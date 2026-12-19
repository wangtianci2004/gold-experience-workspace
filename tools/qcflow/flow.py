import contextlib
import difflib
import json
import math
import os
import re
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

import benchmark
from checks import CLAIM, DEFERRED, fact_record, hash_file, package_manifest, scan, surface, verify_package
from core import (BASELINES, BRANCHES, CHECKS, DIGEST, FLOW_VERSION, GRADES, REASONS, STAGES, STATES,
                  QCError, Store, current, digest, matches, now, project, read_json, write_json)
from progress import REVIEWS, active_scan, review_directory, review_info, start_review
from sampleqc import stats


SHADOW_CHECKS = {"G1.duplicate", "G1.scope", "G1.coarse", "G3.5.probe", "G6.fine", "G4.snapshot"}
REQUIRED = {
    "G0": ("G0.ruler", "G0.revision"),
    "G1": ("G1.structure", "G1.hygiene"),
    "G2": ("G2.statement", "G2.build", "G2.oracle", "G2.contract", "G2.negatives", "G2.false_score", "G2.robustness"),
    "G3": ("G3.contract", "G3.freeze"),
    "G3.5": (),
    "G4": ("G4.reconcile",),
    "G5": ("G5.difficulty",),
    "G6": (),
    "G7": ("G7.delivery",),
    "G8": ("G8.regression",),
}
ALLOW_NA = {"G0.revision", "G8.regression"}
INVALIDATION = {"WAIT_HUMAN", "NEEDS_FIX", "DIFFICULTY_FAIL", "REJECTED", "STOPPED"}


def inside(path, base):
    resolved = Path(path).resolve(strict=True)
    if not resolved.is_relative_to(base):
        raise QCError("工作文件应位于当前工单目录")
    return resolved


def evidence_file(record, path):
    source = inside(path, Path(record["workspace"]))
    if not source.is_file() or source.stat().st_size == 0:
        raise QCError("需要一份非空的工单证据文件")
    return {"path": str(source), "sha256": hash_file(source)}


def write_text(path, text):
    with path.open("w", encoding="utf-8") as stream:
        stream.write(text)


def audit_dir(record):
    directory = Path(record["workspace"]) / "qc-v2"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def contract_values(report):
    return {
        path: {field: sorted({json.dumps(value) for _, value in entries})
               for field, entries in fields.items()}
        for path, fields in report["evidence"].items()
    }


def present(store, record):
    safe = store.state(record)
    safe["id"] = record["id"]
    safe["baseline"] = record.get("baseline")
    safe["hold_detail"] = [key for key, result in record["checks"].items()
                           if result["result"] in ("fail", "unverified")]
    return safe


def contract_for(record, data):
    tasks = data.get("tasks")
    mode = data.get("mode")
    candidate = record["scan"]
    if mode not in ("harbor", "existing") or not isinstance(tasks, dict) or set(tasks) != set(candidate["task_paths"]):
        raise QCError("预算方案必须逐题列出所有任务和运行方式")
    frozen_tasks = {}
    for item, supplied in tasks.items():
        configured = candidate["contract"]["evidence"].get(item, {})
        if not isinstance(supplied, dict):
            raise QCError(f"合同参数格式不正确：{item}")
        timeout = supplied.get("timeout")
        runs = supplied.get("runs")
        models = supplied.get("models")
        network = supplied.get("allow_internet")
        threshold = supplied.get("threshold")
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
                or type(runs) is not int or not 1 <= runs <= 100
                or not isinstance(models, list) or not models or len(models) > 20
                or any(not isinstance(model, str) or not model.strip() or len(model) > 160 for model in models)
                or len(set(models)) != len(models) or type(network) is not bool
                or type(threshold) not in (int, float) or not 0 <= threshold <= 1):
            raise QCError(f"逐题检查时限、模型、联网、次数与通过率门槛：{item}")
        outputs = supplied.get("outputs", [])
        if (not isinstance(outputs, list) or len(outputs) > 30
                or any(not isinstance(path, str) or not path.startswith("/") or ".." in Path(path).parts
                       or path == "/" or Path(path).parts[1:2] in (("proc",), ("sys",), ("dev",))
                       or len(path) > 500 for path in outputs)):
            raise QCError(f"提交物快照路径无效：{item}")
        values = dict(timeout=timeout, runs=runs, models=sorted(models), allow_internet=network, threshold=threshold)
        for key in ("agent_user", "reward_type"):
            if key in supplied:
                values[key] = supplied[key]
        for key, value in values.items():
            if any(value != declared for _, declared in configured.get(key, [])):
                raise QCError(f"运行方案与已有约定冲突：{item} {key}")
        frozen_tasks[item] = {**values, "outputs": sorted(set(outputs))}
    maximum = data.get("max_cny")
    if type(maximum) not in (int, float) or not math.isfinite(maximum) or maximum < 0 or (mode == "harbor" and maximum == 0):
        raise QCError("需要明确的本版预算上限；只核已有轨迹可以填 0")
    if mode == "existing" and maximum != 0:
        raise QCError("已有轨迹复核不产生新预算")
    result = {"mode": mode, "tasks": frozen_tasks, "max_cny": maximum}
    if mode == "harbor":
        agent = data.get("agent")
        parallel = data.get("parallel", 1)
        if not isinstance(agent, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,50}", agent) or type(parallel) is not int or not 1 <= parallel <= 32:
            raise QCError("需要 Harbor 已支持的 agent 与 1 到 32 的并发")
        result.update(agent=agent, parallel=int(parallel))
        if probe := data.get("probe_model"):
            if not isinstance(probe, str) or len(probe) > 160 or not probe.strip():
                raise QCError("秒解探针模型不正确")
            result["probe_model"] = probe
    return result


class Flow:
    def __init__(self, store=None):
        self.store = store or Store()

    @contextlib.contextmanager
    def edit(self, alias):
        with self.store.lock():
            record = self.store.load(alias)
            if not record.get("workspace"):
                raise QCError("请先用当前执行会话的原工单编号完成 intake")
            yield record
            self.store.persist(record)

    def intake(self, native, bench, workspace, created_at=None, legacy=False):
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir():
            raise QCError("需要当前执行会话的工单目录")
        record = self.store.intake(native, bench, created_at=created_at, legacy=legacy)
        with self.store.lock():
            record = self.store.load(record["id"])
            if record.get("workspace") not in (None, str(root)):
                raise QCError("本单已绑定另一工单目录")
            if not record.get("workspace"):
                record["workspace"] = str(root)
                if any(event.get("reason") == "legacy" for event in record["events"]):
                    self.store.append(record, "gate.started", stage="G0")
                audit_dir(record)
                self.store.persist(record)
        return present(self.store, record)

    def check_event(self, record, check, result, evidence, advisory=False):
        record["checks"][check] = {"result": result, "evidence": evidence, "advisory": advisory}
        self.store.append(record, "check.recorded", stage=check.rsplit(".", 1)[0], check=check, result=result,
                          evidence=bool(evidence), advisory=advisory)

    def status(self, record, state, reason, stage=None):
        stage = stage or current(project(record))["stage"]
        self.store.append(record, "ticket.status", stage=stage, state=state, reason=reason)

    def break_freeze(self, record):
        self.store.append(record, "freeze.broken", stage="G3", state="INVALIDATED", reason="drift")
        record.pop("freeze", None)
        record.pop("release", None)
        record.pop("delivery_scan", None)
        record.pop("scoring_scan", None)
        record.pop("original_reconcile", None)
        record["checks"] = {key: value for key, value in record["checks"].items()
                            if key != "G3.freeze" and key.split(".", 1)[0] in ("G0", "G1", "G2", "G3")}

    def preflight(self, alias, package, *, advisory=False):
        with self.edit(alias) as record:
            workspace = Path(record["workspace"])
            root = inside(package, workspace)
            branch_copies = {Path(branch["package"]) for branch in record["branches"].values() if branch.get("accepted")}
            if root == workspace or root.is_relative_to(audit_dir(record)) and root not in branch_copies:
                raise QCError("请选择工单目录中单独解压的题包")
            if record.get("delivery_scan", {}).get("package") == str(root):
                verify_package(root, record["delivery_scan"]["package_digest"])
                return record["delivery_scan"]
            if advisory and any(not branch["closed"] for branch in record["branches"].values()):
                raise QCError("先完成在用的修复分支，再扫描修订版")
            state = current(project(record))
            if advisory and (state["state"] in ("STOPPED", "REJECTED") or state["runtime"] in ("closed", "stopped")):
                raise QCError("已结束的原工单不能重新选择题包")
            report = scan(root)
            previous = record.get("scan")
            changed = not previous or previous["package_digest"] != report["package_digest"]
            selected = changed or advisory and not active_scan(record)
            if record.get("freeze") and previous and selected:
                self.break_freeze(record)
            if selected:
                record["checks"] = {key: value for key, value in record["checks"].items() if key.startswith("G0.")}
                record.pop("proposal", None)
                record.pop("observed_report", None)
                restart = not advisory or (previous is not None and state["state"] in ("RUNNING", "QC_PASSED"))
                if restart and state["stage"] != "G0":
                    self.store.append(record, "gate.started", stage="G0")
            record["scan"] = report
            record["task_count"] = report["task_count"]
            if selected:
                self.store.append(record, "package.scanned", count=report["task_count"], new_version=bool(previous))
            path = audit_dir(record) / f"scan-{report['package_digest']}.json"
            write_json(path, report)
            evidence = evidence_file(record, path)
            if advisory:
                start_review(self.store, record, "G1", source="preflight")
            elif current(project(record))["stage"] == "G0" and all(
                self.satisfied(record, key) for key in REQUIRED["G0"]
            ):
                self.store.append(record, "gate.finished", stage="G0", result="pass")
                self.store.append(record, "gate.started", stage="G1")
            hygiene = bool(report["suspect"] or report["placeholders"])
            contracts = report["contract"]
            findings = {
                "G1.structure": ("pass" if report["task_count"] and not report["missing"] else "fail", advisory),
                "G1.hygiene": ("unverified" if hygiene else "pass", advisory or hygiene),
                "G3.contract": ("fail" if contracts["conflicts"] else
                                "unverified" if contracts["unreadable"] or not contracts["tasks"] else "pass", advisory),
            }
            for check, (result, shadow) in findings.items():
                if record["checks"].get(check) != {"result": result, "evidence": evidence, "advisory": shadow}:
                    self.check_event(record, check, result, evidence, shadow)
            if advisory:
                return {**report, **review_info(record)}
            if report["contract"]["conflicts"]:
                self.status(record, "NEEDS_FIX", "contract")
            elif not report["task_count"] or report["missing"]:
                self.status(record, "NEEDS_FIX", "structure")
            return report

    def review_tool(self, alias, action, package):
        snapshot = self.store.load(alias)
        version = review_info(snapshot)["review_version"]
        if not version:
            return
        root = Path(snapshot["scan"]["package"])
        if action == "inventory" and package != root:
            return
        if action == "oracle" and (not package.is_relative_to(root)
                or package.relative_to(root).as_posix() not in snapshot["scan"]["task_paths"]):
            return
        verify_package(root, snapshot["scan"]["package_digest"])
        with self.edit(alias) as record:
            if review_info(record)["review_version"] == version:
                stage = {"inventory": "G1", "oracle": "G2"}[action]
                start_review(self.store, record, stage, source=f"sampleqc {action}")

    def review_context(self, record, version):
        folder = review_directory(record)
        if not folder or version != folder.name:
            raise QCError("工作单不属于当前版本，请从 status 或本次 preflight 取 review_version")
        workspace = Path(record["workspace"])
        package = Path(record["scan"]["package"])
        view = current(project(record))
        if (folder.resolve() != folder or not folder.is_relative_to(workspace) or folder.is_relative_to(package)
                or record["legacy"] or record.get("freeze") or view["runtime"] in ("closed", "stopped")
                or view["state"] not in ("RUNNING", "WAIT_HUMAN", "NEEDS_FIX", "QC_PASSED")):
            raise QCError("当前工单不接受该工作单")
        return folder

    def review(self, alias, stage, version):
        snapshot = self.store.load(alias)
        self.review_context(snapshot, version)
        scanned = snapshot["scan"]
        verify_package(scanned["package"], scanned["package_digest"])
        with self.edit(alias) as record:
            folder = self.review_context(record, version)
            if record["scan"]["package"] != scanned["package"]:
                raise QCError("题包位置已变更，请重取工作单")
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            start_review(self.store, record, stage, source="quality worksheet")
            result = {**present(self.store, record), "review_stage": stage, "review_version": version,
                      "work": REVIEWS[stage], "package": scanned["package"], "tasks": scanned["task_paths"],
                      "output": str(folder / f"{stage}.md")}
        if stage == "G3":
            result["contract"] = scanned["contract"]
        if stage == "G4":
            results = stats(scanned["package"])
            result["results_in_package"] = {key: {field: value for field, value in row.items() if field != "trials"}
                                            for key, row in results.items()}
        return result

    def record_check(self, alias, check, result, evidence=None):
        if check not in CHECKS or check in ("G3.contract", "G3.freeze", "G4.reconcile", "G4.snapshot", "G1.coarse"):
            raise QCError("这个检查项由专用命令记录")
        if result not in ("pass", "fail", "na", "unverified") or (result != "unverified" and evidence is None):
            raise QCError("判定需要证据文件")
        if result == "na" and check not in ALLOW_NA | SHADOW_CHECKS:
            raise QCError("这项检查必须完成")
        with self.edit(alias) as record:
            observed = evidence_file(record, evidence) if evidence else None
            if check == "G2.oracle" and result == "pass":
                from runner import oracle_complete
                observed = {**observed, "sources": oracle_complete(record, observed)}
            self.check_event(record, check, result, observed, check in SHADOW_CHECKS)
            return present(self.store, record)

    def stop(self, alias, state, reason):
        if state not in INVALIDATION or reason not in REASONS:
            raise QCError("请使用允许的停止状态与原因")
        with self.edit(alias) as record:
            self.status(record, state, reason)
            return present(self.store, record)

    def satisfied(self, record, check):
        observed = record["checks"].get(check, {})
        return self.check_valid(record, check, observed)

    def check_valid(self, record, check, observed):
        proof = observed.get("evidence")
        if not proof:
            return False
        if "path" in proof:
            try:
                if evidence_file(record, proof["path"])["sha256"] != proof["sha256"]:
                    return False
                if any(evidence_file(record, item["path"]) != item for item in proof.get("sources", ())):
                    return False
            except (QCError, OSError):
                return False
        return observed["result"] == "pass" or observed["result"] == "na" and check in ALLOW_NA

    def required(self, record, stages):
        missing = [key for stage in stages for key in REQUIRED[stage] if not self.satisfied(record, key)]
        if missing:
            raise QCError("仍缺有效检查证据：" + "、".join(missing))

    def next_stage(self, alias, stage):
        with self.edit(alias) as record:
            state = current(project(record))
            old = state["stage"]
            order = list(STAGES)
            if stage == old and state["state"] == "RUNNING":
                return present(self.store, record)
            if order.index(stage) != order.index(old) + 1 or state["state"] not in ("RUNNING", "WAIT_HUMAN", "NEEDS_FIX"):
                raise QCError("请按当前关卡推进")
            if stage in ("G3.5", "G4"):
                self.frozen(record)
            self.required(record, [old])
            if old == "G1" and "G1.coarse" not in record["checks"]:
                raise QCError("先记录本版粗对标，或注明当前缺少的基准材料")
            self.store.append(record, "gate.finished", stage=old, result="pass")
            self.store.append(record, "gate.started", stage=stage)
            return present(self.store, record)

    def observe(self, alias, stage, evidence):
        with self.edit(alias) as record:
            state = current(project(record))
            old = state["stage"]
            order = list(STAGES)
            proof = evidence_file(record, evidence)
            if old == stage and state["state"] == "RUNNING":
                return present(self.store, record)
            if (record.get("freeze") or state["state"] in ("FIXING", "QC_PASSED", "REJECTED", "STOPPED")
                    or order.index(stage) < order.index(old)):
                raise QCError("只可补记未冻结工单当前或已到达的后续关卡")
            path = audit_dir(record) / f"observed-{stage}.json"
            write_json(path, {"stage": stage, "proof": proof})
            if old != stage:
                self.store.append(record, "gate.finished", stage=old, result="unverified", advisory=True)
            self.store.append(record, "gate.started", stage=stage, evidence=True, advisory=True)
            return present(self.store, record)

    def observe_verdict(self, alias, grade, report, *, version=None):
        if version is not None:
            snapshot = self.store.load(alias)
            self.review_context(snapshot, version)
            scanned = snapshot["scan"]
            verify_package(scanned["package"], scanned["package_digest"])
        with self.edit(alias) as record:
            proof = evidence_file(record, report)
            if version is not None:
                folder = self.review_context(record, version)
                review_stages = {event.get("stage") for event in record["events"]
                                 if event["type"] in ("gate.started", "gate.reached")
                                 and event["seq"] >= active_scan(record)["seq"]}
                if Path(proof["path"]).parent != folder or not {"G7", "G8"}.issubset(review_stages):
                    raise QCError("请完成本版终检和结论工作单，并使用当前工作单目录的报告")
                sources = [folder / f"{stage}.md" for stage in ("G7", "G8")]
                if any(path.resolve() != path for path in sources):
                    raise QCError("终检与结论必须是本版的实际文件，不能链接到其他证据")
                proof["sources"] = [evidence_file(record, path) for path in sources]
            view = current(project(record))
            if record.get("freeze") or view["stage"] != "G8" or grade not in GRADES[:2]:
                raise QCError("原流程完成终检后才能记录技术质检结论")
            if view["state"] == "QC_PASSED":
                if view["grade"] != grade or record.get("observed_report") != proof:
                    raise QCError("报告或结论有变动，先复核当前版本")
                return present(self.store, record)
            if view["state"] != "RUNNING":
                raise QCError("请先完成当前工单的待处理问题")
            record["observed_report"] = proof
            self.store.append(record, "verdict.bot", stage="G8", state="QC_PASSED",
                              reason="recorded", grade=grade, advisory=True,
                              sampled=self.store.sample_green(record))
            return present(self.store, record)

    def baseline(self, alias, source, evidence):
        if source not in BASELINES:
            raise QCError("请选择已知的验收基准来源")
        with self.edit(alias) as record:
            record["baseline"] = source
            self.check_event(record, "G0.ruler", "pass", evidence_file(record, evidence))
            return present(self.store, record)

    def comparison_unavailable(self, alias, evidence):
        with self.edit(alias) as record:
            self.check_event(record, "G1.coarse", "unverified", evidence_file(record, evidence), True)
            return present(self.store, record)

    def propose(self, alias, contract_path):
        with self.edit(alias) as record:
            if not record.get("scan"):
                raise QCError("需要先完成题包扫描")
            contract = contract_for(record, read_json(inside(contract_path, Path(record["workspace"]))))
            source = record["scan"]["package_digest"]
            key = digest([alias, source, contract])
            proposal = record.get("proposal")
            if not proposal or proposal["id"] != key:
                record["proposal"] = {"id": key, "at": now(), "package_digest": source, "contract": contract}
            return {"proposal": key, "command": f"质检预算 {alias} {key}" if contract["mode"] == "harbor" else None}

    def freeze(self, alias):
        with self.edit(alias) as record:
            view = current(project(record))
            if view["stage"] != "G3" or view["state"] not in ("RUNNING", "WAIT_HUMAN") or not record.get("proposal"):
                raise QCError("进入 G3 并提交本版运行合同后才能冻结")
            if not self.satisfied(record, "G3.contract") and record.get("scan", {}).get("contract", {}).get("conflicts"):
                raise QCError("题包有合同冲突，修复后再冻结")
            self.required(record, ("G0", "G1", "G2"))
            if "G1.coarse" not in record["checks"]:
                raise QCError("当前版本尚未记录粗对标")
            scan_record = record["scan"]
            proposal = record["proposal"]
            files = verify_package(scan_record["package"], scan_record["package_digest"])
            if proposal["package_digest"] != scan_record["package_digest"]:
                raise QCError("运行合同不属于当前包")
            contract_for(record, proposal["contract"])
            receipt = None
            if proposal["contract"]["mode"] == "harbor":
                path = self.store.root / "budgets" / f"{alias}-{proposal['id']}.json"
                try:
                    receipt = read_json(path)
                except FileNotFoundError:
                    self.status(record, "WAIT_HUMAN", "budget")
                    return {"waiting": True, "command": f"质检预算 {alias} {proposal['id']}"}
                if (receipt.get("source") != "feishu-api" or receipt.get("ticket") != alias
                        or receipt.get("proposal") != proposal["id"]
                        or not matches(DIGEST, receipt.get("message_digest"))
                        or not matches(DIGEST, receipt.get("signer_digest"))
                        or (receipt.get("approved_at") or "") < proposal["at"]):
                    raise QCError("预算回执与新版合同不匹配")
            if scan_record["contract"]["unreadable"]:
                raise QCError("存在不可读取的合同材料，须先对账")
            if proposal["contract"]["mode"] == "harbor" and set(scan_record["contract"]["tasks"]) != set(scan_record["task_paths"]):
                raise QCError("Harbor 合同缺少题目配置")
            if not self.satisfied(record, "G3.contract"):
                if proposal["contract"]["mode"] == "harbor":
                    raise QCError("Harbor 合同缺少可核验证据")
                self.check_event(record, "G3.contract", "pass", {"proposal": proposal["id"]}, True)
            frozen = {"ticket": alias, "at": now(), "ordinal": len(record["events"]) + 1,
                      "package_digest": scan_record["package_digest"], "package": scan_record["package"],
                      "files": files, "contract": proposal["contract"], "proposal": proposal["id"], "receipt": receipt,
                      "verified": {key: value for key, value in record["checks"].items() if self.satisfied(record, key)},
                      "deferred_to_post_rollout": list(DEFERRED)}
            if prior := record.get("freeze"):
                if prior["proposal"] == proposal["id"]:
                    return {"freeze": prior["id"], "path": prior["path"]}
                self.break_freeze(record)
            frozen["id"] = digest(frozen)
            path = audit_dir(record) / f"freeze-{frozen['id']}.json"
            write_json(path, frozen, 0o400)
            record["freeze"] = {"id": frozen["id"], "path": str(path), "proposal": proposal["id"]}
            self.check_event(record, "G3.freeze", "pass", evidence_file(record, path))
            self.store.append(record, "freeze.granted", stage="G3", freeze=frozen["id"])
            return {"freeze": frozen["id"], "path": str(path)}

    def frozen(self, record):
        entry = record.get("freeze")
        if not entry:
            raise QCError("需要本版冻结记录")
        raw = read_json(entry["path"])
        identity = raw.pop("id")
        if identity != entry["id"] or digest(raw) != identity:
            raise QCError("冻结记录的摘要校验失败")
        try:
            verify_package(raw["package"], raw["package_digest"])
        except (QCError, OSError):
            self.break_freeze(record)
            self.store.persist(record)
            raise QCError("工作版本有变动，已有冻结与签字已失效") from None
        if any(not self.check_valid(record, check, evidence) for check, evidence in raw["verified"].items()):
            self.break_freeze(record)
            self.status(record, "NEEDS_FIX", "evidence")
            self.store.persist(record)
            raise QCError("冻结时的证据有变动，须复核并重新定版")
        return {**raw, "id": identity}

    def coarse(self, alias, plan, votes):
        with self.edit(alias) as record:
            workspace = Path(record["workspace"])
            plan_path = inside(plan, workspace)
            data = read_json(plan_path)
            if (data["ticket"] != alias or not record.get("scan") or data["package_digest"] != record["scan"]["package_digest"]):
                raise QCError("粗对标材料不属于当前工单版本")
            result = benchmark.tally(plan_path, inside(votes, workspace))
            path = audit_dir(record) / f"coarse-{digest([data, result])}.json"
            write_json(path, result)
            outcome = "pass" if result["verdict"] in ("above", "aligned") else \
                "fail" if result["verdict"] in ("revise", "reject") else "unverified"
            self.check_event(record, "G1.coarse", outcome, evidence_file(record, path), True)
            return {**result, "would_block": outcome == "fail"}

    def branch_open(self, alias, kind, issue, paths, *, preserve_runs=False):
        with self.edit(alias) as record:
            state = current(project(record))
            previous = record.get("delivery_scan") or record.get("scoring_scan") or record.get("scan")
            if (not previous or kind not in ("fix", "hard", "rescore") or not state["state"] in
                    ("RUNNING", "WAIT_HUMAN", "NEEDS_FIX", "DIFFICULTY_FAIL", "QC_PASSED")
                    or any(not row.get("closed") for row in record["branches"].values())):
                raise QCError("需要现行题包，且每次只执行一个修复或加难分支")
            if kind == "hard" and state["state"] != "DIFFICULTY_FAIL":
                raise QCError("加难分支从已核实的难度卡位失败进入")
            rounds = 1 + sum(row["kind"] == kind for row in record["branches"].values())
            if kind == "hard" and rounds > 2:
                self.status(record, "WAIT_HUMAN", "difficulty_limit")
                return present(self.store, record)
            path_set = sorted(set(paths))
            if not path_set or any(Path(path).is_absolute() or ".." in Path(path).parts or path == "." for path in path_set):
                raise QCError("请逐个列出允许在工作副本变动的相对路径")
            if kind in ("fix", "rescore") and any(fact_record(path) for path in path_set):
                raise QCError("原始运行和验收记录由相应负责人提供")
            existing = record.get("freeze") or preserve_runs
            if kind == "fix" and existing and any(surface(path) != "green" for path in path_set):
                raise QCError("本版已有轨迹，只允许已验证的非评测文件进入自动修复")
            if kind == "rescore":
                if (not record.get("freeze") or record.get("delivery_scan") or rounds > 3
                        or not self.satisfied(record, "G4.reconcile") or not self.satisfied(record, "G4.snapshot")
                        or any(surface(path) != "amber" for path in path_set)
                        or any(path not in package_manifest(previous["package"]) for path in path_set)):
                    raise QCError("快照重评最多三轮，要求已对账、有完整快照且只修改现有判分文件")
            if record.get("freeze"):
                frozen = self.frozen(record)
                if any(key.endswith(frozen["id"]) and not run["finished"]
                       for key, run in record.get("runs", {}).items()):
                    raise QCError("先完成当前版运行的对账再开启修复分支")
            before = verify_package(previous["package"], previous["package_digest"])
            original = evidence_file(record, issue)
            branch = f"{kind}/r{rounds}"
            directory = audit_dir(record) / "branches" / branch
            directory.mkdir(parents=True, mode=0o700)
            shutil.copyfile(original["path"], directory / "original-report")
            (directory / "original-report").chmod(0o400)
            copy = directory / "package"
            shutil.copytree(previous["package"], copy, symlinks=True)
            verify_package(copy, previous["package_digest"])
            record["branches"][branch] = {"kind": kind, "stage": state["stage"], "paths": path_set, "before": before,
                                         "base_package": previous["package"],
                                         "package": str(copy), "original": original, "closed": False,
                                         "preserve_runs": bool(existing)}
            self.store.append(record, "branch.opened", stage=state["stage"], branch=branch, branch_kind=kind)
            self.status(record, "FIXING", {"fix": "small_fix", "rescore": "rescore", "hard": "difficulty"}[kind])
            return {"branch": branch, "package": str(copy), "allowed_paths": path_set}

    def branch_close(self, alias, branch, evidence, success):
        with self.edit(alias) as record:
            active = record["branches"].get(branch)
            if not active or active["closed"]:
                raise QCError("分支不存在或已结束")
            proof = evidence_file(record, evidence)
            after = package_manifest(active["package"])
            before = active["before"]
            changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
            if success and (not changed or set(changed) - set(active["paths"])):
                raise QCError("修复没有实质改动，或变动超出分支允许的文件")
            green_repair = active["kind"] == "fix" and bool(record.get("freeze"))
            preserve_runs = green_repair or active.get("preserve_runs") and active["kind"] == "fix"
            rescored = success and active["kind"] == "rescore"
            if green_repair:
                self.frozen(record)
            if success and preserve_runs and any(surface(path) != "green" for path in changed):
                raise QCError("保留既有轨迹时只允许修改交付说明")
            directory = Path(active["package"]).parent
            sections = []
            previous = Path(active.get("base_package") or record["scan"]["package"])
            verify_package(previous, digest(before))
            for path in changed:
                old = previous / path
                new = Path(active["package"]) / path
                old_bytes = old.read_bytes() if path in before and old.stat().st_size <= 2 * 1024 * 1024 else b""
                new_bytes = new.read_bytes() if path in after and new.stat().st_size <= 2 * 1024 * 1024 else b""
                textual = b"\0" not in old_bytes + new_bytes and all(
                    file.stat().st_size <= 2 * 1024 * 1024 for file in (old, new) if file.exists()
                )
                if not textual:
                    if success and active["kind"] == "fix":
                        raise QCError("不能验证二进制改动是否符合小修范围")
                    sections.append(f"Binary file: {path}\n")
                    continue
                patch = "".join(difflib.unified_diff(old_bytes.decode("utf-8", "replace").splitlines(keepends=True),
                                                     new_bytes.decode("utf-8", "replace").splitlines(keepends=True),
                                                     "before/" + path, "after/" + path))
                if success and active["kind"] in ("fix", "rescore") and any(
                    line.startswith(("+", "-")) and not line.startswith(("+++", "---")) and CLAIM.search(line)
                    for line in patch.splitlines()
                ):
                    raise QCError("改动涉及合同字段或事实声明，交给对应负责人处理")
                sections.append(patch)
            revised = scan(active["package"]) if success else None
            if revised and revised["task_paths"] != record["scan"]["task_paths"]:
                raise QCError("自动路径不能增删题目")
            if success and preserve_runs:
                old_contract = record["scan"]["contract"]
                new_contract = revised["contract"]
                if (new_contract["unreadable"] or new_contract["conflicts"]
                        or contract_values(old_contract) != contract_values(new_contract)):
                    raise QCError("冻结后的交付修复改变了合同字段")
            if success and active["kind"] == "hard" and not any(surface(path) == "red" for path in changed):
                raise QCError("加难须记录实际影响任务难度的改动")
            if rescored:
                frozen = self.frozen(record)
                scoring = active.get("scoring")
                if (not scoring or scoring["freeze"] != frozen["id"]
                        or scoring["package_digest"] != revised["package_digest"]
                        or scoring["recheck"] != proof
                        or not self.check_valid(record, "G4.reconcile",
                                                {"evidence": scoring["evidence"], "result": "pass"})):
                    raise QCError("需要本次修改的可回放原分、新评分及定向复检")
            write_text(directory / "changes.diff", "".join(sections))
            write_json(directory / "result.json", {"before": digest(before), "after": digest(after),
                                                    "changed": changed, "evidence": proof, "pass": success})
            active["closed"] = True
            active["accepted"] = success
            self.store.append(record, "branch.closed", stage=active["stage"], branch=branch, result="pass" if success else "fail")
            if not success:
                self.status(record, "NEEDS_FIX", "repair_failed")
            if success:
                record.pop("release", None)
                if rescored:
                    record.setdefault("original_reconcile", record["checks"]["G4.reconcile"]["evidence"])
                    record["scoring_scan"] = revised
                    record["checks"] = {key: value for key, value in record["checks"].items()
                                        if key.split(".", 1)[0] in ("G0", "G1", "G2", "G3", "G4")}
                    self.check_event(record, "G4.reconcile", "pass", scoring["evidence"])
                    self.store.append(record, "gate.started", stage="G5")
                elif green_repair:
                    record["delivery_scan"] = revised
                    record["checks"] = {key: value for key, value in record["checks"].items()
                                        if not key.startswith(("G7.", "G8."))}
                    stage = "G7" if active["stage"] == "G8" else active["stage"]
                    self.store.append(record, "gate.started", stage=stage)
                else:
                    if record.get("freeze"):
                        self.break_freeze(record)
                    self.store.append(record, "gate.started", stage="G0", new_version=True)
                    record.pop("proposal", None)
                    record["checks"] = {key: value for key, value in record["checks"].items() if key.startswith("G0.")}
            return {"current": present(self.store, record), "revised_package": active["package"] if success else None,
                    "retained_rollout": success and (preserve_runs or rescored)}

    def branch_apply(self, alias, branch, changes):
        with self.edit(alias) as record:
            active = record["branches"].get(branch)
            if not active or active["closed"]:
                raise QCError("分支不存在或已结束")
            raw = read_json(inside(changes, Path(record["workspace"])), 512 * 1024)
            package = Path(active["package"])
            verify_package(package, digest(active["before"]))
            replacements = {}
            if not isinstance(raw, list) or not raw:
                raise QCError("修复会话需要交回逐文件修改列表")
            for item in raw:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise QCError("修复提案需要明确的文件路径")
                relative = item["path"]
                if relative not in active["paths"] or relative in replacements:
                    raise QCError("修复提案含未授权或重复的路径")
                destination = package / relative
                inside(destination.parent, package)
                if destination.exists() and destination.stat().st_size > 2 * 1024 * 1024:
                    raise QCError("只接受小型文本文件的自动修补")
                text = destination.read_text(encoding="utf-8") if destination.exists() else ""
                original = text
                edits = item.get("edits")
                if not isinstance(edits, list) or not edits or len(edits) > 50:
                    raise QCError("逐文件提供待替换的原文和新文")
                for replacement in edits:
                    old, new = replacement["old"], replacement["new"]
                    if not isinstance(new, str) or "\0" in new or (old is None and (text or destination.exists())):
                        raise QCError("新文件或文本替换的格式有误")
                    if old is None:
                        text = new
                    elif not isinstance(old, str) or not old or text.count(old) != 1:
                        raise QCError("原文须逐字匹配且只出现一次")
                    else:
                        text = text.replace(old, new, 1)
                if original == text:
                    raise QCError("修复提案未改变文件")
                if active["kind"] in ("fix", "rescore"):
                    changed = difflib.ndiff(original.splitlines(), text.splitlines())
                    if any(CLAIM.search(line[2:]) for line in changed if line.startswith(("+ ", "- "))):
                        raise QCError("事实声明由负责人处理")
                replacements[relative] = (destination, text)
            for destination, text in replacements.values():
                fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".qc-repair-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        os.fchmod(stream.fileno(), destination.stat().st_mode & 0o777 if destination.exists() else 0o644)
                        stream.write(text)
                    os.replace(temporary, destination)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            return {"changed": list(replacements), "package": str(package)}

    def verdict(self, alias, grade, artifact, release_manifest):
        with self.edit(alias) as record:
            state = current(project(record))
            if state["stage"] != "G8" or state["state"] not in ("RUNNING", "QC_PASSED") or grade not in GRADES[:2]:
                raise QCError("绿档须完成 G8；其余档位使用对应处置状态")
            self.required(record, STAGES)
            frozen = self.frozen(record)
            manifest = read_json(inside(release_manifest, Path(record["workspace"])))
            delivery = evidence_file(record, artifact)
            revised = record.get("delivery_scan") or record.get("scoring_scan") or record["scan"]
            files = verify_package(revised["package"], revised["package_digest"])
            if (manifest.get("freeze") != frozen["id"] or manifest.get("artifact_sha256") != delivery["sha256"]
                    or manifest.get("watermark") != FLOW_VERSION or manifest.get("delivery_package_digest") !=
                    revised["package_digest"]):
                raise QCError("交付标记及包校验和须对应当前冻结版")
            verify_archive(delivery["path"], files)
            if record.get("baseline") != "official":
                grade = "较好"
            if state["state"] == "QC_PASSED":
                if record["release"]["artifact"] != delivery or record["release"]["manifest"] != manifest or state["grade"] != grade:
                    raise QCError("交付内容已变更，须重新终检")
                suffix = " 抽检通过" if state["sampled"] else ""
                return {"current": present(self.store, record),
                        "command": f"质检放行 {alias} {frozen['id']} {state['release']}{suffix}"}
            sampled = self.store.sample_green(record)
            release_id = digest([manifest, delivery["sha256"], len(record["events"]) + 1])
            record["release"] = {"id": release_id, "artifact": delivery, "manifest": manifest}
            self.store.append(record, "verdict.bot", stage="G8", state="QC_PASSED", reason="sample" if sampled else "signoff",
                              freeze=frozen["id"], release=release_id, grade=grade, sampled=sampled)
            suffix = " 抽检通过" if sampled else ""
            return {"current": present(self.store, record), "command": f"质检放行 {alias} {frozen['id']} {release_id}{suffix}"}

    def invalidate_delivery(self, record):
        record.pop("release", None)
        record["checks"] = {key: value for key, value in record["checks"].items()
                            if not key.startswith(("G7.", "G8."))}
        self.store.append(record, "gate.started", stage="G7")
        self.status(record, "NEEDS_FIX", "delivery")
        self.store.persist(record)
        (audit_dir(record) / "signed-watermark.json").unlink(missing_ok=True)

    def delivery(self, alias):
        with self.edit(alias) as record:
            state = self.store.state(record)
            if not state["signed"]:
                raise QCError("当前版本还没有有效的人类签字")
            self.frozen(record)
            delivery = record["release"]["artifact"]
            approval = self.store.approval(alias, state["freeze"])
            try:
                self.required(record, STAGES)
                if revised := record.get("delivery_scan") or record.get("scoring_scan"):
                    verify_package(revised["package"], revised["package_digest"])
                if (evidence_file(record, delivery["path"]) != delivery or not approval
                        or approval["artifact_sha256"] != delivery["sha256"]):
                    raise QCError("签字对应的交付包已变化")
            except (QCError, OSError):
                self.invalidate_delivery(record)
                raise
            watermark = audit_dir(record) / "signed-watermark.json"
            write_json(watermark, {**record["release"]["manifest"], "approval": approval})
            if state["prepared"] != state["release"]:
                self.store.append(record, "delivery.prepared", stage="G8", release=state["release"])
            return {**delivery, "watermark": str(watermark)}


def verify_archive(path, expected):
    import hashlib

    digests = {}

    def verify_entry(name, stream):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or "\\" in name:
            raise QCError("交付归档包含无效文件路径")
        key = relative.as_posix()
        if key in digests:
            raise QCError("交付归档包含重复文件")
        digests[key] = hashlib.file_digest(stream, "sha256").hexdigest()

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                if member.is_dir():
                    continue
                if (member.external_attr >> 16) & 0o170000 == 0o120000:
                    raise QCError("交付归档包含软链接")
                with archive.open(member) as stream:
                    verify_entry(member.filename, stream)
    else:
        try:
            with tarfile.open(path) as archive:
                for member in archive:
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise QCError("交付归档包含链接或特殊文件")
                    with archive.extractfile(member) as stream:
                        verify_entry(member.name, stream)
        except tarfile.TarError:
            raise QCError("终检需要实际的 ZIP 或 TAR 归档") from None
    wanted = {name: entry["sha256"] for name, entry in expected.items()}
    if digests == wanted:
        return
    roots = {name.split("/", 1)[0] for name in digests}
    if len(roots) != 1 or any("/" not in name for name in digests) or {
        name.split("/", 1)[1]: value for name, value in digests.items()
    } != wanted:
        raise QCError("交付归档内容与本版逐文件校验和不符")
