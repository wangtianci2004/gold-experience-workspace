import collections
import datetime as dt
import html
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from briefs import BENCH_NAMES, describe
from core import (BRANCHES, CHECKS, FINAL, REASONS, ROOT, STAGES, STATES,
                  TICKET, Store, current, matches, project, read_json, validated_time)


STORE = Store(Path(os.environ.get("GOLDEXP_BOARD_ROOT", ROOT)))
BOARD_CUTOVER = "2026-12-18T14:04:53.712000+08:00"
RESULTS = {"pass": "通过", "fail": "需处理", "na": "不适用", "unverified": "未验证"}
ACTIVE = set(STATES) - FINAL
RUNTIMES = {"queued": "排队", "running": "执行中", "idle": "待续办", "closed": "原单已结束", "stopped": "已终止"}
PHASES = {"G0": "前置质检", "G3.5": "模型运行与难度", "G7": "验收与放行"}
OUTCOMES = FINAL | {"QC_PASSED"}
# 流程没有在往前走的状态。STOPPED 和 INVALIDATED 也要算进来，
# 否则「冻结版本已失效」「已停止」的单子会被画成蓝色的「正在进行」。
HALTED = {"NEEDS_FIX", "WAIT_HUMAN", "DIFFICULTY_FAIL", "REJECTED", "STOPPED", "INVALIDATED"}
OWNER = "王天赐"
HUMAN_ACTORS = frozenset({"出题方", "交办人", "负责人", "终审人"})
ACTOR_NAMES = {
    "出题方": "出题人",
    "交办人": "交办人",
    "质检侧": "质检机器人",
    "质检侧与合同方": "质检机器人 + 合同口径的人",
    "质检机器人": "质检机器人",
    "负责人": "负责人",
    "终审人": "终审人",
}
ACTOR_HINTS = {
    "出题方": "请联系提交这份小样的人修复",
    "交办人": "请联系发来这份小样的负责人",
    "质检侧": "黄金体验自己处理，不用等人",
    "质检侧与合同方": "黄金体验先核，口径对不上再找人",
    "质检机器人": "黄金体验自己处理，不用等人",
    "负责人": f"{OWNER} / Jiaqi Chen 拍板",
    "终审人": f"{OWNER} / Jiaqi Chen 签字",
}
PLAIN_REASON = {
    "materials": "不知道按什么标准算过关，先把需求文档或要对标的原 Bench 给到。",
    "budget": "要花机时跑模型了，先等预算回执。",
    "structure": "包里缺文件或目录对不上，得重新打包。",
    "contract": "同一件事在题面、配置、交付说明里写的数不一样（比如时限），先统一。",
    "verifier": "题面、环境或判分有能复现的毛病：这些题照说明跑不出该有的结果，或者判分能被绕过。",
    "evidence": "有关键检查没留下能核的证据，不能算查过。",
    "comparison": "和原 Bench 比出来的结论有分歧，要人复核。",
    "below_bench": "粗看下来比原 Bench 的题还浅，先返修，别急着花钱跑。",
    "package": "和约定的基准差太远，退回重做。",
    "small_fix": "都是小毛病，黄金体验已经另开一个会话自己在改，不用等人。",
    "rescore": "只动了判分，用存下来的提交物重算分，不重跑模型。",
    "repair_failed": "改完没通过定向复检，还得再改。",
    "difficulty": "实测下来太好做，难度不够，要加难。",
    "difficulty_limit": "已经加难两轮了，要人拍板：降档交付、换题，还是停。",
    "snapshot": "没有完整的提交物快照，以后改判分就没法免费重算。",
    "rollout": "运行中断，或者结果还没对上账。",
    "delivery": "交付包又动过了，终检要重来。",
    "drift": "文件变过，定的版本作废，要重新定版。",
    "signoff": "技术质检过了，等人对这一版签字才能外发。",
    "sample": "命中首批抽检，等人复核加签字。",
    "recorded": "原流程的技术质检结论已经记下来了。",
    "signed": "已经签字，交付标记齐了。",
    "queued": "已接单，等执行会话开工。",
    "legacy": "接入新流程之前的老单，关卡要靠执行会话补记。",
    "runtime_idle": "执行会话暂时没动静，等它续办。",
    "closed": "原工单已经结束，但还没有能核实的质检结论。",
    "cancelled": "这一单已经停了。",
}
GATE_PLAIN = {
    "G0": "先说清楚这批题按什么标准算过关。",
    "G1": "花钱之前先翻一遍包：缺不缺文件、跟官方题重不重、题是不是太浅。",
    "G2": "真动手查题：题面、环境、判分对不对得上，参考解跑不跑得通。",
    "G3": "把这一版定死。定死之后再改题面或环境，已经跑过的就全白跑。",
    "G3.5": "定版后先让最强的模型每题试一次。一次就做出来，说明题太简单。",
    "G4": "正式跑模型，或者核已经跑过的轨迹。全流程只有这一步花钱。",
    "G5": "算通过率，把超时、限流、环境坏了和模型真不会分开。",
    "G6": "和原 Bench 的题逐项比：我们是更难、持平，还是更浅。",
    "G7": "最后一遍：报告里每句话都能找到出处，包干净、校验和对得上。",
    "G8": "写下这一版的技术质检结论。质检过了不等于能外发，外发要人签字。",
}
GATE_GUIDE = {
    "G0": (
        "收件后确认适用需求、版本和原 Bench，定下通过率区间、模型、次数和时限。",
        "需求、版本和评测口径可核对；无需求文档时写明参照的原 Bench，有花费须先获批。",
    ),
    "G1": (
        "在正式跑之前先筛题包：查文件与分布、官方和内部重复、占位与泄露，再用接近的官方题粗比质量与预计难度。",
        "包齐且没有证据确凿的硬伤才建议继续；明显低于原 Bench 建议先返修，粗比不算实测。",
    ),
    "G2": (
        "对照题面、环境和判分三者的契约，实跑参考解、空提交和反例。",
        "环境能跑、参考解至少两次满分、空提交零分、错解拿不到分；关键检查未验证不算通过。",
    ),
    "G3": (
        "固定本次测试的版本，核对题面、配置和交付说明里的时限、模型、次数是否一致。",
        "版本可核验、运行口径一致、前置阻断问题已清；需要新跑时，预算须已获批。",
    ),
    "G3.5": (
        "这是可选检查：获授权后，用难度锚点模型对定版题目每题试解一次。",
        "一次解出提示可能偏易，需复核；没解出不代表达标。探针不计入正式通过率。",
    ),
    "G4": (
        "有合规轨迹就复核；需要补跑时，在明确授权后按同一版本和约定口径运行。",
        "每个计划路次都有结果或未完成的原因，运行配置、轨迹和汇总能对上。",
    ),
    "G5": (
        "从有效轨迹重算通过率，把超时、限流、环境故障与模型能力不足分开，排查假难度。",
        "有效次数足够、通过率落在约定区间，且难度不是由判分卡点制造的；证据不足就写无法判断。",
    ),
    "G6": (
        "在相同条件下与官方题对比正确性、难度、真实性和判分可靠性，说明优于、持平还是低于。",
        "判定有证据；无官方对照时注明替代基准，不可比则不下结论。六维精对标当前只给改进建议。",
    ),
    "G7": (
        "逐项核对报告事实，在干净环境解包检查，模拟接收方拿到交付包。",
        "报告每项事实有出处，交付包版本唯一、无内部信息、校验和一致，解包终检通过。",
    ),
    "G8": (
        "记录本轮技术质检结论，复查上一轮遗留问题和同源题，确认检查与证据都对应这一版。",
        "结论和复查结果都有记录；质检完成不等于可外发，外发须由人对这一版签字。",
    ),
}
GUIDE_HINT = ('<p class="guide-hint">悬停或点按关卡查看说明和标准。'
              '<span>新增检查目前只作记录和提示，不自动拦截。</span></p>')


def esc(value):
    return html.escape(str(value))


def operator_reason(reason):
    return REASONS.get(reason, ("", ""))


def next_step(row):
    """把『下一步 · 出题方』落到具体是谁。认不出来就直说认不出来，不猜。"""
    actor = row.get("next_actor")
    if not actor or actor == "—":
        return ""
    role = ACTOR_NAMES.get(actor, actor)
    author, submitter = row.get("public_author"), row.get("submitter")
    if actor == "出题方" and author:
        relay = f"，{submitter} 转交" if submitter and submitter != author else ""
        return f"找 {author} 改（{role}{relay}）"
    if actor == "出题方" and submitter:
        return f"找 {submitter} 改（这个包由 {submitter} 送检；{role}没署名，请 {submitter} 转交）"
    if actor == "交办人" and submitter:
        return f"找 {submitter}（{role}，这个包由 {submitter} 发来）"
    if actor in ("负责人", "终审人"):
        return f"找 {OWNER}（{role}）"
    hint = ACTOR_HINTS.get(actor)
    step = f"{role} · {hint}" if hint else role
    if submitter and actor != "质检机器人":
        step += f"，要找人找 {submitter}（送检人）"
    return step


def timestamp(value):
    return value[5:16].replace("T", " ") if value else "—"


def status_badge(state):
    return f'<span class="badge {esc(state.lower())}">{esc(STATES[state])}</span>'


def view(path):
    ticket = project(read_json(path))
    if ticket["id"] != path.stem:
        raise ValueError("工单标识不一致")
    created_at = ticket["created_at"]
    if ticket["legacy"] or created_at is None or created_at < BOARD_CUTOVER:
        return None
    title, summary = describe(ticket)
    state = current(ticket)
    state = current(ticket, STORE.approval(ticket["id"], state["freeze"]))
    state["stop_reason"], state["next_actor"] = operator_reason(state["reason"])
    frozen = state.pop("freeze")
    state["freeze_id"] = frozen[:12] if frozen else None
    state.pop("release")
    state.pop("prepared")
    state.pop("verdict_seq")
    state.pop("verdict_at")
    return {**ticket, **state, "title": title, "summary": summary, "events": [
        {key: value for key, value in event.items() if key not in ("release", "freeze")}
        for event in ticket["events"]
    ], "event_gap": any(event["seq"] != index for index, event in enumerate(ticket["events"], 1))}


def listing():
    rows, invalid = [], 0
    for path in STORE.events.glob("GE-*.json"):
        if matches(TICKET, path.stem):
            try:
                row = view(path)
                if row is not None:
                    rows.append(row)
            except (OSError, ValueError, TypeError, KeyError):
                invalid += 1
    return sorted(rows, key=lambda row: row["updated_at"] or "", reverse=True), invalid


def heartbeat():
    try:
        stamp = validated_time(read_json(STORE.events / "heartbeat.json", 4096)["at"])
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(stamp)
        return {"connected": dt.timedelta(seconds=-30) <= age <= dt.timedelta(minutes=3), "at": stamp}
    except (OSError, ValueError, TypeError, KeyError):
        return {"connected": False, "at": None}


def page(title, body, *, section="flow"):
    live = heartbeat()
    signal = '进度源在线' if live["connected"] else '进度源暂未更新'
    css = "signal" if live["connected"] else "signal delayed"
    links = "".join(
        f'<a href="{url}"{" aria-current=page" if section == key else ""}>{label}</a>'
        for key, url, label in (("flow", "/", "流程树"), ("metrics", "/metrics", "运行概况"))
    )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="20">
<title>{esc(title)} · 黄金体验</title><link rel="stylesheet" href="/board.css">
</head><body>
<header><div class="container masthead">
<div><a class="brand" href="/">Golden Experience · 黄金体验</a>
<h1>{esc(title)}</h1><p>仅展示新版管线启用以来的工单</p></div>
<div class="source"><span class="{css}">{signal}</span>
<span>北京时间 · 每 20 秒刷新</span></div>
<nav aria-label="看板导航">{links}</nav>
</div></header>
<main class="container">{body}</main>
</body></html>"""


def branch_history(row):
    branches = {}
    for event in row["events"]:
        branch = event.get("branch")
        if event["type"] == "branch.opened" and branch and "branch_kind" in event:
            branches[branch] = {**event, "closed": None}
        if event["type"] == "branch.closed" and branch in branches:
            branches[branch]["closed"] = event
    return branches


def card_details(row):
    stage = row["stage"]
    branch = max(branch_history(row).values(),
                 key=lambda event: (event["closed"] or event)["seq"], default=None)
    open_branch = branch and not branch["closed"] and branch.get("stage") == stage
    if open_branch:
        last_entry = max((event["seq"] for event in row["events"] if event["type"] == "gate.started"), default=0)
        open_branch = branch["seq"] > last_entry
    if row["state"] in OUTCOMES or row["state"] == "FIXING":
        note = row["stop_reason"]
    elif row["state"] != "RUNNING":
        note = f'停在这里 · {row["stop_reason"]}' if row["stop_reason"] else ""
    else:
        note = row["stop_reason"] or {"queued": "等待执行会话", "idle": "执行会话待续办"}.get(row["runtime"], "")
    branch_note = ""
    if branch and branch["closed"]:
        label = BRANCHES[branch["branch_kind"]]
        result = RESULTS.get(branch["closed"].get("result"), "已结束")
        branch_note = f'{label} · 第 {branch["branch"].split("/r")[-1]} 轮 {result}'
    progress = ""
    if stage in ("G3.5", "G4"):
        for event in reversed(row["events"]):
            if event.get("stage") != stage:
                continue
            if event["type"] == "rollout.finished" and "done" in event and "planned" in event:
                progress = f'已记录 {event["done"]} / {event["planned"]} 路次'
                break
            if event["type"] == "rollout.started" and "planned" in event:
                progress = f'计划运行 {event["planned"]} 路次'
                break
            if event["type"] == "gate.started":
                if event.get("activity") == "existing_results":
                    progress = "核对已有运行记录"
                break
    return branch if open_branch else None, note, branch_note, progress


def feishu_link_html(row, label="飞书原消息 ↗", *, css="feishu-link"):
    url = row.get("feishu_link")
    if not url:
        return ""
    return (f'<a class="{css}" href="{esc(url)}" target="_blank" '
            f'rel="noopener noreferrer">{esc(label)}</a>')


def advice_heading_label(row):
    return "最新质检建议" if row.get("state") in ("RUNNING", "FIXING") else "最终质检建议"


def advice_html(row, *, max_items=3, show_more=False, block_class="ticket-advice"):
    advice = row.get("advice")
    if not isinstance(advice, dict):
        return ""
    verdict = advice.get("verdict")
    summary = advice.get("summary")
    items = advice.get("items") or []
    label = advice_heading_label(row)
    parts = []
    if verdict:
        parts.append(f'<p class="advice-head"><span class="advice-label">{label}</span>'
                     f'<strong class="advice-verdict">{esc(verdict)}</strong></p>')
    else:
        parts.append(f'<p class="advice-head"><span class="advice-label">{label}</span></p>')
    if summary:
        parts.append(f'<p class="advice-summary">{esc(summary)}</p>')
    if items:
        shown = items[:max_items]
        bullets = "".join(f"<li>{esc(item)}</li>" for item in shown)
        parts.append(f'<ol class="advice-items">{bullets}</ol>')
        if show_more and len(items) > max_items:
            parts.append(f'<p class="advice-more"><a href="/t/{esc(row["id"])}">'
                         f'共 {len(items)} 条建议，查看详情 →</a></p>')
    return f'<div class="{block_class}">{"".join(parts)}</div>'


def ticket_card(row, branch, note, branch_note, progress):
    advice = row.get("advice")
    step = next_step(row)
    show_step = bool(step) and (not advice or row.get("next_actor") in HUMAN_ACTORS)
    next_line = f'<span class="ticket-next">下一步 · {esc(step)}</span>' if show_step else ""
    stage = row["stage"]
    facts = [row["id"], stage]
    if branch:
        facts.append(f'第 {branch["branch"].split("/r")[-1]} 轮')
    if row["grade"]:
        facts.append(row["grade"])
    if row["runtime"] in ("closed", "stopped"):
        facts.append(RUNTIMES[row["runtime"]])
    meta = " · ".join(map(esc, facts))
    if advice:
        body_block = advice_html(row, max_items=3, show_more=True)
        active_note = f'<span>{esc(note)}</span>' if note and row["state"] in ("RUNNING", "FIXING") else ""
        outcome = f'<p class="ticket-outcome">{active_note}{next_line}</p>' if active_note or next_line else ""
    else:
        body_block = f'<p class="ticket-summary">{esc(row["summary"])}</p>'
        outcome = f'<p class="ticket-outcome"><span>{esc(note)}</span>{next_line}</p>' if note or next_line else ""
    annotations = "".join(f'<span>{esc(value)}</span>' for value in (progress, branch_note) if value)
    annotations = f'<p class="ticket-annotations">{annotations}</p>' if annotations else ""
    feishu = feishu_link_html(row, "飞书原消息 ↗")
    updated = row["updated_at"]
    stamp = f'<time datetime="{esc(updated)}">{esc(timestamp(updated))}</time>' if updated else ""
    right = f'<span class="ticket-meta-actions">{feishu}{stamp}</span>' if feishu or stamp else ""
    state = row["state"]
    return f"""<li class="ticket-leaf">
<article class="ticket-card {esc(state.lower())}">
<div class="ticket-head"><h4><a href="/t/{esc(row['id'])}">{esc(row["title"])}</a></h4>{status_badge(state)}</div>
{body_block}{outcome}{annotations}
<div class="ticket-meta"><span>{meta}</span>{right}</div>
</article></li>"""


def stage_children(rows):
    groups = collections.defaultdict(list)
    for row in rows:
        branch, note, branch_note, progress = card_details(row)
        key = branch["branch_kind"] if branch else "outcome" if row["state"] in OUTCOMES else "main"
        groups[key].append(ticket_card(row, branch, note, branch_note, progress))
    leaves = []
    for key, label in (("main", ""), *BRANCHES.items(), ("outcome", "本关结论")):
        if cards := groups.get(key):
            heading = f'<p class="branch-label">{esc(label)}</p>' if label else ""
            leaves.append(f'<li class="flow-fork{(" outcome-fork" if key == "outcome" else "")}">'
                          f'{heading}<ul class="ticket-cards">{"".join(cards)}</ul></li>')
    return f'<ul class="flow-forks">{"".join(leaves)}</ul>' if leaves else ""


def gate_heading(stage, label, *, tag="h3", status=None, detailed=False):
    action, criteria = GATE_GUIDE[stage]
    heading_class, code_class, status_class = (
        ("gate-title", "stage", "phase") if detailed else ("node-heading", "node-code", "node-count")
    )
    marker = (f'<span class="{status_class}" data-phase="{esc(status)}">{esc(status)}</span>'
              if status is not None else "")
    return f"""<details class="gate-help"><summary class="gate-trigger">
<{tag} class="{heading_class}"><span class="{code_class}">{esc(stage)}</span><span>{esc(label)}</span>
<span class="guide-icon" aria-hidden="true">i</span>{marker}</{tag}>
</summary><div class="gate-bubble"><dl class="gate-guide">
<dt>说人话</dt><dd>{esc(GATE_PLAIN[stage])}</dd>
<dt>这一关做什么</dt><dd>{esc(action)}</dd>
<dt>验收标准</dt><dd>{esc(criteria)}</dd></dl></div></details>"""


def stage_map():
    phases = {}
    for stage, label in STAGES.items():
        if stage in PHASES:
            gates = phases[PHASES[stage]] = []
        gates.append(f'<li id="stage-{stage}" class="flow-node">{gate_heading(stage, label, tag="h4")}</li>')
    columns = "".join(
        f'<li><h3>{esc(label)}</h3>'
        f'<ol class="flow-tree">{"".join(gates)}</ol></li>'
        for label, gates in phases.items()
    )
    branches = "".join(f'<span>{esc(label)}</span>' for label in BRANCHES.values())
    return f"""<ol class="stage-map" aria-label="质检主干与分支">{columns}</ol>
<div class="branch-key"><strong>按需分支</strong>{branches}</div>"""


def flow_tree(grouped):
    if not grouped:
        return stage_map()
    nodes, shortcuts = [], []
    for stage, label in STAGES.items():
        rows = grouped.get(stage, [])
        anchor = f"stage-{stage}"
        phase = f'<p class="phase-heading" data-phase-key="{stage}">{PHASES[stage]}</p>' if stage in PHASES else ""
        code = f'<span class="node-code">{stage}</span>'
        marker = ' has-tickets' if rows else ''
        nodes.append(
            f'<li id="{anchor}" class="flow-node{marker}">{phase}'
            f'{gate_heading(stage, label, status=f"{len(rows)} 单")}'
            f'{stage_children(rows)}</li>'
        )
        shortcuts.append(f'<li><a class="{marker.strip()}" href="#{anchor}">{code}'
                         f'<span>{esc(label)}</span><span class="index-count">{len(rows)}</span></a></li>')
    return f"""<div class="workflow-layout">
<nav class="flow-index" aria-label="关卡导航">
<h3>跳到关卡</h3><ol>{"".join(shortcuts)}</ol></nav>
<ol class="flow-tree" aria-label="质检主干与分支">{"".join(nodes)}</ol></div>"""


def overview(rows, state_filter, invalid):
    counts = collections.Counter(row["state"] for row in rows)
    totals = [("all", "全部工单", len(rows)), ("WAIT_HUMAN", "待复核", counts["WAIT_HUMAN"]),
              ("QC_PASSED", "已质检完成", counts["QC_PASSED"]), ("RELEASABLE", "可外发", counts["RELEASABLE"])]
    stats = "".join(
        f'<a href="/?state={key}"'
        f'{" class=\"is-zero\"" if count == 0 else ""}'
        f'{" aria-current=true" if key == state_filter else ""}>'
        f'<span>{label}</span><strong>{count}</strong></a>'
        for key, label, count in totals
    )
    modes = [("all", "全部"), ("active", "在途"), *STATES.items()]
    options = "".join(f'<option value="{key}"{" selected" if key == state_filter else ""}>{label}</option>'
                      for key, label in modes)
    selected = [row for row in rows if state_filter == "all" or row["state"] == state_filter
                or state_filter == "active" and row["state"] in ACTIVE]
    grouped = collections.defaultdict(list)
    for row in selected:
        grouped[row["stage"]].append(row)
    empty = ""
    if not selected:
        if rows:
            empty = '<p class="empty"><strong>当前筛选下没有工单</strong><a href="/">查看全部工单</a></p>'
        elif not invalid:
            empty = ('<p class="empty"><strong>等待首张新工单</strong>'
                     '收到工单后，流程树会在对应关卡显示任务摘要、处理原因和下一步。</p>')
    warning = f'<p class="warning">{invalid} 条记录暂无法读取。</p>' if invalid else ""
    return page("小样质检流程", f"""
<nav class="stats" aria-label="工单统计与快速筛选">{stats}</nav>
<section class="panel" aria-labelledby="workflow-title"><div class="panel-head">
<h2 id="workflow-title">流程树 <small>{len(selected)} 单</small></h2>
<form method="get"><label for="state">工单状态</label>
<select id="state" name="state">{options}</select><button>筛选</button></form></div>
{GUIDE_HINT}{warning}{empty}{flow_tree(grouped)}</section>""")


def trees(row):
    branches = branch_history(row)
    current_stage = row["stage"]
    order = list(STAGES)
    halted = row["state"] in HALTED
    gates = collections.defaultdict(list)
    version_start = max((event["seq"] for event in row["events"] if event.get("new_version")), default=0)
    # 冻结失效、交付作废会把流程退回到前面的关卡，后面那些关卡当初是真做完过的，
    # 结论还在记录里。这种单子不能说「后面的关卡一个都还没做」。
    rolled_back = any(order.index(event["stage"]) > order.index(current_stage)
                      for event in row["events"]
                      if event["type"] == "gate.finished" and "result" in event
                      and event.get("stage") in STAGES and event["seq"] >= version_start)
    for event in row["events"]:
        if stage := event.get("stage"):
            gates[stage].append(event)
    cards = []
    for stage, label in STAGES.items():
        events = gates[stage]
        selected = current_stage == stage
        # 流程现在停在 current_stage，后面的关卡一律没做过：工作单提到过不等于查过。
        ahead = order.index(stage) > order.index(current_stage)
        starts = [event for event in events if event["type"] in ("gate.started", "gate.reached")]
        latest = [event for event in events if stage == "G0" or event["seq"] >= version_start]
        reached = [event for event in starts if stage == "G0" or event["seq"] >= version_start]
        entered = [event for event in reached if event["type"] == "gate.started"]
        completed = [event for event in latest if event["type"] == "gate.finished" and "result" in event]
        checks = {event["check"]: event for event in latest
                  if event["type"] == "check.recorded" and "check" in event and "result" in event}
        if selected:
            phase = STATES[row["state"]]
            kind = "current halted" if halted else "current"
        elif ahead and completed:
            # 这一关当初做完过，之后流程被退回到前面去了（冻结失效、交付作废都会这样）。
            # 结论还在记录里，不能说「没做」，但也不能当成现在还有效。
            phase = f'{RESULTS[completed[-1]["result"]]}（流程已退回，这一关要重做）'
            kind = "problem"
        elif ahead:
            phase = ("未开始（已退回，要重做）" if entered else
                     "未开始（上一版做过，本版要重做）" if starts and not reached else
                     "未开始（只有扫描带出的检查）" if checks else "未开始（检查未进行）")
            kind = "skipped"
        elif completed and (not reached or completed[-1]["seq"] > reached[-1]["seq"]):
            phase = RESULTS[completed[-1]["result"]]
            kind = "done" if phase in ("通过", "不适用") else "problem"
        elif reached and checks:
            phase, kind = "做过，没写结论", "past"
        elif reached:
            # 只被工作单登记过一笔，没有任何检查记录——这不等于查过。
            phase, kind = "只被工作单登记过，没有检查记录", "skipped"
        elif starts:
            phase, kind = "上一版到过这里", "past"
        else:
            phase = "跳过（只有扫描带出的检查）" if checks else "跳过（没做这一关）"
            kind = "skipped"
        children = []
        for check, event in checks.items():
            notes = " · 有证据" if event.get("evidence") else ""
            notes += " · 影子记录" if event.get("advisory") else ""
            children.append(f'<li>{esc(CHECKS[check])}<small>{RESULTS[event["result"]]}{notes}</small></li>')
        for branch in branches.values():
            if branch.get("stage") == stage:
                finish = branch["closed"]
                mark = RESULTS.get(finish.get("result"), "已结束") if finish else "未记录结束"
                children.append(f'<li class="branch">{BRANCHES[branch["branch_kind"]]} · '
                                f'{esc(branch["branch"].split("/")[-1])}<small>{mark}</small></li>')
        if ahead and starts and not reached and not checks and not completed:
            observation = f'上一版在这里登记过（{timestamp(starts[-1]["at"])}），本版还没做'
        elif ahead and starts and not checks and not completed:
            observation = f'只是被工作单提到过（{timestamp(starts[-1]["at"])}），本关没有做检查'
        elif starts:
            observation = f'第 {len(starts)} 次 · {timestamp(starts[-1]["at"])}'
        else:
            observation = ""
        outcome = ""
        if selected and (row["stop_reason"] or row.get("advice")) and row["state"] != "RUNNING":
            _, note, _, _ = card_details(row)
            advice = row.get("advice")
            lines = []
            if advice:
                label = advice_heading_label(row)
                heading = f'{label} · {advice["verdict"]}' if advice.get("verdict") else label
                lines.append(f'<strong>{esc(heading)}</strong>')
                if advice.get("summary"):
                    lines.append(f'<span class="stop-plain">{esc(advice["summary"])}</span>')
                if advice.get("items"):
                    lines.append(f'<a class="stop-jump" href="#final-advice">'
                                 f'查看上方完整建议要点（{len(advice["items"])} 条）↑</a>')
                if (step := next_step(row)) and (row.get("next_actor") in HUMAN_ACTORS or not advice.get("items")):
                    lines.append(f'<span class="stop-next">下一步 · {esc(step)}</span>')
            else:
                plain = PLAIN_REASON.get(row["reason"])
                lines.append(f'<strong>{esc(note)}</strong>')
                if plain:
                    lines.append(f'<span class="stop-plain">{esc(plain)}</span>')
                if step := next_step(row):
                    lines.append(f'<span class="stop-next">下一步 · {esc(step)}</span>')
            if halted:
                # 停在最后一关时，后面根本没有关卡，再说「后面的关卡一个都还没做」就是句空话。
                tail = ('后面的关卡虽然有做完过的，但那是退回之前的结论，要重做。' if rolled_back else
                        '后面的关卡一个都还没做。' if order.index(stage) < len(order) - 1 else
                        '这已经是最后一关。')
                lines.append(f'<span class="stop-plain">流程就停在这一关，{tail}</span>')
            outcome = f'<div class="stop">{"".join(lines)}</div>'
        leaves = '<ul class="leaves">' + "".join(children) + "</ul>" if children else ""
        cards.append(f'<li class="gate {kind}" data-stage="{esc(stage)}">'
                     f'{gate_heading(stage, label, status=phase, detailed=True)}'
                     f'<small class="gate-note">{esc(observation)}</small>{outcome}{leaves}</li>')
    return "<ol class=\"tree\">" + "".join(cards) + "</ol>"


def detail(row):
    invalid = '<p class="warning">进度记录有缺口。</p>' if row["event_gap"] else ""
    freeze = f'<span>冻结版 {esc(row["freeze_id"])}</span>' if row["freeze_id"] else ""
    grade = f'<span>评级 {esc(row["grade"])}</span>' if row["grade"] else ""
    sample = '<span>首批抽检</span>' if row["sampled"] else ""
    runtime = esc(RUNTIMES.get(row["runtime"], "—"))
    bench = ""
    if row["bench"] in BENCH_NAMES:
        guessed = "" if row.get("bench_declared") else "（按名称推断，未声明）"
        bench = f'<span>基准 {esc(BENCH_NAMES[row["bench"]])}{guessed}</span>'
    people = "".join(filter(None, (
        f'<span>出题人 {esc(row["public_author"])}</span>' if row.get("public_author") else "",
        f'<span>送检 {esc(row["submitter"])}</span>' if row.get("submitter") else "",
    )))
    stage = row["stage"]
    advice = row.get("advice")
    standing = f'现在：{"停在" if row["state"] in HALTED else "走到"} {stage} · {STAGES[stage]}（{STATES[row["state"]]}）'
    if advice and advice.get("verdict"):
        standing += f' · {advice["verdict"]}'
    if (step := next_step(row)) and (not advice or row.get("next_actor") in HUMAN_ACTORS):
        standing += f'，下一步 {step}'
    feishu_fact = feishu_link_html(row, "打开飞书原消息 ↗", css="feishu-link fact-link")
    detail_advice = ""
    if advice:
        advice_title = advice_heading_label(row)
        detail_advice = (f'<section id="final-advice" class="panel detail detail-advice-panel '
                         f'{esc(row["state"].lower())}" aria-label="{advice_title}">'
                         f'<div class="detail-advice-head"><h2>{advice_title}</h2></div>'
                         f'{advice_html(row, max_items=10, show_more=False, block_class="detail-advice-body")}'
                         f'</section>')
    return page(row["title"], f"""
<a class="back" href="/">← 返回流程树</a>
<section class="panel detail detail-hero">
<p class="detail-summary">{esc(row["summary"])}</p>
<p class="detail-standing {esc(row["state"].lower())}">{esc(standing)}</p>
<div class="facts">{status_badge(row["state"])}<span>{esc(row["id"])}</span>{bench}{people}
<span>执行 {runtime}</span><span>更新 {esc(timestamp(row["updated_at"]))}</span>{freeze}{grade}{sample}{feishu_fact}</div>
</section>
{detail_advice}{invalid}<section class="panel detail"><h2>质检进度</h2>{GUIDE_HINT}{trees(row)}</section>""")


def metrics(rows, invalid):
    rows = "".join(f'<tr><td>{status_badge(key)}</td><td>{sum(row["state"] == key for row in rows)}</td></tr>'
                   for key, label in STATES.items())
    live = heartbeat()
    return page("运行概况", f"""
<section class="panel detail"><h2>进度源</h2>
<p>最后更新 {esc(timestamp(live["at"]))} · {invalid} 条不可读记录</p></section>
<section class="panel detail"><h2>工单状态</h2><table>
<thead><tr><th>状态</th><th>工单数</th></tr></thead><tbody>{rows}</tbody></table></section>""", section="metrics")


class Handler(BaseHTTPRequestHandler):
    server_version = "GoldExp"
    sys_version = ""

    def log_message(self, *_args):
        return

    def respond(self, code, body, mime="text/html; charset=utf-8"):
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def json_response(self, body, code=200):
        self.respond(code, json.dumps(body, ensure_ascii=False), "application/json; charset=utf-8")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        route = urlsplit(self.path)
        if route.path == "/board.css":
            self.respond(200, Path(__file__).with_name("board.css").read_text(), "text/css; charset=utf-8")
        elif route.path == "/robots.txt":
            self.respond(200, "User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        elif route.path == "/healthz":
            self.json_response(heartbeat())
        elif route.path in ("/", "/metrics", "/api/tickets"):
            rows, invalid = listing()
            if route.path == "/":
                state = parse_qs(route.query).get("state", ["all"])[0]
                self.respond(200, overview(rows, state if state in {"active", "all", *STATES} else "all", invalid))
            elif route.path == "/metrics":
                self.respond(200, metrics(rows, invalid))
            else:
                self.json_response({"tickets": [{key: value for key, value in row.items() if key != "events"}
                                                 for row in rows], "producer": heartbeat(), "invalid": invalid})
        elif route.path.startswith(("/t/", "/api/t/")) and matches(TICKET, route.path.rsplit("/", 1)[-1]):
            try:
                row = view(STORE.events / (route.path.rsplit("/", 1)[-1] + ".json"))
            except FileNotFoundError:
                row = None
            except (OSError, ValueError, TypeError, KeyError):
                self.respond(500, page("这条进度记录暂不可读", '<a href="/">返回流程树</a>'))
                return
            if row is None:
                self.respond(404, page("工单未找到", '<a href="/">返回流程树</a>'))
            elif route.path.startswith("/api/"):
                self.json_response(row)
            else:
                self.respond(200, detail(row))
        else:
            self.respond(404, page("页面未找到", '<a href="/">返回流程树</a>'))


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 8899), Handler) as server:
        server.serve_forever()
