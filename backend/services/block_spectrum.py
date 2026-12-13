"""Frequency matching for rectangular PAN patches in native DN."""

import numpy as np
from scipy.ndimage import binary_dilation
from scipy.fft import dctn

GRID = (
    -100,
    -80,
    -60,
    -50,
    -40,
    -30,
    -20,
    -10,
    -5,
    0,
    5,
    10,
    20,
    30,
    40,
    50,
    60,
    80,
    100,
)


def spectrum(a):
    # Neumann Laplacian eigenvalues for the four-neighbour detail operator.
    # Remove row trends perpendicular to the long axis before measuring energy.
    a = np.where(np.isfinite(a), a, np.nanmedian(a))
    center = np.median(a)
    limit = max(2.0, 10 * np.median(abs(a - center)))
    peaks = abs(a - center) > limit
    if peaks.any():
        a = np.where(binary_dilation(peaks, iterations=2), center, a)
    h, w = a.shape
    y = np.cos(np.pi * np.arange(h) / h)
    x = np.cos(np.pi * np.arange(1, w) / w)
    lam = 1 - (y[:, None] + x) / 2
    power = dctn(a - a.mean(axis=1, keepdims=True), norm="ortho")[:, 1:] ** 2
    return (
        np.bincount(
            np.rint(lam.ravel() * 64).astype(int), weights=power.ravel(), minlength=129
        )
        / a.size
    )


L = np.arange(129) / 64
# Discrete Gaussian heat kernels, sigma in pixels.
DOG = -np.diff(np.exp(-2 * np.square([0, 0.65, 1.4, 3, 7])[:, None] * L), axis=0)
BANDS = np.array(
    [
        L < 0.08,
        (L >= 0.08) & (L < 0.45),
        (L >= 0.45) & (L < 0.95),
        (L >= 0.95) & (L < 1.45),
        L >= 1.45,
    ],
    float,
)


def loss(power, target, fine=True):
    def features(p):
        e = p @ (DOG**2).T
        shape = e / (e.sum(axis=-1, keepdims=True) + 1e-8)
        return np.sqrt(e), shape

    a, p = features(power)
    b, q = features(target)
    dog = np.mean((a - b) ** 2, axis=-1) + np.sum(abs(p - q), axis=-1) ** 2 * np.mean(
        b * b
    )
    if not fine:
        return dog
    # Keep the high end resolved: a single high-pass RMS can hide over-shoot.
    diff = np.sqrt(power @ BANDS.T) - np.sqrt(target @ BANDS.T)
    return np.sum(diff**2, axis=-1) + 0.3 * dog


def windows(strips, meta):
    w, h = meta["region"][2:]
    for vertical, index, core, sides in strips:
        if vertical != (w < h):
            break
        depth = min(92, len(core) - 4, *(len(v) - 4 for v in sides))
        if depth < 8:
            continue
        for start in sorted({2, (len(core) - depth) // 2, len(core) - 2 - depth}):
            a = core[start : start + depth]
            refs = [v[2 : 2 + depth] for v in sides]
            if all(np.isfinite(v).mean() > 0.95 for v in [a] + refs):
                yield index, a, refs


def search(score, seed, checkpoint):
    seen = {}

    def explore(points):
        checkpoint()
        pairs = sorted(
            {(c, s) for c, s in points if max(abs(c), abs(s)) <= 100} - seen.keys()
        )
        if pairs:
            seen.update(zip(pairs, score(np.array(pairs))))
        return sorted(seen, key=seen.get)

    order = explore([(c, s) for c in GRID for s in GRID] + [seed])
    centers = []
    for c, s in order:
        if all(max(abs(c - x), abs(s - y)) >= 15 for x, y in centers):
            centers.append((c, s))
            if len(centers) == 4:
                break
    order = explore(
        (c + i, s + j)
        for c, s in centers
        for i in range(-10, 11, 2)
        for j in range(-10, 11, 2)
    )
    c, s = order[0]
    order = explore((c + i, s + j) for i in range(-3, 4) for j in range(-3, 4))
    # Refine the two simpler models too, even far from the joint optimum.
    for i in (0, 1):
        u = next(k for k in order if k[i] == 0)[1 - i]
        order = explore((0, j) if i == 0 else (j, 0) for j in range(u - 10, u + 11))
    axes = [next(k for k in order if k[i] == 0) for i in (0, 1)]
    return list(dict.fromkeys(order[:3] + axes)), len(order)


def optimize(data, meta, strips, seed, checkpoint, stats, fine=True, legacy=None):
    train, test = [], []
    for index, a, refs in windows(strips(data, meta), meta):
        checkpoint()
        (test if index % 3 == 1 else train).append((a, refs))
    if not train or not test:
        return [], None

    def summarize(rows):
        inside = np.mean([spectrum(a) for a, _ in rows], axis=0)
        outside = np.array([[spectrum(r) for r in refs] for _, refs in rows])
        return inside, outside.mean(axis=(0, 1)), outside

    src, ref, bg = summarize(train)
    _, hold, _ = summarize(test)
    noise = float(loss(bg[:, 0].mean(0), bg[:, 1].mean(0), fine))
    penalty = 0.00035 * ref.sum() + 0.25 * noise if fine else 0

    def cost(pairs):
        c, s = pairs.T
        power = src * ((1 + c[:, None] / 100) * (1 + s[:, None] * L / 100)) ** 2
        return loss(power, ref, fine)

    pairs, count = search(legacy(train) if legacy else cost, seed, checkpoint)
    stats.update(search_count=count, background_loss=noise)

    def amplitude(rows):
        values = np.concatenate(
            [(a - np.nanmedian(a, axis=1, keepdims=True)).ravel() for a in rows]
        )
        q = np.nanpercentile(values, [5, 10, 90, 95])
        return np.array([q[3] - q[0], q[2] - q[1], np.nanmedian(abs(values))])

    target = amplitude([r for _, refs in test for r in refs])
    # Missing dynamic range makes apparent small texture gains unreliable.
    saturation = np.mean([np.mean(a == meta["upper"]) for a, _ in train])
    if fine:
        penalty += saturation * ref.sum()

    def validate(out, params):
        patches = [a for i, a, _ in windows(strips(out, meta), meta) if i % 3 == 1]
        rows = [spectrum(a) for a in patches]
        robust = 0.006 * np.mean((amplitude(patches) - target) ** 2) if fine else 0
        c, s = params["contrast"], params["sharpness"]
        return float(
            robust
            + loss(np.mean(rows, axis=0), hold, fine)
            + penalty * ((c != 0) + (s != 0))
        )

    return pairs, validate
