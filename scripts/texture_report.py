"""Render measured native-pixel comparisons and aggregate ablation tables."""

import csv
from PIL import Image, ImageDraw, ImageFont
import numpy as np
from scripts.bench_texture import ROOT, KEYS, cases, fixture, ft
from backend.services.block_spectrum import DOG, spectrum


def render(name, case, rows):
    sample, clean = fixture(*case[1:])
    src = sample[0]
    params = [{k: int(r[k]) for k in KEYS} for r in rows]
    images = [
        clean,
        src,
        ft.adjust(*sample, params[0]),
        ft.adjust(*sample, dict(params[4], contrast=0, sharpness=0)),
        ft.adjust(*sample, params[4]),
        ft.adjust(*sample, params[5]),
    ]
    page = Image.new("RGB", (1200, 1010), "#111925")
    draw = ImageDraw.Draw(page)
    font = ImageFont.truetype("arial.ttf", 18)

    def label(x, y, text, color="white"):
        draw.text((x, y), text, font=font, fill=color)

    def crop(x):
        return x[78:158, 210:338]

    label(
        10,
        8,
        f"{name.upper()}    /    DN 960 - 1080    /    3x nearest    /    upper boundary at row 18",
    )
    for i, (x, title) in enumerate(
        zip(images, ["Clean", "Input", "V0", "B only", "V4", "Oracle"])
    ):
        l, t = 10 + 400 * (i % 3), 42 + 278 * (i // 3)
        err = abs(x.astype(float) - clean)
        label(l, t, f"{title}     MAE {err[sample[1]==7].mean():.3f} DN")
        tile = Image.fromarray(
            np.clip((crop(x).astype(float) - 960) * 255 / 120, 0, 255).astype("uint8")
        )
        page.paste(tile.resize((384, 240), 0), (l, t + 24))
    for i in range(3):
        j = [1, 2, 4][i]
        err = abs(crop(images[j]).astype(float) - crop(clean))
        tile = np.clip(err[:, :, None] * [32, 12, 4], 0, 255).astype("uint8")
        label(10 + 400 * i, 605, ["Input", "V0", "V4"][i] + "   |error|    0 - 8 DN")
        page.paste(
            Image.fromarray(tile[:44]).resize((384, 132), 0), (10 + 400 * i, 630)
        )
    label(10, 780, "Row mean DN    /    boundary at dashed line")
    label(660, 780, "DoG RMS (DN)    /    fine to coarse")
    idx = [0, 1, 2, 4]
    lines = [crop(images[i]).mean(1) for i in idx]
    bands = [
        np.sqrt((DOG**2) @ spectrum(images[i][98:190, 98:670].astype(float)))
        for i in idx
    ]
    lo, hi = np.min(lines) - 1, np.max(lines) + 1
    label(10, 810, f"{hi:.0f}")
    label(10, 942, f"{lo:.0f}")
    for y in range(820, 961, 10):
        draw.line((190, y, 190, y + 4), fill="gray")
    for i, (curve, bar, color, title) in enumerate(
        zip(
            lines,
            bands,
            ["#f2f2fa", "#ff9159", "#b689fa", "#42deb2"],
            ["Clean", "Input", "V0", "V4"],
        )
    ):
        label(170 + 210 * i, 978, title, color)
        draw.line(
            [
                (60 + 7.2 * j, 960 - 140 * (v - lo) / (hi - lo))
                for j, v in enumerate(curve)
            ],
            fill=color,
            width=2,
        )
        for j, v in enumerate(bar):
            x = 675 + 130 * j + i * 26
            draw.rectangle((x, 960 - 140 * v / np.max(bands), x + 20, 960), fill=color)
    label(660, 810, f"{np.max(bands):.1f}")
    page.save(ROOT / (name + ".png"))


def summarize():
    with (ROOT / "results.csv").open() as f:
        rows = list(csv.DictReader(f))
    data = list(cases())
    assert len(rows) == 6 * len(data)
    for i, case in enumerate(data):
        group, g, s, b, phase, k, seed = case
        if phase or seed == 91:
            continue
        name = {
            ("contrast", 0.8, 0, 0, ""): "contrast",
            ("blur", 1, -0.35, 0, ""): "blur",
            ("sharp", 1, 0.35, 0, ""): "sharp",
            ("mix1", 0.8, -0.35, 120, ""): "joint",
            ("complex", 0.8, 0.35, 120, "glints"): "glints",
        }.get((group, g, s, b, k))
        if name:
            render(name, case, rows[6 * i : 6 * i + 6])
    out = [
        "# 实测分组明细",
        "",
        "MAE 单位为 DN，耗时为毫秒。η 以组均值计算，分母小于 0.01 DN 时略去。",
        "",
    ]
    groups = list(dict.fromkeys(x[0] for x in data)) + [
        "single",
        "mixed",
        "controls",
        "nonland",
    ]
    for group in groups:

        def match(c):
            return {
                "single": c[0] in ("contrast", "blur", "sharp"),
                "mixed": c[0].startswith("mix"),
                "controls": c[0] in ("clean", "control"),
                "nonland": c[0] == "complex" and c[5] != "land",
            }.get(group, c[0] == group)

        subset = [r for r in rows if match((r["group"], 0, 0, 0, 0, r["kind"]))]

        def col(k):
            return np.array([float(r[k]) for r in subset]).reshape(-1, 6)

        mae = col("mae").mean(0)
        ms = col("ms").mean(0)
        changes = (sum(abs(col(k)) for k in KEYS) > 0).sum(0)
        eta = (
            (mae[0] - mae) / (mae[0] - mae[-1]) * 100
            if mae[0] - mae[-1] > 0.01
            else np.full(6, np.nan)
        )
        print(
            group,
            len(subset) // 6,
            mae.round(4),
            round(eta[4], 2),
            changes,
            round(ms[4]),
            sum(col("mae")[:, 4] > col("mae")[:, 0] + 0.001),
        )
        out += [
            f"## {group} · {len(subset)//6} 例",
            "",
            "|版本|MAE|η %|平均耗时|非零建议数|",
            "|---|---:|---:|---:|---:|",
        ]
        for i, r in enumerate(subset[:6]):
            out.append(
                f"|{r['version']}|{mae[i]:.4f}|{eta[i]:.1f}|{ms[i]:.1f}|{changes[i]}|".replace(
                    "nan", "—"
                )
            )
        out.append("")
    (ROOT / "groups.md").write_text("\n".join(out), encoding="utf8")
    for r in rows[4 : 6 * 28 : 6]:
        if r["delta"] == "0" or r["group"] == "mix1" and r["delta"] == "120":
            j = rows.index(r)
            print(
                r["gain"],
                r["detail"],
                r["delta"],
                *(r[k] for k in KEYS),
                *[round(float(rows[j + i]["mae"]), 4) for i in (-4, 0, 1)],
            )
    print(
        [
            np.mean([float(r[k]) for r in rows[4::6]])
            for k in ["sample_ms", "search_ms", "validation_ms", "ms"]
        ]
    )


if __name__ == "__main__":
    summarize()

if __name__ == "__main__":
    with (ROOT / "results.csv").open() as stream:
        records = list(csv.DictReader(stream))

    def params(r):
        return "/".join(r[k] for k in ("brightness", "sharpness", "contrast"))

    table = [
        "# 固定样本与参数对照",
        "",
        "参数顺序 B/S/C，误差单位 DN。改善率为相对 V0 的 MAE 降幅。",
        "",
        "|倍率 / 细节 / 亮度|V0|V4|Oracle|原始 MAE|V0 MAE|V4 MAE|Oracle MAE|改善率|V4 ms|",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for i in range(0, 28 * 6, 6):
        old, new, oracle = records[i], records[i + 4], records[i + 5]
        e, n, o = (float(r["mae"]) for r in (old, new, oracle))
        change = f"{100*(1-n/e):.1f}%" if e else "—"
        table.append(
            f"|{new['gain']} / {new['detail']} / {new['delta']}|{params(old)}|{params(new)}|{params(oracle)}|{float(new['raw']):.4f}|{e:.4f}|{n:.4f}|{o:.4f}|{change}|{float(new['ms']):.1f}|"
        )
    (ROOT / "cases.md").write_text("\n".join(table) + "\n", encoding="utf8")
    sample, a = fixture(1, -0.35)
    print(
        "S only",
        min(
            (
                abs(
                    ft.adjust(*sample, dict(brightness=0, contrast=0, sharpness=s)) - a
                )[sample[1] == 7].mean(),
                s,
            )
            for s in range(-100, 101)
        ),
    )
