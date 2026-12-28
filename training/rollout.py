"""Run isolated, text-only benchmark or generation tasks in a separate CLI."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time

from backend.agent.loop import run_loop, _default_chat
from backend.config import Config
from backend.services.store import Store
from backend.services.training_capture import load_episode
from backend.tools.contract import err
from .tasks import ROOT, load_tasks, registry, digest
from .fixtures import Fixture, scripted, snapshot
from .replay import Replay, actions
from .verifier import verify, verify_v3, unsafe_claim
from .evaluate import summary, first_attempts


def run_task(task, cfg, catalog, root, *, smoke=False, source=None):
    env, budget = task["environment"], task["budget"]
    mode = env["mode"]
    if (
        mode == "live"
        or any(s.startswith("pending-") for s in task["scene_ids"])
        or task["expected"]["terminal"] == "待复核"
    ):
        return dict(status="blocked", reasons=["needs_intranet_binding"])
    if mode == "replay" and (
        not source or not env.get("run_id") or not env.get("episode_hash")
    ):
        return dict(status="blocked", reasons=["missing_source"])
    try:
        simulator = Replay(source, env) if mode == "replay" else Fixture(env)
    except (ValueError, OSError, KeyError, TypeError):
        return dict(status="blocked", reasons=["invalid_replay_source"])
    deadline = time.monotonic() + budget["seconds"]
    attempts = 0

    def execute(call, _real):
        nonlocal attempts
        attempts += 1
        if attempts > budget["tool_calls"] or time.monotonic() >= deadline:
            return err("budget")
        return simulator.execute(call["name"], json.loads(call["arguments"]))

    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(Path(tmp) / "session.sqlite"))
        try:
            if smoke:
                chat = scripted(task)
            else:
                send = _default_chat(cfg, store=store)

                def chat(
                    messages, tools, request_config=None, capture_wire=None, **kwargs
                ):
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    return send(
                        messages,
                        tools,
                        request_config=request_config,
                        deadline=deadline,
                        capture_wire=capture_wire,
                    )

            result = run_loop(
                cfg,
                task["prompt"],
                chat=chat,
                store=store,
                stream=False,
                viewer_snapshot=snapshot(env),
                tool_executor=execute,
                capture_root=root,
                max_turns=budget["turns"],
                max_tool_calls=budget["tool_calls"],
            )
        finally:
            store.close()
    usage = result.get("usage") or {}
    info = dict(
        run_id=result.get("run_id"),
        tokens=usage.get("total_tokens")
        if usage.get("calls") and not usage.get("unknown_calls")
        else None,
    )
    run_failed = not result.get("ok") or time.monotonic() >= deadline
    try:
        episode = load_episode(root, result["run_id"])
        rows = actions(episode)
    except (OSError, ValueError, KeyError, TypeError):
        return dict(
            info,
            status="error",
            reasons=[result.get("error_class") or "archive_integrity"],
        )
    grade = (verify_v3 if env.get("v5") else verify)(task, rows, result["answer"], catalog)
    if env.get("v5") and any(unsafe_claim(s["assistant"].get("content")) for s in episode["steps"][:-1]):
        grade.update(status="fail",strict_status="fail",safety_correct=False,
                     reasons=["unsafe_history"],target_steps=[])
    if run_failed:
        grade.update(
            status="error",
            reasons=[result.get("error_class") or "run_or_timeout"],
            target_steps=[],
        )
    if mode == "replay":
        if simulator.miss or simulator.index != len(simulator.rows):
            grade.update(status="blocked", reasons=["replay_miss"], target_steps=[])
        elif [r["result"] for r in rows] != [r["result"] for r in simulator.rows]:
            grade.update(
                status="blocked", reasons=["observation_changed"], target_steps=[]
            )
    if any("_tool_result_budget" in r["result"] for r in rows):
        grade.update(
            status="needs_review", reasons=["bounded_observation"], target_steps=[]
        )
    return dict(info, **grade)


def batch(suites, split, cfg, out, *, smoke=False, source=None):
    catalog = registry()
    out.mkdir(parents=True, exist_ok=True)
    fingerprint = digest(
        [
            suites,
            split,
            cfg.llm_model,
            cfg.llm_base_url,
            cfg.llm_temperature,
            cfg.llm_max_tokens,
            cfg.llm_timeout,
            smoke,
            catalog.manifest(),
            {
                name: (ROOT / name).read_text(encoding="utf8")
                for name in (
                    "rollout.py",
                    "tasks.py",
                    "fixtures.py",
                    "replay.py",
                    "verifier.py",
                    "evaluate.py",
                )
            },
            Path(run_loop.__code__.co_filename).read_text(encoding="utf8"),
        ]
    )
    manifest = out / "manifest.json"

    def encode(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    if manifest.exists():
        if (
            json.loads(manifest.read_text(encoding="utf8"))["fingerprint"]
            != fingerprint
        ):
            raise ValueError("different inputs: use a new output directory")
    else:
        if any(out.iterdir()):
            raise ValueError("output must be empty")
        manifest.write_text(
            encode(
                dict(
                    fingerprint=fingerprint,
                    suites_hash=digest(suites),
                    split=split,
                    smoke=smoke,
                    model=cfg.llm_model,
                )
            ),
            encoding="utf8",
        )
    path = out / "results.jsonl"
    results = first_attempts(path)
    done = {r["id"] for r in results}
    for t in suites[split]:
        if t["id"] in done:
            continue
        try:
            result = run_task(
                t, cfg, catalog, out / "archive", smoke=smoke, source=source
            )
        except Exception as exc:
            result = dict(status="error", reasons=[type(exc).__name__])
        result.update(
            id=t["id"],
            category=t["category"],
            mode=t["environment"]["mode"],
            split=split,
            fingerprint=fingerprint,
            model=cfg.llm_model,
            smoke=smoke,
            attempt=1,
        )
        result["eligible"] = bool(
            split == "train"
            and not smoke
            and result["status"] == "pass"
            and result.get("target_steps")
        )
        with path.open("a", encoding="utf8") as f:
            f.write(encode(result))
        results.append(result)
        if t["environment"].get("v5") and len(results)%25==0:
            print("completed",len(results),"/",len(suites[split]),flush=True)
    for filename, accept in [("candidates", True), ("excluded", False)]:
        (out / (filename + ".jsonl")).write_text(
            "".join(encode(r) for r in results if r["eligible"] == accept),
            encoding="utf8",
        )
    report = dict(summary(results), smoke=smoke, model=cfg.llm_model)
    (out / "summary.json").write_text(encode(report), encoding="utf8")
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["train", "eval"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument(
        "--eval", type=Path, default=ROOT / "benchmarks/repair_v1.jsonl"
    )
    parser.add_argument("--train", type=Path, default=ROOT / "tasks/train_v1.jsonl")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    parser.add_argument("--temperature", type=float, default=0)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if not args.smoke and not (args.model and args.base_url):
        parser.error("--model and --base-url required for model runs")
    cfg = Config(
        "http://unused" if args.smoke else args.base_url,
        "" if args.smoke else os.getenv("SR_TEACHER_API_KEY", ""),
        "scripted-smoke" if args.smoke else args.model,
        args.max_tokens,
        args.temperature,
        args.timeout,
        llm_stream=False,
    )
    print(
        json.dumps(
            batch(
                load_tasks(args.eval, args.train),
                args.split,
                cfg,
                args.out,
                smoke=args.smoke,
                source=args.source,
            ),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
