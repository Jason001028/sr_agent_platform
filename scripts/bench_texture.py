"""Run python -m scripts.bench_texture from the repository root."""

import csv
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path
from time import perf_counter

import numpy as np
from scipy.ndimage import gaussian_filter
from backend.services import block_tuning as bt, fine_tune as ft
from backend.services.block_spectrum import search
from scripts.texture_cases import fixture, MIX, SINGLE
from scripts.texture_legacy import sequential

ROOT = Path("docs/planning/texture")
KEYS = ("brightness", "contrast", "sharpness")


def original_score(train):
    # Match stage one's row spread and median absolute four-neighbour detail.
    a, refs = train[len(train) // 2]
    target = np.mean([bt.texture(r)[:2] for r in refs], axis=0)
    a = a[:32, :48]

    def lap(x):
        return (
            x[..., 1:-1, 1:-1]
            - (
                x[..., 2:, 1:-1]
                + x[..., :-2, 1:-1]
                + x[..., 1:-1, 2:]
                + x[..., 1:-1, :-2]
            )
            / 4
        )

    detail = lap(a)

    def score(pairs):
        c, s = pairs.T[:, :, None, None]
        x = (a[1:-1, 1:-1] + s * detail / 100) * (1 + c / 100)
        m = x[:, 1:-1, 1:-1]
        spread = np.diff(
            np.percentile(
                m - np.median(m, axis=2, keepdims=True), [10, 90], axis=(1, 2)
            ),
            axis=0,
        )[0]
        high = np.median(abs(lap(x)), axis=(1, 2))
        return abs(np.log((np.stack([spread, high], axis=1) + 1) / (target + 1))).sum(1)

    return score


def oracle(sample, a, options):
    p, f, m = sample
    mask = f == 7
    x = p[mask].astype(float)
    y = a[mask]
    detail = ft.sharpen_detail(p, f, mask)

    def fit(c, s, step):
        pred = m["pivot"] + (x[::step] - m["pivot"] + s * detail[::step] / 100) * (
            1 + c / 100
        )
        b = round(float(np.median(y[::step] - pred)))
        return abs(np.rint(pred + b).clip(0, 4095) - y[::step]).mean(), b

    def score(pairs):
        return [fit(c, s, 29)[0] for c, s in pairs]

    pairs, _ = search(score, (0, 0), lambda: None)
    choices = [
        (abs(ft.adjust(*sample, q)[mask] - y).mean(), tuple(q[k] for k in KEYS))
        for q in options
    ]
    for c, s in pairs:
        for i in range(max(-100, c - 2), min(101, c + 3)):
            for j in range(max(-100, s - 2), min(101, s + 3)):
                err, b = fit(i, j, 1)
                choices.append((err, (b, i, j)))
    return dict(zip(KEYS, min(choices,key=lambda item:(item[0],sum(map(abs,item[1]))))[1]))


def features(a):
    x = a[96:192, 96:672].astype(float)
    g, h = (gaussian_filter(x, i) for i in (1, 3))
    return np.array(
        [
            x.std(),
            np.mean(np.diff(x) ** 2),
            np.mean((g - h) ** 2),
            np.mean((x - g) ** 2),
            np.median(abs(x - g)),
        ]
    )


def measure(case):
    group, g, s, b, phase, kind, seed = case
    sample, a = fixture(*case[1:])
    p, f, m = sample
    mask = f == 7
    ref = features(a)
    options, rows = [], []
    for i in range(6):
        start = perf_counter()
        stats = {}
        if i == 5:
            q = oracle(sample, a, options)
        else:
            kw = [
                dict(sequential=partial(sequential, unlocked=False)),
                dict(sequential=partial(sequential, unlocked=True)),
                dict(legacy=original_score),
                dict(fine=False),
                {},
            ][i]
            r = bt._suggest(sample, bt.ZERO, **kw)
            q, stats = r["recommended"], r["quality"]
            options.append(q)
        ms = (perf_counter() - start) * 1000
        out = ft.adjust(*sample, q)
        err = out - a
        assert np.array_equal(out[~mask], p[~mask])
        rel = features(out) / (ref + 1e-9) - 1
        rows.append(
            dict(
                zip(
                    ("group", "gain", "detail", "delta", "phase", "kind", "seed"), case
                ),
                version="Oracle" if i == 5 else "V" + str(i),
                **q,
                mae=abs(err[mask]).mean(),
                raw=abs((p - a)[mask]).mean(),
                rmse=np.sqrt(np.mean(err[mask] ** 2)),
                spread=rel[0],
                gradient=rel[1],
                mid=rel[2],
                high=rel[3],
                noise=rel[4],
                edge=abs(err[[96, 191], 96:672].mean(axis=1)).mean(),
                clips=int(((out[mask] == 4095) & (p[mask] != 4095)).sum()),
                ms=ms,
                sample_ms=stats.get("sample_ms", 0),
                search_ms=stats.get("search_ms", 0),
                validation_ms=stats.get("validation_ms", 0)
            )
        )
    return rows


def cases():
    for phase in range(8):
        for g, s in [(1, 0)] + SINGLE + MIX:
            group = (
                ("clean" if g == 1 else "contrast")
                if not s
                else (
                    ("blur" if s < 0 else "sharp")
                    if g == 1
                    else "mix" + str(MIX.index((g, s)) + 1)
                )
            )
            for b in ([0, 120, 240, -120] if (g, s) in MIX else [0]):
                yield group, g, s, b, phase, "", 6
    for seed in (37, 91):
        for kind in (
            "random",
            "calm",
            "waves",
            "grain",
            "glints",
            "diagonal",
            "spots",
            "trend",
            "land",
        ):
            for g, s in [(1, 0)] + MIX:
                yield "control" if not s else "complex", g, s, (
                    120 if s else 0
                ), 0, kind, seed
    for s in (0.5, 0.8, 1, 1.5, 2):
        yield "gauss", 1, s, 0, 0, "gauss", 6
    for g in (0.5, 0.6, 1.25, 1.5):
        yield "wide", g, 0, 0, 0, "", 6
    for g, s, b, k in [
        (0.8, 0, 120, ""),
        (0.7, 0, 240, ""),
        (1.25, 0, -120, ""),
        (1, -0.15, 120, ""),
        (0.8, -0.15, 240, ""),
        (0.7, -0.25, 120, ""),
        (1.25, 0.35, -120, "usm"),
        (0.8, 0, 120, "extra"),
        (1.2, 0.35, 240, "spots"),
        (0.8, -0.15, 0, ""),
        (1, 0.5, 0, "usm"),
    ]:
        yield "other", g, s, b, 0, k, 6


if __name__ == "__main__":
    ROOT.mkdir(exist_ok=True)
    with ProcessPoolExecutor(6) as pool, (ROOT / "results.csv").open(
        "w", newline=""
    ) as stream:
        for i, rows in enumerate(pool.map(measure, cases())):
            if not i:
                writer = csv.DictWriter(stream, fieldnames=rows[0])
                writer.writeheader()
            writer.writerows(rows)
            stream.flush()
