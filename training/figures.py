"""Offline figures, one 16:9 canvas per page."""
from collections import Counter

import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager

from matplotlib.colors import LinearSegmentedColormap

TEAL = "#0AAE9C"
BLUE = "#5087EA"
GOLD = "#E9A443"
RED = "#EE6A63"


def configure(theme, font):
    if font:
        font_manager.fontManager.addfont(str(font))
        name = font_manager.FontProperties(fname=str(font)).get_name()
    else:
        names = {f.name for f in font_manager.fontManager.ttflist}
        name = next(
            (
                s
                for s in [
                    "Microsoft YaHei",
                    "Noto Sans CJK SC",
                    "Source Han Sans SC",
                    "SimHei",
                    "WenQuanYi Zen Hei",
                ]
                if s in names
            ),
            None,
        )
    if not name:
        raise ValueError("Supply --font pointing to a local Chinese TTF/OTF")
    dark = theme == "dark"
    ink, bg = ("#E3EFFA", "#101C32") if dark else ("#152C46", "#F5F8FA")
    plt.rcParams.update(
        {
            "font.family": [name, "DejaVu Sans"],
            "font.size": 12,
            "text.color": ink,
            "axes.labelcolor": ink,
            "axes.edgecolor": ink,
            "axes.facecolor": bg,
            "figure.facecolor": bg,
            "xtick.color": ink,
            "ytick.color": ink,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.spines.bottom": False,
            "axes.unicode_minus": False,
            "pdf.fonttype": 42,
            "svg.fonttype": "path",
            "axes.formatter.useoffset": False,
        }
    )


def page(title, note):
    fig = plt.figure(figsize=(16, 9))
    from matplotlib.lines import Line2D
    fig.add_artist(Line2D([.055,.105],[.944,.944],transform=fig.transFigure,color=TEAL,lw=4))
    fig.text(.055, .855, title[:53], weight="bold", fontsize=26)
    fig.text(.055, .805, note[:110], fontsize=13, alpha=.88)
    return fig


def bars(ax, labels, values, color=TEAL):
    y = np.arange(len(labels))
    b = ax.barh(y, values, color=color, height=0.62)
    ax.set_yticks(y, labels, fontsize=10 if len(labels) > 12 else 12)
    ax.invert_yaxis()
    ax.bar_label(b, padding=5, fontsize=10)
    ax.set_xlim(0, max(1, max(values, default=0)) * 1.21)
    ax.set_xticks([])


def matrix(ax, values, x, y, delta=False, decimals=0):
    data = np.array(values, dtype=float)
    high = max(0.001, np.nanmax(np.abs(data)))
    colors = (
        ["#CC514E", "#EFF3F6", "#008D80"]
        if delta
        else ["#E8F1F5", "#57C1B2", "#064C64"]
    )
    # Use vector cells instead of embedding a raster in the SVG.
    ax.pcolormesh(
        np.arange(len(x) + 1) - 0.5,
        np.arange(len(y) + 1) - 0.5,
        data,
        cmap=LinearSegmentedColormap.from_list("sr", colors),
        shading="flat",
        vmin=-high if delta else 0,
        vmax=high,
    )
    ax.invert_yaxis()
    ax.set_xticks(
        range(len(x)),
        x,
        rotation=30 if len(x) > 7 else 0,
        ha="right" if len(x) > 7 else "center",
        fontsize=9,
    )
    ax.set_yticks(range(len(y)), y, fontsize=max(6, min(11, 280 / len(y))))
    if data.size < 320:
        for (i, j), v in np.ndenumerate(data):
            if np.isfinite(v):
                ax.text(
                    j,
                    i,
                    f"{v:.{decimals}f}",
                    ha="center",
                    va="center",
                    color="white" if abs(v) > high * 0.58 else "#17364A",
                    fontsize=10,
                )


def graph(data, kind):
    import networkx as nx

    g = nx.DiGraph()
    for r in data:
        if r["kind"] != kind:
            continue
        a, b = r["origin"], r["destination"]
        g.add_edge(a, b, weight=g.get_edge_data(a, b, {}).get("weight", 0) + r["count"])
    if not g:
        return
    fig = page(
        "工具调用路径  /  " + ("预期" if kind == "planned" else "实际归档"),
        "节点面积表示进入次数，连线宽度表示转移频次。START 代表第一次调用，自环包含分页与重试。",
    )
    ax = fig.add_axes([0.04, 0.08, 0.57, 0.69])
    pos = nx.circular_layout(g)
    size = [
        600
        + 1800
        * np.sqrt(g.in_degree(n, weight="weight") / max(1, g.size(weight="weight")))
        for n in g
    ]
    colors = [
        GOLD
        if n == "START"
        else BLUE
        if n.startswith(("get", "query", "list"))
        else TEAL
        for n in g
    ]
    nx.draw_networkx_nodes(g, pos, node_size=size, node_color=colors, ax=ax)
    nx.draw_networkx_edges(
        g,
        pos,
        node_size=size,
        edge_color=BLUE,
        alpha=0.48,
        connectionstyle="arc3,rad=.13",
        arrowsize=16,
        width=[
            0.6 + 5 * np.sqrt(d["weight"] / g.size(weight="weight"))
            for a, b, d in g.edges(data=True)
        ],
        ax=ax,
    )
    for j, n in enumerate(g):
        ax.text(
            *pos[n],
            str(j + 1),
            ha="center",
            va="center",
            weight="bold",
            color="white",
            fontsize=11,
        )
        fig.text(0.635, 0.73 - 0.59 * j / len(g), f"{j+1:02}    {n}", fontsize=11)
        fig.text(
            0.94,
            0.73 - 0.59 * j / len(g),
            str(g.in_degree(n, weight="weight") or "—"),
            ha="right",
            fontsize=11,
            color=TEAL,
        )
    ax.set_xlim(-1.22, 1.22)
    ax.set_ylim(-1.22, 1.22)
    ax.axis("off")
    yield "network_" + kind, fig


def figures(t):
    if t["inference"]:
        from .single_trace import charts

        yield from charts(t)
    for source in sorted({r["source"] for r in t["families"]}):
        group = [r for r in t["families"] if r["source"] == source]
        group.sort(key=lambda r: r["tasks"], reverse=True)
        for offset in range(0, len(group), 24):
            yield from family_pages(group, source, offset)
    yield from other_pages(t)


def family_pages(group, source, offset):
    fig = page("任务构成  /  " + source, "原始题单 · 使用第一条标准路径统计。多调用包含同轮联合操作，不代表多轮用户对话。")
    for i, part in enumerate(
        (group[offset : offset + 12], group[offset + 12 : offset + 24])
    ):
        if part:
            bars(
                fig.add_axes([0.17 + 0.47 * i, 0.13, 0.30, 0.59]),
                [r["family"] for r in part],
                [r["tasks"] for r in part],
                TEAL if not i else BLUE,
            )
    fig.text(
        0.055,
        0.745,
        f'{sum(r["tasks"] for r in group):,} 道题     /     {len(group)} 个任务族     /     {sum(r["multi_call"] for r in group):,} 道多调用任务',
        weight="bold",
    )
    yield "families", fig


def other_pages(t):
    if t["coverage"]:
        fig = page("从题单到训练候选", "每条横线对应一个评分版本。灰色为题单总数，蓝色为有记录的独立任务，绿色为可用任务。")
        ax = fig.add_axes([0.24, 0.15, 0.65, 0.59])
        for j, r in enumerate(t["coverage"]):
            for k, c in [
                ("planned", "#9BABC1"),
                ("observed", BLUE),
                ("eligible", TEAL),
            ]:
                ax.barh(j, r[k], color=c, height=0.45)
            ax.text(
                r["planned"] * 1.02,
                j,
                f'{r["eligible"]:,}  /  {r["pct"]:.1f}%',
                va="center",
            )
        ax.set_yticks(
            range(j + 1),
            [r["source"] + " · " + r["stage"] for r in t["coverage"]],
            fontsize=10,
        )
        ax.invert_yaxis()
        ax.set_xlim(0, max(r["planned"] for r in t["coverage"]) * 1.24)
        yield "coverage", fig
    for kind in ("planned", "observed"):
        yield from graph(t["edges"], kind)
    if t["failure"]:
        counts = Counter()
        for r in t["failure"]:
            counts[r["reason"]] += r["count"]
        fig = page("原始轨迹的失败与复核原因", "按原因出现次数排序，同一条记录可能包含多项原因。")
        bars(
            fig.add_axes([0.27, 0.14, 0.63, 0.59]),
            *zip(*counts.most_common(14)),
            color=RED,
        )
        yield "failure", fig
    for start in range(0, len(t["splits"]), 18):
        group = t["splits"][start : start + 18]
        fig = page("联合数据集  /  任务与监督样本", "按任务族展示。左侧为原始任务规模，右侧为各分区实际产出的样本。")
        matrix(
            fig.add_axes([0.21, 0.14, 0.73, 0.60]),
            [[r[k] for k in list(r)[1:]] for r in group],
            ["原始题数", "训练任务", "验证任务", "留出任务", "训练样本", "验证样本", "留出样本"],
            [r["family"] for r in group],
        )
        yield "split", fig
    if t["token_length"]:
        fig = page("编码长度与有效监督", "来自真实模板编码。仅统计编码成功的样本，包含超过训练上限的记录。")
        for j, (k, title) in enumerate(
            [("length", "输入序列 Token"), ("labels", "有效监督 Token")]
        ):
            ax = fig.add_axes([0.09 + j * 0.47, 0.16, 0.38, 0.53])
            vals = [r[k] for r in t["token_length"] if r["length"]]
            if vals:
                ax.hist(vals, bins=32, color=[BLUE, TEAL][j])
                ax.set_title(f"{title}    P95 {np.percentile(vals,95):.0f}")
        yield "tokens", fig
    if t["masks"]:
        fig = page("工具决策监督的实际位置", "灰色为屏蔽区间，绿色为非 -100 且权重大于 0 的标签。每个工具展示一个通过审计的样本。")
        ax = fig.add_axes([0.25, 0.15, 0.65, 0.60])
        for j, r in enumerate(t["masks"]):
            ax.barh(j, r["length"], height=0.58, color="#A8B9CC")
            for a, b in r["spans"]:
                ax.barh(j, b - a, left=a, height=0.58, color=TEAL)
        ax.set_yticks(range(j + 1), [r["tool"] for r in t["masks"]], fontsize=10)
        ax.set_xlabel("Token position")
        yield "supervision", fig
    for exp in sorted(
        {r["experiment"] for r in t["history"] + t["gpu"] + t["benchmark"]}
    ):

        def subset(k):
            return [r for r in t[k] if r["experiment"] == exp]

        for tab, keys, x in [
            (
                "history",
                [
                    "loss",
                    "eval_loss",
                    "learning_rate",
                    "grad_norm",
                    "train_tokens_per_second",
                    "epoch",
                ],
                "step",
            ),
            ("gpu", ["memory_mib", "util_pct", "temp_c", "watts"], "unix"),
        ]:
            data = subset(tab)
            if not data:
                continue
            valid = [
                k
                for k in keys
                if any(isinstance(r.get(k), (float, int)) and x in r for r in data)
            ]
            if not valid:
                continue
            fig = page(
                ("训练过程" if tab == "history" else "GPU 资源采样") + "  /  " + exp,
                "横轴为训练步数，竖线为已保存检查点。"
                if tab == "history"
                else "横轴为首次采样后分钟数。指标来自整张设备，包含同卡其他进程。",
            )
            n = (len(valid) + 1) // 2
            for j, k in enumerate(valid):
                ax = fig.add_axes(
                    [
                        0.095 + 0.455 * (j % 2),
                        0.145 + 0.64 * (n - 1 - j // 2) / n,
                        0.355,
                        0.43 / n,
                    ]
                )
                for z, dev in enumerate(sorted({r.get("gpu", -1) for r in data})):
                    values = [
                        (r[x] if tab == "history" else (r[x] - data[0][x]) / 60, r[k])
                        for r in data
                        if r.get("gpu", -1) == dev
                        and isinstance(r.get(k), (float, int))
                        and x in r
                    ]
                    if values:
                        ax.plot(
                            *zip(*values),
                            color=[TEAL, BLUE, GOLD, RED][z % 4],
                            marker=".",
                            ms=3,
                            label="GPU " + str(dev),
                        )
                if tab == "gpu" and j == 0:
                    ax.legend(fontsize=8, ncol=4)
                if tab == "history":
                    for ck in subset("checkpoints"):
                        ax.axvline(ck["step"], ls=":", alpha=0.4, color=GOLD)
                ax.set_title(k, fontsize=12)
                ax.grid(alpha=0.18)
            yield tab, fig
        bench = subset("benchmark")
        if not bench:
            continue
        tag = "脚本自测 · 无模型成绩" if bench[0]["smoke"] else "模型实测"
        keys = [
            "pass_all",
            "pass_graded",
            "tool_accuracy",
            "argument_accuracy",
            "recovery",
        ]
        fig = page("固定集表现  /  " + exp, tag + "   ·   单位为 %。空白代表没有可用分母，工具序列与参数准确率分别统计。")
        matrix(
            fig.add_axes([0.18, 0.25, 0.73, 0.39]),
            [[r[k] * 100 if r[k] != None else np.nan for k in keys] for r in bench],
            ["全量通过", "已判定通过", "工具序列", "参数正确", "异常恢复"],
            [r["stage"] for r in bench],
            decimals=1,
        )
        yield "benchmark", fig
        caps = subset("capability")
        if caps:
            fig = page(
                "分能力对照  /  " + exp, tag + "   ·   通过率分母包含未判定任务。改善与退步仅统计明确通过或失败的配对。"
            )
            matrix(
                fig.add_axes([0.2, 0.16, 0.43, 0.56]),
                [[r["base_pct"], r["sft_pct"]] for r in caps],
                ["Base %", "SFT %"],
                [r["category"] + "   n=" + str(r["n"]) for r in caps],
                decimals=1,
            )
            matrix(
                fig.add_axes([0.66, 0.16, 0.25, 0.56]),
                [[r["delta_pp"]] for r in caps],
                ["变化（百分点）"],
                [""] * len(caps),
                True,
                1,
            )
            yield "capability", fig
        conf = subset("confusion")
        names = sorted({r[k] for r in conf for k in ("expected", "actual")})
        mats = {}
        for stage in ("baseline", "finetuned"):
            records = [r for r in conf if r["stage"] == stage]
            if not records:
                continue
            a = np.zeros((len(names), len(names)))
            for r in records:
                a[names.index(r["expected"]), names.index(r["actual"])] += r["count"]
            mats[stage] = a
        if len(mats) == 2 and all(
            all(r["available"] for r in subset("cases") if r["stage"] == s)
            for s in mats
        ):
            mats["delta"] = mats["finetuned"] - mats["baseline"]
        for key, m in mats.items():
            fig = page(
                "首次工具选择  /  " + key + "  ·  " + exp,
                tag + "   ·   行为预期，列为实际。仅包含可读取的归档，差值为微调后次数减基座次数。",
            )
            short = [v.replace("_repair", "").replace("workspace", "ws") for v in names]
            matrix(
                fig.add_axes([0.2, 0.23, 0.73, 0.52]), m, short, short, key == "delta"
            )
            yield "confusion_" + key, fig
        cases = sorted(
            subset("paired"), key=lambda r: r["change"] not in ("gain", "regression")
        )
        selected = [r for r in cases if r.get("highlight")]
        if not selected:
            for change in ("gain", "regression", "same", "ungraded"):
                choices = [r for r in cases if r["change"] == change]
                if choices:
                    selected.append(choices[0])
            selected = (selected + [r for r in cases if r not in selected])[:3]
        for item in selected:
            from .single_trace import paired_pages

            yield from paired_pages(item, subset("steps"), subset("cases"), tag)
    for bench, smoke in sorted({(r["benchmark"], r["smoke"]) for r in t["ablation"]}):
        group = [
            r for r in t["ablation"] if (r["benchmark"], r["smoke"]) == (bench, smoke)
        ]
        if len(group) < 2:
            continue
        fig = page(
            "多组实验对照  /  " + bench[:10],
            ("脚本自测 · 无模型成绩" if smoke else "模型实测")
            + "   ·   固定题集，全量通过率。各组配置见 ablation 表，多变量同时变化无法归因。",
        )
        matrix(
            fig.add_axes([0.29, 0.16, 0.59, 0.55]),
            [[r["base_pct"], r["sft_pct"]] for r in group],
            ["Base %", "SFT %"],
            [r["experiment"] + "  " + r.get("strategy", "") for r in group],
            decimals=1,
        )
        yield "ablation", fig
    if t["adapter"]:
        params = Counter()
        for r in t["adapter"]:
            params[r["module"]] += r["params"]
        fig = page(
            "LoRA 参数分布", f"共 {sum(params.values()):,} 个 A / B 矩阵参数，按模块汇总。不含额外保存的完整层。"
        )
        bars(fig.add_axes([0.22, 0.15, 0.64, 0.57]), *zip(*params.most_common()))
        yield "parameters", fig
        layers = sorted({r["layer"] for r in t["adapter"]})
        modules = sorted({r["module"] for r in t["adapter"]})
        agg = Counter()
        for r in t["adapter"]:
            agg[r["module"], r["layer"]] += r["norm"] ** 2
        fig = page("LoRA 参数更新强度", "颜色表示按层与模块聚合的 ΔW Frobenius 范数。空白表示无对应参数，−1 表示无法定位层号。")
        matrix(
            fig.add_axes([0.19, 0.15, 0.74, 0.57]),
            [
                [np.sqrt(agg[m, k]) if (m, k) in agg else np.nan for k in layers]
                for m in modules
            ],
            layers,
            modules,
            decimals=3,
        )
        yield "adapter", fig
        fig = page("低秩更新奇异值谱", "按模块展示各层奇异值的中位数，横轴为序号。")
        ax = fig.add_axes([0.10, 0.16, 0.78, 0.55])
        for m in modules:
            ax.plot(
                np.median(
                    [r["spectrum"] for r in t["adapter"] if r["module"] == m], axis=0
                ),
                label=m,
            )
        ax.legend(fontsize=9, ncol=3)
        yield "spectrum", fig
