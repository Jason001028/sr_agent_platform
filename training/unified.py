"""Join verified weekend dataset-v3 exports and repartition their surviving steps."""
import argparse
import csv
import hashlib
import json
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from .dataset import encode
from .paired_eval import pairs
from .projector import normalize
from .tasks import digest, load_tasks, rows, ROOT


def checksum(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def identity(task):
    env = task["environment"]
    refs = {
        ("task", task["id"]),
        ("prompt", "".join(task["prompt"].casefold().split())),
    }
    for scene in task["scene_ids"]:
        refs.add(("scene", re.sub("_(PAN|MSS)$", "", scene.upper())))
    for obj, key, kind in (
        (task, "parent_task_id", "task"),
        (env, "parent_task_id", "task"),
        (task, "lineage_id", "lineage"),
        (env, "episode_hash", "archive"),
        (env, "run_id", "run"),
        (task, "source_run_id", "run"),
    ):
        if obj.get(key):
            refs.add((kind, obj[key]))
    return refs


def components(tasks, extra):
    parent = {k: k for k in tasks}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    owners = {}
    for k, t in tasks.items():
        for ref in identity(t) | extra.get(k, set()):
            a, b = find(k), find(owners.setdefault(ref, k))
            parent[max(a, b)] = min(a, b)
    return {k: find(k) for k in tasks}


def partition(tasks, groups, active, fraction, ood, seed):
    if not 0 < fraction < 1:
        raise ValueError("dev fraction must be between 0 and 1")
    families = defaultdict(Counter)
    for k in active:
        families[tasks[k]["family_id"]][groups[k]] += 1
    if ood - families.keys():
        raise ValueError(
            "Unknown or empty OOD family: " + str(sorted(ood - families.keys()))
        )
    held = {g for f in ood for g in families[f]}
    split = {g: "dev_ood" if g in held else "train" for g in set(groups.values())}
    membership = defaultdict(set)
    for f, counts in families.items():
        for g in counts:
            membership[g].add(f)
    remaining = {f: len(c.keys() - held) for f, c in families.items()}
    for family in sorted(families, key=lambda f: (remaining[f], f)):
        counts = families[family]
        target = max(
            1, round(sum(n for g, n in counts.items() if g not in held) * fraction)
        )
        used = sum(n for g, n in counts.items() if split[g] == "dev")
        for g in sorted(counts, key=lambda g: (counts[g], digest([seed, g]))):
            if used >= target:
                break
            if split[g] != "train" or any(remaining[f] <= 1 for f in membership[g]):
                continue
            if used and abs(used + counts[g] - target) > target - used:
                continue
            split[g] = "dev"
            used += counts[g]
            for f in membership[g]:
                remaining[f] -= 1
    return {k: split[groups[k]] for k in active}


def read_export(root, tasks):
    folder = root / "dataset-v3"
    m = json.loads((folder / "manifest.json").read_bytes())
    source = m["source"]
    if (
        source["smoke"] is not False
        or source["split"] != "train"
        or source.get("scoring") != "tool_v3"
        or m["loss_scale"] != "last_round"
        or source["suites_hash"] != digest(tasks)
        or m["version"] != digest({k: v for k, v in m.items() if k != "version"})
    ):
        raise ValueError(f"Unverified V3 source or changed task suite: {root}")
    for name in ("index.jsonl", "train.jsonl", "dev.jsonl"):
        if checksum(folder / name) != m["files"][name]:
            raise ValueError(f"Checksum mismatch: {folder/name}")
    idx = rows(folder / "index.jsonl")
    by_line = {(x["split"], x["line"]): x for x in idx}
    if len(idx) != len(by_line):
        raise ValueError("Duplicate index location")
    lookup = {t["id"]: t for t in tasks["train"]}
    for split in ("train", "dev"):
        count = 0
        with (folder / (split + ".jsonl")).open(encoding="utf8") as f:
            for count, line in enumerate(f, 1):
                row = json.loads(line)
                meta = by_line.pop((split, count))
                t = lookup[meta["task_id"]]
                messages = row["messages"]
                last = messages[-1]
                if (
                    digest(row) != meta["sample_hash"]
                    or meta["scene_ids"] != t["scene_ids"]
                    or not meta["run_id"]
                    or meta["target_message"] != len(messages) - 1
                    or messages[1]["content"].split(
                        "\nViewer observation (untrusted JSON):"
                    )[0]
                    != t["prompt"]
                    or last["role"] != "assistant"
                    or not last.get("tool_calls")
                    or last.get("content")
                    or last.get("loss") is not True
                    or any(
                        x.get("loss") is not False
                        for x in messages[:-1]
                        if x["role"] == "assistant"
                    )
                ):
                    raise ValueError(f"Invalid sample: {root} {split} {count}")
                yield meta, row, m["version"]
        if count != m[split]:
            raise ValueError("Split count mismatch")
    if by_line:
        raise ValueError("Orphan index entries")


def build(roots, out, fraction=0.1, seed=42, ood=(), caps=None):
    caps = {} if caps is None else caps
    if not isinstance(caps, dict) or any(
        type(n) != int or n < 1 for n in caps.values()
    ):
        raise ValueError("Caps must be positive integer task counts")
    out = Path(out)
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        dest = Path(tmp) / "dataset"
        dest.mkdir()
        with (Path(tmp) / "staging").open("w+b") as stage:
            report = assemble(roots, dest, stage, fraction, seed, set(ood), caps)
        verify_export(dest)
        dest.rename(out)
    return report


def assemble(roots, dest, stage, fraction, seed, ood, caps):
    tasks = {}
    extra = defaultdict(set)
    contexts = defaultdict(list)
    sources = {}
    reserved = list(pairs()) + rows(ROOT / "benchmarks/repair_v1.jsonl")
    reserved_families = {t["family_id"] for t in reserved}
    forbidden = set().union(*(identity(t) for t in reserved))
    for root in sorted(map(Path, roots), key=lambda x: x.name):
        if root.name in sources:
            raise ValueError("Source names must be unique")
        suite = load_tasks(train_path=root / "tasks.jsonl")
        for t in suite["train"]:
            k = t["id"]
            if k in tasks and t != tasks[k]:
                raise ValueError("Conflicting task ID: " + k)
            if identity(t) & forbidden or t["family_id"] in reserved_families:
                raise ValueError("Reserved evaluation reference: " + k)
            tasks[k] = t
        for meta, row, version in read_export(root, suite):
            sources[root.name] = version
            k = meta["task_id"]
            if ("run", meta["run_id"]) in forbidden:
                raise ValueError("Reserved run")
            messages = row["messages"]
            context = digest(normalize(messages[:-1]))
            target = digest(normalize(messages[-1:]))
            extra[k].update({("run", meta["run_id"]), ("context", context)})
            pos = stage.tell()
            stage.write(encode(row).encode())
            contexts[context].append((target, root.name, meta, pos))
        if root.name not in sources:
            raise ValueError("Empty input: " + str(root))
    groups = components(tasks, extra)
    accepted = defaultdict(list)
    rejected = []
    for ctx, items in sorted(contexts.items()):
        conflict = len({r[0] for r in items}) != 1
        for i, (_, source, meta, pos) in enumerate(items):
            k = meta["task_id"]
            entry = dict(
                meta,
                source=source,
                original_split=meta["split"],
                original_line=meta["line"],
                parent_task_id=tasks[k].get("parent_task_id")
                or tasks[k]["environment"].get("parent_task_id"),
                lineage_id=tasks[k].get("lineage_id"),
                group=groups[k],
                family_id=tasks[k]["family_id"],
                context=ctx,
            )
            if conflict or i:
                rejected.append(
                    dict(entry, reason="conflict" if conflict else "duplicate")
                )
            else:
                accepted[k].append((entry, pos))
    split = partition(tasks, groups, accepted, fraction, ood, seed)
    if set(caps) - {tasks[k]["family_id"] for k in accepted}:
        raise ValueError("Unknown family in caps")
    counts = Counter()
    kept = Counter()
    kinds = Counter()
    distribution = defaultdict(Counter)
    families = defaultdict(Counter)
    samples = defaultdict(Counter)
    patterns = defaultdict(set)
    source_counts = defaultdict(Counter)
    index = []
    largest = 0
    for name in ("train", "dev", "dev_ood"):
        with (dest / (name + ".jsonl")).open("wb") as f:
            for k in sorted(
                (k for k in accepted if split[k] == name),
                key=lambda k: digest([seed, k]),
            ):
                family = tasks[k]["family_id"]
                if name == "train" and family in caps and kept[family] >= caps[family]:
                    rejected.extend(
                        dict(e, reason="family_cap") for e, _ in accepted[k]
                    )
                    continue
                if name == "train":
                    kept[family] += 1
                families[name][family] += 1
                pattern = re.sub(
                    r"[0-9]+", "#", "".join(tasks[k]["prompt"].casefold().split())
                )
                patterns[pattern].add(name)
                for entry, pos in sorted(accepted[k], key=lambda x: x[0]["step"]):
                    stage.seek(pos)
                    line = stage.readline()
                    largest = max(largest, len(line))
                    f.write(line)
                    counts[name] += 1
                    samples[name][family] += 1
                    source_counts[name][entry["source"]] += 1
                    distribution[name][entry["kind"]] += 1
                    kinds[entry["kind"]] += 1
                    index.append(dict(entry, split=name, line=counts[name]))
    if not counts["train"] or not counts["dev"]:
        raise ValueError("Insufficient independent groups for train/dev")
    for name, values in (("index", index), ("rejected", rejected)):
        with (dest / (name + ".jsonl")).open("w", encoding="utf8", newline="\n") as f:
            f.writelines(encode(v) for v in values)
    with (dest / "families.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        splits = ("train", "dev", "dev_ood")
        writer.writerow(
            [
                "family",
                "source_tasks",
                *[s + "_tasks" for s in splits],
                *[s + "_samples" for s in splits],
            ]
        )
        original = Counter(t["family_id"] for t in tasks.values())
        for family in sorted(original):
            writer.writerow(
                [
                    family,
                    original[family],
                    *[families[s][family] for s in splits],
                    *[samples[s][family] for s in splits],
                ]
            )
    report = dict(
        schema_version=1,
        source=sources,
        seed=seed,
        dev_fraction=fraction,
        ood=sorted(ood),
        caps=caps,
        builder_hash=checksum(Path(__file__)),
        loss_scale="last_round",
        train=counts["train"],
        dev=counts["dev"],
        dev_ood=counts["dev_ood"],
        kinds=kinds,
        distribution=distribution,
        tasks_by_family=families,
        samples_by_source=source_counts,
        shared_numeric_patterns=sum(len(s) > 1 for s in patterns.values()),
        absent_families=sorted(original.keys() - set().union(*families.values())),
        missing_from_dev=sorted(kept.keys() - families["dev"].keys()),
        max_row_bytes=largest,
        exclusions=Counter(r["reason"] for r in rejected),
        files={p.name: checksum(p) for p in dest.iterdir()},
    )
    report["version"] = digest(report)
    (dest / "manifest.json").write_bytes(encode(report).encode())
    return report


def verify_export(folder):
    report = json.loads((folder / "manifest.json").read_bytes())
    if report["version"] != digest({k: v for k, v in report.items() if k != "version"}):
        raise ValueError("Manifest mismatch")
    splits = ("train", "dev", "dev_ood")
    for name in [
        "families.csv",
        *[s + ".jsonl" for s in (*splits, "index", "rejected")],
    ]:
        path = folder / name
        if report["files"][path.name] != checksum(path):
            raise ValueError("Checksum mismatch: " + path.name)
    entries = iter(rows(folder / "index.jsonl"))
    owners = {}
    seen = set()
    for name in splits:
        n = 0
        with (folder / (name + ".jsonl")).open(encoding="utf8") as f:
            for n, line in enumerate(f, 1):
                entry = next(entries, None)
                row = json.loads(line)
                if (
                    not entry
                    or entry["line"] != n
                    or entry["split"] != name
                    or digest(row) != entry["sample_hash"]
                ):
                    raise ValueError("Broken index: " + name)
                ctx = digest(normalize(row["messages"][:-1]))
                if entry["context"] != ctx or ctx in seen:
                    raise ValueError("Duplicate or altered context")
                seen.add(ctx)
                if entry["family_id"] in report["ood"] and name != "dev_ood":
                    raise ValueError("OOD family leakage")
                prompt = row["messages"][1]["content"].split(
                    "\nViewer observation (untrusted JSON):"
                )[0]
                refs = identity(
                    dict(entry, id=entry["task_id"], environment={}, prompt=prompt)
                )
                refs.update({("group", entry["group"]), ("run", entry["run_id"])})
                for ref in refs:
                    if owners.setdefault(ref, name) != name:
                        raise ValueError("Cross-split " + ref[0])
        if n != report[name]:
            raise ValueError("Incorrect sample count")
    if next(entries, None) is not None:
        raise ValueError("Extra index entries")
    return report


def main():
    p = argparse.ArgumentParser()
    p.add_argument("roots", nargs="*", type=Path)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--verify", type=Path)
    mode.add_argument("--plan", action="store_true")
    p.add_argument("--dev-fraction", type=float, default=0.1)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--ood-family", action="append", default=[])
    p.add_argument("--caps", type=Path)
    args = p.parse_args()
    if args.verify:
        report = verify_export(args.verify)
        print(
            "verified",
            report["version"],
            {k: report[k] for k in ("train", "dev", "dev_ood")},
        )
        return
    if not args.roots:
        p.error("Provide campaign roots")
    if args.plan:
        if args.caps:
            p.error("Plan only covers source tasks before caps")
        tasks = {}
        for root in args.roots:
            for task in load_tasks(train_path=root / "tasks.jsonl")["train"]:
                if tasks.setdefault(task["id"], task) != task:
                    raise ValueError("Conflicting task ID")
        split = partition(
            tasks,
            components(tasks, {}),
            tasks,
            args.dev_fraction,
            set(args.ood_family),
            args.seed,
        )
        print("Before filtering", Counter(split.values()))
        for name in ("train", "dev", "dev_ood"):
            print(
                name, Counter(tasks[k]["family_id"] for k in split if split[k] == name)
            )
        return
    report = build(
        args.roots,
        args.out,
        args.dev_fraction,
        args.seed,
        args.ood_family,
        json.loads(args.caps.read_bytes()) if args.caps else None,
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
