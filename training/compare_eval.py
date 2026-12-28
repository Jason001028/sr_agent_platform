"""Freeze offline cases, then evaluate one service at a time on a shared GPU."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from urllib.parse import urlsplit

from backend.config import Config
from .experiment import read, save
from .experiment_report import report
from .paired_eval import metrics, pairs
from .rollout import batch, run_loop
from .tasks import ROOT, digest, load_tasks, registry, rows


def freeze(out):
    core = load_tasks()["eval"]
    paired = list(pairs())
    cases = [t for t in core if t["environment"]["mode"] == "fixture"] + paired
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "tasks.jsonl"
        path.write_text("".join(json.dumps(t) + "\n" for t in cases), encoding="utf8")
        suites = load_tasks(eval_path=path)
    code = [
        ROOT / name
        for name in (
            "rollout.py",
            "tasks.py",
            "fixtures.py",
            "replay.py",
            "verifier.py",
            "evaluate.py",
            "paired_eval.py",
            "compare_eval.py",
        )
    ]
    code.append(Path(run_loop.__code__.co_filename))
    spec = dict(
        tasks=cases,
        excluded=[t["id"] for t in core if t not in cases],
        contract=digest(
            [registry().manifest(), *[p.read_text(encoding="utf8") for p in code]]
        ),
    )
    path = out / "benchmark.json"
    if path.exists():
        if read(path) != spec:
            raise ValueError(
                "Benchmark or evaluation code changed. Use a new experiment."
            )
    else:
        save(path, spec)
    return suites, paired, digest(spec)


def evaluate(out, stage, url, model, smoke=False):
    suites, paired, key = freeze(out)
    path = out / (stage + ".json")
    if path.exists():
        raise ValueError("Stage already recorded")
    if stage == "finetuned":
        base = read(out / "baseline.json")
        if (
            base["benchmark"] != key
            or base["smoke"] != smoke
            or (not smoke and base["model"] == model)
        ):
            raise ValueError("Require matching benchmark and distinct served model IDs")
    service = out / (stage + "-service.json")
    deployment = read(service) if service.exists() else None
    if deployment and (
        deployment["name"] != model or deployment["port"] != urlsplit(url).port
    ):
        raise ValueError("Service differs from recorded deployment")
    if not smoke:
        with urlopen(url.rstrip("/") + "/models", timeout=15) as response:
            if model not in [m["id"] for m in json.load(response)["data"]]:
                raise ValueError("Service does not advertise " + model)
    cfg = Config(url, "local", model, 4096, 0, 180, llm_stream=False)
    folder = out / stage
    summary = batch(suites, "eval", cfg, folder, smoke=smoke)
    results = rows(folder / "results.jsonl")
    ids = {t["id"] for t in paired}
    if [r["id"] for r in results] != [t["id"] for t in suites["eval"]]:
        raise ValueError("Incomplete, reordered or duplicate results")
    scores = metrics(paired, [r for r in results if r["id"] in ids])
    data = dict(
        benchmark=key,
        smoke=smoke,
        model=model,
        deployment=deployment,
        summary=summary,
        pairs=scores,
        results=results,
    )
    save(path, data)
    if stage == "finetuned":
        report(out)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=["freeze", "baseline", "finetuned", "smoke"])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--base-url", default="http://127.0.0.1:8101/v1")
    p.add_argument("--model")
    a = p.parse_args()
    os.umask(0o077)
    if a.stage == "freeze":
        suites, paired, key = freeze(a.out)
        print(len(suites["eval"]), key)
        return
    if a.stage == "smoke":
        for stage in ("baseline", "finetuned"):
            summary = evaluate(
                a.out / "scripted", stage, "http://unused", "scripted", True
            )
            if summary["pass_all"]["rate"] != 1:
                raise SystemExit(str(summary))
        return
    if not a.model:
        p.error("--model required")
    result = evaluate(a.out, a.stage, a.base_url, a.model)
    print(result)
    if result["status"].get("error"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
