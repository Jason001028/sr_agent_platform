"""Read-only coverage report for one or more Weekend dataset-v3 roots."""
import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path


def lines(path):
    with path.open(encoding="utf8") as f:
        for s in f:
            if s.strip():
                yield json.loads(s)


def audit(roots):
    owners = defaultdict(set)
    result = {}
    for root in roots:
        tasks = {t["id"]: t for t in lines(root / "tasks.jsonl")}
        src = root / "dataset-v3"
        manifest = json.loads((src / "manifest.json").read_bytes())
        idx = src / "index.jsonl"
        if hashlib.sha256(idx.read_bytes()).hexdigest() != manifest["files"][idx.name]:
            raise ValueError("index checksum mismatch")
        split_counts = defaultdict(Counter)
        seen = defaultdict(set)
        for row in lines(idx):
            split = row["split"]
            task = tasks[row["task_id"]]
            split_counts[split][task["family_id"]] += 1
            seen[split].add(task["id"])
            prompt = "".join(task["prompt"].casefold().split())
            for typ, value in [
                ("prompt", prompt),
                ("numeric_pattern", re.sub("[0-9]+", "#", prompt)),
                ("run", row["run_id"]),
                ("family", task["family_id"]),
                ("sample", row["sample_hash"]),
            ]:
                owners[typ, value].add(split)
            for scene in task["scene_ids"]:
                owners[
                    "scene", scene.upper().removesuffix("_PAN").removesuffix("_MSS")
                ].add(split)
        report = {}
        for split in ("train", "dev"):
            counts = split_counts[split]
            if sum(counts.values()) != manifest[split]:
                raise ValueError("count mismatch")
            report[split] = dict(
                tasks=len(seen[split]), samples=sum(counts.values()), families=counts
            )
        report["single_family_dev"] = len(split_counts["dev"]) <= 1
        result[str(root)] = report
    return dict(
        datasets=result,
        overlap=Counter(k for (k, v), splits in owners.items() if len(splits) > 1),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("roots", type=Path, nargs="+")
    print(json.dumps(audit(p.parse_args().roots), indent=2))
