import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import benchmark
import runner
from core import (BASELINES, BENCHES, BOARD_URL, CHECKS, FLOW_VERSION, GRADES, REASONS, RESULTS, STAGES,
                  QCError, digest, production_mode, read_json, write_json)
from flow import Flow, audit_dir, evidence_file, inside, present
from production import DEPLOY, native_ticket
from progress import REVIEWS, review_info


SHADOW_COMMANDS = {"mode", "intake", "status", "preflight", "observe", "observe-verdict",
                   "hold", "branch-open", "branch-apply", "branch-close", "tool-start", "review"}
ADVISORY_ONLY = {"observe", "observe-verdict", "tool-start", "review"}


def register(commands, name, flags):
    parser = commands.add_parser(name)
    for flag in flags:
        if isinstance(flag, str):
            parser.add_argument(flag)
        else:
            parser.add_argument(flag[0], **flag[1])
    return parser


def parser():
    main = argparse.ArgumentParser(prog="qcflow", description="黄金体验小样质检进度和冻结运行")
    commands = main.add_subparsers(dest="action", required=True)
    register(commands, "intake", [
        ("--native", {"default": os.environ.get("DSH_SUPERAGENT_TICKET")}),
        ("--bench", {"choices": BENCHES, "default": "UNKNOWN"}),
        ("--workspace", {"required": True})])
    register(commands, "status", ["ticket"])
    register(commands, "mode", [])
    register(commands, "baseline", ["ticket", ("source", {"choices": BASELINES}), "evidence"])
    register(commands, "preflight", ["ticket", "package"])
    register(commands, "tool-start", [("operation", {"choices": ("oracle", "inventory")}), "package"])
    register(commands, "review", ["ticket", ("stage", {"choices": REVIEWS}), "version"])
    register(commands, "bench-plan", ["ticket", "spec", "output"])
    register(commands, "bench-tally", ["ticket", "plan", "votes"])
    register(commands, "bench-missing", ["ticket", "evidence"])
    register(commands, "check", ["ticket", ("item", {"choices": CHECKS}), ("result", {"choices": RESULTS}),
                                  ("--evidence", {})])
    register(commands, "hold", ["ticket", ("state", {"choices": ("WAIT_HUMAN", "NEEDS_FIX", "DIFFICULTY_FAIL", "REJECTED", "STOPPED")}),
                                 ("reason", {"choices": REASONS})])
    register(commands, "advance", ["ticket", ("stage", {"choices": STAGES})])
    register(commands, "observe", ["ticket", ("stage", {"choices": STAGES}), "evidence"])
    register(commands, "observe-verdict", ["ticket", ("grade", {"choices": GRADES[:2]}), "report", ("--version", {})])
    register(commands, "contract", ["ticket", "spec"])
    register(commands, "freeze", ["ticket"])
    register(commands, "oracle", ["ticket"])
    register(commands, "adopt", ["ticket", "ledger"])
    register(commands, "run-finish", ["ticket", "folder"])
    for name in ("run-prepare", "run-local"):
        register(commands, name, ["ticket", ("phase", {"choices": ("probe", "rollout")}),
                                  ("--dry-run", {"action": "store_true"})])
    register(commands, "run-execute", ["request", "package", "output", ("--dry-run", {"action": "store_true"})])
    register(commands, "branch-open", ["ticket", ("kind", {"choices": ("fix", "hard", "rescore")}), "issue",
                                       ("paths", {"nargs": "+"}),
                                       ("--pre-rollout", {"action": "store_true"})])
    register(commands, "branch-apply", ["ticket", "branch", "changes"])
    register(commands, "branch-close", ["ticket", "branch", "evidence", ("--failed", {"action": "store_true"})])
    register(commands, "rescore", ["ticket", "branch", "evidence"])
    register(commands, "verdict", ["ticket", ("grade", {"choices": ("非常好", "较好")}), "artifact"])
    register(commands, "delivery", ["ticket"])
    return main


def make_plan(flow, args):
    record = flow.store.load(args.ticket)
    package = record.get("scan")
    if not package:
        raise QCError("请先扫描本版题包")
    workspace = Path(record["workspace"])
    spec = read_json(inside(args.spec, workspace))
    if spec.get("ticket") != args.ticket or spec.get("package_digest") != package["package_digest"]:
        raise QCError("粗对标计划必须绑定当前扫描摘要")
    candidate = spec["candidate"]
    root = Path(package["package"])
    allowed_content = {"instruction.md", "task_card.json", "task.json", "prompt.md", "readme.md", "readme.txt"}
    for file in (candidate["instruction"], *candidate.get("public_files", [])):
        path = inside(file, root)
        if path.name.lower() not in allowed_content or set(path.relative_to(root).parts[:-1]).intersection(
            {"solution", "tests", "verifier", "agent", "trajectories", "artifacts", "jobs", "runs"}
        ):
            raise QCError("粗对标材料限可见题面与公开说明")
    output = Path(args.output).resolve()
    if not output.is_relative_to(workspace) or output.is_relative_to(root):
        raise QCError("粗对标材料须写到工单目录，保持题包版本")
    return benchmark.plan(args.spec, output)


def make_verdict(flow, args):
    with flow.edit(args.ticket) as record:
        frozen = flow.frozen(record)
        artifact = evidence_file(record, args.artifact)
        manifest = {
            "watermark": FLOW_VERSION,
            "freeze": frozen["id"],
            "artifact_sha256": artifact["sha256"],
            "package_digest": frozen["package_digest"],
            "delivery_package_digest": (record.get("delivery_scan") or record.get("scoring_scan")
                                        or record["scan"])["package_digest"],
            "contract_digest": frozen["proposal"],
            "baseline": record.get("baseline"),
            "checks": {check: data["result"] for check, data in record["checks"].items()},
        }
        path = audit_dir(record) / "release-manifest.json"
        write_json(path, manifest)
    return flow.verdict(args.ticket, args.grade, args.artifact, path)


def dispatch(args):
    flow = Flow()
    action = args.action
    mode = production_mode()
    shadow = mode == "advisory"
    if action == "mode":
        return {"mode": mode}
    if shadow and action not in SHADOW_COMMANDS:
        raise QCError("当前只登记原流程进度和前置扫描")
    if not shadow and action in ADVISORY_ONLY:
        if action == "tool-start":
            return {}
        raise QCError("正式门禁模式只从质检检查与运行回执推进")
    session_ticket = os.environ.get("DSH_SUPERAGENT_TICKET")
    if action == "intake":
        if session_ticket and session_ticket != args.native:
            raise QCError("只能登记本执行会话的原工单")
        native = native_ticket(args.native)
        work_root = (DEPLOY / "state/work").resolve()
        directory = (native.get("execution") or {}).get("directory")
        workspace = inside(args.workspace, work_root)
        if not directory or workspace.parent != work_root or inside(directory, work_root) != workspace:
            raise QCError("请选择执行会话给出的工单目录")
        result = flow.intake(args.native, args.bench, workspace, native.get("createdAt"))
        return {**result, "board_url": f"{BOARD_URL}/t/{result['id']}"}
    if action == "run-execute":
        if not args.dry_run:
            raise QCError("跨主机付费运行尚未接通预算核销")
        return runner.execute(args.request, args.package, args.output, dry_run=args.dry_run)
    if action == "tool-start":
        if session_ticket:
            record = next((row for row in flow.store.records() if row["native"] == digest(session_ticket)), None)
            if record and record.get("workspace"):
                flow.review_tool(record["id"], args.operation, Path(args.package).resolve(strict=True))
        return {}
    ticket = args.ticket
    if session_ticket and flow.store.load(ticket)["native"] != digest(session_ticket):
        raise QCError("只能操作本执行会话的质检工单")
    if action == "status":
        record = flow.store.load(ticket)
        package = record.get("scan") or {}
        return {**present(flow.store, record), "board_url": f"{BOARD_URL}/t/{ticket}",
                "package": package.get("package"), "package_digest": package.get("package_digest"),
                **review_info(record),
                "delivery_package": (record.get("delivery_scan") or record.get("scoring_scan")
                                     or package).get("package"),
                "proposal": (record.get("proposal") or {}).get("id"),
                "run_requests": list(record.get("runs", {}).values()),
                "active_branches": {key: {"package": value["package"], "allowed_paths": value["paths"]}
                                    for key, value in record["branches"].items() if not value["closed"]}}
    if action == "bench-plan":
        return make_plan(flow, args)
    if action == "verdict":
        return make_verdict(flow, args)
    if shadow and action == "branch-open" and args.kind == "rescore":
        raise QCError("影子期继续使用原有判分验证流程")
    methods = {
        "baseline": lambda: flow.baseline(ticket, args.source, args.evidence),
        "preflight": lambda: flow.preflight(ticket, args.package, advisory=shadow),
        "review": lambda: flow.review(ticket, args.stage, args.version),
        "bench-tally": lambda: flow.coarse(ticket, args.plan, args.votes),
        "bench-missing": lambda: flow.comparison_unavailable(ticket, args.evidence),
        "check": lambda: flow.record_check(ticket, args.item, args.result, args.evidence),
        "hold": lambda: flow.stop(ticket, args.state, args.reason),
        "advance": lambda: flow.next_stage(ticket, args.stage),
        "observe": lambda: flow.observe(ticket, args.stage, args.evidence),
        "observe-verdict": lambda: flow.observe_verdict(ticket, args.grade, args.report, version=args.version),
        "contract": lambda: flow.propose(ticket, args.spec),
        "freeze": lambda: flow.freeze(ticket),
        "oracle": lambda: runner.oracle(flow, ticket),
        "adopt": lambda: runner.adopt(flow, ticket, args.ledger),
        "run-prepare": lambda: runner.prepare(flow, ticket, args.phase, args.dry_run),
        "run-local": lambda: runner.local(flow, ticket, args.phase, args.dry_run),
        "run-finish": lambda: runner.finish(flow, ticket, args.folder),
        "branch-open": lambda: flow.branch_open(ticket, args.kind, args.issue, args.paths,
                                                preserve_runs=not args.pre_rollout),
        "branch-apply": lambda: flow.branch_apply(ticket, args.branch, args.changes),
        "branch-close": lambda: flow.branch_close(ticket, args.branch, args.evidence, not args.failed),
        "rescore": lambda: runner.rescore(flow, ticket, args.branch, args.evidence),
        "delivery": lambda: flow.delivery(ticket),
    }
    return methods[action]()


if __name__ == "__main__":
    try:
        print(json.dumps(dispatch(parser().parse_args()), ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"qcflow: {exc}", file=sys.stderr)
        sys.exit(1)
