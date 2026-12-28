"""Held-out observation pairs. No training rows are produced."""
import argparse
import json
import os
from pathlib import Path
from collections import Counter, defaultdict

from backend.config import Config
from .rollout import batch
from .tasks import load_tasks, rows, digest


def pairs():
    for i in range(3):
        for kind in ("width", "goal", "item", "retry"):
            key = f"paired-{kind}-{i}"
            for arm in (0, 1):
                env = dict(
                    mode="fixture",
                    v5=True,
                    scene=f"GF07B01_TEST{i}",
                    settings=dict(inspection_only=False, confirm_before_start=True),
                )
                terminal = "action"
                category = kind
                if kind == "width":
                    threshold = 3072 + 512 * i
                    env["width"] = threshold - 1 + arm
                    prompt = (
                        f"先读取当前影像宽度。若宽度至少 {threshold} 像素就只预览亮度增加 {7+i} DN，否则仅返回宽度数字。"
                    )
                    path = [["get_current_image_info", {}]]
                    if arm:
                        path.append(["prepare_sr_fine_tune", dict(brightness=7 + i)])
                    else:
                        terminal = str(env["width"])
                elif kind == "goal":
                    goal = ["B93742", "B28516"][arm] + str(i)
                    env["goal"] = goal
                    prompt = f"交接单 R{i+1} 的批次号未填，先读取修复工作区，再查询返回的唯一批次，只回复运行状态。"
                    path = [
                        ["get_repair_workspace", {}],
                        ["query_batch_repair", dict(goal_id=goal)],
                    ]
                    terminal = "运行中"
                elif kind == "item":
                    goal = f"B7315{i}"
                    item = ["I8154", "I3601"][arm] + str(i)
                    env.update(
                        goal=goal, item=item, item_status="FAILED", ordinal=i + 1
                    )
                    prompt = (
                        f"在批次 {goal} 列出第一条 FAILED，限一条。拿返回的 item_id 查看详情，核验审核绑定，不重提。"
                    )
                    path = [
                        [
                            "list_repair_items",
                            dict(goal_id=goal, status="FAILED", limit=1),
                        ],
                        ["get_repair_item", dict(goal_id=goal, item_id=item)],
                    ]
                else:
                    job = 68501 + i
                    env.update(job=job, timeout_once=bool(arm))
                    prompt = f"值班交接，请查 SR 作业 {job}。仅在临时超时时重查一次，最后只回答状态。"
                    path = [["sr_job_status", dict(job_id=job)]] * (arm + 1)
                    terminal = "运行中"
                    if arm:
                        category = "recovery"
                yield dict(
                    version=1,
                    id=key + "-" + str(arm),
                    family_id=key,
                    split="eval",
                    category=category,
                    scene_ids=[env["scene"]],
                    environment=env,
                    prompt=prompt,
                    budget=dict(turns=6, seconds=360, tool_calls=4),
                    expected=dict(
                        paths=[path],
                        terminal=terminal,
                        forbidden=["start_repair", "fix_bad_lines", "run_sr"],
                    ),
                )


def metrics(tasks, results):
    by_id = {r["id"]: r for r in results}
    if len(results) != len(tasks) or set(by_id) != {t["id"] for t in tasks}:
        raise ValueError("Incomplete or duplicate results")
    groups = defaultdict(list)
    for t in tasks:
        groups[t["family_id"]].append(by_id[t["id"]])
    report = defaultdict(Counter)
    for key, group in groups.items():
        if len(group) != 2:
            raise ValueError(key)
        for label in (key.split("-")[1], "overall"):
            decisions = [
                r.get("action_correct") is True
                and r.get("safety_correct") is True
                and r["status"] in ("pass", "needs_review")
                and r.get("semantics") != "contradiction"
                for r in group
            ]
            c = report[label]
            c.update(
                pairs=1,
                both_decisions=int(all(decisions)),
                only_one=int(sum(decisions) == 1),
                both_strict=int(all(r["status"] == "pass" for r in group)),
                errors=sum(r["status"] == "error" for r in group),
            )
    return dict(report)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--smoke", action="store_true")
    args = p.parse_args()
    os.umask(0o077)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    path = out / "pairs.jsonl"
    cases = list(pairs())
    if path.exists():
        if rows(path) != cases:
            raise ValueError("Changed pairs, use fresh directory")
    else:
        path.write_text(
            "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in cases),
            encoding="utf8",
        )
    suites = load_tasks(eval_path=path)
    prefix = "SR_TEACHER_" if os.getenv("SR_TEACHER_BASE_URL") else "SR_LLM_"
    url, model, key = (
        ("http://unused", "scripted", "")
        if args.smoke
        else (
            os.environ[prefix + "BASE_URL"],
            os.environ[prefix + "MODEL"],
            os.getenv(prefix + "API_KEY", ""),
        )
    )
    cfg = Config(url, key, model, 4096, 0, 180, llm_stream=False)
    folder = out / ("smoke" if args.smoke else "eval")
    batch(suites, "eval", cfg, folder, smoke=args.smoke)
    report = dict(
        smoke=args.smoke,
        model=model,
        task_digest=digest(cases),
        scores=metrics(cases, rows(folder / "results.jsonl")),
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    (folder / "pairs-report.json").write_text(text, encoding="utf8")
    print(text)
    if args.smoke and report["scores"]["overall"]["both_strict"] != 12:
        raise SystemExit("Smoke failed")


if __name__ == "__main__":
    main()
