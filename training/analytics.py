"""Phase 3C read-only collectors. Tables are built from observed files only."""
import json
import re
import math
from collections import Counter, defaultdict
from pathlib import Path
import numpy as np
from .experiment import read
from .tasks import rows, digest
from .replay import actions
from backend.services.training_capture import load_episode


def calls(root, r):
    if not r.get("run_id"):
        return None
    try:
        return actions(load_episode(root / "archive", r["run_id"]))
    except (OSError, KeyError, ValueError, TypeError, IndexError):
        return None


def edges(table, source, seq):
    if seq:
        table.update((source, a, b) for a, b in zip(["START"] + seq, seq))


def campaign(root, tables):
    tasks = rows(root / "tasks.jsonl")
    by = {t["id"]: t for t in tasks}
    if not tasks or len(by) != len(tasks):
        raise ValueError("Duplicate/empty tasks")
    name = root.name
    families = defaultdict(Counter)
    graph = Counter()
    for t in tasks:
        path = t["expected"]["paths"][0]
        seq = [n for n, a in path]
        c = families[t["family_id"]]
        c["tasks"] += 1
        c["expected_calls"] += len(path)
        c["multi_call"] += int(len(path) > 1)
        edges(graph, "planned", seq)
    src = root / "full"
    raw = rows(src / "results.jsonl") if (src / "results.jsonl").exists() else []
    failures = Counter()
    lengths = defaultdict(list)
    for r in raw:
        fam = by[r["id"]]["family_id"]
        c = families[fam]
        c["attempts"] += 1
        c[r["status"]] += 1
        if r.get("tokens") is not None:
            lengths[fam].append(r["tokens"])
        for reason in r.get("reasons", []):
            failures[fam, reason] += 1
        seen = calls(src, r)
        if seen is None:
            c["unavailable"] += 1
        else:
            edges(graph, "observed", [a["name"] for a in seen])
    for (fam, reason), count in failures.items():
        tables["failure"].append(
            dict(source=name, family=fam, reason=reason, count=count)
        )
    for (kind, a, b), n in graph.items():
        tables["edges"].append(
            dict(source=name, kind=kind, origin=a, destination=b, count=n)
        )
    stages = [("original", raw)]
    for v in ("v2", "v3"):
        folder = root / ("rescored-" + v)
        if (folder / "results.jsonl").is_file():
            manifest = read(folder / "manifest.json")
            if raw and manifest.get("source_digest") != digest(raw):
                raise ValueError("Different rescore source")
            selected = rows(folder / "results.jsonl")
            if "selected_digest" in manifest and manifest["selected_digest"] != digest(
                selected
            ):
                raise ValueError("Modified rescore results")
            if len({r["id"] for r in selected}) != len(selected):
                raise ValueError("Duplicate rescored task")
            stages.append((v, selected))
    for stage, records in stages:
        if not records:
            continue
        chosen = {r["id"] for r in records if r["eligible"]}
        observed = {r["id"] for r in records}
        if observed - set(by):
            raise ValueError("Unknown task in results")
        tables["funnel"].append(
            dict(
                source=name,
                stage=stage,
                records=len(records),
                unique_tasks=len(observed),
                missing=len(by) - len(observed),
                excluded=len(observed - chosen),
                eligible=len(chosen),
            )
        )
        for fam, c in families.items():
            c[stage + "_tasks"] = 0
        for k in chosen:
            families[by[k]["family_id"]][stage + "_tasks"] += 1
        tables["coverage"].append(
            dict(
                source=name,
                stage=stage,
                planned=len(tasks),
                observed=len({r["id"] for r in records}),
                eligible=len(chosen),
                pct=round(100 * len(chosen) / len(tasks), 2),
            )
        )
    for fam, c in sorted(families.items()):
        values = lengths[fam]
        if raw:
            for key in (
                "attempts",
                "pass",
                "fail",
                "needs_review",
                "error",
                "blocked",
                "unavailable",
            ):
                c.setdefault(key, 0)
        tables["families"].append(
            dict(
                source=name,
                family=fam,
                **c,
                mean_calls=round(c["expected_calls"] / c["tasks"], 2),
                pattern_count=len(
                    {
                        re.sub("[0-9]+", "#", t["prompt"])
                        for t in tasks
                        if t["family_id"] == fam
                    }
                ),
                known_usage=len(values),
                p95_usage=float(np.percentile(values, 95)) if values else None
            )
        )


def dataset(folder, tables):
    import csv
    from .unified import verify_export

    m = verify_export(folder)
    with (folder / "families.csv").open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            tables["splits"].append(
                {k: int(v) if k != "family" else v for k, v in r.items()}
            )
    for k, v in m["exclusions"].items():
        tables["exclusions"].append(dict(reason=k, samples=v))
    for split, counts in m["distribution"].items():
        for kind, n in counts.items():
            tables["samples"].append(dict(split=split, kind=kind, samples=n))
    return m["version"]


def labels(path, tables, version):
    m = read(path)
    if version and version != m.get("manifest"):
        raise ValueError("Label audit dataset mismatch")
    for k, v in m["stats"].items():
        tables["token_stats"].append(dict(scope=k, **v))
    tables["token_length"].extend(m.get("lengths", []))
    for row in m.get("examples", []):
        if sum(b - a for a, b in row["spans"]) != row["labels"]:
            raise ValueError("Bad mask spans")
        tables["masks"].append(row)


def gpu(path, tables):
    last = {}
    totals = defaultdict(Counter)
    for r in rows(path):
        tables["gpu"].append(r)
        key = (r["session"], r["gpu"])
        prev = last.get(key)
        if prev and "watts" in prev and "watts" in r:
            dt = r["elapsed"] - prev["elapsed"]
            if 0 < dt <= 90:
                totals[key].update(
                    seconds=dt, kwh=dt * (r["watts"] + prev["watts"]) / 7200000
                )
        last[key] = r
    for (session, device), c in totals.items():
        tables["energy"].append(dict(session=session, gpu=device, **c))


def experiment(root, tables):
    name = root.name
    config = read(root / "config.json") if (root / "config.json").exists() else {}
    metrics = (
        read(root / "training_metrics.json")
        if (root / "training_metrics.json").exists()
        else {}
    )
    checkpoints = sorted(
        (root / "checkpoints").glob("checkpoint-*/trainer_state.json"),
        key=lambda p: int(p.parent.name[11:]),
    )
    history = metrics.get("history", [])
    if checkpoints and not history:
        history = read(checkpoints[-1]).get("log_history", [])
    for p in checkpoints:
        tables["checkpoints"].append(
            dict(
                experiment=name,
                step=int(p.parent.name[11:]),
                adapter=(p.parent / "adapter_model.safetensors").is_file(),
            )
        )
    for row in history:
        tables["history"].append(dict(experiment=name, **row))
    if (root / "gpu.jsonl").is_file():
        local = defaultdict(list)
        gpu(root / "gpu.jsonl", local)
        for tab, values in local.items():
            tables[tab].extend(dict(experiment=name, **r) for r in values)
    if config or metrics:
        tables["runs"].append(
            dict(
                experiment=name,
                model=Path(config.get("model", "")).name,
                dataset_id=config.get("manifest"),
                gpus=config.get("gpus"),
                **config.get("profile", {}),
                **{
                    k: metrics[k]
                    for k in (
                        "step",
                        "loss",
                        "eval_loss",
                        "status",
                        "elapsed_seconds",
                        "gpu_peak_mib",
                    )
                    if k in metrics
                }
            )
        )
    if not (root / "baseline.json").exists():
        return
    spec = read(root / "benchmark.json")
    tasks = {t["id"]: t for t in spec["tasks"]}
    paired = {}
    for stage in ("baseline", "finetuned"):
        if not (root / (stage + ".json")).is_file():
            continue
        d = read(root / (stage + ".json"))
        if d["benchmark"] != digest(spec) or [r["id"] for r in d["results"]] != list(
            tasks
        ):
            raise ValueError("Evaluation mismatch")
        if paired and paired["baseline"]["smoke"] != d["smoke"]:
            raise ValueError("Mixed smoke and real evaluations")
        paired[stage] = d
        summary = d["summary"]
        summary_keys = [
            "pass_all",
            "pass_graded",
            "tool_accuracy",
            "argument_accuracy",
            "recovery",
        ]
        metric = dict(
            experiment=name,
            stage=stage,
            model=d["model"],
            smoke=d["smoke"],
            benchmark=d["benchmark"],
            violations=summary["violations"],
        )
        for k in summary_keys:
            v = summary[k]
            metric[k] = v["rate"]
            metric[k + "_n"] = v["n"]
            metric[k + "_d"] = v["d"]
        metric.update(d["pairs"]["overall"])
        tables["benchmark"].append(metric)
        confusion = Counter()
        for r in d["results"]:
            t = tasks[r["id"]]
            trace = calls(root / stage, r)
            item = dict(
                experiment=name,
                id=r["id"],
                stage=stage,
                status=r["status"],
                category=t["category"],
                reasons=r.get("reasons"),
                tokens=r.get("tokens"),
                available=trace is not None,
            )
            if trace is not None:
                actual = [a["name"] for a in trace]
                paths = [[n for n, a in path] for path in t["expected"]["paths"]]

                def prefix(seq):
                    return next(
                        (i for i, (a, b) in enumerate(zip(seq, actual)) if a != b),
                        min(len(seq), len(actual)),
                    )

                expected = max(paths, key=lambda seq: (seq == actual, prefix(seq)))
                confusion[
                    expected[0] if expected else "STOP", actual[0] if actual else "STOP"
                ] += 1
                item.update(
                    expected=expected,
                    actual=actual,
                    first_divergence=prefix(expected) + 1
                    if expected != actual
                    else None,
                )
                for j, a in enumerate(trace, 1):
                    tables["steps"].append(
                        dict(
                            experiment=name,
                            id=r["id"],
                            stage=stage,
                            position=j,
                            tool=a["name"],
                            args=a["args"],
                            ok=a["result"]["ok"],
                        )
                    )
            tables["cases"].append(item)
        for (a, b), n in confusion.items():
            tables["confusion"].append(
                dict(experiment=name, stage=stage, expected=a, actual=b, count=n)
            )
    if "finetuned" in paired:
        for a, b in zip(paired["baseline"]["results"], paired["finetuned"]["results"]):
            x, y = a["status"], b["status"]
            change = (
                "ungraded"
                if {x, y} - {"pass", "fail"}
                else "same"
                if x == y
                else "gain"
                if y == "pass"
                else "regression"
            )
            tables["paired"].append(
                dict(
                    experiment=name,
                    smoke=d["smoke"],
                    id=a["id"],
                    category=tasks[a["id"]]["category"],
                    base=x,
                    sft=y,
                    change=change,
                    prompt=tasks[a["id"]]["prompt"],
                )
            )
        pairs = [r for r in tables["paired"] if r["experiment"] == name]
        for cat in sorted({r["category"] for r in pairs}):
            group = [r for r in pairs if r["category"] == cat]
            rates = [
                100 * sum(r[k] == "pass" for r in group) / len(group)
                for k in ("base", "sft")
            ]
            counts = Counter(r["change"] for r in group)
            tables["capability"].append(
                dict(
                    experiment=name,
                    smoke=d["smoke"],
                    category=cat,
                    n=len(group),
                    base_pct=rates[0],
                    sft_pct=rates[1],
                    delta_pp=rates[1] - rates[0],
                    gain=counts["gain"],
                    regression=counts["regression"],
                    ungraded=counts["ungraded"],
                )
            )
        base, sft = tables["benchmark"][-2:]
        run = next((r for r in tables["runs"] if r["experiment"] == name), {})
        tables["ablation"].append(
            dict(
                run,
                experiment=name,
                benchmark=d["benchmark"],
                smoke=d["smoke"],
                base_pct=100 * base["pass_all"],
                sft_pct=100 * sft["pass_all"],
                delta_pp=100 * (sft["pass_all"] - base["pass_all"]),
                violations=sft["violations"],
            )
        )


def spectrum(a, b, scale):
    # Singular values of B@A via two thin QR decompositions.
    ra = np.linalg.qr(a.T, mode="r")
    rb = np.linalg.qr(b, mode="r")
    vals = np.linalg.svd(rb @ ra.T, compute_uv=False) * abs(scale)
    mass = vals[vals > 0]
    p = mass / mass.sum() if mass.size else mass
    return (
        float(np.linalg.norm(vals)),
        float(np.exp(-p @ np.log(p))) if p.size else 0,
        vals.tolist(),
    )


def adapter(path, tables):
    from safetensors import safe_open

    cfg = read(path / "adapter_config.json")
    if cfg.get("peft_type") != "LORA" or any(
        cfg.get(k) for k in ("use_dora", "alpha_pattern", "rank_pattern")
    ):
        raise ValueError("Only uniform LoRA or rsLoRA adapters supported")
    rank = cfg["r"]
    scale = cfg["lora_alpha"] / (math.sqrt(rank) if cfg.get("use_rslora") else rank)
    with safe_open(
        str(path / "adapter_model.safetensors"), framework="pt", device="cpu"
    ) as f:
        for key in f.keys():
            if not key.endswith(".lora_A.weight"):
                continue
            bkey = key.replace(".lora_A.", ".lora_B.")
            a, b = [f.get_tensor(k).float().numpy() for k in (key, bkey)]
            if a.ndim != 2 or b.ndim != 2 or a.shape[0] != rank or b.shape[1] != rank:
                raise ValueError("Unexpected LoRA shape")
            norm, eff, sv = spectrum(a, b, scale)
            module = key.split(".")[-3]
            layer = re.search(r"layers\.(\d+)\.", key)
            tables["adapter"].append(
                dict(
                    checkpoint=path.name,
                    layer=int(layer[1]) if layer else -1,
                    module=module,
                    weight=key,
                    params=a.size + b.size,
                    norm=norm,
                    effective_rank=eff,
                    spectrum=sv,
                )
            )
