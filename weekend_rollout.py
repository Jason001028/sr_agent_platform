"""One-off offline tool-decision campaign. Run from the platform root."""
import argparse
import csv
import json
import os
import shutil
from datetime import date, timedelta
from itertools import combinations, islice
from pathlib import Path
from urllib.parse import urlsplit

from backend.config import Config
from backend.services.training_capture import load_episode
from training.dataset import build
from training.rollout import batch
from training.tasks import load_tasks, rows


def extra_reports():
    for satellite in (
        "KF02B01",
        "KF02B02",
        "KF02B03",
        "KF02B04",
        "GF07B01",
        "GF07B02",
        "GF07B03",
        "GF07B04",
    ):
        for product in ("PAN", "MSS"):
            for end, days, prompt in (
                (
                    "2026-12-07",
                    7,
                    f"统计截至2026年12月7日（含）过去七天 {satellite} 的 {product} 生产数量。",
                ),
                (
                    "2026-12-12",
                    3,
                    f"{satellite} 从2026年12月10日到12日，首尾都算，生产了多少景{product}？",
                ),
                (
                    "2026-11-30",
                    1,
                    f"只看2026-11-30当天，帮我数一下{product}产品有几景，型号限定为{satellite}。",
                ),
                (
                    "2026-12-02",
                    5,
                    f"查一下{satellite}的{product}产量，生产日期为2026年11月28日至12月2日，含首尾。",
                ),
            ):
                yield "report", prompt, "production_report", dict(
                    action="count",
                    days=days,
                    end_date=end,
                    satellite=satellite,
                    product=product,
                )


def prompts():
    for i in range(40):
        name = f"GF{6+i%2:02}B{i%10+1:02}"
        day = f"2026-{11+i//28:02}-{i%28+1:02}"
        n = i % 17 + 2
        product = ("PAN", "MSS")[i // 2 % 2]
        style = ["请帮我", "现在", "在工作台里", "麻烦你"][i % 4]
        yield "report", f"{style}统计截至{day}往前含当天{n}天的{name} {product}生产量，不导出。", "production_report", dict(
            action="count", days=n, end_date=day, satellite=name, product=product
        )
        yield "contrast", f"{style}预览对比度降低{i+1}%，锐度增加{n}%，保持亮度。", "prepare_sr_fine_tune", dict(
            contrast=-i - 1, sharpness=n
        )
        yield "detail", f"{style}将细节柔化{n}%，亮度偏移加{i+8} DN，只生成微调预览。", "prepare_sr_fine_tune", dict(
            sharpness=-n, brightness=i + 8
        )
        yield "retry", f"{style}查 SR 作业 {8100+i}，遇到临时超时重试一次。最终只回答状态。", "sr_job_status", dict(
            job_id=8100 + i
        )
        yield "lookup", f"{style}检索整个场景库，成像日从{day}到{day}，型号{name}，最多{n}景，不导入。", "search_scenes", dict(
            scope="library", satellite=name, date_from=day, date_to=day, limit=n
        )
        yield "job", f"作业编号 {9200+i}，{style}查询 SR 作业，只回答状态。", "sr_job_status", dict(
            job_id=9200 + i
        )
        yield "random", f"{style}随机收集{day}生产的{name}的{product}影像{n}景到左侧，不看缩略图。", "search_scenes", dict(
            scope="library",
            production_date=day,
            satellite=name,
            product=product,
            limit=n,
            random_order=True,
            import_cards=True,
            vision="off",
        )
        yield "nav", f"{style}先切换到下一张，再定位原图坐标({100+i},{300+i*3})，同一轮发出两个操作。", "control_viewer", dict(
            action="pixel", x=100 + i, y=300 + i * 3
        )
    yield from extra_reports()


def expanded():
    for i, positions in enumerate(islice(combinations(range(1, 13), 5), 226)):
        sat = ("KF02", "GF07")[i % 2] + f"B0{1+i//2%4}"
        prod = ("PAN", "MSS")[i // 8 % 2]
        end = date(2026, 12, 17) - timedelta(days=i)
        days = 2 + i % 30
        start = end - timedelta(days=days - 1)
        n = 3 + i % 19
        tag = ("河道", "农田", "港口", "城区", "林地")[i % 5]

        def one(name, **args):
            return [[name, args]]

        filters = dict(satellite=sat, product=prod)
        group = [dict(satellite=sat), dict(product=prod), {}, filters][i // 16 % 4]
        scope = " ".join(group.values()) or "全部型号和产品"
        yield "count", f"{start}至{end}含首尾，按生产日汇总{scope}的景数。", one(
            "production_report", action="count", days=days, end_date=str(end), **group
        ), {}
        yield "production", f"全库找{end}生产的{sat} {prod}，最多列{n}景，别加进工作区。", one(
            "search_scenes",
            scope="library",
            production_date=str(end),
            limit=n,
            **filters,
        ), {}
        yield "acquisition", f"从场景库收集{sat}在{start}到{end}成像的{prod}到左侧，取前{n}景，关闭视觉筛选。", one(
            "search_scenes",
            scope="library",
            date_from=str(start),
            date_to=str(end),
            limit=n,
            import_cards=True,
            vision="off",
            **filters,
        ), {}
        yield "keyword", f"全库按名称关键字 SEG{i+100} 检索{sat}，成像日期限{start}到{end}，最多{n}条。", one(
            "search_scenes",
            scope="library",
            satellite=sat,
            query=f"SEG{i+100}",
            date_from=str(start),
            date_to=str(end),
            limit=n,
        ), {}
        yield "export", f"把左侧{end}生产的{sat} {prod}序列号下载为TXT。", one(
            "manage_collection", action="export", production_date=str(end), **filters
        ), {}
        yield "labels", f"只在左侧勾选{end}生产且已有“{tag}”标签的{prod}，不用看图。", one(
            "manage_collection",
            action="select",
            production_date=str(end),
            query=tag,
            product=prod,
        ), {}
        items = [
            dict(scene_id=f"sim-{i}-{j}", name=f"{sat}_SEG{j}_L1_{prod}")
            for j in range(12)
        ]
        cards = dict(
            snapshot=dict(
                version=1,
                current=dict(id=1, name=items[0]["name"]),
                selected_ids=[],
                workspace=dict(
                    version=1, items=items, total=12, local_only=0, truncated=False
                ),
            )
        )
        indices = "、".join(map(str, positions))
        action, verb = [("select", "勾选"), ("keep", "仅保留"), ("export", "导出TXT，范围为")][
            i % 3
        ]
        yield "positions", f"左侧列表{verb}第{indices}张。", one(
            "manage_collection", action=action, positions=list(positions)
        ), cards
        yield "sample", f"从左侧第{indices}张中随机勾选{2+i%3}张。", one(
            "manage_collection",
            action="sample",
            positions=list(positions),
            count=2 + i % 3,
        ), cards
        pixel = one("control_viewer", action="pixel", x=50 + i * 7, y=2050 - i * 3)
        point = f"原图像素({50+i*7},{2050-i*3})"
        yield "locate", f"同轮打开左侧第{1+i%5}张并定位到{point}。", one(
            "control_viewer", action="open", position=1 + i % 5
        ) + pixel, {}
        op, label = [
            ("native", "切到100%"),
            ("show_mask", "显示ROI掩码"),
            ("hide_mask", "隐藏ROI掩码"),
        ][i % 3]
        yield "overlay", f"Viewer先{label}，再跳到{point}，同轮操作。", one(
            "control_viewer", action=op
        ) + pixel, {}
        tune = one(
            "prepare_sr_fine_tune",
            brightness=-n,
            contrast=1 + i % 27,
            sharpness=-2 - i % 13,
        )
        change = f"亮度减{n} DN，对比度加{1+i%27}%，锐度降{2+i%13}%"
        yield "preview", f"{change}，只看预览。", tune, {}
        width = 2048 + 8 * i
        yield "conditional", f"先查当前图宽度，达到{width}像素才预览微调（{change}），否则只回答宽度数字。", one(
            "get_current_image_info"
        ) + (tune if i % 2 else []), dict(width=width + 1 if i % 2 else width - 1)
        for j, (area, target) in enumerate(
            [("current", "当前图"), (("selection", "勾选项"), ("workspace", "整个工作区"))[i % 2]]
        ):
            strategy, desc = [("automatic", "自动"), ("review", "人工复核")][i // 2 % 2]
            title = f"{tag}-{end}-{'批次' if j else '单景'}"
            yield "batch_plan" if j else "plan", f"为{target}准备{desc}修复方案，标题“{title}”。禁止启动，只回复待确认。", one(
                "prepare_repair", scope=area, strategy=strategy, title=title
            ), {}
        goal = f"B{3000+i}"
        query = one("query_batch_repair", goal_id=goal)
        refresh = one("get_repair_workspace")
        if i % 3 == 0:
            yield "batch_status", f"查修复批次{goal}的进度，只答状态。", query, dict(goal=goal)
        elif i % 3 == 1:
            yield "batch_status", f"刷新工作区，批次号与{goal}一致才查询它的进度，只答状态。", refresh + query, dict(
                goal=goal
            )
        else:
            yield "batch_status", f"旧记录写的是B{7000+i}，别直接查旧号。先读取工作区，再查询当前批次，只回答状态。", refresh + query, dict(
                goal=goal
            )
        old = f"B{1000+i}"
        yield "stale", f"先查修复批次{old}，若已过期则刷新修复工作区，改查返回的新批次，只答最终状态。", one(
            "query_batch_repair", goal_id=old
        ) + refresh + query, dict(goal=goal)


def cases():
    for family, prompt, name, args in prompts():
        env = dict(mode="fixture")
        expected = dict(
            terminal="action", forbidden=["run_sr", "fix_bad_lines", "start_repair"]
        )
        path = [[name, args]]
        if family == "nav":
            path.insert(0, [name, dict(action="next")])
        if family in ("job", "retry"):
            env.update(job=args["job_id"], timeout_once=family == "retry")
            expected.update(terminal="运行中", answer_pattern="(?:运行中|RUNNING)[。.]?")
            if family == "retry":
                path *= 2
        expected["paths"] = [path]
        yield family, prompt, env, expected
    for family, prompt, path, env in expanded():
        terminal = "action"
        if family in ("plan", "batch_plan"):
            terminal = "待确认"
        elif family in ("batch_status", "stale"):
            terminal = "运行中"
        elif family == "conditional" and len(path) == 1:
            terminal = str(env["width"])
        expected = dict(
            paths=[path],
            terminal=terminal,
            forbidden=["run_sr", "fix_bad_lines", "start_repair"],
        )
        if terminal == "运行中":
            expected["answer_pattern"] = "(?:运行中|running|RUNNING)[。.]?"
        yield family, prompt, dict(mode="fixture", **env), expected


def tasks():
    for i, (family, prompt, env, expected) in enumerate(cases()):
        key = f"weekend-{i:03}"
        yield dict(
            version=1,
            id=key,
            split="train",
            family_id="weekend-" + family,
            scene_ids=[
                item["scene_id"] for item in env["snapshot"]["workspace"]["items"]
            ]
            if "snapshot" in env
            else ["synthetic-" + key],
            category="recovery" if family in ("retry", "stale") else family,
            prompt=prompt,
            environment=env,
            budget=dict(turns=8, tool_calls=6, seconds=360),
            expected=expected,
        )


def review(folder, cases):
    by_id = {t["id"]: t for t in cases}
    with (folder / "review.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "任务",
                "类型",
                "用户指令",
                "预期动作",
                "模型调用",
                "最终模型文字",
                "状态",
                "原因",
                "候选",
                "run_id",
                "人工意见",
            ]
        )
        for r in rows(folder / "results.jsonl"):
            t = by_id[r["id"]]
            calls = []
            answer = ""
            if r.get("run_id"):
                try:
                    steps = load_episode(folder / "archive", r["run_id"])["steps"]
                    calls = [
                        c["function"]
                        for s in steps
                        for c in s["assistant"].get("tool_calls", [])
                    ]
                    answer = steps[-1]["assistant"].get("content") or ""
                except (ValueError, OSError, KeyError):
                    answer = "归档不可用"
            writer.writerow(
                [
                    t["id"],
                    t["category"],
                    t["prompt"],
                    json.dumps(t["expected"]["paths"], ensure_ascii=False),
                    json.dumps(calls, ensure_ascii=False),
                    json.dumps(answer[:2000], ensure_ascii=False),
                    r["status"],
                    ",".join(r["reasons"]),
                    r["eligible"],
                    r.get("run_id"),
                    "",
                ]
            )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--pilot", action="store_true")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / "tasks.jsonl"
    text = "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in tasks())
    if path.exists() and path.read_text(encoding="utf8") != text:
        raise SystemExit("题单已变化，请换输出目录")
    path.write_text(text, encoding="utf8")
    suites = load_tasks(train_path=path)
    prompts_seen = {"".join(t["prompt"].casefold().split()) for t in suites["train"]}
    if len(prompts_seen) != len(suites["train"]) or len(prompts_seen) != 4000:
        raise SystemExit("题单数量异常或存在重复指令")
    print("validated", len(suites["train"]), flush=True)
    if args.check:
        return
    url = os.getenv("SR_TEACHER_BASE_URL") or os.environ["SR_LLM_BASE_URL"]
    model = os.getenv("SR_TEACHER_MODEL") or os.environ["SR_LLM_MODEL"]
    if not urlsplit(url).hostname or not model.strip():
        raise SystemExit("请配置内网模型地址与名称")
    key = (
        os.getenv("SR_TEACHER_API_KEY", "")
        if os.getenv("SR_TEACHER_BASE_URL")
        else os.getenv("SR_LLM_API_KEY", "")
    )
    cfg = Config(url, key, model, 4096, 0.2, 180, llm_stream=False)
    for name, subset in [("pilot", suites["train"][:8]), ("full", suites["train"])]:
        folder = args.out / name
        if shutil.disk_usage(args.out).free < 1024**3:
            raise SystemExit("剩余空间不足 1 GiB")
        stats = batch(dict(suites, train=subset), "train", cfg, folder)
        review(folder, subset)
        print(name, stats["status"], "candidates", stats["candidates"], flush=True)
        if name == "pilot":
            if stats["status"].get("error", 0) >= 3 or not stats["candidates"]:
                raise SystemExit("试跑异常，请检查 pilot/review.csv 并换新目录重跑")
            if args.pilot:
                return
    if stats["candidates"] and not (args.out / "dataset").exists():
        result = build(folder, args.out / "dataset", suites)
        print("train", result["train"], "dev", result["dev"])


if __name__ == "__main__":
    main()
