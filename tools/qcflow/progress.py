import datetime as dt
import os
import stat
from pathlib import Path

from checks import verify_package
from core import DIGEST, STAGES, current, matches, project, read_json


REVIEWS = {
    "G2": "逐题核对题面、环境与判分；验证参考解、空提交和相关反例。",
    "G3": "核对本版任务、环境、判分、镜像和运行参数是否一致；记录实际采用的测试版本。",
    "G4": "核对已有轨迹的版本、模型、时限和次数；把缺口与结论分开。此入口不启动模型运行。",
    "G5": "从本版有效路次判断难度与区分度，分开模型失败、超时和基础设施问题。",
    "G6": "按同一口径与原 Bench 样本逐项比较，记录证据、不可比项与结论。",
    "G7": "逐条核对报告事实、交付清单、内部信息和校验和。",
    "G8": "复核上轮整改和同源题；确定本版的技术质检结论，外发另行签字。",
}


def start_review(store, record, stage, *, source):
    state = current(project(record))
    previous = state["stage"]
    if (stage not in ("G1", *REVIEWS) or record["legacy"] or record.get("freeze")
            or state["state"] not in ("RUNNING", "WAIT_HUMAN", "NEEDS_FIX")
            or state["runtime"] in ("closed", "stopped") or not (wave := active_scan(record))):
        return False
    order = tuple(STAGES)
    history_only = order.index(stage) <= order.index(previous) or state["state"] != "RUNNING"
    recorded = ("gate.started", "gate.reached") if history_only else ("gate.started",)
    if any(event["type"] in recorded and event.get("stage") == stage
           and event["seq"] >= wave["seq"] for event in record["events"]):
        return False
    activity = {"activity": "existing_results"} if stage == "G4" else {}
    seq = store.append(record, "gate.reached" if history_only else "gate.started",
                       stage=stage, evidence=True, advisory=True, **activity)
    record.setdefault("progress_sources", {})[str(seq)] = {"scan": wave["seq"], "source": source}
    return True


def active_scan(record):
    scan = record.get("scan") or {}
    if (not matches(DIGEST, scan.get("package_digest"))
            or any(not branch["closed"] for branch in record["branches"].values())):
        return None
    for event in reversed(record["events"]):
        if event["type"] == "package.scanned":
            return event
        if event["type"] == "freeze.broken" or (event["type"] == "branch.closed" and event.get("result") == "pass"):
            return None
    return None


def review_directory(record):
    event = active_scan(record)
    if event is None or not record.get("workspace"):
        return None
    version = record["scan"]["package_digest"][:16]
    return Path(record["workspace"]) / "review" / f"v{event['seq']}-{version}"


def review_info(record):
    folder = review_directory(record)
    return {"review_version": folder.name, "review_directory": str(folder)} if folder else {
        "review_version": None, "review_directory": None,
    }


def artifact_info(path, workspace, after, limit):
    try:
        if path.resolve(strict=True) != path or not path.is_relative_to(workspace):
            return None
        info = path.lstat()
        if (stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit
                and info.st_mtime_ns >= after):
            return info
    except (OSError, RuntimeError):
        return None
    return None


def active_verifier_output(record, workspace, after):
    events = record["events"]
    scans = [index for index, event in enumerate(events) if event["type"] == "package.scanned"]
    if len(scans) != 1 or not scans[0] or "new_version" in events[scans[0]]:
        return None
    reset = events[scans[0] - 1]
    previous = next((event for event in reversed(events[:scans[0] - 1])
                     if event["type"] in ("gate.started", "ticket.status")), {})
    if (reset["type"] != "gate.started" or reset.get("stage") != "G0"
            or previous.get("stage") != "G2"):
        return None
    copy = workspace / "work" / "task"
    output = workspace / "work" / "out"
    package = Path(record["scan"]["package"])
    if not copy.is_dir() or not output.is_dir() or output.is_relative_to(package):
        return None
    try:
        with os.scandir(output) as cases:
            for index, case in enumerate(cases):
                if index >= 128:
                    break
                if not case.is_dir(follow_symlinks=False):
                    continue
                reward = Path(case.path) / "reward.json"
                log = reward.with_name("verify.log")
                score_info = artifact_info(reward, workspace, after, 65536)
                log_info = artifact_info(log, workspace, after, 65536)
                if (not score_info or not log_info
                        or abs(score_info.st_mtime_ns - log_info.st_mtime_ns) > 5_000_000_000):
                    continue
                try:
                    data = read_json(reward, 65536)
                except (OSError, ValueError):
                    continue
                score = data.get("reward") if isinstance(data, dict) else None
                if type(score) not in (float, int) or not 0 <= score <= 1:
                    continue
                if copy.resolve(strict=True) != copy:
                    return None
                for folder in (copy, package):
                    if not bounded_replay(folder):
                        return None
                expected = record["scan"]["package_digest"]
                verify_package(copy, expected)
                verify_package(package, expected)
                return str(reward.relative_to(workspace))
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def bounded_replay(folder):
    size = 0
    for index, path in enumerate(folder.rglob("*"), 1):
        info = path.lstat()
        if index > 1000 or path.is_symlink():
            return False
        size += info.st_size
        if size > 64 * 1024 * 1024:
            return False
    return True


def sync_review(store, record, native_workspace):
    state = current(project(record))
    if (record["legacy"] or record.get("freeze") or not native_workspace
            or record.get("workspace") != native_workspace or state["state"] != "RUNNING"
            or state["runtime"] in ("closed", "stopped") or state["stage"] not in ("G0", "G1")
            or not (event := active_scan(record))):
        return False
    workspace = Path(native_workspace)
    stamp = dt.datetime.fromisoformat(event["at"]).astimezone(dt.timezone.utc)
    elapsed = stamp - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    after = (elapsed.days * 86400 + elapsed.seconds) * 1_000_000_000 + elapsed.microseconds * 1000
    source = active_verifier_output(record, workspace, after)
    return bool(source and start_review(store, record, "G2", source=source))
