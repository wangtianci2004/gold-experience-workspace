import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

from briefs import public_advice, public_author, public_brief, public_feishu_link


ROOT = Path("/var/lib/goldexp-qc")
MODE_PATH = Path("/etc/goldexp-qcboard/flow-mode")
FLOW_VERSION = "2.0"
BOARD_URL = "https://43.152.242.230"
ZONE = dt.timezone(dt.timedelta(hours=8))
TICKET = re.compile(r"GE-\d{8}-\d{2,5}")
DIGEST = re.compile(r"[0-9a-f]{64}")
NATIVE = re.compile(r"[0-9a-f]{32}")
STAGES = {
    "G0": "收件与验收口径",
    "G1": "前置筛查与粗对标",
    "G2": "题面、环境与判分实质检查",
    "G3": "合同对账与冻结",
    "G3.5": "秒解探针",
    "G4": "基线运行与轨迹核对",
    "G5": "难度与失败归因",
    "G6": "原 Bench 精对标",
    "G7": "终检与打包",
    "G8": "质检结论与放行",
}
STATES = {
    "RUNNING": "质检中",
    "WAIT_HUMAN": "待复核",
    "NEEDS_FIX": "有错误需要修复",
    "FIXING": "正在修复",
    "DIFFICULTY_FAIL": "难度卡位不过关",
    "REJECTED": "提包问题大，已打回",
    "QC_PASSED": "已质检完成",
    "RELEASABLE": "可外发",
    "INVALIDATED": "冻结版本已失效",
    "STOPPED": "已停止",
}
FINAL = {"REJECTED", "RELEASABLE", "STOPPED"}
REASONS = {
    "materials": ("缺少必需材料或验收口径", "交办人"),
    "budget": ("等待本版 rollout 预算回执", "交办人"),
    "structure": ("包结构或题目材料需要修复", "出题方"),
    "contract": ("题面、配置或实际运行参数不一致", "质检侧与合同方"),
    "verifier": ("题面、环境或判分存在可复现问题", "出题方"),
    "evidence": ("关键检查缺少有效证据", "质检侧"),
    "comparison": ("对标分歧或基准证据需要复核", "质检侧"),
    "below_bench": ("粗对标显示低于基准水位", "出题方"),
    "package": ("题包与约定基准差距大，退回重做", "出题方"),
    "small_fix": ("独立会话正在修复工作副本", "质检机器人"),
    "rescore": ("用已保存提交物复跑判分", "质检机器人"),
    "repair_failed": ("修复未通过定向复检", "质检侧"),
    "difficulty": ("实测难度未达到卡位要求", "出题方"),
    "difficulty_limit": ("已加难两轮，等待选降档交付、换题或停止", "负责人"),
    "snapshot": ("缺少完整提交物快照", "质检侧"),
    "rollout": ("运行中断或结果对账未完成", "质检侧"),
    "delivery": ("交付包已变动，需要重新终检", "质检机器人"),
    "drift": ("文件有变动，需要重新定版", "质检机器人"),
    "signoff": ("技术质检通过，等待对当前冻结版签字", "终审人"),
    "sample": ("命中首批抽检，等待复核和签字", "终审人"),
    "recorded": ("原流程的技术质检结论已记录", "质检侧"),
    "signed": ("当前冻结版已签字，交付标记齐备", "—"),
    "queued": ("已接单，等待执行会话", "质检机器人"),
    "legacy": ("接入前的工单，等待执行会话补记关卡", "质检机器人"),
    "runtime_idle": ("执行会话暂无运行记录，等待续办", "质检机器人"),
    "closed": ("原工单已结束，尚无可核实的质检结论", "质检侧"),
    "cancelled": ("工单已停止", "—"),
}
BENCHES = ("UNKNOWN", "TB", "TB21", "TB4", "TBS", "ALE", "HLE", "GDPVAL", "SWE", "AGENTBENCH", "OSWORLD", "CAD", "CFD",
           "CUA", "PROGRAMBENCH", "FRONTIERSWE", "CRITPT", "EDGE", "FRONTIERCS", "FRONTIERCODE", "FRONTIERMATH",
           "OTHER")
CHECKS = {
    "G0.ruler": "验收标准和基准来源",
    "G0.revision": "上一版问题与验收范围",
    "G1.structure": "包结构和必要文件",
    "G1.hygiene": "交付卫生与占位值",
    "G1.duplicate": "官方题与历史交付查重",
    "G1.scope": "覆盖范围与任务重复",
    "G1.coarse": "盲化粗对标",
    "G2.statement": "题面质量与真实性",
    "G2.build": "环境构建与执行身份",
    "G2.oracle": "参考解两次满分、空提交零分",
    "G2.contract": "题面、环境与判分映射",
    "G2.negatives": "八类反例",
    "G2.false_score": "至少三条错解拿分反例",
    "G2.robustness": "抗作弊与可重复性",
    "G3.contract": "题面、配置及运行参数对账",
    "G3.freeze": "版本哈希、后置项与冻结记录",
    "G3.5.probe": "冻结版秒解探针",
    "G4.reconcile": "模型、时限、次数和结果对账",
    "G4.snapshot": "提交物快照",
    "G5.difficulty": "难度、区分度与故障归因",
    "G6.fine": "带实测数据的六维对标",
    "G7.delivery": "承诺对账、包与校验和",
    "G8.regression": "上轮整改与同源题回归",
}
RESULTS = ("pass", "fail", "na", "unverified")
GRADES = ("非常好", "较好", "中等", "差", "不满足要求")
BRANCHES = {"fix": "独立自动修复", "hard": "加难", "rescore": "快照重评", "rework": "返修复检"}
BASELINES = ("official", "accepted", "real_material", "adjacent", "unavailable")
BRANCH = re.compile(r"(fix|hard|rescore|rework)/r[1-9]\d{0,3}")
EVENTS = {
    "ticket.created", "gate.started", "gate.reached", "gate.finished", "check.recorded",
    "ticket.status", "branch.opened", "branch.closed", "freeze.granted",
    "freeze.broken", "rollout.started", "rollout.finished", "verdict.bot",
    "runtime.recorded", "package.scanned", "delivery.prepared",
}


class QCError(ValueError):
    pass


def production_mode():
    try:
        mode = MODE_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return "advisory"
    return "enforce" if mode == "enforce" else "advisory"


def now():
    return dt.datetime.now(ZONE).isoformat(timespec="microseconds")


def validated_time(value):
    if not isinstance(value, str) or len(value) > 32:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(ZONE).isoformat(timespec="microseconds") if parsed.tzinfo else None


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def read_json(path, limit=8 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise QCError("记录格式或大小不受支持")
        return json.loads(stream.read(limit + 1))


def write_json(path, value, mode=0o600):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".qc-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(encoded(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def public_event(raw):
    if not isinstance(raw, dict) or raw.get("type") not in EVENTS:
        return None
    stamp = validated_time(raw.get("at"))
    seq = raw.get("seq")
    if not stamp or type(seq) is not int or seq < 1:
        return None
    event = {"type": raw["type"], "at": stamp, "seq": seq}
    for key, allowed in (("stage", STAGES), ("state", STATES), ("reason", REASONS),
                         ("check", CHECKS), ("result", RESULTS), ("grade", GRADES),
                         ("runtime", ("queued", "running", "idle", "closed", "stopped")),
                         ("branch_kind", BRANCHES), ("baseline", BASELINES),
                         ("activity", ("existing_results",))):
        value = raw.get(key)
        if isinstance(value, str) and value in allowed:
            event[key] = value
    if matches(BRANCH, raw.get("branch")):
        event["branch"] = raw["branch"]
    for key in ("evidence", "advisory", "sampled", "new_version"):
        if type(raw.get(key)) is bool:
            event[key] = raw[key]
    for key in ("parent", "count", "planned", "done"):
        value = raw.get(key)
        if type(value) is int and 0 <= value <= 100000:
            event[key] = value
    for key in ("freeze", "release"):
        value = raw.get(key)
        if matches(DIGEST, value):
            event[key] = value
    return event


def project(raw):
    ticket = raw.get("id")
    if not matches(TICKET, ticket):
        raise QCError("工单编号格式不正确")
    declared = raw.get("public_bench", raw.get("bench"))
    declared = declared if isinstance(declared, str) and declared in BENCHES else "UNKNOWN"
    guessed = raw.get("title_bench")
    guessed = guessed if isinstance(guessed, str) and guessed in BENCHES else "UNKNOWN"
    count = raw.get("task_count")
    # 声明成 OTHER 只说明「不在清单里」，名称里认得出具体 Bench 时用认出来的那个，
    # 并按「按名称推断」显示，不冒充已声明。
    specific = declared not in ("UNKNOWN", "OTHER")
    use_declared = specific or guessed in ("UNKNOWN", "OTHER")
    return {
        "id": ticket,
        # project() 会被套用两次（私有记录 → 投影 → 看板），所以来源要原样留在投影里，
        # 否则第二次投影会把「按名称推断」的基准读成「已声明」。
        "public_bench": declared,
        "title_bench": guessed,
        "bench": (declared if declared != "UNKNOWN" else guessed) if use_declared else guessed,
        "bench_declared": declared != "UNKNOWN" and use_declared,
        "submitter": public_author(raw.get("submitter")),
        "task_count": count if type(count) is int and 0 <= count <= 10000 else None,
        "public_author": public_author(raw.get("public_author")),
        "brief": public_brief(raw.get("brief")),
        "feishu_link": public_feishu_link(raw.get("feishu_link")),
        "advice": public_advice(raw.get("advice")),
        "legacy": raw.get("legacy") is True,
        "created_at": validated_time(raw.get("created_at")),
        "events": [event for row in raw.get("events", []) if (event := public_event(row))],
    }


def current(ticket, approval=None):
    state = dict(stage="G0", state="RUNNING", reason="queued", freeze=None, release=None,
                 sampled=False, grade=None, runtime=None, verdict_seq=None, verdict_at=None, prepared=None, signed=False,
                 updated_at=ticket["created_at"])
    for event in ticket["events"]:
        kind = event["type"]
        if kind == "gate.started":
            state.update(stage=event["stage"], state="RUNNING", reason=None,
                         grade=None, release=None, sampled=False, verdict_seq=None, verdict_at=None, prepared=None)
        elif kind in ("ticket.status", "verdict.bot", "freeze.broken"):
            if not (kind == "ticket.status" and event.get("state") in ("RELEASABLE", "QC_PASSED")):
                for key in ("stage", "state", "reason", "freeze", "release", "sampled", "grade"):
                    if key in event:
                        state[key] = event[key]
            if kind == "verdict.bot":
                state.update(verdict_seq=event["seq"], verdict_at=event["at"], prepared=None)
            if kind == "freeze.broken":
                state.update(freeze=None, release=None, grade=None, sampled=False,
                             verdict_seq=None, verdict_at=None, prepared=None)
        elif kind == "freeze.granted":
            state["freeze"] = event["freeze"]
        elif kind == "package.scanned" and state["state"] == "INVALIDATED":
            state.update(state="RUNNING", reason=None)
        elif kind == "delivery.prepared" and event.get("release") == state["release"]:
            state["prepared"] = event["release"]
        elif kind == "runtime.recorded":
            state["runtime"] = event["runtime"]
            if event["runtime"] in ("closed", "stopped") and state["state"] in ("RUNNING", "FIXING"):
                state.update(state="WAIT_HUMAN" if event["runtime"] == "closed" else "STOPPED",
                             reason="closed" if event["runtime"] == "closed" else "cancelled")
            elif event["runtime"] == "running" and state["reason"] == "closed":
                state.update(state="RUNNING", reason=None)
        state["updated_at"] = event["at"]
    if state["state"] == "QC_PASSED" and approval and state["stage"] == "G8":
        if (approval.get("source") == "feishu-api"
                and matches(DIGEST, state["freeze"]) and matches(DIGEST, state["release"])
                and approval.get("ticket") == ticket["id"] and state["freeze"] == approval.get("freeze")
                and state["release"] == approval.get("release") and approval.get("watermark") == FLOW_VERSION
                and approval.get("verdict_seq") == state["verdict_seq"] and state["verdict_at"]
                and matches(DIGEST, approval.get("artifact_sha256"))
                and matches(DIGEST, approval.get("message_digest"))
                and matches(DIGEST, approval.get("signer_digest"))
                and (validated_time(approval.get("signed_at")) or "") >= state["verdict_at"]
                and (not state["sampled"] or approval.get("sample_reviewed") is True)):
            state["signed"] = True
            if state["prepared"] == state["release"]:
                state.update(state="RELEASABLE", reason="signed",
                             updated_at=max(state["updated_at"], approval["signed_at"]))
    return state


class Store:
    def __init__(self, root=ROOT):
        self.root = root
        self.private = root / "private"
        self.events = root / "events"
        self.approvals = root / "approvals"

    def records(self):
        return [self.load(path.stem) for path in self.private.glob("GE-*.json") if matches(TICKET, path.stem)]

    @contextlib.contextmanager
    def lock(self):
        fd = os.open(self.private / "write.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def approval(self, ticket, freeze):
        if not matches(TICKET, ticket) or not matches(DIGEST, freeze):
            return None
        try:
            record = read_json(self.approvals / f"{ticket}-{freeze}.json", 8192)
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and validated_time(record.get("signed_at")) else None

    def load(self, ticket):
        if not matches(TICKET, ticket):
            raise QCError("请使用工单 GE 编号")
        try:
            return read_json(self.private / f"{ticket}.json")
        except FileNotFoundError:
            raise QCError("找不到质检工单") from None

    def persist(self, ticket):
        projection = project(ticket)
        write_json(self.private / f"{ticket['id']}.json", ticket)
        write_json(self.events / f"{ticket['id']}.json", projection, 0o640)

    def append(self, ticket, kind, **payload):
        seq = len(ticket["events"]) + 1
        event = {"type": kind, "at": now(), "seq": seq, **payload}
        if public_event(event) != event or kind == "ticket.status" and payload.get("state") in ("RELEASABLE", "QC_PASSED"):
            raise QCError("事件包含未定义的字段或值")
        ticket["events"].append(event)
        return seq

    def intake(self, native, bench="UNKNOWN", *, created_at=None, legacy=False, task_count=None, confirmed=True):
        if not matches(NATIVE, native):
            raise QCError("请使用执行会话给出的原工单 ticket_id")
        if bench not in BENCHES:
            raise QCError("基准代号不在列表内")
        with self.lock():
            records = self.records()
            native_digest = digest(native)
            prior = next((record for record in records if record["native"] == native_digest), None)
            if prior:
                if confirmed:
                    self.enroll(prior, records)
                if bench != "UNKNOWN":
                    prior["bench"] = bench
                if task_count is not None:
                    prior["task_count"] = task_count
                if confirmed or bench != "UNKNOWN" or task_count is not None or not (self.events / f"{prior['id']}.json").exists():
                    self.persist(prior)
                return prior
            stamp = validated_time(created_at) or now()
            prefix = "GE-" + stamp[:10].replace("-", "") + "-"
            ordinal = 1 + max((int(record["id"][len(prefix):]) for record in records
                               if record["id"].startswith(prefix)), default=0)
            ticket = {"id": f"{prefix}{ordinal:02d}", "native": native_digest, "bench": bench,
                      "created_at": stamp, "task_count": task_count, "legacy": legacy,
                      "events": [], "checks": {}, "branches": {}}
            if confirmed:
                self.enroll(ticket, records)
            self.append(ticket, "ticket.created")
            self.append(ticket, "gate.started", stage="G0")
            if legacy:
                self.append(ticket, "ticket.status", stage="G0", state="WAIT_HUMAN", reason="legacy")
            self.persist(ticket)
            return ticket

    def enroll(self, ticket, records):
        if not ticket["legacy"] and "cohort_ordinal" not in ticket:
            ticket["cohort_ordinal"] = 1 + max((row.get("cohort_ordinal", 0) for row in records), default=0)

    def sample_green(self, ticket):
        ordinal = ticket.get("cohort_ordinal")
        if ordinal is None or not 1 <= ordinal <= 20:
            return False
        sample_file = self.private / "sample-cohort-1.json"
        if not sample_file.exists():
            write_json(sample_file, sorted(secrets.SystemRandom().sample(range(20), 6)))
        return ordinal - 1 in read_json(sample_file, 1024)

    def state(self, ticket):
        view = project(ticket)
        state = current(view)
        return current(view, self.approval(view["id"], state["freeze"]))
