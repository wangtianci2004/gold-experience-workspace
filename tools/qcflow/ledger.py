"""小样工单台账：把看板上的每张工单同步进飞书多维表格，再把表里「项目（人工修正）」读回给看板。

一行一张工单，按「工单号」对齐，只改有变化的行，从不删行。「项目（人工修正）」只读不写：
人在表里填了项目名，就写进 events/project-overrides.json，看板按它分组；清空就恢复自动推断。

配置在 private/ledger.json（不含密钥）：
    {"base": "<base_token>", "table": "<table_id>", "cli": ["/home/goldexp/.local/bin/lark-bot"], "extra": []}
cli 是能调飞书开放平台的命令行，按 `<cli> api <METHOD> <path> --data <json> <extra...>` 调用；
lark-cli 和 feishu-cli 都是这个形状（feishu-cli 用 extra=["--as", "bot"]）。
"""
import argparse
import contextlib
import datetime as dt
import json
import subprocess
import sys

import board
from core import BOARD_URL, ROOT, STAGES, STATES, TICKET, QCError, digest, matches, read_json, write_json
from production import DATABASE, connect


CONFIG = ROOT / "private" / "ledger.json"
OVERRIDE_FIELD = "项目（人工修正）"
SYNC_FIELD = "同步时间"
ENV = {
    "HOME": "/home/goldexp",
    "PATH": "/opt/node24/bin:/usr/local/bin:/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
    "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
}
BATCH = 100


class LedgerError(QCError):
    pass


def phase_of(stage):
    phase = None
    for code in STAGES:
        phase = board.PHASES.get(code, phase)
        if code == stage:
            return phase
    return None


def millis(stamp):
    if not stamp:
        return None
    return int(dt.datetime.fromisoformat(stamp).timestamp() * 1000)


def plain(value):
    """多维表格读回来的单元格值统一成 str / int / None，方便和要写的值比较。"""
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, list):
        parts = [item.get("text", "") if isinstance(item, dict) else str(item) for item in value]
        return "".join(parts) or None
    if isinstance(value, dict):
        return value.get("text") or value.get("link") or None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def same(existing, wanted):
    """表里读回的值和要写的值是否一致。数字列读回来是字符串（"6"），按数值比。"""
    have = plain(existing)
    if isinstance(wanted, int) and isinstance(have, str):
        try:
            return float(have) == wanted
        except ValueError:
            return False
    return have == wanted


class Client:
    def __init__(self, config, runner=subprocess.run):
        cli = config.get("cli")
        if not isinstance(cli, list) or not cli or not all(isinstance(part, str) for part in cli):
            raise LedgerError("台账配置缺少 cli")
        self.cli, self.extra, self.runner = cli, list(config.get("extra") or []), runner
        self.base, self.table = config.get("base"), config.get("table")
        if not (isinstance(self.base, str) and self.base.isalnum() and isinstance(self.table, str)
                and self.table.startswith("tbl") and self.table.isalnum()):
            raise LedgerError("台账配置里的 base / table 不对")

    def call(self, method, path, *, data=None, params=None):
        args = [*self.cli, "api", method, f"/open-apis/bitable/v1/apps/{self.base}/tables/{self.table}{path}"]
        if params:
            args += ["--params", json.dumps(params, ensure_ascii=False)]
        if data is not None:
            args += ["--data", json.dumps(data, ensure_ascii=False)]
        result = self.runner(args + self.extra, capture_output=True, text=True, check=False, timeout=45, env=ENV)
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            payload = None
        if result.returncode or not isinstance(payload, dict):
            detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            raise LedgerError(f"飞书接口调用失败（{method} {path}）：{detail[0][:300]}")
        if payload.get("ok") is False or payload.get("code") not in (None, 0):
            raise LedgerError(f"飞书接口返回错误（{method} {path}）：{str(payload.get('msg') or payload)[:300]}")
        if "data" in payload and ("ok" in payload or "code" in payload):
            return payload["data"] or {}
        return payload

    def records(self):
        found, token = {}, None
        for _ in range(50):
            params = {"page_size": 500, **({"page_token": token} if token else {})}
            data = self.call("GET", "/records", params=params)
            for item in data.get("items") or []:
                fields = {name: plain(value) for name, value in (item.get("fields") or {}).items()}
                ticket = fields.get("工单号")
                if matches(TICKET, ticket) and ticket not in found:
                    found[ticket] = (item["record_id"], fields)
            token = data.get("page_token")
            if not data.get("has_more") or not token:
                return found
        raise LedgerError("台账记录太多，翻页没翻完")

    def create(self, rows):
        for offset in range(0, len(rows), BATCH):
            self.call("POST", "/records/batch_create",
                      data={"records": [{"fields": fields} for fields in rows[offset:offset + BATCH]]})

    def update(self, rows):
        for offset in range(0, len(rows), BATCH):
            self.call("POST", "/records/batch_update",
                      data={"records": [{"record_id": key, "fields": fields}
                                        for key, fields in rows[offset:offset + BATCH]]})


def private_titles(store, db_path=DATABASE):
    """工单号 → 送检时的原始标题。只写进多维表格（有权限控制），不上公开看板。"""
    aliases = {record["native"]: record["id"] for record in store.records()}
    titles = {}
    with contextlib.closing(connect(db_path)) as db:
        for native, raw in db.execute("SELECT id, value FROM ticket"):
            alias = aliases.get(digest(native))
            if not alias:
                continue
            try:
                ticket = json.loads(raw)
            except ValueError:
                continue
            title = ticket.get("title") if isinstance(ticket, dict) else None
            if isinstance(title, str) and title.strip():
                titles[alias] = " ".join(title.split())[:200]
    return titles


def desired(row, titles):
    advice = row.get("advice") or {}
    step = board.next_step(row) if row["holder"] != "done" else ""
    waiting = row.get("waiting_on") or ("送检人待确认" if row["holder"] == "human" else None)
    fields = {
        "工单号": row["id"],
        "项目": row["project"],
        "项目来源": row["project_source"],
        "小样名称": titles.get(row["id"]),
        "当前关卡": f'{row["stage"]} {STAGES[row["stage"]]}',
        "阶段": phase_of(row["stage"]),
        "状态": STATES[row["state"]],
        "进度": board.HOLDERS[row["holder"]],
        "等谁": waiting,
        "送检人": row.get("submitter"),
        "出题人": row.get("public_author"),
        "题数": row.get("task_count"),
        "质检结论": advice.get("verdict"),
        "结论摘要": advice.get("summary"),
        "下一步": step or None,
        "飞书原消息": row.get("feishu_link"),
        "看板详情": f"{BOARD_URL}/t/{row['id']}",
        "收件时间": millis(row.get("created_at")),
        "最后更新": millis(row.get("updated_at")),
    }
    return {name: value if value != "" else None for name, value in fields.items()}


def overrides_from(records):
    result = {}
    for ticket, (_, fields) in records.items():
        value = fields.get(OVERRIDE_FIELD)
        if isinstance(value, str):
            label = " ".join(value.split())[:32]
            if label and label.isprintable():
                result[ticket] = label
    return dict(sorted(result.items()))


def write_overrides(store, overrides):
    path = store.events / board.PROJECT_OVERRIDES
    try:
        current = read_json(path, 65536).get("projects")
    except (OSError, ValueError, AttributeError):
        current = None
    if current == overrides:
        return False
    write_json(path, {"projects": overrides}, 0o640)
    return True


def plan(rows, titles, records, stamp):
    creates, updates = [], []
    for row in rows:
        fields = desired(row, titles)
        if row["id"] not in records:
            creates.append({**{k: v for k, v in fields.items() if v is not None}, SYNC_FIELD: stamp})
            continue
        key, existing = records[row["id"]]
        changed = {name: value for name, value in fields.items() if not same(existing.get(name), value)}
        if changed:
            updates.append((key, {**changed, SYNC_FIELD: stamp}))
    return creates, updates


def sync(store=None, config_path=CONFIG, *, dry_run=False, runner=subprocess.run, db_path=DATABASE, clock=None):
    store = store or board.STORE
    config = read_json(config_path, 8192)
    client = Client(config, runner)
    records = client.records()
    # 先落人工修正，再读看板，这样这一轮写回表里的「项目」已经是修正后的。
    overrides = overrides_from(records)
    moved = False if dry_run else write_overrides(store, overrides)
    rows, invalid = board.listing()
    titles = private_titles(store, db_path)
    stamp = int((clock or dt.datetime.now)(dt.timezone.utc).timestamp() * 1000)
    creates, updates = plan(rows, titles, records, stamp)
    if not dry_run:
        client.create(creates)
        client.update(updates)
    return {"tickets": len(rows), "invalid": invalid, "created": len(creates), "updated": len(updates),
            "overrides": len(overrides), "overrides_changed": moved, "dry_run": dry_run}


def main(argv=None):
    parser = argparse.ArgumentParser(description="把小样工单同步进飞书多维表格台账")
    parser.add_argument("command", choices=("sync",))
    parser.add_argument("--dry-run", action="store_true", help="只读表、算差异，不写表也不写修正文件")
    args = parser.parse_args(argv)
    try:
        result = sync(dry_run=args.dry_run)
    except (QCError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"台账同步失败：{error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
