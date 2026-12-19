import collections
import datetime as dt
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import tomllib
from uuid import UUID
from pathlib import Path

from checks import hash_file, package_manifest, verify_package
from core import DIGEST, QCError, current, digest, matches, now, project, read_json, write_json
from flow import audit_dir, evidence_file, inside


AGENT_TERMINATIONS = {
    "AgentTimeoutError", "ContextWindowExceededError", "OutputTokenExceededError",
    "ContextLengthExceededError", "OutputLengthExceededError", "AgentSafetyRefusalError",
    "ContentPolicyViolationError",
}


def candidate_task(package, relative):
    return inside(package / relative, package)


def harbor_bin():
    installed = Path.home() / "hvenv/bin/harbor"
    harbor = os.environ.get("HARBOR") or (str(installed) if installed.is_file() else shutil.which("harbor"))
    if not harbor:
        default = Path.home() / ".local/bin/harbor"
        harbor = str(default) if default.is_file() else None
    if not harbor:
        raise QCError("当前执行机没有 Harbor")
    return str(Path(harbor).resolve(strict=True))


def task_settings(task):
    with (task / "task.toml").open("rb") as stream:
        return tomllib.load(stream)


def task_checksum(task):
    with Path(harbor_bin()).open("rb") as stream:
        shebang = stream.readline().decode("utf-8").strip()
    interpreter = shebang.removeprefix("#!")
    if not shebang.startswith("#!") or not Path(interpreter).is_file():
        raise QCError("需要 Harbor 配套的 Python 环境核对题目版本")
    command = [interpreter, "-W", "ignore::DeprecationWarning", "-c",
               "from harbor.models.task.task import Task; import sys; print(Task(sys.argv[1]).checksum)",
               str(task)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300)
    checksum = result.stdout.strip()
    if result.returncode or not matches(DIGEST, checksum):
        raise QCError(f"Harbor 无法核对题目版本：{task.name}")
    return checksum


def task_check(task, expected):
    config = task_settings(task)
    environment = config.get("environment", {})
    network_mode = config.get("agent", {}).get("network_mode", environment.get("network_mode"))
    network = {"public": True, "no-network": False}.get(network_mode, environment.get("allow_internet"))
    if network is None or network != expected["allow_internet"]:
        raise QCError(f"Harbor 题目没有明确配置合同中的联网模式：{task.name}")
    want_user = expected.get("agent_user")
    if want_user is not None and str(config.get("agent", {}).get("user")) != str(want_user):
        raise QCError(f"运行用户与冻结合同不一致：{task.name}")


def make_job(packet, task, relative, jobs, index):
    expected = packet["contract"]["tasks"][relative]
    task_check(task, expected)
    models = [packet["contract"]["probe_model"]] if packet["phase"] == "probe" else expected["models"]
    runs = 1 if packet["phase"] == "probe" else expected["runs"]
    return {
        "job_name": f"{packet['phase']}-{index:03d}", "jobs_dir": str(jobs), "n_attempts": runs,
        "n_concurrent_trials": packet["contract"]["parallel"], "environment": {"type": "docker"},
        "tasks": [{"path": str(task)}], "artifacts": expected["outputs"],
        "agents": [{"name": packet["contract"]["agent"], "model_name": model,
                    "override_timeout_sec": expected["timeout"]} for model in models],
    }


def job_contract(config):
    return {
        "job_name": config.get("job_name"), "jobs_dir": config.get("jobs_dir"),
        "n_attempts": config.get("n_attempts", 1), "n_concurrent_trials": config.get("n_concurrent_trials", 4),
        "environment": {"type": (config.get("environment") or {}).get("type", "docker")},
        "tasks": [{"path": entry.get("path")} for entry in (config.get("tasks") or [])],
        "artifacts": config.get("artifacts") or [],
        "agents": [{key: entry.get(key) for key in ("name", "model_name", "override_timeout_sec")}
                   for entry in (config.get("agents") or [])],
    }


def compare_job(config, expected):
    if (job_contract(config) != expected or config.get("install_only") is True
            or config.get("timeout_multiplier", 1.0) != 1.0
            or config.get("agent_timeout_multiplier") not in (None, 1.0)
            or (config.get("verifier") or {}).get("disable") is True
            or any((config.get("environment") or {}).get(field) for field in
                   ("mounts", "privileged", "extra_hosts"))
            or (config.get("environment") or {}).get("override_allow_internet") is not None
            or config.get("extra_instructions") or config.get("extra_instruction_paths")):
        raise QCError("Harbor 实际配置与冻结合同不一致")


def uuid_text(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def terminal(result):
    try:
        started = dt.datetime.fromisoformat(result["started_at"])
        finished = dt.datetime.fromisoformat(result["finished_at"])
        return finished >= started
    except (KeyError, TypeError, ValueError):
        return False


def collected_artifacts(file, expected):
    if not expected:
        return [], []
    directory = file.parent / "artifacts"
    manifest = directory / "manifest.json"
    if not manifest.is_file() or manifest.is_symlink() or directory.is_symlink():
        return [], []
    entries = read_json(manifest)
    if not isinstance(entries, list):
        raise QCError("提交物清单结构无效")
    snapshots = []
    sources = [{"path": str(manifest), "sha256": hash_file(manifest)}]
    for output in expected:
        canonical = directory / output.lstrip("/")
        matched = [row for row in entries if row.get("source") == output and row.get("status") == "ok"
                   and row.get("service") in (None, "main")]
        if len(matched) != 1 or not canonical.exists():
            continue
        entry = matched[0]
        if canonical.resolve() != canonical or not canonical.is_relative_to(directory):
            raise QCError("提交物中含链接")
        destination = Path(entry["destination"])
        if destination.parts[-len(canonical.relative_to(directory).parts):] != canonical.relative_to(directory).parts:
            continue
        if entry["type"] == "file" and canonical.is_file():
            files = {canonical.name: {"sha256": hash_file(canonical)}}
            sources.append({"path": str(canonical), "sha256": files[canonical.name]["sha256"]})
        elif entry["type"] == "directory" and canonical.is_dir() and any(canonical.iterdir()):
            files = package_manifest(canonical)
            sources.extend({"path": str(canonical / name), "sha256": item["sha256"]} for name, item in files.items())
        else:
            continue
        snapshots.append({"output": output, "path": canonical.relative_to(directory).as_posix(),
                          "sha256": digest(files)})
    return snapshots, sources


def trial_result(file, checksum, *, task_path=None, job_id=None, expected_artifacts=()):
    result = read_json(file)
    reward = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
    agent = result.get("agent_result") or {}
    config = result.get("config") or {}
    configured = config.get("agent") or {}
    trial_id = uuid_text(result.get("id"))
    actual_job = uuid_text(config.get("job_id"))
    original_path = (config.get("task") or {}).get("path")
    trial_name = result.get("trial_name")
    if (not trial_id or job_id is not None and job_id != actual_job
            or trial_name != file.parent.name or config.get("trial_name", trial_name) != trial_name
            or result.get("task_checksum") != checksum
            or task_path is not None and original_path != task_path
            or original_path and result.get("task_name") != Path(original_path).name):
        raise QCError(f"原始路次未绑定到本版题目和任务：{file.parent.name}")
    exceptions = [value.get("exception_type") or "unknown"
                  for row in (result, *(result.get("step_results") or []))
                  if (value := row.get("exception_info"))]
    valid = (terminal(result) and type(reward) in (int, float) and math.isfinite(reward)
             and 0 <= reward <= 1 and all(error in AGENT_TERMINATIONS for error in exceptions)
             and not config.get("install_only") and not config.get("source_trial")
             and not (config.get("verifier") or {}).get("disable")
             and not config.get("extra_instructions") and not config.get("extra_instruction_paths"))
    snapshots, sources = collected_artifacts(file, expected_artifacts if valid else ())
    return {"trial": str(file), "id": trial_id, "job": actual_job, "sha256": hash_file(file),
            "model": configured.get("model_name"), "agent": configured.get("name"),
            "timeout": configured.get("override_timeout_sec"), "reward": reward if valid else None,
            "exceptions": exceptions, "valid": valid, "task_checksum": checksum,
            "timeout_multiplier": config.get("agent_timeout_multiplier") or config.get("timeout_multiplier", 1.0),
            "started_at": result.get("started_at"), "finished_at": result.get("finished_at"),
            "tokens_in": agent.get("n_input_tokens"), "tokens_out": agent.get("n_output_tokens"),
            "snapshots": snapshots, "snapshot_sources": sources,
            "snapshot_complete": bool(expected_artifacts) and len(snapshots) == len(expected_artifacts)}


def raw_sources(trials):
    return [{"path": trial["trial"], "sha256": trial["sha256"]} for trial in trials]


def get_packet(path):
    packet = read_json(path)
    identifier = packet.pop("id")
    if digest(packet) != identifier:
        raise QCError("运行请求摘要校验失败")
    return {**packet, "id": identifier}


def prepare(flow, alias, phase, inspect_only=False):
    with flow.edit(alias) as record:
        state = current(project(record))
        if state["stage"] != ("G3.5" if phase == "probe" else "G4") or state["state"] != "RUNNING":
            raise QCError("只能在对应关卡申请运行")
        flow.required(record, ("G0", "G1", "G2", "G3"))
        frozen = flow.frozen(record)
        if frozen["contract"]["mode"] != "harbor":
            raise QCError("本版只核已有轨迹，不下发新 rollout")
        contract = frozen["contract"]
        if phase == "probe" and not contract.get("probe_model"):
            raise QCError("预算回执未包含秒解探针")
        hard_round = sum(branch["kind"] == "hard" and branch.get("closed") for branch in record["branches"].values())
        expected = sum(1 if phase == "probe" else task["runs"] * len(task["models"])
                       for task in contract["tasks"].values())
        requests = record.setdefault("runs", {})
        key = f"{phase}-{frozen['id']}"
        if not inspect_only and key in requests:
            raise QCError("本轮已经下发过；查看或收回已有运行结果")
        packet = {"freeze": frozen["id"], "ticket": alias, "phase": phase, "hard_round": hard_round,
                  "package_digest": frozen["package_digest"], "contract": contract, "expected": expected}
        identifier = digest(packet)
        folder = audit_dir(record) / "runs" / identifier
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        file = folder / "request.json"
        write_json(file, {**packet, "id": identifier}, 0o400)
        if not inspect_only:
            requests[key] = {"id": identifier, "phase": phase, "path": str(file), "finished": False}
            flow.store.append(record, "rollout.started", stage=state["stage"], planned=expected, done=0)
        return {"request": str(file), "package": frozen["package"], "id": identifier, "planned": expected}


def execute(request, package, output, *, dry_run=False, progress=None):
    packet = get_packet(request)
    package = Path(package).resolve(strict=True)
    output = Path(output).resolve()
    if output.is_relative_to(package):
        raise QCError("运行记录不能写入冻结题包")
    verify_package(package, packet["package_digest"])
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    harbor = harbor_bin()
    configurations = []
    for sequence, relative in enumerate(packet["contract"]["tasks"], 1):
        expected = make_job(packet, candidate_task(package, relative), relative, output / "jobs", sequence)
        config_path = output / f"job-{sequence:03d}.json"
        write_json(config_path, expected, 0o400)
        command = [harbor, "run", "--config", str(config_path)]
        result = subprocess.run([*command, "--print-config"], cwd=output, capture_output=True, text=True, timeout=60)
        if result.returncode:
            (output / f"config-{sequence:03d}.log").write_text(result.stderr, encoding="utf-8")
            raise QCError("Harbor 无法解析下发配置，查本单 config 日志")
        compare_job(json.loads(result.stdout), expected)
        configurations.append((relative, expected, command, task_checksum(candidate_task(package, relative))))
    if dry_run:
        return {"checked": len(configurations), "planned": packet["expected"], "executed": 0}
    with (output / ".started").open("x") as marker:
        marker.write(now())
    write_json(output / "execution.json", {"request": packet["id"], "package": str(package), "output": str(output)})
    results = []
    done = 0
    for relative, expected, command, checksum in configurations:
        verify_package(package, packet["package_digest"])
        directory = Path(expected["jobs_dir"]) / expected["job_name"]
        log = output / (expected["job_name"] + ".log")
        with log.open("xb") as stream:
            process = subprocess.Popen([*command, "-y"], cwd=output, stdout=stream, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            try:
                while process.poll() is None:
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        verify_package(package, packet["package_digest"])
            except BaseException:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
        verify_package(package, packet["package_digest"])
        if not (directory / "config.json").is_file():
            raise QCError("Harbor 未保存有效的运行配置")
        compare_job(read_json(directory / "config.json"), expected)
        write_json(directory / "qc-exit.json", {"returncode": process.returncode})
        job = observed_job(relative, expected, directory, checksum)
        done += len(job["trials"])
        results.append(job)
        write_json(output / "reconciliation.json", {"request": packet["id"], "freeze": packet["freeze"],
                                                    "package_digest": packet["package_digest"], "done": done,
                                                    "planned": packet["expected"], "jobs": results})
        if progress:
            progress(done)
    return {"run_directory": str(output), "result": str(output / "reconciliation.json"),
            "done": done, "planned": packet["expected"]}


def observed_job(relative, expected, directory, checksum):
    compare_job(read_json(directory / "config.json"), expected)
    trials = []
    job_path = directory / "result.json"
    if not job_path.exists():
        return {"task": relative, "trials": [], "failed": [], "complete": False}
    job = read_json(job_path)
    job_id = uuid_text(job.get("id"))
    if not job_id or not terminal(job):
        return {"task": relative, "trials": [], "failed": [], "complete": False}
    planned = {agent["model_name"]: expected["n_attempts"] for agent in expected["agents"]}
    definitions = {agent["model_name"]: agent for agent in expected["agents"]}
    unique, failed = set(), []
    for file in sorted(directory.glob("*/result.json")):
        if file.is_symlink() or file.parent.is_symlink():
            raise QCError("运行结果包含软链接")
        trial = trial_result(file, checksum, task_path=expected["tasks"][0]["path"], job_id=job_id,
                             expected_artifacts=expected["artifacts"])
        if trial["id"] in unique:
            raise QCError("运行路次重复")
        unique.add(trial["id"])
        definition = definitions.get(trial["model"])
        if (not definition or trial["agent"] != definition["name"] or trial["timeout"] != definition["override_timeout_sec"]
                or trial["timeout_multiplier"] != 1.0):
            raise QCError("实际运行的模型、执行代理或时限与冻结合同不一致")
        (trials if trial["valid"] else failed).append(trial)
    counted = collections.Counter(trial["model"] for trial in trials)
    if any(value > planned[model] for model, value in counted.items()):
        raise QCError("实际运行的模型或次数与冻结合同不一致")
    exit_record = directory / "qc-exit.json"
    code = read_json(exit_record).get("returncode") if exit_record.is_file() else None
    stats = job.get("stats") or {}
    complete = (code == 0 and counted == planned and job.get("n_total_trials") == sum(planned.values())
                and stats.get("n_completed_trials", stats.get("n_trials")) == sum(planned.values()))
    return {"task": relative, "trials": trials, "planned": planned, "exit": code, "failed": failed,
            "id": job_id, "complete": complete,
            "sources": [{"path": str(path), "sha256": hash_file(path)} for path in
                        (directory / "config.json", job_path, exit_record) if path.is_file()]}


def finish(flow, alias, run_directory):
    with flow.edit(alias) as record:
        frozen = flow.frozen(record)
        output = inside(run_directory, Path(record["workspace"]))
        execution = read_json(output / "execution.json")
        request = next((item for item in record.get("runs", {}).values() if item["id"] == execution.get("request")), None)
        if not request:
            raise QCError("这个运行结果未绑定当前冻结版")
        packet = get_packet(request["path"])
        if packet["freeze"] != frozen["id"] or packet["package_digest"] != frozen["package_digest"]:
            raise QCError("这个运行结果未绑定当前冻结版")
        stage = "G3.5" if request["phase"] == "probe" else "G4"
        if current(project(record))["stage"] != stage:
            raise QCError("运行结果不属于当前关卡")
        if request["finished"]:
            return {"done": packet["expected"], "planned": packet["expected"], "already_recorded": True}
        jobs = []
        for sequence, relative in enumerate(frozen["contract"]["tasks"], 1):
            task = candidate_task(Path(frozen["package"]), relative)
            expected = make_job(packet, task, relative, Path(execution["output"]) / "jobs", sequence)
            expected["tasks"] = [{"path": str(Path(execution["package"]) / relative)}]
            directory = output / "jobs" / expected["job_name"]
            if (directory / "config.json").is_file():
                jobs.append(observed_job(relative, expected, inside(directory, output), task_checksum(task)))
        trials = [trial for job in jobs for trial in job["trials"]]
        result = {"request": packet["id"], "freeze": packet["freeze"], "package_digest": packet["package_digest"],
                  "done": len(trials), "planned": packet["expected"], "jobs": jobs}
        all_trials = [trial for job in jobs for trial in job["trials"] + job["failed"]]
        job_ids = [job["id"] for job in jobs if "id" in job]
        if len({trial["id"] for trial in all_trials}) != len(all_trials) or len(set(job_ids)) != len(job_ids):
            raise QCError("至少两个任务使用了同一个原始运行记录")
        path = audit_dir(record) / "runs" / packet["id"] / "verified.json"
        write_json(path, result)
        proof = evidence_file(record, path)
        proof["sources"] = raw_sources(all_trials) + [source for job in jobs for source in job.get("sources", [])]
        complete = len(trials) == packet["expected"] and all(job["complete"] for job in jobs)
        if stage == "G3.5":
            solved = any(trial["reward"] == 1 and not trial["exceptions"] for trial in trials)
            flow.check_event(record, "G3.5.probe", "fail" if solved else "pass" if complete else "unverified", proof, True)
        else:
            flow.check_event(record, "G4.reconcile", "pass" if complete else "unverified", proof)
            snapshots = complete and all(trial.get("snapshot_complete") for trial in trials)
            snapshot_proof = {**proof, "sources": proof["sources"] +
                              [source for trial in trials for source in trial["snapshot_sources"]]}
            flow.check_event(record, "G4.snapshot", "pass" if snapshots else "unverified", snapshot_proof, True)
            if not complete:
                flow.status(record, "WAIT_HUMAN", "rollout")
        request["finished"] = complete
        flow.store.append(record, "rollout.finished", stage=stage, planned=result["planned"], done=result["done"])
        return {"done": result["done"], "planned": result["planned"], "evidence": proof, "advisory": stage == "G3.5"}


def local(flow, alias, phase, dry_run=False):
    info = prepare(flow, alias, phase, dry_run)
    output = Path(info["request"]).parent / "execution"
    stage = "G3.5" if phase == "probe" else "G4"

    def progress(done):
        with flow.edit(alias) as record:
            flow.store.append(record, "rollout.started", stage=stage, planned=info["planned"], done=done)

    try:
        result = execute(info["request"], info["package"], output, dry_run=dry_run, progress=progress)
    except (OSError, QCError, subprocess.SubprocessError):
        if not dry_run:
            with flow.edit(alias) as record:
                flow.frozen(record)
                if phase == "probe":
                    flow.check_event(record, "G3.5.probe", "unverified", None, True)
                else:
                    flow.status(record, "WAIT_HUMAN", "rollout")
        raise
    return result if dry_run else finish(flow, alias, output)


def adopt(flow, alias, path):
    with flow.edit(alias) as record:
        frozen = flow.frozen(record)
        if frozen["contract"]["mode"] != "existing" or current(project(record))["stage"] != "G4":
            raise QCError("请在 G4 按冻结合同核对已有结果")
        proof = evidence_file(record, path)
        report = read_json(proof["path"])
        if report.get("freeze") != frozen["id"] or set(report.get("tasks", {})) != set(frozen["contract"]["tasks"]):
            raise QCError("已有轨迹台账缺少本版冻结号或任务覆盖")
        accepted = []
        seen = set()
        for relative, task in frozen["contract"]["tasks"].items():
            rows = report["tasks"][relative]
            if not isinstance(rows, list):
                raise QCError("已有轨迹台账应逐次列出记录")
            counts = collections.Counter()
            candidate = candidate_task(Path(frozen["package"]), relative)
            checksum = task_checksum(candidate)
            configured_timeout = task_settings(candidate).get("agent", {}).get("timeout_sec")
            for row in rows:
                record_path = evidence_file(record, row["record"])
                trial = trial_result(Path(record_path["path"]), checksum, expected_artifacts=task["outputs"])
                timeout = trial["timeout"] if trial["timeout"] is not None else configured_timeout
                if (trial["id"] in seen or not trial["valid"] or trial["model"] not in task["models"]
                        or type(timeout) not in (int, float) or timeout * trial["timeout_multiplier"] != task["timeout"]):
                    raise QCError("已有轨迹存在重复、失效路次，或时限、模型与冻结合同不一致")
                seen.add(trial["id"])
                counts[trial["model"]] += 1
                accepted.append({**trial, "task": relative})
            if counts != {model: task["runs"] for model in task["models"]}:
                raise QCError("已有轨迹次数与合同不一致，将缺口单列")
        verified = audit_dir(record) / f"adopted-{frozen['id']}.json"
        write_json(verified, {"freeze": frozen["id"], "trials": accepted})
        verified_proof = {**evidence_file(record, verified), "sources": [proof, *raw_sources(accepted)]}
        flow.check_event(record, "G4.reconcile", "pass", verified_proof)
        snapshot_proof = {**verified_proof, "sources": verified_proof["sources"] +
                          [source for trial in accepted for source in trial["snapshot_sources"]]}
        flow.check_event(record, "G4.snapshot", "pass" if all(trial["snapshot_complete"] for trial in accepted)
                         else "unverified", snapshot_proof, True)
        return {"evidence": verified_proof, "paid_runs_started": 0}


def offline_verifier(task):
    settings = task_settings(task)
    verifier = settings.get("verifier", {})
    if (settings.get("steps") or verifier.get("environment_mode") != "separate"
            or verifier.get("network_mode") != "no-network"):
        raise QCError("自动重评支持单步、独立且断网的 verifier")


def replay_trial(source, task, checksum, output, name):
    command = [harbor_bin(), "trials", "regrade", str(source.parent), "-p", str(task),
               "-e", "docker", "-o", str(output), "--trial-name", name]
    isolated = {key: os.environ[key] for key in ("HOME", "PATH", "LANG", "LC_ALL", "USER", "LOGNAME")
                if key in os.environ}
    with (output / f"{name}.log").open("xb") as log:
        process = subprocess.run(command, env=isolated, stdout=log, stderr=subprocess.STDOUT, timeout=1800)
    result_file = output / name / "result.json"
    if process.returncode or not result_file.is_file():
        raise QCError("Harbor 未能重放完整快照，见分支日志")
    result = read_json(result_file)
    original = read_json(source)
    config = result.get("config") or {}
    origin = config.get("source_trial") or {}
    score = ((result.get("verifier_result") or {}).get("rewards") or {}).get("reward")
    verifier = result.get("verifier") or {}
    if (origin.get("action") != "regrade" or origin.get("type") != "local"
            or origin.get("path") != str(source.parent) or origin.get("trial_id") != original["id"]
            or result.get("trial_name") != name or result.get("task_checksum") != checksum
            or (config.get("task") or {}).get("path") != str(task)
            or result.get("task_name") != task.name or not terminal(result) or not terminal(verifier)
            or result.get("agent_execution") is not None or result.get("step_results")
            or result.get("exception_info") or not uuid_text(result.get("id")) or result["id"] == original["id"]
            or type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1):
        raise QCError("重评结果未能绑定原路次、完整判分及本次版本")
    return score, {"path": str(result_file), "sha256": hash_file(result_file)}


def rescore(flow, alias, branch, recheck):
    with flow.edit(alias) as record:
        active = record["branches"].get(branch)
        if not active or active["kind"] != "rescore" or active["closed"]:
            raise QCError("请先创建仅修改判分文件的重评分支")
        frozen = flow.frozen(record)
        reconcile = record.get("original_reconcile") or record["checks"]["G4.reconcile"]["evidence"]
        snapshot = record["checks"]["G4.snapshot"]["evidence"]
        if not all(flow.check_valid(record, "G4.reconcile", {"result": "pass", "evidence": proof})
                   for proof in (reconcile, snapshot)):
            raise QCError("原始分数或快照已经变动")
        proof = evidence_file(record, recheck)
        revised = Path(active["package"])
        manifest = package_manifest(revised)
        changed = {path for path in active["before"].keys() | manifest.keys()
                   if active["before"].get(path) != manifest.get(path)}
        if (not changed or changed - set(active["paths"]) or manifest.keys() != active["before"].keys()):
            raise QCError("仅接受已登记判分文件的文本改动")
        selection = digest(manifest)
        original_run = read_json(reconcile["path"])
        if original_run.get("freeze") != frozen["id"]:
            raise QCError("原始轨迹不属于当前冻结记录")
        trials = (original_run["trials"] if "trials" in original_run else
                  [{**trial, "task": job["task"]} for job in original_run["jobs"] for trial in job["trials"]])
        if not trials or not all(trial["snapshot_complete"] for trial in trials):
            raise QCError("缺少可回放的提交物快照")
        output = Path(tempfile.mkdtemp(prefix="replay-", dir=revised.parent))
    original = Path(frozen["package"])
    all_before = verify_package(original, frozen["package_digest"])
    all_after = verify_package(revised, selection)
    rows = []
    sources = [proof, *reconcile.get("sources", []), *snapshot.get("sources", [])]
    revision = {}
    for relative in sorted({trial["task"] for trial in trials}):
        before, after = original / relative, revised / relative
        offline_verifier(before)
        offline_verifier(after)
        revision[relative] = (before.resolve(), after.resolve(), task_checksum(before), task_checksum(after))
    for index, trial in enumerate(trials, 1):
        before, after, old_checksum, new_checksum = revision[trial["task"]]
        source = Path(trial["trial"])
        recorded = read_json(source)
        if (hash_file(source) != trial["sha256"] or recorded["task_checksum"] != old_checksum
                or recorded.get("step_results") or (source.parent / "steps").exists()):
            raise QCError("原路次不符合单步重评")
        artifact_root = source.parent / "artifacts"
        if artifact_root.resolve(strict=True) != artifact_root:
            raise QCError("提交物快照目录包含链接")
        artifacts = package_manifest(artifact_root)
        if any(item.get("status") not in ("ok", "empty") for item in
               read_json(artifact_root / "manifest.json")):
            raise QCError("至少一份提交物无法完整恢复")
        baseline, baseline_proof = replay_trial(source, before, old_checksum, output, f"old-{index:04d}")
        if baseline != trial["reward"]:
            raise QCError("未能用原判分复现原分，保留已有评分")
        score, new_proof = replay_trial(source, after, new_checksum, output, f"new-{index:04d}")
        verify_package(artifact_root, digest(artifacts))
        rows.append({"trial": trial["id"], "task": trial["task"], "model": trial["model"],
                     "old": baseline, "new": score, "snapshot_digest": digest(artifacts),
                     "old_result": baseline_proof, "new_result": new_proof})
        sources += [baseline_proof, new_proof, *(
            {"path": str(artifact_root / name), "sha256": item["sha256"]} for name, item in artifacts.items()
        )]
    verify_package(original, digest(all_before))
    verify_package(revised, digest(all_after))
    summary = output / "regraded.json"
    write_json(summary, {"freeze": frozen["id"], "package_digest": selection, "scores": rows,
                         "paid_runs_started": 0})
    with flow.edit(alias) as record:
        active = record["branches"][branch]
        if active["closed"] or flow.frozen(record)["id"] != frozen["id"]:
            raise QCError("重评期间工单版本变动，结果尚未入账")
        evidence = {**evidence_file(record, summary), "sources": list({
            (source["path"], source["sha256"]): source for source in sources
        }.values())}
        active["scoring"] = {"freeze": frozen["id"], "package_digest": selection, "recheck": proof,
                             "evidence": evidence}
    return flow.branch_close(alias, branch, recheck, True)


def oracle_complete(record, evidence):
    summary = read_json(evidence["path"])
    if not record.get("scan") or summary.get("package_digest") != record["scan"]["package_digest"]:
        raise QCError("参考解证据不属于当前题包")
    tasks = summary.get("tasks") or {}
    if set(tasks) != set(record["scan"]["task_paths"]):
        raise QCError("参考解证据未覆盖逐题")
    seen = set()
    sources = []
    for relative, evidence_by_agent in tasks.items():
        task = candidate_task(Path(record["scan"]["package"]), relative)
        checksum = task_checksum(task)
        for agent, target, minimum in (("oracle", 1, 2), ("nop", 0, 1)):
            results = evidence_by_agent.get(agent) or []
            if not isinstance(results, list) or len(results) < minimum:
                raise QCError(f"参考解两次满分与空提交零分的证据不齐：{relative}")
            for path in results:
                proof = evidence_file(record, path)
                trial = trial_result(Path(proof["path"]), checksum)
                if (not trial["valid"] or trial["exceptions"] or trial["reward"] != target
                        or trial["agent"] != agent or trial["id"] in seen):
                    raise QCError(f"参考解与空提交结果需要逐条复核：{relative}")
                seen.add(trial["id"])
                sources.append(proof)
    return sources


def oracle(flow, alias):
    with flow.edit(alias) as record:
        observed = record.get("scan")
        if not observed or current(project(record))["stage"] != "G2":
            raise QCError("先完成前置检查，再在 G2 跑参考解")
        if set(observed["contract"]["tasks"]) != set(observed["task_paths"]):
            raise QCError("当前题包不是 Harbor 合同，使用原基准的参考解和空提交记录")
        root = Path(observed["package"])
        folder = audit_dir(record) / "oracle" / observed["package_digest"]
    verify_package(root, observed["package_digest"])
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = folder / "evidence.json"
    if not report.is_file():
        if any(folder.iterdir()):
            folder = Path(tempfile.mkdtemp(prefix="retry-", dir=folder))
            report = folder / "evidence.json"
        outcomes = {}
        harbor = harbor_bin()
        for index, relative in enumerate(observed["task_paths"], 1):
            outcomes[relative] = {}
            for agent, attempts in (("oracle", 2), ("nop", 1)):
                verify_package(root, observed["package_digest"])
                job = f"task-{index:03d}-{agent}"
                with (folder / f"{job}.log").open("xb") as log:
                    result = subprocess.run([harbor, "run", "-p", str(root / relative), "-a", agent, "-k", str(attempts),
                                             "-n", "1", "-o", str(folder), "--job-name", job, "-y"],
                                            stdout=log, stderr=subprocess.STDOUT)
                if result.returncode:
                    raise QCError(f"{job} 未跑完，查工单日志")
                outcomes[relative][agent] = [str(file) for file in sorted((folder / job).glob("*/result.json"))]
        verify_package(root, observed["package_digest"])
        write_json(report, {"package_digest": observed["package_digest"], "tasks": outcomes})
    return flow.record_check(alias, "G2.oracle", "pass", report)
