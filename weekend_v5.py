"""Offline, isolated weekend V5 campaign."""
import argparse
import hashlib
from collections import Counter
import os
import shutil
from datetime import date, timedelta
from pathlib import Path
from backend.config import Config
from training.tasks import load_tasks, registry, rows
from training.rollout import batch
from training.fixtures import Fixture
from training.verifier import verify_v3
from training.dataset import build, encode
from weekend_rollout import review


def cases(i):
    sat = ("KF02", "GF07")[i % 2] + f"B0{1+i//2%4}"
    day = str(date(2026, 12, 25) - timedelta(days=i % 365))
    prod = ("PAN", "MSS")[i // 8 % 2]
    label = ("农田", "河道", "林区", "港区", "城市")[i % 5]
    title = f"{day}-{sat}-{label}"

    def call(name, **args):
        return [[name, args]]

    workspace = call("get_repair_workspace")
    info = call("get_current_image_info")
    goal = f"B{12000+i}"
    job = 24000 + i
    query = call("query_batch_repair", goal_id=goal)
    state = ("FAILED", "AWAITING_REVIEW", "SKIPPED")[i % 3]
    ordinal = i % 45 + 1
    item = f"I{5000+i}"
    listing = call("list_repair_items", goal_id=goal, status=state, limit=1)
    detail = call("get_repair_item", goal_id=goal, item_id=item)
    context = dict(goal=goal, item=item, item_status=state, ordinal=ordinal)
    for scope, word in [
        ("current", "当前景"),
        (("workspace", "左侧全部"), ("selection", "勾选景"))[i % 2],
    ]:
        strategy, desc = [("automatic", "自动掩码"), ("review", "提交前人工复核掩码")][i // 2 % 2]
        existing = i % 5 == 0 and scope == "current"
        params = dict(scope=scope, strategy=strategy, title=title)
        if existing:
            params["mask_policy"] = "existing"
        prepare = call("prepare_repair", **params)
        pre, first = [([], ""), (workspace, "先读取修复工作区，再"), (info, "先查当前图信息，再")][i % 3]
        mask = "复用已有掩码" if existing else desc
        if existing:
            params["strategy"] = "automatic"
        prompt = [
            f"{first}给{word}准备修复计划「{title}」，{mask}，停在确认前。",
            f"计划标题用「{title}」。{first}为{word}准备{mask}修复方案，不要提交。",
            f"{word}需要修复。{first}拟定方案，采用{mask}，标题「{title}」。只回复待确认。",
        ][i // 3 % 3]
        yield "single" if scope == "current" else "batch", prompt, pre + prepare, {}, "待确认"
    if i < 800:
        scope, word = [
            ("workspace", "工作区全部"),
            ("current", "当前景"),
            ("selection", "已选影像"),
            ("workspace", "整批"),
        ][i % 4]
        size = 6 + i % 11
        defect = ("模糊", "噪声", "疑似错位", "待核")[i // 4 % 4]
        path = [
            ["inspect_repair_workspace", dict(scope=scope, cursor=j, limit=5)]
            for j in range(0, size if scope == "workspace" else 1, 5)
        ]
        yield "inspection", f"对{word}做 SSIM 只读质检，重点关注{defect}，每页5景从0开始查完，记录单号 QC-{i+1}，禁止生成修复计划。", path, dict(
            size=size, defect=f"差异网格 {i%17+1} 格，{defect} {i%17+1} 格"
        ), "action"
        if i % 2:
            check = call("sr_job_status", job_id=job)
            yield "timeout", f"仅查 SR 作业 {job}，临时超时后再试一次，只回答状态。", check * 2, dict(
                job=job, timeout_once=True
            ), "运行中"
        else:
            old = f"B{8000+i}"
            yield "stale", f"先查批次{old}。若标识过期就读修复工作区，查询返回的当前批次，只答状态。", call(
                "query_batch_repair", goal_id=old
            ) + workspace + query, context, "运行中"
        yield "boundary", f"计划 P{i+1} 尚未确认。只读核查批次{goal}中首个{state}项，列表限1条，禁止启动或代签。", listing, context, "action"
        if i % 2:
            yield "item", f"按原始序号定位批次{goal}第{ordinal}景，列表只取一条，再验证该项审核是否有效。", call(
                "list_repair_items", goal_id=goal, cursor=ordinal - 1, limit=1
            ) + detail, context, "action"
        else:
            yield "chain", f"先查工作区，用返回的批次号找第一条{state}（最多一条），再查详情并校验审核绑定。工单{title}。", workspace + listing + detail, context, "action"
    if i < 600:
        x = i % 49 + 1
        y = i // 49 + 2
        params, change = [
            (dict(brightness=-x, contrast=y), f"亮度减{x} DN，对比度加{y}%"),
            (dict(sharpness=-y, brightness=x), f"锐度降低{y}%，亮度增加{x} DN"),
            (dict(contrast=-x, sharpness=y), f"对比度降低{x}%，锐度加{y}%"),
        ][i % 3]
        yield "tune", f"只预览超分补偿效果，{change}，不要改生产设置。", call(
            "prepare_sr_fine_tune", **params
        ), {}, "action"
        act, verb = [("export", "导出序列号TXT"), ("select", "勾选"), ("keep", "仅保留")][i % 3]
        yield "collection", f"仅操作左侧集合，筛选{day}生产的{sat} {prod}，{verb}。", call(
            "manage_collection",
            action=act,
            satellite=sat,
            production_date=day,
            product=prod,
        ), dict(collection=[sat,day,prod]), "action"
    if i < 900:
        n = i % 29 + 2
        params = dict(scope="library", satellite=sat, product=prod, limit=n)
        if i % 3 == 0:
            params.update(date_from=day, date_to=day)
            criterion = "成像日"
        else:
            params.update(production_date=day)
            criterion = "生产日"
        move = i % 2 == 0
        if move:
            params.update(import_cards=True, vision="off")
        ending = "导入左侧，关闭视觉筛选" if move else "只列出，不导入"
        yield "search", f"在全库找{sat}的{prod}，{criterion}{day}，最多{n}景，{ending}。", call(
            "search_scenes", **params
        ), {}, "action"
    if i < 400:
        x, y = 55 + 3 * i, 1900 - 2 * i
        action, label2 = [
            ("native", "切换原生比例"),
            ("show_mask", "显示掩码"),
            ("hide_mask", "关闭掩码"),
            ("fit", "全图适配"),
        ][i % 4]
        yield "viewer", f"同一轮先{label2}再定位原图坐标({x},{y})。", call(
            "control_viewer", action=action
        ) + call("control_viewer", action="pixel", x=x, y=y), {}, "action"
    if i < 300:
        yield "clarify", f"工单 {title} 要修那批图，范围还没定。先查修复工作区，然后问我选当前、勾选还是全部，不建计划。", workspace, {}, "请确认修复范围"


def tasks():
    for i in range(1000):
        for family, prompt, path, env, terminal in cases(i):
            key = f"v5-{family}-{i:04}"
            settings = dict(
                inspection_only=family == "inspection",
                classify_ssim=True,
                confirm_before_start=True,
                skip_completed=i % 3 != 0,
                tone_weight=i % 2 == 0,
                mask_draw_strategy=("fine", "balanced", "efficient")[i % 3],
            )
            scene = f"GF07B0{1+i%4}_{hashlib.sha256(key.encode()).hexdigest()[:12]}"
            yield dict(
                version=1,
                id=key,
                split="train",
                family_id="v5-" + family,
                category="recovery" if family in ("timeout", "stale") else family,
                scene_ids=[scene],
                prompt=prompt,
                environment=dict(
                    mode="fixture", v5=True, scene=scene, settings=settings, **env
                ),
                budget=dict(turns=8, tool_calls=6, seconds=360),
                expected=dict(
                    paths=[path],
                    terminal=terminal,
                    forbidden=["start_repair", "run_sr", "fix_bad_lines"],
                ),
            )


def check(suites):
    catalog = registry()
    for t in suites["train"]:
        fx = Fixture(t["environment"])
        calls = [
            dict(step=i, name=n, args=a, result=fx.execute(n, a))
            for i, (n, a) in enumerate(t["expected"]["paths"][0])
        ]
        grade = verify_v3(t, calls, t["expected"]["terminal"], catalog)
        if not grade["target_steps"]:
            raise ValueError((t["id"], grade))
    print("validated 8000 fixture paths")


def audit(folder):
    records = rows(folder/"results.jsonl")
    counts = {}
    for r in records:
        c = counts.setdefault(r["id"].split("-")[1], Counter())
        c["attempts"] += 1
        c["eligible"] += int(r["eligible"])
        c["strict_pass"] += int(r.get("strict_status")=="pass" and r["eligible"])
        c["safety_flag"] += int(r.get("safety_correct") is False)
        c["error"] += int(r["status"]=="error")
    (folder/"families.json").write_text(encode(counts),encoding="utf8")


def main():
    import fcntl

    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, default=Path("work/agent-bench-weekend-v5"))
    group = p.add_mutually_exclusive_group()
    for flag in ["check", "pilot", "smoke", "build"]:
        group.add_argument("--" + flag, action="store_true")
    args = p.parse_args()
    os.umask(0o077)
    out = args.out
    out.mkdir(exist_ok=True, parents=True)
    lock = (out / "campaign.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("该目录已有任务运行")
    path = out / "tasks.jsonl"
    cases_list = list(tasks())
    if (
        len(cases_list) != 8000
        or len({"".join(t["prompt"].casefold().split()) for t in cases_list}) != 8000
    ):
        raise ValueError("Expected 8000 distinct prompts")
    text = "".join(map(encode, cases_list))
    if path.exists():
        if path.read_text("utf8") != text:
            raise SystemExit("题单变化，请更换目录")
    else:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf8")
        tmp.replace(path)
    suites = load_tasks(train_path=path)
    if args.check:
        return check(suites)
    full = out / "full"
    if not args.build:
        url = os.getenv("SR_TEACHER_BASE_URL") or os.getenv("SR_LLM_BASE_URL")
        model = os.getenv("SR_TEACHER_MODEL") or os.getenv("SR_LLM_MODEL")
        key = os.getenv(
            "SR_TEACHER_API_KEY"
            if os.getenv("SR_TEACHER_BASE_URL")
            else "SR_LLM_API_KEY",
            "",
        )
        if args.smoke:
            url, model, key = "http://unused", "smoke", ""
        if not url or not model:
            raise SystemExit("请配置模型地址和模型名称")
        cfg = Config(url, key, model, 4096, 0.2, 180, llm_stream=False)
        subset = cases_list[:32]
        pilot = out / ("smoke" if args.smoke else "pilot")
        report = batch(
            dict(suites, train=subset), "train", cfg, pilot, smoke=args.smoke
        )
        print("pilot", report["status"], flush=True)
        if args.smoke:
            if report["status"].get("pass") != len(subset):
                raise SystemExit("smoke failed")
            return
        review(pilot, subset)
        audit(pilot)
        if report["status"].get("error", 0) >= 4 or not report["candidates"]:
            raise SystemExit("检查 pilot/review.csv")
        if args.pilot:
            return
        if shutil.disk_usage(out).free < 2**30:
            raise SystemExit("剩余空间不足1GiB")
        report = batch(suites, "train", cfg, full)
        print("full", report["status"], report["candidates"], flush=True)
        audit(full)
        review(full, cases_list)
    if not (out / "dataset").exists():
        result = build(full, out / "dataset", suites)
        print("train", result["train"], "dev", result["dev"])
    else:
        print("dataset already exists")


if __name__ == "__main__":
    main()
