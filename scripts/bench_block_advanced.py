"""Run from repository root with python -m scripts.bench_block_advanced."""

import csv
import time
import tracemalloc
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter as blur, median_filter

from backend.services import block_advanced as op, fine_tune as ft

ROOT = Path('docs/planning/block-advanced')
ROOT.mkdir(exist_ok=True)
SCALES = [(0.8, 2), (1, 3), (1.5, 4.5), (2, 6), (1.4, 3)]
VARS = ['sc', 'scg', 'scm', 'scd', 'scmd', 'scmdg']
KEYS = dict(b='brightness', s='sharpness', c='contrast', m='midTexture', d='denoise', g='gamma')
ZERO = dict(b=0, s=0, c=0, m=0, d=0, g=100)


def save(name, rows):
    with (ROOT / (name + '.csv')).open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=rows[0])
        w.writeheader()
        w.writerows(rows)


def scene(seed, kind):
    rng = np.random.default_rng(seed)
    y, x = np.indices((48, 128))
    base = 700 + seed * 15
    wave = 17 * np.sin((x + 0.45 * y) * 2 * np.pi / (8 + seed % 9) + seed) + 9 * np.cos(
        0.63 * y - 0.35 * x + seed
    )
    noise = rng.normal(0, 7, x.shape)
    fine = rng.normal(0, 1.7, x.shape)
    level = base + 13 * np.exp(-((x - 74) ** 2 + (y - 21) ** 2) / 330)
    if kind in ('shore', 'mixed', 'lights'):
        level += (x > 90 + y // 4) * 90
    if kind in ('lights', 'noise', 'mixed', 'waves+noise'):
        level[16, 25] += 250
        level[12:37, 55] += 82
    if kind == 'lights':
        level[::7, ::8] += 110
        level[19:30, 68:80] -= 85
    if kind == 'wide':
        level += x * 11
    if kind == 'calm':
        level = base + 0.1 * (level - base)
        wave *= 0.1
        fine *= 0.2
    if kind == 'noise':
        wave *= 0
        fine *= 0
    clean = level + wave + fine
    if kind in ('calm', 'wide', 'shore', 'lights', 'gamma'):
        lo, hi = np.percentile(clean, [1, 99])
        t = np.clip((clean - lo) / (hi - lo), 0, 1)
        bad = clean + 0.46 * (hi - lo) * t * (1 - t)
    elif kind in ('weak', 'strong'):
        bad = level + wave * (0.57 if kind == 'weak' else 1.65) + fine
    elif kind == 'blur':
        bad = base + 0.78 * (blur(clean, 0.72) - base)
    elif kind == 'noise':
        bad = clean + noise
    else:
        bad = level + 0.64 * wave + fine + noise
        if kind == 'mixed':
            bad += 59 + 0.002 * (bad - base) ** 2
    return clean.round(), bad.round().astype('uint16')


def run(a, mask, p, cache):
    params = {k: p[i] / 100 if i == 'g' else p[i] for i, k in KEYS.items()}
    meta = dict(pivot=a.mean(), upper=4095, nodata=None)
    return ft.adjust(a, mask, meta, params, cache=cache).astype(float)


def search(a, truth):
    mask = np.full(a.shape, 7, np.uint8)
    cache = {}
    best = []
    for version, axes in enumerate(VARS):

        def evaluate(p):
            p = dict(p, b=0)
            out = run(a, mask, p, cache)
            p['b'] = int(np.rint(np.median(truth - out)))
            out = run(a, mask, p, cache)
            return np.abs(out - truth).mean(), p, out

        score, p, out = min(
            [evaluate(ZERO)] + [v for v, k in zip(best, VARS) if set(k) <= set(axes)], key=lambda r: r[0]
        )
        for step in (25, 10, 5, 2, 1):
            for k in axes[::-1]:
                lo = 50 if k == 'g' else 0 if k == 'd' else -100
                hi = 200 if k == 'g' else 100
                for v in range(
                    max(lo, p[k] - step * 8 if step == 25 else p[k] - step * 2),
                    min(hi, p[k] + step * (8 if step == 25 else 2)) + 1,
                    step,
                ):
                    r = evaluate(dict(p, **{k: v}))
                    if r[0] < score:
                        score, p, out = r
        best.append((score, p, out))
    return best


def metrics(t, a, z):
    e = z - t

    def rms(x):
        return np.mean(x * x) ** 0.5

    def high(x):
        return rms(x - blur(x, 0.7))

    def mid(x):
        return rms(blur(x, 1) - blur(x, 3))

    peak = np.unravel_index(t.argmax(), t.shape)

    def grad(x):
        return np.diff(x, axis=1)

    def boundary(x):
        return np.concatenate([x[0], x[-1], x[:, 0], x[:, -1]])

    flat = np.s_[:10, :20]
    return dict(
        mae=np.abs(e).mean(),
        rmse=rms(e),
        bias=e.mean(),
        contrast=z.std() - t.std(),
        high=high(z) - high(t),
        mid=mid(z) - mid(t),
        mid_ratio=mid(z) / mid(t),
        noise=e[flat].std(),
        peak_loss=-e[peak],
        peak_ratio=z[peak] / t[peak],
        displacement=np.linalg.norm(np.subtract(peak, np.unravel_index(z.argmax(), t.shape))),
        line_ratio=(z[12:37, 55] - z[12:37, 54]).mean() / max(1, (t[12:37, 55] - t[12:37, 54]).mean()),
        gradient=rms(grad(z)) - rms(grad(t)),
        boundary=np.abs(boundary(e)).mean(),
        clipped=int((((z == 0) | (z == 4095)) & (z != a)).sum()),
        changed=int((a != z).sum()),
    )


def timed(fn):
    tracemalloc.start()
    start = time.perf_counter()
    z = fn()
    ms = (time.perf_counter() - start) * 1000
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return z, dict(ms=ms, bytes=peak)


def plot(name, x, series):
    im = Image.new('RGB', (840, 350), 'white')
    d = ImageDraw.Draw(im)
    low, high = np.min(list(series.values())), np.max(list(series.values()))
    for i in range(6):
        y = 300 - i * 50
        d.line((64, y, 810, y), '#dae4e2')
        d.text((4, y - 6), f'{low+(high-low)*i/5:.2f}', fill='black')
    for i, v in enumerate(x):
        if i % max(1, len(x) // 10) == 0:
            d.text((60 + i * 740 / (len(x) - 1), 310), str(v), fill='black')
    for j, (label, ys) in enumerate(series.items()):
        c = ['#116454', '#cc5835', '#3659af', '#bd7b0c', '#814487', '#288caf'][j]
        d.text((65 + j * 125, 15), label, fill=c)
        d.line(
            [(64 + i * 740 / (len(x) - 1), 300 - 250 * (v - low) / (high - low)) for i, v in enumerate(ys)],
            fill=c,
            width=2,
        )
    im.save(ROOT / (name + '.png'))


def gallery(t, a, results):
    panels = [t, a] + [results[i][2] for i in (0, 2, 4, 5)]
    for name, arr, scale in [
        ('compare', panels, 3),
        ('peak', [v[6:28, 14:38] for v in panels], 12),
        ('errors', [abs(v - t) for v in panels], 3),
        ('spectrum', [np.log1p(abs(np.fft.fftshift(np.fft.fft2(v - v.mean())))) for v in panels], 3),
    ]:
        h, w = np.array(arr[0].shape) * scale
        im = Image.new('RGB', (3 * w, 2 * (h + 28)), '#143c36')
        for i, v in enumerate(arr):
            x, y = i % 3 * w, i // 3 * (h + 28)
            ImageDraw.Draw(im).text(
                (x + 8, y + 7), ['Truth', 'Input', 'V0', 'V2', 'V4', 'V5'][i], fill='white'
            )
            lo, hi = (
                (0, 20)
                if name == 'errors'
                else (
                    (0, 11)
                    if name == 'spectrum'
                    else (t.mean() - 42, t.mean() + (265 if name == 'peak' else 42))
                )
            )
            lum = np.clip((v - lo) * 255 / (hi - lo), 0, 255).astype('uint8')
            if name == 'errors':
                lum = np.stack([lum, lum // 3, 255 - lum], axis=2)
            im.paste(Image.fromarray(lum).resize((w, h), Image.Resampling.NEAREST), (x, y + 28))
        im.save(ROOT / (name + '.png'))
    plot(
        'profile',
        range(128),
        {label: v[16] for label, v in zip(['Truth', 'Input', 'V0', 'V2', 'V4', 'V5'], panels)},
    )


def trials():
    rows = []
    for period in (2, 4, 8, 12, 16, 32, 64):
        a = np.tile(np.cos(2 * np.pi * np.arange(768) / period), (48, 1))
        m = np.ones_like(a, bool)

        def gain(d):
            s = np.s_[2:-2, 24:-24]
            return 100 * (d.reshape(a.shape)[s] * a[s]).sum() / (a[s] ** 2).sum()

        rows.append(
            dict(
                period=period,
                S=gain(
                    ft.sharpen_detail((10000 + a * 9000).round().astype('uint16'), m.astype('uint8') * 7, m)
                    / 9000
                ),
                **{str(pair): gain(op.dog(a, m, pair)) for pair in SCALES},
            )
        )
    save('frequency', rows)
    plot('frequency', [r['period'] for r in rows], {k: [r[k] for r in rows] for k in list(rows[0])[1:]})
    rows = []
    for seed in (6, 19, 37):
        for kind in (
            'weak',
            'strong',
            'waves+noise',
            'noise',
            'mixed',
            'calm',
            'gamma',
            'shore',
            'lights',
            'wide',
        ):
            t, raw = scene(seed, kind)
            a = raw.astype(float)
            m = np.ones_like(a, bool)

            def test(label, fn):
                z, perf = timed(fn)
                rows.append(
                    dict(
                        seed=seed,
                        kind=kind,
                        method=label,
                        median_shift=np.median(z) - np.median(a),
                        **metrics(t, a, z),
                        **perf,
                    )
                )

            test('input', lambda: a)
            if kind == 'waves+noise':
                for s in (0, 8, 16):
                    for m_gain in (0, 60, 100):
                        for d in (0, 75, 100):
                            p = dict(ZERO, s=s, m=m_gain, d=d)
                            test(
                                f'S{s}M{m_gain}D{d}', lambda: run(raw, np.full(a.shape, 7, np.uint8), p, {})
                            )
            if kind in ('weak', 'strong', 'waves+noise', 'mixed'):
                for pair in SCALES:
                    test(
                        str(pair),
                        lambda: a
                        + (-0.65 if kind == 'strong' else 1) * op.dog(a, m, pair).reshape(a.shape),
                    )
            if kind in ('waves+noise', 'noise', 'mixed'):
                test('Gaussian', lambda: blur(a, 1))
                test('median', lambda: median_filter(a, 3))
                for r in range(1, 4):
                    test('B' + str(r), lambda: a + op.bilateral(a, m, r, (r + 1) / 2).reshape(a.shape))
            bounds = np.percentile(a, [2, 98])
            if kind == 'mixed':

                def order(seq):
                    b = a.copy()
                    for k in seq:
                        if k == 'D':
                            b += 0.8 * op.bilateral(b, m).reshape(a.shape)
                        if k == 'G':
                            b = op.curve(b, bounds, 0.85)
                        if k == 'M':
                            b += 0.6 * op.dog(b, m).reshape(a.shape)
                        if k == 'S':
                            b += 0.1 * op.detail(b, m).reshape(a.shape)
                    return b - 59

                for seq in ('DGMS', 'GDMS', 'DMSG'):
                    test(seq, lambda: order(seq))
            if kind in ('calm', 'gamma', 'shore', 'lights', 'wide'):
                for i in range(3):
                    test('G' + str(i), lambda: op.curve(a, bounds if i else (0, 4095), 1.4, i == 2))
    save('trials', rows)
    from scripts.bench_block_tuning import scene as stripe

    rows = []
    for kind in ('flat', 'diagonal', 'spots', 'nodata'):
        for phase in (0, 3, 7):
            sample, clean = stripe(120, phase=phase, kind=kind)
            for mid in (0, 1, 65):
                p = dict(brightness=-120, contrast=0, sharpness=0, midTexture=mid)
                out, perf = timed(lambda: ft.adjust(*sample, p))
                mask = sample[1] & 4 != 0
                assert (sample[0][~mask] == out[~mask]).all()
                err = np.where(mask, out.astype(float) - clean, np.nan)[96:192, 96:672]
                sides = [err[0], err[:, -1], err[-1], err[:, 0]]
                rows.append(
                    dict(
                        kind=kind,
                        phase=phase,
                        mid=mid,
                        mae=np.nanmean(abs(err)),
                        minimum=np.nanmin(err),
                        **{
                            k: np.nanmean(abs(v)) for k, v in zip(['top', 'right', 'bottom', 'left'], sides)
                        },
                        **perf,
                    )
                )
    save('strip', rows)
    x = np.arange(930, 1071)
    plot('gamma', x, {str(g): op.curve(x, (950, 1050), g) for g in (0.5, 0.8, 1, 1.4, 2)})


def main():
    trials()
    rows = []
    kinds = 'calm gamma wide shore lights weak strong noise waves+noise blur mixed'.split()
    for seed in (6, 19, 37):
        for kind in kinds:
            t, a = scene(seed, kind)
            results = search(a, t)
            if kind == 'waves+noise' and seed == 19:
                gallery(t, a, results)
            for i, (_, p, z) in enumerate(results):
                check, perf = timed(lambda: run(a, np.full(a.shape, 7, np.uint8), p, {}))
                np.testing.assert_array_equal(check, z)
                rows.append(dict(seed=seed, kind=kind, v=i, **p, **metrics(t, a, z), **perf))
    save('oracle', rows)
    plot(
        'oracle',
        kinds,
        {
            'V'
            + str(i): [np.mean([r['mae'] for r in rows if r['kind'] == k and r['v'] == i]) for k in kinds]
            for i in range(6)
        },
    )
    rows = []
    for shape in [(96, 576), (32, 2048), (512, 768)]:
        a = np.random.default_rng(42).integers(900, 960, shape, dtype='uint16')
        mask = np.full(shape, 7, np.uint8)
        for p in [
            ZERO,
            dict(ZERO, m=50),
            dict(ZERO, d=70),
            dict(ZERO, g=115),
            dict(b=2, c=5, s=10, g=115, m=50, d=70),
        ]:
            cache = {}
            for cold in (True, False):
                times = []
                for i in range(20):
                    start = time.perf_counter()
                    run(a, mask, dict(p, b=i), {} if cold else cache)
                    times.append(1000 * (time.perf_counter() - start))
                rows.append(dict(shape=shape, cold=cold, **p, p95=np.percentile(times, 95)))
    save('speed', rows)


if __name__ == '__main__':
    main()
