"""Native DN fixtures shared by regression tests and offline experiments."""

import numpy as np
from scipy.ndimage import gaussian_filter
from scripts.bench_block_tuning import scene

MIX = [(g, s) for g in (0.8, 1.2) for s in (-0.35, 0.35)]
SINGLE = [(g, 0) for g in (0.9, 0.8, 0.7, 1.1, 1.2)] + [
    (1, s) for s in (-0.15, -0.25, -0.35, -0.5, 0.15, 0.35)
]


def fixture(g=1, s=0, b=0, phase=0, kind="", seed=6):
    (_, f, m), a = scene(phase=phase, kind=kind, trend=kind == "trend")
    rng = np.random.default_rng(seed)
    if kind in ("random", "calm", "waves", "grain"):
        y, x = np.indices(a.shape)
        z = rng.normal(size=a.shape)
        wave = 20 * np.sin((x + y * 0.7) / 6) if kind == "waves" else 0
        a = np.rint(
            1000
            + wave
            + gaussian_filter(z, 2) * 60
            + z * dict(calm=1, grain=30).get(kind, 6)
        ).astype(int)
    elif seed != 6:
        a += rng.integers(-12,13,a.shape)-np.random.default_rng(6).integers(-12,13,a.shape)
    if kind == "glints":
        y,x = np.indices(a.shape)
        a += np.rint(18*np.sin((x+y)/8)).astype(int)
        a[::19,::17] += 400
    mask = f == 7
    pivot = a[mask].mean()
    d = a - sum(np.roll(a, i, j) for i in (-1, 1) for j in (0, 1)) / 4
    v = a + s * d
    if kind == "gauss":
        v = gaussian_filter(a.astype(float), s)
    if kind == "usm":
        v = a + s * (a - gaussian_filter(a.astype(float), 1))
    if kind == "extra":
        v += rng.normal(0, 5, a.shape)
    p = a.copy()
    p[mask] = np.rint(pivot + g * (v[mask] - pivot)) + b
    return (p.clip(0, 4095).astype("uint16"), f, dict(m, pivot=p[mask].mean())), a
