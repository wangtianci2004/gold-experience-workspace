import hashlib
import json
import math
import re
import stat
import tomllib
from pathlib import Path

from core import QCError, digest
from sampleqc import find_tasks, scan_suspect


IGNORED_TASK_DIRS = {"trajectories", "validation", "artifacts", "jobs", "runs", "verifier", "agent"}
NEEDED_HARBOR = ("task.toml", "instruction.md", "environment/Dockerfile", "tests/test.sh", "solution/solve.sh")
DEFERRED = (
    "failure_attribution", "model_judge_on_real_trajectories", "difficulty",
    "discrimination", "trajectory_integrity", "alternative_model_solution",
)
TIMEOUT_KEY = re.compile(
    r"(?i)(?:\b(?:agent[._ -]+)?(?:timeout(?:_sec(?:onds)?)?|time[ _-]?limit)\b|"
    r"(?:单次|任务|运行|模型|每次)?(?:时限|超时(?:上限|限制)?))"
)
TASK_ORDER = re.compile(r"(?:前\s*(\d+)|第\s*(\d+))\s*题")
TIME_VALUE = re.compile(r"(?i)(?<![\w.])(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|小时|分钟|秒)(?![a-z])")
EXPLICIT = {
    "allow_internet": re.compile(r"(?i)\ballow_internet\s*[=:：|]\s*(true|false)\b"),
    "agent_user": re.compile(r"(?i)(?:\[agent\]\s*\.?\s*user|agent[._ ]user)\s*[=:：|]\s*[\"'`]?([a-z_][\w-]*)"),
    "reward_type": re.compile(r"(?i)\breward_type\s*[=:：|]\s*[\"'`]?([\w-]+)"),
    "runs": re.compile(r"(?i)\b(?:runs_per_model|n_attempts)\s*[=:：|]\s*(\d+)\b"),
    "threshold": re.compile(r"(?i)\b(?:pass_rate_threshold|difficulty_threshold)\s*[=:：|]\s*(\d+(?:\.\d+)?%?)"),
    "models": re.compile(r"(?i)\b(?:baseline_models|model_names)\s*[=:：|]\s*(\[[^\n]{1,500}\])"),
}
PLACEHOLDER = re.compile(r"""(?im)^\s*["']?[\w.-]+["']?\s*[:=]\s*["']?(?:TBD|TODO|FIXME|待定|待填写|owner waived|accepted|N/A)["']?\s*[,#]?\s*$""")
CLAIM = re.compile(
    r"(?i)(通过率|签核|签字|已验收|已通过|成功率|审计|pass[_ -]?rate|success[_ -]?rate|"
    r"sign[ -]?off|watermark|approved|certified|acceptance[_ -]?status|verdict|"
    r"\b\d+\s*/\s*\d+\s+(?:runs?|trials?)\b)"
)


def time_unit(number, unit):
    unit = unit.lower()
    factor = 3600 if unit.startswith("h") or unit == "小时" else 60 if unit.startswith("m") or unit == "分钟" else 1
    return float(number) * factor


def small_text(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def surface(relative):
    parts = relative.lower().split("/")
    lower = relative.lower()
    if any(part in ("environment", "workspace", "data", "input", "inputs") for part in parts):
        return "red"
    if "solution" in parts:
        return "amber_oracle"
    if "tests" in parts or Path(relative).name.lower() in ("verifier.py", "evaluator.py", "rubric.toml"):
        return "amber"
    if lower.endswith((".md", ".txt", ".rst")) and not any(
        part in ("agent", "verifier", "artifacts", "runs", "jobs", "trajectories", "validation") for part in parts[:-1]
    ):
        if len(parts) == 1 and re.fullmatch(r"(readme|changelog|license|delivery|notes)(?:[._-][^/]*)?", lower):
            return "green"
    return "red"


def fact_record(relative):
    parts = Path(relative.lower()).parts
    return parts[-1] in ("job.json", "result.json", "reward.txt", "reward.json") or bool(
        {"trajectories", "artifacts", "jobs", "runs", "records", "validation"}.intersection(parts[:-1])
    )


def package_manifest(directory):
    source = Path(directory).resolve(strict=True)
    if not source.is_dir():
        raise QCError("请选择已解压的题包目录")
    files = {}
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source).as_posix()
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise QCError(f"包内含链接或特殊文件，无法冻结：{relative}")
        files[relative] = {"sha256": hash_file(path), "mode": info.st_mode & 0o777, "surface": surface(relative)}
    if not files:
        raise QCError("题包没有可冻结的文件")
    return files


def task_table_order(text, names):
    orders = set()
    for table in re.findall(r"(?m)(?:^[ \t]*\|[^\n]*\n?)+", text):
        first_cells = [row.strip().split("|", 2)[1].strip(" `") for row in table.rstrip("\n").split("\n")]
        order = tuple(cell for cell in first_cells if cell in names)
        if len(order) == len(names) and set(order) == names:
            orders.add(order)
    return next(iter(orders)) if len(orders) == 1 else ()


def timings(text, task_name, names):
    order = task_table_order(text, names)
    for number, line in enumerate(text.splitlines(), 1):
        if not TIMEOUT_KEY.search(line):
            continue
        scopes = list(TASK_ORDER.finditer(line))
        clauses = [(match, line[match.start():scopes[index + 1].start() if index + 1 < len(scopes) else len(line)])
                   for index, match in enumerate(scopes)] if scopes else [(None, line)]
        for scope, clause in clauses:
            if re.search(r"(?:verifier|build|docker|判分|构建)[\w -]{0,12}(?:timeout|时限|超时)", clause, re.I):
                continue
            key = TIMEOUT_KEY.search(clause)
            if not key and not scope:
                continue
            offset = key.end() if key else scope.end() - scope.start()
            tail = clause[offset:]
            if key and re.match(r"(?i)\s+multiplier\b", tail):
                continue
            values = {time_unit(match[1], match[2]) for match in TIME_VALUE.finditer(tail)}
            if key and "timeout" in key[0].lower():
                simple = re.match(r"^\s*[`:\|=：]+\s*[` ]*(\d{2,7}(?:\.\d+)?)\s*(?:[`,|]\s*)?(?:$|[（(])", tail)
                if simple:
                    values.add(float(simple[1]))
            if not values:
                continue
            named = {name for name in names if f"`{name}`" in clause}
            if scope:
                position = int(scope[1] or scope[2])
                if not 0 < position <= len(order):
                    yield number, None
                    continue
                named = set(order[:position]) if scope[1] else {order[position - 1]}
            if named and task_name not in named:
                continue
            if not named and len(names) > 1 and len(values) > 1:
                yield number, None
                continue
            for value in sorted(values):
                yield number, value


def normalize(key, value):
    if key == "models":
        value = json.loads(value) if isinstance(value, str) else value
        if not isinstance(value, (list, tuple)) or not value or any(not isinstance(item, str) or not item for item in value):
            raise ValueError("模型字段需要模型列表")
        return sorted(set(value))
    if key == "threshold":
        value = float(value[:-1]) / 100 if isinstance(value, str) and value.endswith("%") else float(value)
        if not 0 <= value <= 1:
            raise ValueError("通过率以 0 到 1 表示")
        return value
    if key in ("timeout", "runs"):
        value = float(value)
        if not math.isfinite(value) or value <= 0 or key == "runs" and value != int(value):
            raise ValueError("时限和重复次数必须为正")
        return int(value) if key == "runs" else value
    if key == "allow_internet":
        if type(value) is bool:
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValueError("联网字段必须是布尔值")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("合同字段不能为空")
    return value.strip()


def contract_fields(config):
    values = []
    for section, local, normalized in (
        ("agent", "timeout_sec", "timeout"), ("agent", "user", "agent_user"),
        ("environment", "allow_internet", "allow_internet"), ("verifier", "reward_type", "reward_type"),
        ("task", "reward_type", "reward_type"), ("task", "baseline_models", "models"),
        ("task", "runs_per_model", "runs"), ("task", "pass_rate_threshold", "threshold"),
    ):
        container = config.get(section, {})
        if isinstance(container, dict) and local in container:
            values.append((normalized, f"{section}.{local}", normalize(normalized, container[local])))
    for local, normalized in (("timeout_sec", "timeout"), ("allow_internet", "allow_internet"),
                              ("reward_type", "reward_type"), ("baseline_models", "models"),
                              ("runs_per_model", "runs"), ("pass_rate_threshold", "threshold")):
        if local in config:
            values.append((normalized, local, normalize(normalized, config[local])))
    return values


def job_fields(job, declared_time):
    values = []
    add = lambda field, key, raw: values.append((field, key, normalize(field, raw)))
    for key in ("agent_timeout_sec", "timeout_sec"):
        if job.get(key) is not None:
            add("timeout", key, job[key])
    attempts = next((key for key in ("n_attempts", "n_samples") if job.get(key) is not None), None)
    if attempts:
        add("runs", attempts, job[attempts])
    agents = [item for item in job.get("agents", []) if isinstance(item, dict)]
    models = [job["model"]] if isinstance(job.get("model"), str) and job["model"] else []
    for index, agent in enumerate(agents):
        if agent.get("override_timeout_sec") is not None:
            add("timeout", f"agents[{index}].override_timeout_sec", agent["override_timeout_sec"])
        if agent.get("model_name"):
            models.append(agent["model_name"])
    if models:
        add("models", "agents[].model_name", models)
    multiplier = job.get("agent_timeout_multiplier")
    if not any(field == "timeout" for field, _, _ in values) and declared_time and multiplier is not None:
        add("timeout", "agent_timeout_multiplier × task.agent.timeout_sec", declared_time * float(multiplier))
    environment = job.get("environment") or {}
    if isinstance(environment, dict) and environment.get("override_allow_internet") is not None:
        add("allow_internet", "environment.override_allow_internet", environment["override_allow_internet"])
    return values


def job_applies(job, task, tasks, root):
    entries = [item for item in (job.get("tasks") or []) if isinstance(item, dict)]
    names = [str(item.get("path") or item.get("name") or "").rstrip("/") for item in entries]
    if isinstance(job.get("task_id"), str) and job["task_id"]:
        names = [job["task_id"].rstrip("/")]
    if not any(names):
        return True
    relative = task.relative_to(root).as_posix()
    unique = sum(other.name == task.name for other in tasks) == 1
    for name in names:
        if not name:
            continue
        if name in (relative, str(task)) or unique and name.rsplit("/", 1)[-1] == task.name:
            return True
        if relative != "." and name.endswith("/" + relative):
            return True
    return False


def collect_contract(root, paths):
    jobs = []
    for file in sorted({*root.rglob("job.json"), *root.rglob("config.json")}):
        native = file.name == "config.json"
        if native and not any((file.parent / name).is_file() for name in ("result.json", "lock.json")):
            continue
        text = small_text(file)
        if text:
            try:
                job = json.loads(text)
                if not isinstance(job, dict) or native and not isinstance(job.get("agents"), list):
                    continue
                agents = [entry for entry in job.get("agents", []) if isinstance(entry, dict)]
                if agents and all(entry.get("name") in ("oracle", "nop") for entry in agents):
                    continue
                if native and not any(entry.get("model_name") for entry in agents):
                    continue
                if native and "n_attempts" not in job and "n_samples" not in job:
                    job["n_attempts"] = 1
                jobs.append((file.relative_to(root).as_posix(), job))
            except ValueError:
                jobs.append((file.relative_to(root).as_posix(), None))
    conflicts, errors, records, trail = [], [], {}, {}
    for task in paths:
        relative = task.relative_to(root).as_posix()
        config = task / "task.toml"
        if not config.is_file():
            continue
        try:
            fields = contract_fields(tomllib.loads(small_text(config)))
        except (ValueError, AttributeError, TypeError):
            errors.append(config.relative_to(root).as_posix())
            continue
        declared = {}
        sources = {}
        for key, config_key, value in fields:
            declared.setdefault(key, value)
            sources.setdefault(key, []).append((f"{config.relative_to(root)}:{config_key}", value))
        dirs = {root, task, *(parent for parent in task.parents if parent.is_relative_to(root))}
        docs = {task / "instruction.md"}
        for folder in dirs:
            docs.update(file for file in folder.iterdir() if file.name.lower() in (
                "readme.md", "readme.txt", "acceptance.md", "验收.md", "delivery.md", "calibration.md"
            ))
        for doc in sorted(docs):
            text = small_text(doc)
            scope_names = {item.name for item in paths if item.is_relative_to(doc.parent)}
            for line, value in timings(text, task.name, scope_names):
                if value is None:
                    errors.append(f"{doc.relative_to(root)}:{line}")
                    continue
                sources.setdefault("timeout", []).append((f"{doc.relative_to(root)}:{line}", value))
            for line, content in enumerate(text.splitlines(), 1):
                for key, matcher in EXPLICIT.items():
                    if match := matcher.search(content):
                        try:
                            sources.setdefault(key, []).append((f"{doc.relative_to(root)}:{line}", normalize(key, match[1])))
                        except (ValueError, TypeError):
                            errors.append(f"{doc.relative_to(root)}:{line}")
        for label, job in jobs:
            if job is None:
                errors.append(label)
                continue
            try:
                if job_applies(job, task, paths, root):
                    for key, job_key, value in job_fields(job, declared.get("timeout")):
                        if key not in ("models", "runs"):
                            sources.setdefault(key, []).append((f"{label}:{job_key}", value))
                        else:
                            sources.setdefault(f"actual_{key}", []).append((f"{label}:{job_key}", value))
            except (TypeError, ValueError):
                errors.append(label)
        for key, evidence in sources.items():
            if not key.startswith("actual_") and len({json.dumps(value, sort_keys=True) for _, value in evidence}) > 1:
                conflicts.append({"task": relative, "field": key, "sources": evidence})
        for field in ("models", "runs"):
            expected = sources.get(field, [])
            observed = sources.get(f"actual_{field}", [])
            if not expected or not observed:
                continue
            baseline = expected[0][1]
            inconsistent = [(label, value) for label, value in observed if
                            (not set(value).issubset(baseline) if field == "models" else value > baseline)]
            if inconsistent:
                conflicts.append({"task": relative, "field": field, "sources": expected + inconsistent})
        records[relative] = declared
        trail[relative] = sources
    return {"tasks": records, "evidence": trail, "conflicts": conflicts, "unreadable": sorted(set(errors))}


def scan(directory):
    root = Path(directory).resolve(strict=True)
    files = package_manifest(root)
    tasks = find_tasks(root)
    missing = []
    for task in tasks:
        if (task / "task.toml").is_file():
            for name in NEEDED_HARBOR:
                if not (task / name).is_file():
                    missing.append((task.relative_to(root).as_posix(), name))
    metadata = []
    for relative in files:
        path = root / relative
        if path.suffix.lower() in (".toml", ".json", ".yaml", ".yml") and not IGNORED_TASK_DIRS.intersection(path.relative_to(root).parts[:-1]):
            for match in PLACEHOLDER.finditer(small_text(path)):
                metadata.append((relative, small_text(path)[:match.start()].count("\n") + 1))
                if len(metadata) >= 100:
                    break
        if len(metadata) >= 100:
            break
    statements = {}
    duplicates = []
    for task in tasks:
        statement = task / "instruction.md"
        if statement.is_file():
            text = " ".join(small_text(statement).lower().split())
            if text:
                if text in statements:
                    duplicates.append((statements[text], task.relative_to(root).as_posix()))
                else:
                    statements[text] = task.relative_to(root).as_posix()
    return {"package": str(root), "package_digest": digest(files), "task_count": len(tasks),
            "task_paths": [task.relative_to(root).as_posix() for task in tasks],
            "missing": missing, "placeholders": metadata, "suspect": scan_suspect(root),
            "duplicates": duplicates, "contract": collect_contract(root, tasks)}


def verify_package(package, expected):
    files = package_manifest(package)
    if digest(files) != expected:
        raise QCError("当前题包与冻结哈希不一致")
    return files
