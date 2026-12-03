"""Read-only calibration for one verified local SR fine-tune session."""
from dataclasses import dataclass
from itertools import product
import json
from pathlib import Path
import time

import numpy as np

from SR_code.variants import repair_sr
from backend.pathguard import ensure_allowed
from backend.services import fine_tune

KEYS = ('brightness', 'sharpness', 'contrast')
NEUTRAL = (0, 0, 0)
MAX_SAMPLE_WINDOWS = 24


@dataclass
class Window:
    raw: np.ndarray
    detail: np.ndarray
    cells: np.ndarray
    reference: np.ndarray
    seam: np.ndarray
    exterior: np.ndarray
    flat: np.ndarray
    limit: float


def make_window(pixels, flags, detail, nosr, scale):
    """Evaluate the exact local edit using one pixel of seam context."""
    selected = (flags & fine_tune.SELECTED) != 0
    valid = (flags & fine_tune.VALID) != 0
    inner = np.s_[1:-1, 1:-1]
    seam = np.zeros(selected[inner].shape, dtype=np.float64)
    edges = np.zeros(seam.shape, dtype=np.uint8)
    for side in (np.s_[:-2, 1:-1], np.s_[2:, 1:-1], np.s_[1:-1, :-2], np.s_[1:-1, 2:]):
        border = ~selected[side] & valid[side]
        seam += np.where(border, pixels[side], 0)
        edges += border
    inside = selected[inner]
    sx, sy = scale
    h, w = inside.shape
    shape = (h // sy, sy, w // sx, sx)
    cell_valid = inside.reshape(shape).all(axis=(1, 3)) & np.isfinite(nosr)
    if cell_valid.sum() < 32:
        return None
    # Fully selected NOSR cells compare mean SR DN at the actual sensor scale.
    # Pixels lacking a trusted reference can still contribute to seam/noise checks.
    ids = np.full(cell_valid.shape, -1, dtype=np.int32)
    ids[cell_valid] = np.arange(cell_valid.sum())
    cells = np.repeat(np.repeat(ids, sy, axis=0), sx, axis=1)[inside]
    reference = nosr[cell_valid]
    native_detail = detail[inner][inside]
    texture = np.abs(native_detail)
    limit = max(4., float(np.percentile(texture, 95)))
    return Window(pixels[inner][inside], native_detail, cells, reference,
                  edges[inside] > 0, (seam / np.maximum(edges, 1))[inside],
                  texture <= np.percentile(texture, 35), limit)


def cell_means(values, window):
    trusted = window.cells >= 0
    ids = window.cells[trusted]
    return np.bincount(ids, weights=values[trusted]) / np.bincount(ids)


def fit(windows, pivot):
    x = np.concatenate([cell_means(w.raw, w) for w in windows])
    y = np.concatenate([w.reference for w in windows])
    xmid, ymid = np.median(x), np.median(y)
    xi, yi = (np.subtract(*np.percentile(v, [75, 25])) for v in (x, y))
    gain = np.clip(yi / xi, .25, 2.) if xi >= 8 else 1.
    offset = np.median(y - gain * (x - xmid))
    if xi >= 8:
        centered = x - xmid
        for _ in range(4):
            error = y - (gain * centered + offset)
            scale = max(2., 1.4826 * np.median(np.abs(error - np.median(error))))
            weight = np.minimum(1., 1.345 * scale / np.maximum(np.abs(error), 1e-6))
            # Trim leverage from isolated extreme radiances without trimming broad tones.
            weight *= np.minimum(1., (4 * xi / np.maximum(np.abs(centered), 1e-6)) ** 2)
            mx, my = np.average(centered, weights=weight), np.average(y, weights=weight)
            variance = np.dot(weight, (centered - mx) ** 2)
            if variance < 1:
                break
            gain = np.clip(np.dot(weight * (centered - mx), y - my) / variance, .25, 2.)
            offset = my - gain * mx
    contrast = round(100 * (gain - 1))
    brightness = round(offset - pivot + (pivot - xmid) * (1 + contrast / 100))
    return brightness, 0, contrast


def evaluate(windows, params, pivot, upper, nodata, normalizer):
    measured = []
    for w in windows:
        values, low, high = repair_sr.compensate_dn(w.raw, w.detail, pivot, *params, 0, upper)
        if any(np.any(values == code) for code in nodata):
            return None
        values = values.astype(np.float64)
        error = cell_means(values, w) - w.reference
        residual = float(np.mean(np.minimum(np.abs(error), 4 * normalizer)))
        local = abs(float(np.median(error)))
        seam = float(np.median(np.abs(values[w.seam] - w.exterior[w.seam]))) if w.seam.any() else None
        amplification = max(0., (1 + params[2] / 100) * (1 + params[1] / 100) - 1)
        flat = float(np.mean(np.abs(w.detail[w.flat]))) * amplification if w.flat.any() else 0.
        # Escalating high-frequency extremes penalizes overshoot and ringing;
        # a small positive sharpness fraction can win only with measured gain.
        overshoot = float(np.mean(np.maximum(0, np.abs(w.detail) * (1 + amplification) - w.limit)))
        measured.append((residual, local, seam, flat, overshoot, (low + high) / w.raw.size))
    residual, local, noise, overshoot, clipping = (
        float(np.mean([row[i] for row in measured])) for i in (0, 1, 3, 4, 5))
    seams = [row[2] for row in measured if row[2] is not None]
    seam = float(np.mean(seams)) if seams else None
    score = (residual + .35 * local + .20 * (seam or 0.) + .65 * noise + .30 * overshoot) / normalizer + 8 * clipping
    return dict(score=score, residual_dn=residual, local_bias_dn=local, seam_dn=seam,
                noise_growth_proxy_dn=noise, overshoot_proxy_dn=overshoot, clipped_fraction=clipping)


def optimize(train, holdout, current, pivot, upper, nodata=(), checkpoint=lambda: None):
    reference = np.concatenate([w.reference for w in train])
    normalizer = max(8., np.subtract(*np.percentile(reference, [75, 25])) / 4)
    initial = fit(train, pivot)
    bounds = ((-upper, upper), (0, 100), (-100, 100))
    cache = {}

    def candidate(params):
        params = tuple(int(np.clip(v, low, high)) for v, (low, high) in zip(params, bounds))
        if params not in cache:
            checkpoint()
            cache[params] = evaluate(train, params, pivot, upper, nodata, normalizer)
        return params

    def score(params):
        return cache[params]['score'] if cache[params] else float('inf')

    candidate(NEUTRAL)
    candidate(current)
    for sharpness in (0, 8, 16, 32, 50):
        candidate((initial[0], sharpness, initial[2]))
    for step in (max(2, round(normalizer / 8)), 1):
        center = min(cache, key=score)
        for offset in product((-step, 0, step), (-4, 0, 4), (-2, 0, 2)):
            candidate(tuple(a + b for a, b in zip(center, offset)))
    best = min(cache, key=score)
    validation = {key: evaluate(holdout, params, pivot, upper, nodata, normalizer)
                  for key, params in (('neutral', NEUTRAL), ('current_manual', current), ('recommended', best))}
    baselines = [(validation[key]['score'], params) for key, params in
                 (('neutral', NEUTRAL), ('current_manual', current)) if validation[key]]
    tested = validation['recommended']
    improved = bool(baselines and tested and tested['score'] < min(baselines)[0] * .98)
    if improved:
        comparison = min(baselines)[1]
        wins = 0
        for window in holdout:
            before = evaluate([window], comparison, pivot, upper, nodata, normalizer)
            after = evaluate([window], best, pivot, upper, nodata, normalizer)
            wins += after is not None and (before is None or after['score'] < before['score'])
        improved = wins * 2 >= len(holdout)
    if not improved:
        best = current if validation['current_manual'] else NEUTRAL
        validation['recommended'] = validation['current_manual'] or validation['neutral']
    return best, improved, {'fit': {'neutral': cache[NEUTRAL], 'current_manual': cache[current],
                                    'recommended': cache[best]}, 'holdout': validation}


def reference_scale(pan, nosr):
    """Only accept coextensive, integer-grid reference cells with known geometry."""
    from osgeo import gdal, osr
    if any(ds.RasterCount != 1 or ds.GetRasterBand(1).DataType != gdal.GDT_UInt16
           for ds in (pan, nosr)):
        raise fine_tune.FineTuneConflict('智能调参需要单波段 UInt16 PAN 和 NOSR')
    pw, ph = repair_sr._size(pan)
    nw, nh = repair_sr._size(nosr)
    sx, rx = divmod(pw, nw)
    sy, ry = divmod(ph, nh)
    p, n = pan.GetGeoTransform(can_return_null=True), nosr.GetGeoTransform(can_return_null=True)
    ps, ns = pan.GetProjection(), nosr.GetProjection()
    if (rx or ry or not 1 <= sx <= 4 or not 1 <= sy <= 4 or (sx, sy) == (1, 1)
            or not p or not n or not ps or not ns
            or not osr.SpatialReference(wkt=ps).IsSame(osr.SpatialReference(wkt=ns))):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的低频参考网格无法核实')
    expected = (p[0], p[1] * sx, p[2] * sy, p[3], p[4] * sx, p[5] * sy)
    if not np.allclose(n, expected, rtol=0, atol=max(abs(p[1]), abs(p[5])) * .001):
        raise fine_tune.FineTuneConflict('NOSR 像元边界与 PAN 未配准')
    if any(pan.GetRasterBand(1).GetMetadataItem(k, 'IMAGE_STRUCTURE') !=
           nosr.GetRasterBand(1).GetMetadataItem(k, 'IMAGE_STRUCTURE') for k in ('NBITS',)):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的 DN 位深不同')
    pband, nband = pan.GetRasterBand(1), nosr.GetRasterBand(1)
    if (pband.GetScale() or 1, pband.GetOffset() or 0, pband.GetUnitType()) != (
            nband.GetScale() or 1, nband.GetOffset() or 0, nband.GetUnitType()):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的 DN 标定不同')
    return sx, sy


def read_windows(pixels, flags, meta, nosr, scale, gdal, checkpoint=lambda: None):
    sx, sy = scale
    bx, by, width, height = meta['box']
    target = (flags & fine_tune.SELECTED) != 0
    detail = np.zeros_like(pixels, dtype=np.float64)
    detail[target] = fine_tune.sharpen_detail(pixels, flags, target)
    x0, y0 = ((bx + sx) // sx * sx - bx, (by + sy) // sy * sy - by)
    x1 = (bx + width - 1) // sx * sx - bx
    y1 = (by + height - 1) // sy * sy - by
    edge = 96 if target.sum() >= 32768 else 24
    dx, dy = edge // sx * sx, edge // sy * sy
    candidates = []
    for y in range(y0, y1, dy):
        checkpoint()
        for x in range(x0, x1, dx):
            w, h = min(dx, x1 - x), min(dy, y1 - y)
            core = target[y:y+h, x:x+w]
            if core.reshape(h // sy, sy, w // sx, sx).all(axis=(1, 3)).sum() < 32:
                continue
            texture = float(np.mean(np.abs(detail[y:y+h, x:x+w][core])))
            boundary = sum(np.count_nonzero(core & ~adjacent) for adjacent in (
                target[y-1:y+h-1, x:x+w], target[y+1:y+h+1, x:x+w],
                target[y:y+h, x-1:x+w-1], target[y:y+h, x+1:x+w+1],
            ))
            candidates.append((x, y, w, h, texture, boundary))
    selected = range(len(candidates))
    if len(candidates) > MAX_SAMPLE_WINDOWS:
        spread = set(np.linspace(0, len(candidates) - 1, 16, dtype=int))
        textures = sorted(selected, key=lambda i: candidates[i][4])
        edges = sorted(selected, key=lambda i: -candidates[i][5])
        selected = sorted(spread.union(textures[:2], textures[-2:], edges[:4]))
    band = nosr.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    validity = None if band.GetMaskFlags() & gdal.GMF_ALL_VALID else band.GetMaskBand()
    windows = []
    for index in selected:
        checkpoint()
        x, y, w, h, _, _ = candidates[index]
        crop = np.s_[y-1:y+h+1, x-1:x+w+1]
        lr = (bx + x) // sx, (by + y) // sy, w // sx, h // sy
        reference = fine_tune.array(band, lr).astype(np.float64)
        if nodata is not None:
            reference[reference == nodata] = np.nan
        if validity is not None:
            reference[fine_tune.array(validity, lr) == 0] = np.nan
        window = make_window(pixels[crop], flags[crop], detail[crop], reference, scale)
        if window is not None:
            windows.append(window)
    if len(windows) < 2:
        raise fine_tune.FineTuneConflict('有效掩码样本不足，无法划分独立验证窗口')
    return windows


def reference_source(binding):
    fine_tune.assert_binding(binding)
    receipt = json.loads(binding.receipt.read_text(encoding='utf-8'))
    if not receipt.get('nosr') or not receipt.get('nosr_signature'):
        raise fine_tune.FineTuneConflict('原 SR 回执缺少可核验的 NOSR 版本')
    nosr_path = ensure_allowed(Path(receipt['nosr']), kind='file')
    nosr_identity = repair_sr.pan_identity(nosr_path)
    if repair_sr.signature(nosr_path) != receipt['nosr_signature']:
        raise fine_tune.FineTuneConflict('SR 作业使用的 NOSR 已变化')
    return nosr_path, nosr_identity


def check_reference(binding):
    nosr_path, _ = reference_source(binding)
    with fine_tune.raster(binding.body) as pan, fine_tune.raster(nosr_path) as nosr:
        reference_scale(pan, nosr)
    return {'available': True}


def load_samples(binding, center, polygon, checkpoint):
    started = time.monotonic()
    checkpoint()
    nosr_path, nosr_identity = reference_source(binding)
    checkpoint()
    pixels, flags, meta = fine_tune.frozen_window(binding, center, polygon)
    checkpoint()
    gdal = fine_tune._gdal()
    with fine_tune.raster(binding.body) as pan, fine_tune.raster(nosr_path) as nosr:
        scale = reference_scale(pan, nosr)
        windows = read_windows(pixels, flags, meta, nosr, scale, gdal, checkpoint)
    return windows, meta, nosr_path, nosr_identity, round((time.monotonic() - started) * 1000)


def score_samples(samples, current, checkpoint):
    windows, meta, _, _, read_ms = samples
    started = time.monotonic()
    checkpoint()
    nodata = () if meta['nodata'] is None else (meta['nodata'],)
    best, improved, quality = optimize([w for i, w in enumerate(windows) if i % 4 != 0],
                                      windows[::4], current, meta['pivot'], meta['upper'], nodata, checkpoint)
    return dict(recommended=dict(zip(KEYS, best)), improved=improved, quality=quality,
                sample_pixels=sum(w.raw.size for w in windows), windows=len(windows),
                read_ms=read_ms, optimize_ms=round((time.monotonic() - started) * 1000))


def verify_samples(binding, nosr_path, nosr_identity):
    fine_tune.assert_binding(binding)
    if repair_sr.pan_identity(nosr_path) != nosr_identity:
        raise fine_tune.FineTuneConflict('估参期间 NOSR 已变化，请重试')
