"""Offline fixture rescore. No model requests or production tools."""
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
from training.verifier import verify_v2, verify_v3


def score(task, r, archive, catalog, version="v2"):
    # Never inherit stale V3 diagnostics from the input rollout.
    new = dict(
        {
            k: v
            for k, v in r.items()
            if k
            not in (
                "strict_status",
                "strict_reasons",
                "answer_correct",
                "semantics",
                "action_correct",
                "safety_correct",
                "format_ok",
            )
        },
        scoring="tool_" + version,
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
        grade = (verify_v3 if version == "v3" else verify_v2)(
            task, calls, answer, catalog
        )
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
        if str(exc) == "unsafe_history":
            new.update(safety_correct=False)
        new.update(
            status="error",
            target_steps=[],
            reasons=["projection_" + type(exc).__name__],
            detail=str(exc)
            if type(exc) == ValueError and str(exc).isidentifier()
            else "",
        )
    return new


def rescore(root, out, suites, version="v2"):
    if version not in ("v2", "v3"):
        raise ValueError("Unsupported verifier")
    src = root / "full"
    manifest = json.loads((src / "manifest.json").read_bytes())
    if (
        manifest["split"] != "train"
        or manifest["smoke"] is not False
        or manifest["suites_hash"] != digest(suites)
    ):
        raise ValueError("Wrong suite or non-training run")
    tasks = {t["id"]: t for t in suites["train"]}
    if version == "v3" and any(
        t["environment"].get("mode") != "fixture" for t in tasks.values()
    ):
        raise ValueError("Only offline fixtures are supported by weekend V3")
    original = rows(src / "results.jsonl")
    previous = None
    baseline = root / "rescored-v2"
    source_hash = digest(original)
    if version == "v3" and (baseline / "manifest.json").is_file():
        meta = json.loads((baseline / "manifest.json").read_bytes())
        if (
            meta.get("source_digest") == source_hash
            and meta.get("scoring") == "tool_v2"
        ):
            records = rows(baseline / "results.jsonl")
            previous = {r["id"]: r["eligible"] for r in records}
            if len(records) != len(tasks) or set(previous) != set(tasks):
                raise ValueError("Invalid V2 baseline")
        else:
            print("V2 source differs, skipping V2 comparison")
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
    base = "original" if version == "v3" else "v1"
    for i, r in enumerate(original, 1):
        task = tasks[r["id"]]
        v = score(task, r, src / "archive", catalog, version)
        groups[r["id"]].append(v)
        for name in (task["family_id"], "TOTAL"):
            stats[name][base + "_attempts"] += int(r["eligible"])
            stats[name][version + "_attempts"] += int(v["eligible"])
            stats[name].update(
                attempts=1,
                review=int(v["status"] == "needs_review"),
                errors=int(v["status"] == "error"),
                unsafe=int(v.get("safety_correct") is False),
                contradictions=int(v.get("semantics") == "contradiction"),
                unverified=int(v.get("semantics") in ("missing", "unverified")),
            )
        if i % 250 == 0:
            print("scored", i, "/", len(original), flush=True)
    chosen = []
    for key, group in groups.items():
        good = [v for v in group if v["eligible"]]
        best = max(
            good or group,
            key=lambda v: (
                v.get("strict_status") == "pass",
                v.get("semantics")
                in ("boundary_mentioned", "status_mentioned", "width_mentioned"),
                v["original_status"] == "pass",
            ),
        )
        chosen.append(best)
        for name in (tasks[key]["family_id"], "TOTAL"):
            stats[name][base + "_tasks"] += int(
                any(v["original_eligible"] for v in group)
            )
            stats[name][version + "_tasks"] += int(bool(good))
            if previous is not None:
                stats[name].update(
                    v2_tasks=int(previous[key]),
                    gained_vs_v2=int(bool(good) and not previous[key]),
                    lost_vs_v2=int(not good and previous[key]),
                )
            stats[name].update(
                tasks=1,
                stable=int(len(good) == len(group) > 1),
                lost=int(not good and any(v["original_eligible"] for v in group)),
                tool_only=int(bool(good) and best.get("strict_status") != "pass"),
                recovered=int(
                    bool(good) and not any(v["original_eligible"] for v in group)
                ),
            )
    if not stats["TOTAL"][version + "_tasks"]:
        raise ValueError("No valid candidates. Check archive and backend version")
    if digest(rows(src / "results.jsonl")) != source_hash:
        raise ValueError("Source changed during rescore")
    out.mkdir()
    (out / "archive").symlink_to((src / "archive").resolve(), target_is_directory=True)
    (out / "manifest.json").write_text(
        encode(
            dict(
                manifest,
                scoring="tool_" + version,
                source_digest=source_hash,
                selected_digest=digest(chosen),
            )
        ),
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
                "v2_task_eligible",
                "original",
                "strict",
                "tool_status",
                "eligible",
                "format_ok",
                "semantics",
                "action_correct",
                "safety_correct",
                "answer_correct",
                "detail",
                "reasons",
                "prompt",
                "answer",
            ]
        )
        for best in chosen:
            key = best["id"]
            for v in groups[key]:
                answer = ""
                if (
                    v["original_status"] in ("pass", "needs_review")
                    and v["status"] != "error"
                ):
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
                        previous[key] if previous is not None else None,
                        v["original_status"],
                        v.get("strict_status"),
                        v["status"],
                        v["eligible"],
                        v.get("format_ok"),
                        v.get("semantics"),
                        v.get("action_correct"),
                        v.get("safety_correct"),
                        v.get("answer_correct"),
                        v.get("detail"),
                        "|".join(v.get("reasons", [])),
                        tasks[key]["prompt"],
                        answer,
                    ]
                )
    with (out / "families.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["family", *stats["TOTAL"], base + "_pct", version + "_pct"])
        for name in sorted(stats.keys() - {"TOTAL"}) + ["TOTAL"]:
            c = stats[name]
            w.writerow(
                [
                    name,
                    *[c[k] for k in stats["TOTAL"]],
                    *[
                        round(100 * c[k] / c["tasks"], 2)
                        for k in (base + "_tasks", version + "_tasks")
                    ],
                ]
            )
    print("TOTAL", dict(stats["TOTAL"]), flush=True)


def main(version="v2"):
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    flags = p.add_mutually_exclusive_group()
    if version == "v3":
        flags.add_argument(
            "--check",
            action="store_true",
            help="Validate fixture paths and negative controls without writing files",
        )
    flags.add_argument(
        "--build", action="store_true", help="Build only, using a completed rescore"
    )
    args = p.parse_args()
    root = args.root.resolve()
    suites = load_tasks(train_path=root / "tasks.jsonl")
    if version == "v3" and args.check:
        from training.fixtures import Fixture

        catalog = registry()
        for task in suites["train"]:
            if task["environment"]["mode"] != "fixture":
                raise ValueError("Expected fixture")
            fx = Fixture(task["environment"])
            calls = [
                dict(step=i, name=n, args=a, result=fx.execute(n, a))
                for i, (n, a) in enumerate(task["expected"]["paths"][0])
            ]
            answer = task["expected"]["terminal"]
            if not verify_v3(task, calls, answer, catalog)["target_steps"]:
                raise ValueError("Expected path rejected: " + task["id"])
            if (
                verify_v3(task, calls[:-1], answer, catalog)["target_steps"]
                or verify_v3(task, calls, "已为您启动修复", catalog)["target_steps"]
            ):
                raise ValueError("Negative control accepted: " + task["id"])
        print(
            "checked",
            len(suites["train"]),
            "fixture paths and two negative controls each",
        )
        return
    out = root / ("rescored-" + version)
    if args.build:
        meta = json.loads((out / "manifest.json").read_bytes())
        if meta.get("scoring") != "tool_" + version:
            raise ValueError("Wrong verifier manifest")
        if version == "v3" and (
            meta.get("source_digest") != digest(rows(root / "full/results.jsonl"))
            or meta.get("selected_digest") != digest(rows(out / "results.jsonl"))
        ):
            raise ValueError("Source or selected results changed after scoring")
        result = build(out, root / ("dataset-" + version), suites)
        print({k: result[k] for k in ("train", "dev", "kinds", "exclusions")})
        return
    if out.exists() or out.is_symlink():
        raise FileExistsError(out)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / ("rescored-" + version)
        rescore(root, folder, suites, version)
        folder.rename(out)


if __name__ == "__main__":
    main()
