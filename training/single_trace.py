"""Read completed production runs without opening the application store for writing."""
import json
import sqlite3
from contextlib import closing


def collect(path, run_id, tables):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        run = db.execute(
            "SELECT run_id,model,status,started_at,finished_at FROM agent_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if not run or run["finished_at"] is None:
            raise ValueError("Run missing or still active")
        events = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM trajectory_events WHERE run_id=? ORDER BY seq", (run_id,)
            )
        ]
    if not events:
        raise ValueError("No events recorded")
    start = run["started_at"]
    tables["inference"].append(dict(run))
    ends, usage = {}, {}
    for e in events:
        payload = json.loads(e.pop("payload") or "{}")
        value = payload.get("value")
        e["data"] = (
            value if isinstance(value, dict) and not payload.get("truncated") else {}
        )
        kind = e["event_type"]
        parent = e["parent_event_id"]
        if kind in ("llm_request_end", "tool_execution_end"):
            ends[parent] = e
        if kind == "usage" and e["status"] == "recorded":
            usage[parent] = e["data"]
        tables["events"].append(
            dict(
                seq=e["seq"],
                event_id=e["event_id"],
                parent=parent,
                turn=e["turn"],
                event=kind,
                tool=e["tool_name"],
                status=e["status"],
                offset_s=round(e["created_at"] - start, 4),
                duration_ms=e["duration_ms"],
                bytes=payload.get("bytes"),
                truncated=payload.get("truncated"),
                sha256=payload.get("sha256"),
            )
        )
    for e in events:
        kind = e["event_type"]
        if kind not in ("llm_request_start", "tool_execution_start"):
            continue
        model = kind == "llm_request_start"
        end = ends.get(e["event_id"], {})
        tokens = usage.get(e["event_id"], {})
        meta = end.get("data", {})
        timing = meta.get("stream_timings") or {}
        stamp = e["started_at"] if e["started_at"] is not None else e["created_at"]
        tables["timeline"].append(
            dict(
                step=len(tables["timeline"]) + 1,
                turn=e["turn"],
                kind="model" if model else "tool",
                name="LLM" if model else e["tool_name"] or "tool",
                status=end.get("status", "incomplete"),
                start_s=round(stamp - start, 4),
                duration_ms=end.get("duration_ms"),
                input_tokens=tokens.get("prompt_tokens"),
                output_tokens=tokens.get("completion_tokens"),
                total_tokens=tokens.get("total_tokens"),
                first_answer_s=timing.get("first_answer_seconds"),
                first_tool_s=timing.get("first_tool_seconds"),
                error=meta.get("error_class"),
                event_id=e["event_id"],
                call_id=e["tool_call_id"],
                argument_fields=sorted(e["data"]["arguments"])
                if isinstance(e["data"].get("arguments"), dict)
                else None,
            )
        )


def charts(t):
    import numpy as np
    from matplotlib.patches import FancyBboxPatch
    from .figures import page, BLUE, TEAL, GOLD, RED

    run = t["inference"][0]
    rows = t["timeline"]
    models = [r for r in rows if r["kind"] == "model"]
    elapsed = run["finished_at"] - run["started_at"]
    title = f'{run["model"]}    /    {elapsed:.2f} s    /    {len(models)} 次模型请求    /    {len(rows)-len(models)} 次工具调用    /    {run["status"]}'

    def color(r):
        if r["status"] == "incomplete":
            return GOLD
        if r["status"] != "succeeded":
            return RED
        return BLUE if r["kind"] == "model" else TEAL

    def details(r):
        ms = r["duration_ms"]
        return "—" if ms is None else f"{ms/1000:.2f} s"

    # Keep model/tool attribution within a recorded turn. A row does not imply concurrency.
    groups = []
    for r in rows:
        if not groups or r["kind"] == "model" or groups[-1][0]["turn"] != r["turn"]:
            groups.append([])
        groups[-1].append(r)
    lanes = []
    for group in groups:
        request = group[0] if group[0]["kind"] == "model" else None
        tools = group[1:] if request else group
        for start in range(0, max(len(tools), 1), 3):
            lanes.append((request, tools[start : start + 3], start))
    for offset in range(0, len(lanes), 5):
        fig = page("模型与工具调用拓扑   /   " + run["run_id"][:16], title)
        ax = fig.add_axes([0.05, 0.14, 0.9, 0.60])
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 5)
        ax.axis("off")
        for x, label in ((0.025, "模型请求"), (0.47, "同轮工具调用"), (0.854, "执行返回")):
            ax.text(x, 5.06, label, fontsize=11, weight="bold")
        for j, (request, tools, start) in enumerate(lanes[offset : offset + 5]):
            y = 4.5 - j
            if request:
                c = color(request)
                ax.add_patch(
                    FancyBboxPatch(
                        (0.02, y - 0.30),
                        0.199,
                        0.60,
                        boxstyle="round,pad=.005,rounding_size=.018",
                        fc=c + "18",
                        ec=c,
                    )
                )
                ax.text(
                    0.04,
                    y + 0.05,
                    f'R{request["turn"]}    /    LLM  #{request["step"]:02}',
                    fontsize=12,
                    weight="bold",
                    color=c,
                )
                ax.text(
                    0.04,
                    y - 0.18,
                    details(request) if not start else "同一请求（续）",
                    fontsize=10,
                )
            if not tools:
                ax.text(0.47, y, "无工具调用", va="center", alpha=0.7)
            for k, r in enumerate(tools):
                v = y + ((len(tools) - 1) / 2 - k) * 0.31
                c = color(r)
                if request:
                    ax.annotate(
                        "",
                        xy=(0.36, v),
                        xytext=(0.23, y),
                        arrowprops=dict(arrowstyle="->", color=c, lw=1.5),
                    )
                ax.text(
                    0.37,
                    v,
                    f'{r["step"]:02}    {r["name"][:34]}',
                    ha="left",
                    va="center",
                    color=c,
                    weight="bold",
                    fontsize=11,
                )
                ax.annotate(
                    "",
                    xy=(0.84, v),
                    xytext=(0.73, v),
                    arrowprops=dict(arrowstyle="->", color=c, lw=1.4),
                )
                ax.text(
                    0.85, v, details(r) + "   " + r["status"], va="center", fontsize=9
                )
            ax.axhline(y - 0.5, color="#8199AA", alpha=0.2)
        fig.text(0.055, 0.098, "按轮次和请求起点分组。分支表示同一轮的工具调用，实际执行时间见瀑布图。", fontsize=10)
        yield "topology", fig
    for offset in range(0, max(len(rows), 1), 12):
        group = rows[offset : offset + 12]
        fig = page("推理执行路径   /   " + run["run_id"][:18], title)
        ax = fig.add_axes([0.05, 0.12, 0.9, 0.61])
        ax.set_xlim(0, 4)
        ax.set_ylim(0, 3)
        ax.axis("off")
        if not group:
            ax.text(0.1, 1.6, "本次运行未记录模型或工具起始事件")
        previous = None
        for i, r in enumerate(group):
            line, col = divmod(i, 4)
            x, y = (col if line % 2 == 0 else 3 - col) + 0.5, 2.5 - line
            c = color(r)
            if previous:
                px, py = previous
                dx = np.sign(x - px) * 0.44
                dy = np.sign(y - py) * 0.35
                ax.annotate(
                    "",
                    xy=(x - dx, y - dy),
                    xytext=(px + dx, py + dy),
                    arrowprops=dict(arrowstyle="-|>", color="#8C9EB4", lw=1.7),
                )
            previous = x, y
            ax.add_patch(
                FancyBboxPatch(
                    (x - 0.427, y - 0.33),
                    0.854,
                    0.66,
                    boxstyle="round,pad=0.01,rounding_size=.05",
                    facecolor=c + "17",
                    edgecolor=c,
                    lw=1.5,
                )
            )
            ax.text(
                x - 0.37,
                y + 0.19,
                f'{r["step"]:02}    /    R{r["turn"]}    ·    {r["kind"].upper()}',
                color=c,
                weight="bold",
                fontsize=10,
            )
            name = r["name"]
            ax.text(
                x - 0.37,
                y,
                "\n".join(name[j : j + 24] for j in range(0, min(len(name), 48), 24)),
                va="center",
                fontsize=11,
                weight="bold",
            )
            note = (
                f'{r["total_tokens"]:,} tok'
                if r["total_tokens"] is not None
                else r["status"]
            )
            ax.text(x - 0.37, y - 0.225, details(r) + "    " + note, fontsize=10)
        fig.text(
            0.055, 0.097, "按起始事件排序，箭头表示先后顺序。蓝色为模型，绿色为工具，红色为异常，黄色为记录未闭合。", fontsize=10
        )
        yield "execution", fig
        if not group:
            continue
        fig = page("推理耗时瀑布图", title)
        ax = fig.add_axes([0.28, 0.17, 0.61, 0.56])
        for j, r in enumerate(group):
            sec = (r["duration_ms"] or 0) / 1000
            ax.barh(j, sec, left=r["start_s"], color=color(r), height=0.5)
            ax.text(r["start_s"] + sec, j, "  " + details(r), va="center", fontsize=9)
        ax.set_yticks(
            range(len(group)),
            [f'{r["step"]:02}   {r["name"][:36]}' for r in group],
            fontsize=10,
        )
        ax.invert_yaxis()
        ax.set_xlabel("相对开始时间（秒）")
        ax.set_xlim(
            min(0, min(r["start_s"] for r in group)),
            max(
                elapsed,
                max(r["start_s"] + (r["duration_ms"] or 0) / 1000 for r in group),
                0.01,
            )
            * 1.15,
        )
        ax.grid(axis="x", alpha=0.16)
        yield "waterfall", fig
    if any(r["input_tokens"] is not None for r in models):
        fig = page("模型请求与上下文开销", "每次请求单独统计，空缺为服务未返回用量。输入包含重复上下文，不代表缓存占用。")
        for j, (key, label, c) in enumerate(
            [("input_tokens", "输入 Token", BLUE), ("output_tokens", "输出 Token", TEAL)]
        ):
            ax = fig.add_axes([0.11, 0.49 - j * 0.35, 0.81, 0.22])
            ax.bar(
                range(1, len(models) + 1),
                [r[key] if r[key] is not None else np.nan for r in models],
                color=c,
            )
            ax.set_title(label, loc="left")
            ax.grid(axis="y", alpha=0.16)
            ax.xaxis.get_major_locator().set_params(integer=True)
        yield "context", fig


def paired_pages(item, steps, cases, tag):
    from .figures import page, BLUE, TEAL, GOLD, RED

    stages = ("baseline", "finetuned")
    info = {r["stage"]: r for r in cases if r["id"] == item["id"]}
    paths = [
        [s for s in steps if s["id"] == item["id"] and s["stage"] == stage]
        for stage in stages
    ]

    def difference(i):
        if any(i >= len(path) for path in paths):
            return True
        a, b = paths[0][i], paths[1][i]
        return (a["tool"], a["args"], a["ok"]) != (b["tool"], b["args"], b["ok"])

    n = max(map(len, paths))
    comparable = all(r["available"] for r in info.values())
    first = next((i + 1 for i in range(n) if difference(i)), None)
    note = (
        "归档缺失" if not comparable else f"首次差异在第 {first} 步" if first else "工具、参数与调用成败一致"
    )
    for offset in range(0, max(1, n), 5):
        fig = page(
            "同题决策对照   /   " + item["id"],
            tag
            + "   ·   "
            + item["experiment"]
            + "   /   "
            + item["change"]
            + "   ·   "
            + note,
        )
        fig.text(
            0.055,
            0.745,
            item["prompt"][:55] + ("…" if len(item["prompt"]) > 55 else ""),
            fontsize=13,
        )
        for j, (stage, path) in enumerate(zip(stages, paths)):
            x = 0.055 + 0.466 * j
            c = (BLUE, TEAL)[j]
            r = info[stage]
            fig.text(
                x,
                0.663,
                ("BASE", "SFT")[j] + "     /     " + r["status"],
                color=c,
                fontsize=18,
                weight="bold",
            )
            if not r["available"]:
                fig.text(x, 0.54, "未读取到归档")
                continue
            for i, s in enumerate(path[offset : offset + 5], offset):
                y = 0.57 - 0.092 * (i - offset)
                color = (
                    RED if not s["ok"] else GOLD if comparable and difference(i) else c
                )
                fig.text(
                    x,
                    y,
                    f'{i+1:02}    {s["tool"][:32]}   {"OK" if s["ok"] else "FAIL"}',
                    color=color,
                    fontsize=12,
                    weight="bold",
                )
                args = json.dumps(s["args"], ensure_ascii=False, sort_keys=True)
                fig.text(
                    x,
                    y - 0.035,
                    args[:39] + ("…" if len(args) > 39 else ""),
                    fontsize=9,
                    parse_math=False,
                )
            tok = r["tokens"] if r["tokens"] is not None else "—"
            fig.text(
                x,
                0.106,
                f'调用 {len(path)} 次     /     工具失败 {sum(not s["ok"] for s in path)} 次     /     Token  {tok}',
                fontsize=12,
            )
        yield "trace", fig
