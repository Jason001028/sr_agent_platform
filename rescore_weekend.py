"""Offline weekend-v4 rescore. No model requests or production tools."""
import argparse
import csv
import json
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from jsonschema.exceptions import ValidationError, SchemaError
from backend.services.training_capture import load_episode
from training.dataset import build, encode
from training.projector import project
from training.replay import actions
from training.tasks import load_tasks, digest, rows, registry
from training.verifier import verify_v2


def score(task, r, archive, catalog):
    new = dict(
        r,
        scoring="tool_v2",
        original_status=r["status"],
        original_eligible=r["eligible"],
        eligible=False,
        target_steps=[],
    )
    if r["status"] in ("error", "blocked"):
        return new
    try:
        ep = load_episode(archive, r["run_id"])
        calls = actions(ep)
        answer = ep["steps"][-1]["assistant"].get("content")
        grade = verify_v2(task, calls, answer, catalog)
        new.update(grade)
        if r["status"] != "pass" and not (
            r["status"] == "needs_review" and r["reasons"] == ["terminal_review"]
        ):
            new.update(status=r["status"], reasons=r["reasons"], target_steps=[])
        elif grade["status"] == "pass" and grade["target_steps"]:
            if not project(task, new, ep, catalog):
                raise ValueError("empty projection")
            new["eligible"] = True
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        OSError,
        ValidationError,
        SchemaError,
    ) as exc:
        new.update(
            status="error",
            target_steps=[],
            reasons=["projection_" + type(exc).__name__],
            detail=str(exc)
            if type(exc) == ValueError and str(exc).isidentifier()
            else "",
        )
    return new


def rescore(root, out, suites):
    src = root / "full"
    manifest = json.loads((src / "manifest.json").read_bytes())
    if (
        manifest["split"] != "train"
        or manifest["smoke"] is not False
        or manifest["suites_hash"] != digest(suites)
    ):
        raise ValueError("Wrong suite or non-training run")
    tasks = {t["id"]: t for t in suites["train"]}
    original = rows(src / "results.jsonl")
    if set(tasks) != {r["id"] for r in original}:
        raise ValueError("Missing or unknown tasks")
    seen = set()
    for r in original:
        if any(r[k] != manifest[k] for k in ("fingerprint", "model", "split", "smoke")):
            raise ValueError("Mixed run provenance")
        if r.get("run_id"):
            if r["run_id"] in seen:
                raise ValueError("Repeated run ID")
            seen.add(r["run_id"])
    if not (src / "archive" / "episodes").is_dir():
        raise ValueError("Missing archive")
    catalog = registry()
    groups = defaultdict(list)
    stats = defaultdict(Counter)
    for i, r in enumerate(original, 1):
        task = tasks[r["id"]]
        v = score(task, r, src / "archive", catalog)
        groups[r["id"]].append(v)
        for name in (task["family_id"], "TOTAL"):
            stats[name].update(
                attempts=1,
                v1_attempts=int(r["eligible"]),
                v2_attempts=int(v["eligible"]),
                review=int(v["status"] == "needs_review"),
                errors=int(v["status"] == "error"),
            )
        if i % 250 == 0:
            print("scored", i, "/", len(original), flush=True)
    chosen = []
    for key, group in groups.items():
        good = [v for v in group if v["eligible"]]
        best = max(good or group, key=lambda v: v["original_status"] == "pass")
        chosen.append(best)
        for name in (tasks[key]["family_id"], "TOTAL"):
            stats[name].update(
                tasks=1,
                v1_tasks=int(any(v["original_eligible"] for v in group)),
                v2_tasks=int(bool(good)),
                stable=int(len(good) == len(group) > 1),
                recovered=int(
                    bool(good) and not any(v["original_eligible"] for v in group)
                ),
            )
    if not stats["TOTAL"]["v2_tasks"]:
        raise ValueError("No valid candidates. Check archive and backend version")
    out.mkdir()
    (out / "archive").symlink_to((src / "archive").resolve(), target_is_directory=True)
    (out / "manifest.json").write_text(
        encode(dict(manifest, scoring="tool_v2", source_digest=digest(original))),
        encoding="utf8",
    )
    for name, records in [
        ("attempts", (v for g in groups.values() for v in g)),
        ("results", chosen),
        ("candidates", [v for v in chosen if v["eligible"]]),
        ("excluded", [v for v in chosen if not v["eligible"]]),
    ]:
        with (out / (name + ".jsonl")).open("w", encoding="utf8") as f:
            f.writelines(encode(v) for v in records)
    with (out / "audit.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "family",
                "id",
                "run_id",
                "selected",
                "original",
                "strict",
                "tool_status",
                "eligible",
                "format_ok",
                "semantics",
                "reasons",
                "prompt",
                "answer",
            ]
        )
        for best in chosen:
            key = best["id"]
            for v in groups[key]:
                answer = ""
                if v["original_status"] == "needs_review" and v["status"] != "error":
                    ep = load_episode(src / "archive", v["run_id"])
                    answer = json.dumps(
                        ep["steps"][-1]["assistant"].get("content"), ensure_ascii=False
                    )
                w.writerow(
                    [
                        tasks[key]["family_id"],
                        key,
                        v.get("run_id"),
                        v is best,
                        v["original_status"],
                        v.get("strict_status"),
                        v["status"],
                        v["eligible"],
                        v.get("format_ok"),
                        v.get("semantics"),
                        "|".join(v.get("reasons", [])),
                        tasks[key]["prompt"],
                        answer,
                    ]
                )
    with (out / "families.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["family", *stats["TOTAL"], "v1_pct", "v2_pct"])
        for name in sorted(stats.keys() - {"TOTAL"}) + ["TOTAL"]:
            c = stats[name]
            w.writerow(
                [
                    name,
                    *[c[k] for k in stats["TOTAL"]],
                    *[
                        round(100 * c[k] / c["tasks"], 2)
                        for k in ("v1_tasks", "v2_tasks")
                    ],
                ]
            )
    print("TOTAL", dict(stats["TOTAL"]), flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument(
        "--build", action="store_true", help="Build only, using a completed rescore"
    )
    args = p.parse_args()
    root = args.root.resolve()
    suites = load_tasks(train_path=root / "tasks.jsonl")
    out = root / "rescored-v2"
    if args.build:
        if json.loads((out / "manifest.json").read_bytes()).get("scoring") != "tool_v2":
            raise ValueError("Missing V2 manifest")
        result = build(out, root / "dataset-v2", suites)
        print({k: result[k] for k in ("train", "dev", "kinds", "exclusions")})
        return
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / "rescored-v2"
        rescore(root, folder, suites)
        folder.rename(out)


if __name__ == "__main__":
    main()
