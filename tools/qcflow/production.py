import argparse
import contextlib
import datetime as dt
import json
import re
import sqlite3
import subprocess
from pathlib import Path

from briefs import infer_brief, public_author, submitted_metadata, title_bench, title_sender
from core import (DIGEST, FLOW_VERSION, NATIVE, ROOT, ZONE, QCError, Store, current, digest, matches, now,
                  production_mode, project, read_json, validated_time, write_json)
from progress import sync_review


DEPLOY = Path("/home/goldexp/gold-experience-deployment")
DATABASE = DEPLOY / "state/orchestrator.sqlite"
AUTHORITY = Path("/etc/goldexp-qcboard/approvers.json")
ROSTER = Path("/etc/goldexp-qcboard/people.json")
MESSAGE = re.compile(r"om_[a-zA-Z0-9]{16,80}")
USER = re.compile(r"ou_[a-zA-Z0-9]{16,80}")
FORMATS = {
    "budget": re.compile(r"质检预算\s+(GE-\d{8}-\d{2,5})\s+([0-9a-f]{64})"),
    "release": re.compile(r"质检放行\s+(GE-\d{8}-\d{2,5})\s+([0-9a-f]{64})\s+([0-9a-f]{64})(?:\s+(抽检通过))?"),
}
QC_TITLE = re.compile(r"(?:质检|小样验收|小样审核|小样复检|样包复检|质检复盘)")


def connect(path=DATABASE):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)


def fetch(db, table, key):
    if table not in ("ticket", "trigger", "disposition"):
        raise QCError("原工单读取类型不受支持")
    row = db.execute(f"SELECT value FROM {table} WHERE id = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def native_ticket(key):
    if not matches(NATIVE, key):
        raise QCError("需要当前会话的原工单编号")
    with contextlib.closing(connect()) as db:
        ticket = fetch(db, "ticket", key)
        if not ticket:
            raise QCError("原编排器中没有这张工单")
        return ticket


def auto_qc(ticket):
    return "auto-sample-qc" in (ticket.get("mandate", {}).get("basis", {}).get("rules") or [])


def observed_runtime(ticket):
    if ended := ticket.get("ended"):
        return "stopped" if ended.get("by") == "human" else "closed"
    assignments = ticket.get("assignments") or []
    latest = assignments[-1] if isinstance(assignments, list) and assignments else {}
    status = latest.get("state")
    if status == "pending":
        return "queued"
    if status in ("running", "active") and not latest.get("report") and not ticket.get("attention"):
        return "running"
    return "idle"


def people_roster(path=ROSTER):
    """open_id 到真名的花名册，由人维护；没有这个文件就只能从工单标题里认人。"""
    try:
        data = read_json(path, 65536)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    roster = {}
    for key, value in data.items():
        name = public_author(value if isinstance(value, str) else (value or {}).get("name"))
        if matches(USER, key) and name:
            roster[key] = name
    return roster


def title_actor(db, ticket):
    """这张工单是谁发来的（飞书 open_id）加上标题里的署名，两者都拿不准就返回空。"""
    origin = origin_trigger(db, ticket)
    actor = (origin.get("actor") or {}).get("id")
    if origin.get("source") != "feishu" or origin.get("human") is not True or not matches(USER, actor):
        return None, None
    return actor, title_sender(ticket.get("title"))


def known_senders(db, rows, minimum=2):
    """在所有工单标题里至少被认出 minimum 次的名字，用来给单条标题的解析结果做佐证。

    单条标题的解析会出错（把『打招呼』『bearing-demo』这种词当成人名），所以一个名字要在
    整个工单表里出现过不止一次才敢往公开页面上写。看板是公开页面，写错同事的名字比写
    『待确认』糟糕得多。

    注意这里只统计名字出现的次数，不把名字绑到某个 open_id 上：提工单的人（origin trigger
    actor）和标题里写的送检人经常不是同一个人——有人专门替别人转单——把两者对应起来会把
    转单人的名字安到别人的小样上。次数只增不减，所以已经公开过的名字不会因为来了新工单
    而忽然变掉或消失。
    """
    counts = {}
    for native, raw in rows:
        if not matches(NATIVE, native):
            continue
        try:
            ticket = json.loads(raw)
        except ValueError:
            continue
        if name := title_sender(ticket.get("title")):
            counts[name] = counts.get(name, 0) + 1
    return frozenset(name for name, count in counts.items() if count >= minimum)


def public_facts(db, ticket, roster, names, record):
    """送检人和按名称推断的 Bench：看板要显示到具体是谁，但不替代已声明的出题人。"""
    actor, name = title_actor(db, ticket)
    # 人工花名册按 open_id 认人，是唯一可信的「提单人是谁」；没有花名册就只认这张工单
    # 自己的标题写了谁，且这个名字在别处也出现过。绝不拿别的工单的署名安到这一张上。
    submitter = roster.get(actor) if actor else None
    submitter = submitter or (name if name in names else None)
    package = Path((record.get("scan") or {}).get("package") or "").name
    return {"submitter": submitter,
            "title_bench": title_bench(" ".join(filter(None, (ticket.get("title"), package))))}


def sync(store, db_path=DATABASE, *, advisory=None):
    if advisory is None:
        advisory = production_mode() == "advisory"
    checkpoint = store.private / "producer-start.json"
    first = not checkpoint.exists()
    activation = now() if first else read_json(checkpoint)["at"]
    known = {ticket["native"]: ticket["id"] for ticket in store.records()}
    synced = 0
    with contextlib.closing(connect(db_path)) as db:
        rows = db.execute("SELECT id, value FROM ticket ORDER BY json_extract(value, '$.createdAt')").fetchall()
        # 人工维护的花名册是唯一的 open_id → 真名来源；标题解析出的名字另要佐证。
        roster = people_roster()
        names = known_senders(db, rows)
        for native, raw in rows:
            if not matches(NATIVE, native):
                continue
            ticket = json.loads(raw)
            alias = known.get(digest(native))
            if not alias and not ticket.get("ended"):
                created = validated_time(ticket.get("createdAt"))
                legacy = not created or created < activation
                if auto_qc(ticket) or first and QC_TITLE.search(ticket.get("title") or ""):
                    alias = store.intake(native, created_at=created, legacy=legacy, confirmed=auto_qc(ticket))["id"]
            if not alias:
                continue
            observed = observed_runtime(ticket)
            brief = infer_brief(ticket.get("title"))
            with store.lock():
                record = store.load(alias)
                changed = store.state(record)["runtime"] != observed
                if changed and observed not in ("closed", "stopped"):
                    store.append(record, "runtime.recorded", runtime=observed)
                if not record["legacy"]:
                    metadata = ticket_metadata(db, ticket)
                    for field in ("public_bench", "public_author"):
                        if record.get(field) != metadata.get(field):
                            if metadata.get(field) is None:
                                record.pop(field, None)
                            else:
                                record[field] = metadata[field]
                            changed = True
                    workspace = (ticket.get("execution") or {}).get("directory")
                    if advisory and observed != "stopped":
                        changed = sync_review(store, record, workspace) or changed
                if changed and observed in ("closed", "stopped") and store.state(record)["runtime"] != observed:
                    store.append(record, "runtime.recorded", runtime=observed)
                facts = public_facts(db, ticket, roster, names, record)
                restated = any(record.get(field) != value for field, value in facts.items())
                if changed or restated or record.get("brief", {}) != brief:
                    for field, value in facts.items():
                        if value is None:
                            record.pop(field, None)
                        else:
                            record[field] = value
                    record["brief"] = brief
                    store.persist(record)
            synced += 1
    if first:
        write_json(checkpoint, {"at": activation})
    write_json(store.events / "heartbeat.json", {"at": now(), "tickets": synced}, 0o640)
    return synced


def fetch_message(message_id):
    result = subprocess.run(
        ["/usr/local/bin/feishu-cli", "--config", "/etc/goldexp-qcboard/feishu-cli.yaml",
         "msg", "get", message_id, "--output", "json"],
        capture_output=True, check=False, timeout=8,
        env={"HOME": "/var/lib/goldexp-qc-receipts", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
    )
    if result.returncode:
        raise QCError("飞书回执查询失败")
    response = json.loads(result.stdout)
    items = (response.get("data") or response).get("items")
    if isinstance(items, list) and len(items) == 1:
        return items[0]
    return response if response.get("message_id") == message_id else {}


def origin_trigger(db, ticket):
    return fetch(db, "trigger", (ticket.get("origin") or {}).get("triggerId"))


def ticket_metadata(db, ticket):
    origin = origin_trigger(db, ticket)
    origin_id = (ticket.get("origin") or {}).get("triggerId")
    if (origin.get("source") != "feishu" or origin.get("human") is not True or not origin.get("actor")
            or fetch(db, "disposition", origin_id).get("filtered")):
        return {}
    fields = {}

    def collect(message):
        for key, value in submitted_metadata(message.get("text")).items():
            values = fields.setdefault(key, set())
            if value is None or value == "UNKNOWN":
                values.clear()
            else:
                values.add(value)

    collect(origin)
    for item in ticket.get("inputs") or []:
        key = item.get("triggerId")
        if not key or key == origin_id or item.get("context") or item.get("kind") != "trigger":
            continue
        message = fetch(db, "trigger", key)
        if (message.get("source") != "feishu" or message.get("human") is not True
                or message.get("actor") != origin["actor"] or fetch(db, "disposition", key).get("filtered")):
            continue
        collect(message)
    result = {key: next(iter(values)) for key, values in fields.items() if len(values) == 1}
    if "public_bench" in fields and "public_bench" not in result:
        result["public_bench"] = "UNKNOWN"
    return result


def canonical_message(trigger, read_message):
    if trigger.get("source") != "feishu":
        return None
    message_id = (trigger.get("meta") or {}).get("messageId")
    if not matches(MESSAGE, message_id):
        return None
    message = read_message(message_id)
    sender = message.get("sender") or {}
    if (message.get("message_id") != message_id or not isinstance(message.get("chat_id"), str)
            or message.get("deleted") is True or sender.get("sender_type") != "user"
            or sender.get("id_type") != "open_id" or not matches(USER, sender.get("id"))):
        return None
    return message


def thread_key(message):
    return (message["chat_id"], message.get("thread_id") or message.get("root_id") or message["message_id"])


def authorized_messages(db, ticket, permitted, earliest, origin, read_message):
    if not permitted or not origin:
        return
    anchor = thread_key(origin)
    for item in ticket.get("inputs") or []:
        key = item.get("triggerId")
        if not key or item.get("context") or item.get("kind") != "trigger":
            continue
        trigger = fetch(db, "trigger", key)
        if not isinstance(trigger.get("text"), str) or not any(
            pattern.fullmatch(trigger["text"].strip()) for pattern in FORMATS.values()
        ):
            continue
        if fetch(db, "disposition", key).get("filtered"):
            continue
        message = canonical_message(trigger, read_message)
        if (not message or message["message_id"] == origin["message_id"] or thread_key(message) != anchor
                or message["sender"]["id"] not in permitted or message.get("msg_type") != "text"):
            continue
        try:
            stamp = dt.datetime.fromtimestamp(int(message["create_time"]) / 1000, ZONE).isoformat(timespec="microseconds")
            text = json.loads(message["body"]["content"])["text"]
        except (ValueError, OverflowError, OSError, KeyError, TypeError):
            continue
        if stamp >= earliest and isinstance(text, str) and len(text) <= 400:
            yield stamp, message["message_id"], message["sender"]["id"], text.strip()


def verify_receipts(store, db_path=DATABASE, authority=AUTHORITY, read_message=fetch_message):
    policy = read_json(authority, 8192)
    roles = {name: frozenset(policy.get(name, [])) for name in FORMATS}
    records = {row["native"]: row for row in store.records()}
    saved = {"budget": 0, "release": 0}
    with contextlib.closing(connect(db_path)) as db:
        for native_id, raw in db.execute("SELECT id, value FROM ticket"):
            record = records.get(digest(native_id))
            if not record:
                continue
            native = json.loads(raw)
            view = current(project(record))
            alias = record["id"]
            proposal = record.get("proposal")
            origin = None
            if proposal and matches(DIGEST, proposal.get("id")) and proposal.get("at"):
                path = store.root / "budgets" / f"{alias}-{proposal['id']}.json"
                try:
                    receipt = read_json(path, 8192)
                except (OSError, ValueError):
                    receipt = {}
                if (receipt.get("source") != "feishu-api" or receipt.get("ticket") != alias
                        or receipt.get("proposal") != proposal["id"]
                        or (validated_time(receipt.get("approved_at")) or "") < proposal["at"]):
                    origin = canonical_message(origin_trigger(db, native), read_message) if roles["budget"] else None
                    for stamp, key, actor, text in authorized_messages(
                        db, native, roles["budget"], proposal["at"], origin, read_message
                    ):
                        candidate = FORMATS["budget"].fullmatch(text)
                        if candidate and candidate.groups() == (alias, proposal["id"]):
                            write_json(path, {"ticket": alias, "proposal": proposal["id"], "approved_at": stamp,
                                              "message_digest": digest(key), "signer_digest": digest(actor),
                                              "source": "feishu-api"}, 0o640)
                            saved["budget"] += 1
                            break
            if not roles["release"] or view["state"] != "QC_PASSED" or not all(
                matches(DIGEST, view[field]) for field in ("freeze", "release")
            ):
                continue
            existing = store.approval(alias, view["freeze"])
            if current(project(record), existing)["signed"]:
                continue
            artifact = (record.get("release") or {}).get("artifact") or {}
            if not matches(DIGEST, artifact.get("sha256")) or record["release"]["id"] != view["release"]:
                continue
            origin = origin or canonical_message(origin_trigger(db, native), read_message)
            for stamp, key, actor, text in authorized_messages(
                db, native, roles["release"], view["verdict_at"], origin, read_message
            ):
                candidate = FORMATS["release"].fullmatch(text)
                if not candidate or candidate.groups()[:3] != (alias, view["freeze"], view["release"]):
                    continue
                if view["sampled"] and candidate[4] is None:
                    continue
                receipt = {"ticket": alias, "freeze": view["freeze"], "release": view["release"],
                           "verdict_seq": view["verdict_seq"], "sample_reviewed": candidate[4] is not None,
                           "artifact_sha256": artifact["sha256"], "watermark": FLOW_VERSION, "signed_at": stamp,
                           "message_digest": digest(key), "signer_digest": digest(actor), "source": "feishu-api"}
                write_json(store.approvals / f"{alias}-{view['freeze']}.json", receipt, 0o640)
                saved["release"] += 1
                break
    return saved


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("sync", "verify-receipts"))
    options = parser.parse_args()
    store = Store(ROOT)
    print(json.dumps(sync(store) if options.action == "sync" else verify_receipts(store)))
