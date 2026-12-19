import collections
import math
import re
import secrets
import string
from pathlib import Path

from core import BASELINES, DIGEST, TICKET, QCError, digest, matches, read_json, write_json


FATALS = {"任务不真实", "目标含糊", "过于简单", "换皮", "材料不全", "领域外行", "堆条件"}
FAMILY = re.compile(r"[a-z][a-z0-9-]{0,35}")
PRIVATE_MARKS = re.compile(
    r"(?i)\b(?:AKID[a-z0-9]{16,}|sk-[a-z0-9_-]{20,}|gh[opsu]_[a-z0-9_]{20,}|[a-z]+_[a-z0-9]{4,})\b"
    r"|/home/[^\s/]+/|/Users/[^\s/]+/|https?://[^\s]+"
)


def sample_body(entry):
    chunks = []
    selected = [entry["instruction"], *entry.get("public_files", [])]
    total = 0
    for name in selected:
        path = Path(name)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 200_000:
            raise QCError("粗对标只读题面和文本公开材料，每件上限 200 KB")
        text = path.read_text(encoding="utf-8")
        text = PRIVATE_MARKS.sub("[已盲化]", text)
        chunks.append("\n".join(line.rstrip() for line in text.splitlines()).strip())
        total += len(text)
    if not chunks[0] or total > 300_000:
        raise QCError("粗对标可见材料为空或过大")
    return "\n\n".join(chunks), len(selected) - 1


def plan(spec_path, output):
    spec = read_json(spec_path)
    candidate = sample_body(spec["candidate"])
    refs = spec["comparators"]
    source = spec.get("source", "official")
    primary, secondary = spec["judge_families"]
    author = spec.get("author_family", "unknown")
    if (not matches(TICKET, spec.get("ticket")) or not matches(DIGEST, spec.get("package_digest"))
            or source not in BASELINES or source == "unavailable" or len(refs) != 2
            or not all(FAMILY.fullmatch(family) for family in (primary, secondary, author))
            or primary == secondary or author in (primary, secondary)):
        raise QCError("需要两个对照、两个独立判官模型族和明确的基准来源")
    if source == "official" and not any(item.get("holdout") is True for item in refs):
        raise QCError("官方对照中至少一道来自留出集")
    if not all(isinstance(item.get("source_ref"), str) and item["source_ref"].strip()
               and isinstance(item.get("revision"), str) and item["revision"].strip() for item in refs):
        raise QCError("需要可追溯的对照来源和版本标记")
    comparators = [sample_body(entry) for entry in refs]
    if comparators[0] == comparators[1]:
        raise QCError("两道对照题的材料重复")
    text = Path(__file__).with_name("coarse-prompt.txt").read_text()
    output.mkdir(parents=True, exist_ok=True)
    packets = {}
    for pair_id, comparator in enumerate(comparators, 1):
        families = [(primary, 8, 4), (secondary, 8 if author == "unknown" else 2, 4 if author == "unknown" else 2)]
        for family, total, initial in families:
            for index in range(total):
                order = index % 2
                left, right = (candidate, comparator) if not order else (comparator, candidate)
                labels = []
                while len(set(labels)) < 2:
                    labels = ["".join(secrets.choice(string.ascii_uppercase) for _ in range(2)) for _ in range(2)]
                key = f"p{pair_id}-{family}-{index + 1}"
                prompt = text.format(
                    label_left=labels[0], label_right=labels[1],
                    body_left=left[0], body_right=right[0],
                    stats_left=f"{len(left[0].split())} 词，{left[0].count(chr(10)) + 1} 行，公开附件 {left[1]}",
                    stats_right=f"{len(right[0].split())} 词，{right[0].count(chr(10)) + 1} 行，公开附件 {right[1]}",
                )
                packets[key] = dict(pair=pair_id, order=order, family=family, labels=labels, initial=index < initial,
                                    prompt_digest=digest(prompt))
                (output / f"{key}.txt").write_text(prompt, encoding="utf-8")
    record = {"ticket": spec["ticket"], "package_digest": spec["package_digest"], "source": source,
              "candidate": candidate[0], "references": [
                  {"source_ref": entry["source_ref"], "revision": entry["revision"], "rendered_digest": digest(body)}
                  for entry, body in zip(refs, comparators, strict=True)
              ],
              "holdout": [index for index, entry in enumerate(refs, 1) if entry.get("holdout") is True],
              "primary": primary, "secondary": secondary, "author": author, "packets": packets,
              "prompt_version": digest(text)}
    write_json(output / "plan.json", record)
    return {"initial_packets": [key for key, packet in packets.items() if packet["initial"]],
            "secondary_family": secondary, "prompt_version": record["prompt_version"]}


def tally(plan_path, votes_dir):
    record = read_json(plan_path)
    grouped = collections.defaultdict(list)
    normalized = []
    pending = []
    for key, packet in record["packets"].items():
        path = votes_dir / f"{key}.json"
        if not path.is_file():
            if packet["initial"]:
                pending.append(key)
            continue
        ballot = read_json(path, 16_384)
        response = ballot.get("response")
        if (ballot.get("prompt_digest") != packet["prompt_digest"] or ballot.get("family") != packet["family"]
                or not isinstance(response, dict) or not isinstance(ballot.get("model"), str) or not ballot["model"]):
            raise QCError(f"判官版本或题面摘要不匹配：{key}")
        labels = packet["labels"]
        ours, other = labels[packet["order"]], labels[1 - packet["order"]]
        verdict = {f"{ours}_better": "ours", f"{other}_better": "official", "tie": "tie"}.get(response.get("verdict"))
        if verdict is None or not isinstance(response.get("gap_reason"), str) or not response["gap_reason"].strip():
            raise QCError(f"判官票格式不正确：{key}")
        fatal = response.get("fatal")
        quote = fatal.get("quote") if isinstance(fatal, dict) and fatal.get("sample") == ours else None
        verified = bool(isinstance(quote, str) and len(quote.strip()) >= 4
                        and quote in record["candidate"] and fatal.get("category") in FATALS
                        and fatal.get("category") != "换皮")
        vote = {**packet, "key": key, "verdict": verdict, "fatal": (fatal["category"], quote) if verified else None,
                "model": ballot["model"],
                "difficulty": response.get("difficulty"), "recognized_public": response.get("recognized_public", [])}
        grouped[packet["pair"], packet["family"]].append(vote)
        normalized.append(vote)
    for group, votes in grouped.items():
        if len(votes) == 4 and max(collections.Counter(vote["verdict"] for vote in votes).values()) < 3:
            pending.extend(key for key, packet in record["packets"].items()
                           if (packet["pair"], packet["family"]) == group and not packet["initial"])
        elif len(votes) in (5, 6, 7):
            pending.extend(key for key, packet in record["packets"].items()
                           if (packet["pair"], packet["family"]) == group and not (votes_dir / f"{key}.json").is_file())
    if pending:
        return {"verdict": "unverified", "needed": sorted(set(pending)), "advisory": True}
    main = [vote for vote in normalized if vote["family"] == record["primary"]]
    backup = [vote for vote in normalized if vote["family"] == record["secondary"]]
    splits = 0
    comparisons = 0
    for pair in (1, 2):
        forward = [vote["verdict"] for vote in main if vote["pair"] == pair and vote["order"] == 0]
        reverse = [vote["verdict"] for vote in main if vote["pair"] == pair and vote["order"] == 1]
        for left, right in zip(forward, reverse, strict=True):
            comparisons += 1
            splits += {left, right} == {"ours", "official"}
    flip_rate = splits / comparisons
    counts = collections.Counter(vote["verdict"] for vote in main)
    fatal = [vote for vote in main if vote["fatal"]]
    fatal_back = [vote for vote in backup if vote["fatal"]]
    holdout_bad = any(
        sum(vote["verdict"] == "official" for vote in main if vote["pair"] == pair)
        >= math.ceil(0.75 * sum(vote["pair"] == pair for vote in main)) for pair in record["holdout"]
    )
    n_votes = len(main)
    confirmed_fatal = any(
        {vote["order"] for vote in fatal if vote["fatal"] == finding} == {0, 1}
        and {vote["pair"] for vote in fatal if vote["fatal"] == finding} == {1, 2}
        and {vote["order"] for vote in fatal_back if vote["fatal"] == finding} == {0, 1}
        for finding in {vote["fatal"] for vote in fatal}
    )
    if record["source"] == "official" and confirmed_fatal:
        verdict = "reject"
    elif flip_rate > 0.5 or len(fatal) >= 2:
        verdict = "review"
    elif holdout_bad or counts["official"] >= math.ceil(0.5 * n_votes) and counts["official"] > counts["ours"]:
        verdict = "revise"
    elif counts["ours"] + counts["tie"] >= math.ceil(0.75 * n_votes):
        confirms = {vote["order"] for vote in backup if vote["verdict"] in ("ours", "tie")}
        if any(vote["verdict"] == "official" for vote in backup) or confirms != {0, 1}:
            verdict = "review"
        else:
            verdict = "above" if counts["ours"] >= math.ceil(0.5 * n_votes) else "aligned"
    else:
        verdict = "review"
    return {"verdict": verdict, "votes": dict(counts), "normalized": normalized, "flip_rate": flip_rate,
            "source": record["source"], "grade_cap": None if record["source"] == "official" else "较好",
            "advisory": True, "prompt_version": record["prompt_version"], "ticket": record["ticket"],
            "package_digest": record["package_digest"], "plan_digest": digest(record)}
