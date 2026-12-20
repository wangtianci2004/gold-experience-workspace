import argparse
import contextlib
import datetime as dt
import json
import re
import sqlite3
import subprocess
from pathlib import Path

from briefs import (infer_brief, public_advice, public_author, public_feishu_link,
                    submitted_metadata, title_bench, title_sender)
from core import (DIGEST, FLOW_VERSION, NATIVE, ROOT, ZONE, QCError, Store, current, digest, matches, now,
                  production_mode, project, read_json, validated_time, write_json)
from progress import review_directory, sync_review


DEPLOY = Path("/home/goldexp/gold-experience-deployment")
DATABASE = DEPLOY / "state/orchestrator.sqlite"
AUTHORITY = Path("/etc/goldexp-qcboard/approvers.json")
ROSTER = Path("/etc/goldexp-qcboard/people.json")
LARK_BOT = Path("/home/goldexp/.local/bin/lark-bot")
MESSAGE = re.compile(r"om_[a-zA-Z0-9]{16,80}")
CHAT = re.compile(r"oc_[a-zA-Z0-9]{16,80}")
THREAD = re.compile(r"omt_[a-zA-Z0-9]{8,80}")
USER = re.compile(r"ou_[a-zA-Z0-9]{16,80}")
LINK_RETRY_SECONDS = 120
QC_VERDICT_TITLE = re.compile(
    r"非常好|较好|中等|差|不满足要求|合格|不合格|改完再发|可发|不能发|返修|打回|通过|质检结论|终验|USABLE"
)
QC_REPLY_SIGNAL = re.compile(
    r"总体评价|总体结论|结论[：:]|必须改|终验|最终\s*USABLE|复检通过|质检通过|不满足要求|"
    r"改完再发|改完.{0,12}发|不建议发|不能发|硬伤|P0\s*候选|P1\s*候选"
)
CARD_CONCLUSION_HEAD = re.compile(r"^\s*(?:\*\*)?(?:结论|总体评价|总体结论|质检结论)(?:\*\*)?\s*[：:]\s*(.+)", re.S)
CARD_ISSUES_HEAD = re.compile(r"^\s*(?:\*\*)?(?:必须改|关键问题|硬伤|主要问题|问题清单|整改清单)")
CARD_NEXT_HEAD = re.compile(r"^\s*(?:\*\*)?(?:下一步|整改建议|处理建议|建议)")
TABLE_ISSUE_COL = re.compile(r"问题|必须改|硬伤|缺陷|整改")
TABLE_DETAIL_COL = re.compile(r"一句话|说明|详情|原因|建议|改法")
BULLET_LINE = re.compile(r"^\s*(?:(\d+)[.、)）]|[-*•])\s*(.*)$")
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


def fetch_thread(db, key):
    if not isinstance(key, str) or not key:
        return {}
    row = db.execute("SELECT value FROM thread WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def thread_applink(chat_id, thread_id):
    return (f"https://applink.feishu.cn/client/thread/open?"
            f"open_chat_id={chat_id}&open_thread_id={thread_id}"
            f"&openchatid={chat_id}&openthreadid={thread_id}&thread_position=-1")


def chat_applink(chat_id):
    return f"https://applink.feishu.cn/client/chat/open?openChatId={chat_id}"


def feishu_origin_info(db, ticket):
    """提取原飞书送检消息的 chat_id / message_id，以及编排库里已有的 thread_id。"""
    origin = origin_trigger(db, ticket)
    if origin.get("source") != "feishu":
        return None
    meta = origin.get("meta") or {}
    chat_id = meta.get("chatId")
    if not matches(CHAT, chat_id):
        return None
    message_id = meta.get("messageId") if matches(MESSAGE, meta.get("messageId")) else None
    thread_id = meta.get("threadId") if matches(THREAD, meta.get("threadId")) else None
    if not thread_id:
        for ref in origin.get("threads") or []:
            if isinstance(ref, dict) and ref.get("source") == "feishu" and isinstance(ref.get("id"), str):
                candidate = (fetch_thread(db, f"feishu:{ref['id']}").get("meta") or {}).get("threadId")
                if matches(THREAD, candidate):
                    thread_id = candidate
                    break
    if not thread_id and message_id:
        for item in ticket.get("inputs") or []:
            key = item.get("triggerId")
            if not key or item.get("context") or item.get("kind") != "trigger":
                continue
            trig = fetch(db, "trigger", key)
            tmeta = trig.get("meta") or {}
            if (trig.get("source") == "feishu" and tmeta.get("chatId") == chat_id
                    and tmeta.get("rootId") == message_id and matches(THREAD, tmeta.get("threadId"))):
                thread_id = tmeta["threadId"]
                break
    return {"chat_id": chat_id, "message_id": message_id, "thread_id": thread_id}


def fetch_message_links(requests, lark_bot=LARK_BOT):
    """用机器人 lark-bot 批量查询飞书原消息的直达 AppLink；不可用或超时时静默返回空映射。"""
    if not requests or not lark_bot or not Path(lark_bot).is_file():
        return {}
    resolved = {}
    items = list(requests.items())
    env = {
        "HOME": "/home/goldexp",
        "PATH": "/opt/node24/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }
    for offset in range(0, len(items), 20):
        chunk = dict(items[offset:offset + 20])
        try:
            result = subprocess.run(
                [str(lark_bot), "im", "+messages-mget", "--message-ids", ",".join(chunk), "--no-reactions"],
                capture_output=True, text=True, check=False, timeout=10, env=env,
            )
            if result.returncode:
                continue
            payload = json.loads(result.stdout)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            continue
        messages = ((payload.get("data") or payload).get("messages")
                    if isinstance(payload, dict) else None)
        if not isinstance(messages, list):
            continue
        for item in messages:
            if not isinstance(item, dict) or item.get("deleted") is True:
                continue
            mid = item.get("message_id")
            if mid not in chunk or item.get("chat_id") != chunk[mid]:
                continue
            if link := public_feishu_link(item.get("message_app_link")):
                resolved[mid] = link
    return resolved


def needs_link_lookup(record, info, observed, now_epoch):
    if not info or not info.get("message_id") or info.get("thread_id"):
        return False
    existing = record.get("feishu_link") or ""
    if "/client/thread/open?" in existing or "/client/message/link/open?" in existing:
        return False
    checked = validated_time(record.get("feishu_link_checked_at"))
    if checked:
        checked_epoch = dt.datetime.fromisoformat(checked).timestamp()
        if observed in ("closed", "stopped") and "position=" in existing:
            return False
        if now_epoch - checked_epoch < LINK_RETRY_SECONDS:
            return False
    return True


def _safe_workspace_file(path, workspace, limit):
    try:
        raw = Path(path)
        if raw.is_symlink():
            return None
        base = Path(workspace).resolve(strict=True)
        target = raw.resolve(strict=True)
        if not base.is_dir() or not target.is_relative_to(base):
            return None
        info = target.lstat()
        if not target.is_file() or not 0 < info.st_size <= limit:
            return None
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _version_cutoff_epoch(record):
    for event in reversed(record.get("events") or []):
        if event.get("type") == "package.scanned" and event.get("new_version") is True:
            stamp = validated_time(event.get("at"))
            if stamp:
                return dt.datetime.fromisoformat(stamp).timestamp() - 30.0
    return None


def _parse_bullets(text, *, drop_heading=True):
    lines = text.splitlines()
    if drop_heading and lines:
        lines = lines[1:]
    numbered_raw = []
    items = []
    for raw in lines:
        if not raw.strip():
            continue
        match = BULLET_LINE.match(raw)
        if match:
            num, body = match.group(1), match.group(2)
            if num is not None:
                numbered_raw.append(body)
            item = body.strip()
            if item:
                items.append(item)
        else:
            items.append(raw.strip())
    # 兼容 dafeiyu-card 旧模板把字符串按单字拆成「1. 出 / 2. 题 / 3. 方…」的异常输出。
    if len(numbered_raw) >= 4 and all(len(part) <= 1 for part in numbered_raw):
        reconstructed = "".join(part if part else " " for part in numbered_raw).strip()
        return [reconstructed] if reconstructed else []
    return items


def _card_markdowns(elements):
    markdowns, tables = [], []
    if not isinstance(elements, list):
        return markdowns, tables
    for elem in elements:
        if not isinstance(elem, dict):
            continue
        tag = elem.get("tag")
        if tag == "markdown" and isinstance(elem.get("content"), str):
            markdowns.append(elem["content"])
        elif tag == "table":
            tables.append(elem)
        elif tag == "column_set":
            for col in elem.get("columns") or []:
                if isinstance(col, dict):
                    sub_md, sub_tbl = _card_markdowns(col.get("elements") or [])
                    markdowns.extend(sub_md)
                    tables.extend(sub_tbl)
    return markdowns, tables


def _extract_table_issues(tables):
    for table in tables:
        columns = table.get("columns") or []
        rows = table.get("rows") or []
        if not isinstance(columns, list) or not isinstance(rows, list) or not rows:
            continue
        issue_col = detail_col = None
        for col in columns:
            if not isinstance(col, dict):
                continue
            name, label = col.get("name"), col.get("display_name") or ""
            if not isinstance(name, str):
                continue
            if issue_col is None and TABLE_ISSUE_COL.search(label):
                issue_col = name
            elif detail_col is None and name != issue_col and TABLE_DETAIL_COL.search(label):
                detail_col = name
        if not issue_col:
            continue
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            issue = str(row.get(issue_col) or "").strip()
            detail = str(row.get(detail_col) or "").strip() if detail_col else ""
            if not issue:
                continue
            entry = f"{issue}：{detail}" if detail and detail not in issue else issue
            items.append(entry)
        if items:
            return items
    return []


def parse_card_advice(card_data):
    """从黄金体验已发出的飞书质检结果卡片提取最终结论与整改建议，跳过非质检说明卡片。"""
    if not isinstance(card_data, dict):
        return None
    title = (((card_data.get("header") or {}).get("title") or {}).get("content") or "").strip()
    elements = (card_data.get("body") or {}).get("elements") or []
    markdowns, tables = _card_markdowns(elements)
    conclusion = None
    issue_items, next_items = [], []
    for block in markdowns:
        if conclusion is None and (match := CARD_CONCLUSION_HEAD.match(block)):
            conclusion = match.group(1).strip()
        elif not issue_items and CARD_ISSUES_HEAD.match(block):
            issue_items = _parse_bullets(block, drop_heading=True)
        elif not next_items and CARD_NEXT_HEAD.match(block):
            next_items = _parse_bullets(block, drop_heading=True)
    if not conclusion and not QC_VERDICT_TITLE.search(title):
        return None
    table_items = _extract_table_issues(tables)
    if len(next_items) >= 2:
        items = next_items[:5]
    elif len(issue_items) >= 2:
        items = issue_items[:5]
    elif len(table_items) >= 2:
        if next_items:
            items = table_items[:4] + [next_items[0]]
        elif len(table_items) > 5:
            items = table_items[:4] + [f"其余 {len(table_items) - 4} 项详见飞书完整报告"]
        else:
            items = table_items[:5]
    else:
        items = next_items or issue_items or table_items
    return public_advice({"verdict": title, "summary": conclusion, "items": items})


def parse_reply_advice(text):
    """从无卡片工单的已交付文字回复提取最新质检结论与建议。"""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r"^\s*已交付\s*", "", text).strip()
    cleaned = re.sub(r"\n+\s*监控继续[^\n]*$", "", cleaned).strip()
    if not cleaned or not QC_REPLY_SIGNAL.search(cleaned):
        return None
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n+", cleaned) if part.strip()]
    if not paragraphs:
        return None
    verdict = None
    summary = None
    items = []
    prose = []
    for para in paragraphs:
        lines = [line.strip() for line in para.splitlines() if line.strip()]
        if not lines:
            continue
        first = lines[0]
        if re.match(r"^(?:完整)?(?:质检)?报告[：:]\s*https?://", first):
            continue
        if len(lines) > 1 and any(BULLET_LINE.match(line) for line in lines[1:]):
            if BULLET_LINE.match(first):
                items.extend(_parse_bullets(para, drop_heading=False))
            else:
                if CARD_ISSUES_HEAD.match(first) or CARD_NEXT_HEAD.match(first) or first.endswith(("：", ":")):
                    if not verdict and len(first) <= 100 and not CARD_ISSUES_HEAD.match(first) and not CARD_NEXT_HEAD.match(first):
                        prose.append(first.rstrip("：:"))
                    items.extend(_parse_bullets(para, drop_heading=True))
                else:
                    prose.append(first)
                    items.extend(_parse_bullets(para, drop_heading=True))
            continue
        if len(lines) == 1 and BULLET_LINE.match(first):
            items.extend(_parse_bullets(para, drop_heading=False))
            continue
        if re.match(r"^下一步[：:]", first):
            items.append(re.sub(r"^下一步[：:]\s*", "", para).strip())
            continue
        if re.match(r"^(?:我实际跑过的|没做的)[：:]", first):
            continue
        prose.append(para)
    if prose:
        lead = prose[0]
        head_match = re.match(r"^(?:总体评价|总体结论|结论)[：:]\s*(.+)", lead, re.S)
        if head_match:
            rest = head_match.group(1).strip()
            parts = re.split(r"(?<=[。！？])\s*", rest, maxsplit=1)
            verdict = parts[0].strip()
            if len(parts) > 1 and parts[1].strip():
                summary = parts[1].strip()
        else:
            lead_clean = lead.rstrip("：:")
            if len(lead_clean) <= 100 and len(prose) > 1:
                verdict = lead_clean
                summary = prose[-1]
            elif len(lead_clean) <= 100 and items:
                verdict = lead_clean
            else:
                parts = re.split(r"(?<=[。！？])\s*", lead_clean, maxsplit=1)
                verdict = parts[0].strip()
                if len(parts) > 1 and parts[1].strip():
                    summary = parts[1].strip()
        if not summary and len(prose) > 1:
            summary = prose[-1]
    return public_advice({"verdict": verdict, "summary": summary, "items": items[:5]})


def parse_g8_advice(text):
    """兜底：尚未发卡片或回复、但已落盘 G8.md 时提取结论与必须改项。"""
    if not isinstance(text, str) or not text.strip():
        return None
    verdict = None
    summary = None
    items = []
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("##"):
            section = line.lstrip("#").strip()
            continue
        if not verdict and (m := re.match(r"^(?:[-*]\s*)?(?:总体评价|总体结论|结论)[：:]\s*(.+)", line)):
            verdict = m.group(1).strip()
            continue
        if section and "结论" in section:
            if not verdict:
                verdict = line.lstrip("-* ").strip()
            elif not summary:
                summary = line.lstrip("-* ").strip()
        elif section and re.search(r"必须改|问题|建议", section):
            if BULLET_LINE.match(line):
                items.extend(_parse_bullets(line, drop_heading=False))
    return public_advice({"verdict": verdict, "summary": summary, "items": items[:5]})


def extract_qc_advice(db, native_id, ticket, record, workspace, observed):
    """按优先级提取最终质检建议：已发结果卡片 → outbox 完整回复 → say 日志回复 → 终检 G8.md。"""
    cutoff = _version_cutoff_epoch(record)
    delivered_texts = []
    if workspace:
        say_file = _safe_workspace_file(Path(workspace) / ".dafeiyu-say.jsonl", workspace, 4 * 1024 * 1024)
        if say_file:
            cards = []
            try:
                lines = say_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            for line in lines:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                at = entry.get("at")
                if cutoff is not None and isinstance(at, (int, float)) and at < cutoff:
                    continue
                kind = entry.get("kind")
                if kind in ("card", "card-update") and isinstance(entry.get("file"), str):
                    cards.append(entry["file"])
                elif isinstance(entry.get("text"), str) and entry["text"].lstrip().startswith("已交付"):
                    delivered_texts.append(entry["text"])
            for card_ref in reversed(cards):
                card_path = _safe_workspace_file(card_ref, workspace, 256 * 1024)
                if not card_path:
                    continue
                try:
                    card_data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    continue
                if advice := parse_card_advice(card_data):
                    return advice
    # outbox 里已发出的 reply 保存完整原文（.dafeiyu-say.jsonl 的 text 会被截断到 200 字），优先于 say 文本。
    allow_outbox = True
    if cutoff is not None:
        ended_at = validated_time((ticket.get("ended") or {}).get("at"))
        assigns = ticket.get("assignments") or []
        last_rep_at = validated_time(((assigns[-1].get("report") or {}).get("at")) if assigns else None)
        latest_at = ended_at or last_rep_at
        allow_outbox = bool(latest_at and dt.datetime.fromisoformat(latest_at).timestamp() >= cutoff)
    if allow_outbox:
        rows = db.execute(
            "SELECT value FROM outbox WHERE json_extract(value, '$.ticketId') = ? ORDER BY rowid DESC",
            (native_id,),
        ).fetchall()
        for (raw,) in rows:
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            if item.get("kind") != "reply" or item.get("status") != "sent":
                continue
            if advice := parse_reply_advice(item.get("text")):
                return advice
    for text in reversed(delivered_texts):
        if advice := parse_reply_advice(text):
            return advice
    if workspace and (observed in ("closed", "stopped") or current(project(record))["state"] != "RUNNING"):
        folder = review_directory(record)
        if folder:
            g8_file = _safe_workspace_file(folder / "G8.md", workspace, 256 * 1024)
            if g8_file:
                try:
                    if advice := parse_g8_advice(g8_file.read_text(encoding="utf-8", errors="replace")):
                        return advice
                except OSError:
                    pass
    return None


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


def sync(store, db_path=DATABASE, *, advisory=None, fetch_links=fetch_message_links):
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
        targets = []
        pending_mget = {}
        now_epoch = dt.datetime.now(dt.timezone.utc).timestamp()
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
                    known[digest(native)] = alias
            if not alias:
                continue
            observed = observed_runtime(ticket)
            snapshot = store.load(alias)
            info = None if snapshot["legacy"] else feishu_origin_info(db, ticket)
            if info and len(pending_mget) < 20 and needs_link_lookup(snapshot, info, observed, now_epoch):
                pending_mget[info["message_id"]] = info["chat_id"]
            targets.append((native, ticket, alias, observed, info))
        resolved_links = fetch_links(pending_mget) if pending_mget else {}
        checked_stamp = now() if pending_mget else None
        for native, ticket, alias, observed, info in targets:
            brief = infer_brief(ticket.get("title"))
            workspace = (ticket.get("execution") or {}).get("directory")
            snapshot = store.load(alias)
            advice = (None if snapshot["legacy"]
                      else extract_qc_advice(db, native, ticket, snapshot, workspace, observed))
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
                    if advisory and observed != "stopped":
                        changed = sync_review(store, record, workspace) or changed
                if changed and observed in ("closed", "stopped") and store.state(record)["runtime"] != observed:
                    store.append(record, "runtime.recorded", runtime=observed)
                facts = public_facts(db, ticket, roster, names, record)
                if not record["legacy"]:
                    link = None
                    if info:
                        if info["thread_id"]:
                            link = thread_applink(info["chat_id"], info["thread_id"])
                        elif info["message_id"] and info["message_id"] in resolved_links:
                            link = resolved_links[info["message_id"]]
                        else:
                            existing = public_feishu_link(record.get("feishu_link"))
                            if existing and info["chat_id"] in existing:
                                link = existing
                            else:
                                link = chat_applink(info["chat_id"])
                    facts["feishu_link"] = link
                    facts["advice"] = advice
                checked_updated = False
                if (checked_stamp and info and info.get("message_id") in pending_mget
                        and record.get("feishu_link_checked_at") != checked_stamp):
                    record["feishu_link_checked_at"] = checked_stamp
                    checked_updated = True
                restated = any(record.get(field) != value for field, value in facts.items())
                if changed or restated or checked_updated or record.get("brief", {}) != brief:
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
