"""Build versioned text SFT datasets from verified train rollouts only."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import tempfile

from jsonschema.exceptions import ValidationError, SchemaError
from backend.services.training_capture import load_episode
from .tasks import ROOT, digest, load_tasks, registry, rows
from .projector import project
from .export_swift import swift_row


def partitions(tasks, dev_fraction):
    """Keep connected scenes, templates and source runs on one side."""
    if not 0 <= dev_fraction < 1:
        raise ValueError("dev fraction must be in [0,1)")
    parent = {t["id"]: t["id"] for t in tasks}

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    owners = {}
    for t in tasks:
        key = t["id"]
        refs = [
            ("scene", s.upper().removesuffix("_PAN").removesuffix("_MSS"))
            for s in t["scene_ids"]
        ]
        refs.extend(
            [
                ("family", t["family_id"]),
                ("prompt", "".join(t["prompt"].casefold().split())),
            ]
        )
        for field in ("run_id", "episode_hash"):
            if t["environment"].get(field):
                refs.append((field, t["environment"][field]))
        for ref in refs:
            other = owners.setdefault(ref, key)
            a, b = find(key), find(other)
            parent[max(a, b)] = min(a, b)
    groups = sorted({find(k) for k in parent}, key=digest)
    n = (
        min(len(groups) - 1, max(1, round(len(groups) * dev_fraction)))
        if dev_fraction
        else 0
    )
    dev = set(groups[:n])
    return {k: "dev" if find(k) in dev else "train" for k in parent}


def encode(row):
    return (
        json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        + "\n"
    )


def build(source, out, suites, dev_fraction=0.1):
    source, out = Path(source), Path(out)
    if out.exists():
        raise FileExistsError(out)
    manifest = json.loads((source / "manifest.json").read_bytes())
    if manifest["split"] != "train" or manifest["smoke"] is not False:
        raise ValueError("only non-smoke train runs are eligible")
    if manifest.get("suites_hash") != digest(suites):
        raise ValueError(
            "task suite mismatch or legacy rollout; regenerate with current rollout"
        )
    tasks = {t["id"]: t for t in suites["train"]}
    split = partitions(suites["train"], dev_fraction)
    catalog = registry()
    records = rows(source / "results.jsonl")
    results = {r["id"]: r for r in records}
    if len(records) != len(results) or set(results) != set(tasks):
        raise ValueError("incomplete or duplicate results")
    candidates = rows(source / "candidates.jsonl")
    if candidates != [r for r in records if r["eligible"]]:
        raise ValueError("candidate index mismatch")
    reserved = {t["environment"].get("run_id") for t in suites["eval"]}
    rejected = [
        dict(
            id=r["id"],
            reason="not_eligible",
            status=r["status"],
            reasons=r.get("reasons", []),
        )
        for r in records
        if not r["eligible"]
    ]
    seen = set()
    groups = defaultdict(list)
    for c in candidates:
        key = c["id"]
        run = c["run_id"]
        task = tasks[key]
        if (
            c["fingerprint"] != manifest["fingerprint"]
            or (manifest.get("scoring") and c.get("scoring") != manifest["scoring"])
            or c["model"] != manifest["model"]
            or c["split"] != "train"
            or c["smoke"] is not False
            or c["status"] != "pass"
            or c["eligible"] is not True
            or not c["target_steps"]
            or c.get("approval_violations") != 0
            or not isinstance(run, str)
            or not run
            or run in reserved
            or run in seen
        ):
            raise ValueError("invalid candidate provenance: " + key)
        seen.add(run)
        try:
            episode = load_episode(source / "archive", run)
            projected = project(task, c, episode, catalog)
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OSError,
            ValidationError,
            SchemaError,
        ) as exc:
            reason = (
                str(exc)
                if type(exc) is ValueError and str(exc).isidentifier()
                else "invalid_archive"
            )
            rejected.append(dict(id=key, reason=reason))
            continue
        for sample in projected:
            groups[sample["context"]].append((key, run, sample))
    counts = Counter()
    kinds = Counter()
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temp:
        folder = Path(temp) / "dataset"
        folder.mkdir()
        index = []
        sizes = []
        for name in ("train", "dev"):
            with (folder / (name + ".jsonl")).open(
                "w", encoding="utf8", newline="\n"
            ) as f:
                for context, group in sorted(groups.items()):
                    conflict = (
                        len({s["target"] for _, _, s in group}) > 1
                        or len({split[k] for k, _, _ in group}) > 1
                    )
                    for i, (key, run, sample) in enumerate(group):
                        if split[key] != name:
                            continue
                        if conflict or i:
                            rejected.append(
                                dict(
                                    id=key,
                                    step=sample["step"],
                                    reason="conflict" if conflict else "duplicate",
                                )
                            )
                            continue
                        row = swift_row(sample["row"])
                        line = encode(row)
                        f.write(line)
                        sizes.append(len(line.encode()))
                        counts[name] += 1
                        kinds[sample["kind"]] += 1
                        index.append(
                            dict(
                                split=name,
                                line=counts[name],
                                task_id=key,
                                run_id=run,
                                step=sample["step"],
                                kind=sample["kind"],
                                scene_ids=tasks[key]["scene_ids"],
                                target_message=len(row["messages"]) - 1,
                                sample_hash=digest(row),
                            )
                        )
        for filename, items in [("index", index), ("rejected", rejected)]:
            (folder / (filename + ".jsonl")).write_bytes(
                "".join(map(encode, items)).encode()
            )
        hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.glob("*.jsonl")
        }
        report = dict(
            schema_version=1,
            source=manifest,
            builder_hash=digest(
                {
                    name: (ROOT / name).read_text(encoding="utf8")
                    for name in (
                        "dataset.py",
                        "projector.py",
                        "export_swift.py",
                        "verifier.py",
                        "tasks.py",
                        "replay.py",
                    )
                }
            ),
            dev_fraction=dev_fraction,
            loss_scale="last_round",
            train=counts["train"],
            dev=counts["dev"],
            kinds=dict(kinds),
            distribution={
                name: dict(Counter(r["kind"] for r in index if r["split"] == name))
                for name in ("train", "dev")
            },
            exclusions=dict(Counter(r["reason"] for r in rejected)),
            max_row_bytes=max(sizes, default=0),
            files=hashes,
        )
        report["version"] = digest(report)
        (folder / "manifest.json").write_bytes(encode(report).encode())
        folder.rename(out)
    return report


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--eval", type=Path, default=ROOT / "benchmarks/repair_v1.jsonl")
    p.add_argument("--train", type=Path, default=ROOT / "tasks/train_v1.jsonl")
    p.add_argument("--dev-fraction", type=float, default=0.1)
    args = p.parse_args()
    report = build(
        args.source, args.out, load_tasks(args.eval, args.train), args.dev_fraction
    )
    print(encode(report))
    if not report["train"]:
        raise SystemExit("no training samples; inspect rejected.jsonl")


if __name__ == "__main__":
    main()
