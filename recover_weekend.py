"""Offline weekend-v4 recovery. Run from the deployment root with Python 3.9+."""
import argparse
import csv
import hashlib
import json
import tempfile
from collections import Counter, defaultdict
from pathlib import Path


def read(path):
    return [
        json.loads(s) for s in path.read_text("utf-8-sig").splitlines() if s.strip()
    ]


def recover(root, out):
    src = root / "full"
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    manifest = json.loads((src / "manifest.json").read_bytes())
    if manifest["split"] != "train" or manifest["smoke"] is not False:
        raise ValueError("Expected real training rollouts")
    tasks = read(root / "tasks.jsonl")
    ids = {t["id"] for t in tasks}
    if len(ids) != len(tasks) or not tasks:
        raise ValueError("Empty or duplicate tasks")
    path = src / "results.jsonl"
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    groups = defaultdict(list)
    runs = set()
    for r in read(path):
        if any(r[k] != manifest[k] for k in ("model", "fingerprint", "split", "smoke")):
            raise ValueError("Mixed runs: " + r["id"])
        run = r.get("run_id")
        if run:
            if run in runs:
                raise ValueError("Repeated run_id: " + run)
            runs.add(run)
        if r["eligible"] is not bool(r["status"] == "pass" and r.get("target_steps")):
            raise ValueError("Inconsistent eligibility: " + r["id"])
        if r["eligible"] and (not run or r.get("approval_violations") != 0):
            raise ValueError("Invalid candidate: " + r["id"])
        groups[r["id"]].append(r)
    if set(groups) != ids:
        raise ValueError("Missing or unexpected task IDs")

    selected, audit = [], []
    counts = defaultdict(Counter)
    reasons = defaultdict(Counter)
    for t in tasks:
        attempts = groups[t["id"]]
        good = [r for r in attempts if r["eligible"]]
        tier = "A" if len(good) == len(attempts) > 1 else "B" if good else "C"
        chosen = (good or attempts)[0]
        selected.append(chosen)
        statuses = [r["status"] for r in attempts]
        family = t["family_id"]
        audit.append(
            [
                t["id"],
                family,
                tier,
                chosen.get("run_id"),
                "|".join(statuses),
                "|".join(r.get("run_id") or "-" for r in attempts),
                t["prompt"],
            ]
        )
        for key in (family, "TOTAL"):
            c = counts[key]
            c.update(statuses)
            c[tier] += 1
            c.update(
                tasks=1,
                attempts=len(attempts),
                repeated=int(len(attempts) > 1),
                differing=int(len(set(statuses)) > 1),
                first=int(statuses[0] == "pass"),
            )
            for r in attempts:
                reasons[key].update(r.get("reasons", []))

    def report(key):
        c = counts[key]
        return dict(
            family=key,
            tasks=c["tasks"],
            attempts=c["attempts"],
            **{
                k: c[k]
                for k in (
                    "pass",
                    "needs_review",
                    "fail",
                    "error",
                    "blocked",
                    "A",
                    "B",
                    "C",
                    "repeated",
                    "differing",
                )
            },
            first_pass_pct=round(100 * c["first"] / c["tasks"], 2),
            attempt_pass_pct=round(100 * c["pass"] / c["attempts"], 2),
            any_eligible_pct=round(100 * (c["A"] + c["B"]) / c["tasks"], 2),
            top_reasons=" | ".join(f"{k}={v}" for k, v in reasons[key].most_common(3)),
        )

    total = report("TOTAL")
    families = sorted(
        (report(k) for k in counts if k != "TOTAL"), key=lambda x: x["first_pass_pct"]
    )
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        dest = Path(tmp) / "recovered"
        dest.mkdir()
        (dest / "manifest.json").write_bytes((src / "manifest.json").read_bytes())
        for name, records in [
            ("results", selected),
            ("candidates", [r for r in selected if r["eligible"]]),
            ("excluded", [r for r in selected if not r["eligible"]]),
        ]:
            with (dest / (name + ".jsonl")).open("w", encoding="utf8") as f:
                for row in records:
                    print(json.dumps(row, ensure_ascii=False), file=f)
        with (dest / "families.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(total))
            w.writeheader()
            w.writerows(families + [total])
        with (dest / "audit.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "id",
                    "family",
                    "tier",
                    "selected_run",
                    "statuses",
                    "all_runs",
                    "prompt",
                ]
            )
            w.writerows(audit)
        if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            raise ValueError("Source changed during recovery")
        (dest / "source.sha256").write_text(
            checksum + "  full/results.jsonl\n", encoding="ascii"
        )
        if (src / "archive").is_dir():
            (dest / "archive").symlink_to(
                (src / "archive").resolve(), target_is_directory=True
            )
        else:
            raise FileNotFoundError(src / "archive")
        dest.rename(out)
    print("Families", len(families), total)
    for row in families[:5]:
        print(row["family"], row["first_pass_pct"], "%", row["top_reasons"])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    recover(args.root, args.out or args.root / "recovered")
