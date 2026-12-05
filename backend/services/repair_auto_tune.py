"""Read-only calibration for one verified local SR fine-tune session."""
from dataclasses import dataclass
from itertools import product
import json
from pathlib import Path
import time

import numpy as np

from SR_code.variants import repair_sr
from backend.pathguard import ensure_allowed
from backend.services import fine_tune, scene_search

KEYS = ('brightness', 'sharpness', 'contrast')
NEUTRAL = (0, 0, 0)
MAX_SAMPLE_WINDOWS = 24
MIN_AUTO_SHARPNESS = -24


@dataclass
class Window:
    raw: np.ndarray
    detail: np.ndarray
    pixels: np.ndarray
    cells: np.ndarray
    weights: np.ndarray
    areas: np.ndarray
    reference: np.ndarray
    seam: np.ndarray
    exterior: np.ndarray
    flat: np.ndarray
    limit: float


@dataclass(frozen=True)
class ReferenceGrid:
    # NOSR cell edges expressed in PAN pixel-edge coordinates.
    scale: tuple
    origin: tuple
    size: tuple

    def window(self, x, y, w, h):
        starts, ends = [], []
        for first, length, origin, scale, count in zip((x, y), (w, h), self.origin, self.scale, self.size):
            starts.append(max(0, int(np.ceil((first - origin) / scale - 1e-7))))
            ends.append(min(count, int(np.floor((first + length - origin) / scale + 1e-7))))
        nx, ny = starts
        return nx, ny, max(0, ends[0] - nx), max(0, ends[1] - ny)


def cell_footprints(shape, scale, origin, selected, valid_reference):
    """Build sparse area weights once, discarding cells that touch unselected pixels."""
    def overlap(count, step, offset, limit):
        start = offset + step * np.arange(count)[:, None]
        pixels = np.floor(start).astype(np.int32) + np.arange(int(np.ceil(step)) + 1)
        weights = np.maximum(0., np.minimum(start + step, pixels + 1) - np.maximum(start, pixels))
        return pixels.clip(0, limit - 1), weights

    h, w = selected.shape
    ny, nx = shape
    sx, sy = scale
    cols, wx = overlap(nx, sx, origin[0], w)
    rows, wy = overlap(ny, sy, origin[1], h)
    weights = wy[:, None, :, None] * wx[None, :, None, :]
    indices = rows[:, None, :, None] * w + cols[None, :, None, :]
    target = selected.ravel()
    cells = valid_reference & (np.sum(weights * target[indices], axis=(2, 3)) >= sx * sy - 1e-6)
    keep = (weights[cells] > 1e-8) & target[indices[cells]]
    ids = np.broadcast_to(np.arange(np.count_nonzero(cells))[:, None, None], keep.shape)[keep]
    pixel_ids = np.cumsum(target, dtype=np.int32) - 1
    return cells, pixel_ids[indices[cells][keep]], ids, weights[cells][keep]


def make_window(pixels, flags, detail, nosr, scale, origin=(0., 0.)):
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
    cell_valid, indices, cells, weights = cell_footprints(nosr.shape, scale, origin, inside, np.isfinite(nosr))
    if cell_valid.sum() < 32:
        return None
    # Fully selected NOSR cells compare mean SR DN at the actual sensor scale.
    # Pixels lacking a trusted reference can still contribute to seam/noise checks.
    reference = nosr[cell_valid]
    native_detail = detail[inner][inside]
    texture = np.abs(native_detail)
    limit = max(4., float(np.percentile(texture, 95)))
    return Window(pixels[inner][inside], native_detail, indices, cells, weights,
                  np.bincount(cells, weights=weights), reference,
                  edges[inside] > 0, (seam / np.maximum(edges, 1))[inside],
                  texture <= np.percentile(texture, 35), limit)


def cell_means(values, window):
    return np.bincount(window.cells, weights=values[window.pixels] * window.weights) / window.areas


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
        texture = np.abs(w.detail)
        gain = (1 + params[2] / 100) * (1 + params[1] / 100)
        flat = float(np.mean(texture[w.flat])) * max(0., gain - 1) if w.flat.any() else 0.
        overshoot = float(np.mean(np.maximum(0, texture * gain - w.limit)))
        # Penalize attenuation of ordinary detail while allowing extreme peaks to soften.
        texture_loss = float(np.mean(np.minimum(texture, w.limit))) * max(0., -params[1] / 100)
        measured.append((residual, local, seam, flat, overshoot, texture_loss, (low + high) / w.raw.size))
    residual, local, noise, overshoot, texture_loss, clipping = (
        float(np.mean([row[i] for row in measured])) for i in (0, 1, 3, 4, 5, 6))
    seams = [row[2] for row in measured if row[2] is not None]
    seam = float(np.mean(seams)) if seams else None
    score = (residual + .35 * local + .20 * (seam or 0.) + .65 * noise
             + .30 * overshoot + .25 * texture_loss) / normalizer + 8 * clipping
    return dict(score=score, residual_dn=residual, local_bias_dn=local, seam_dn=seam,
                noise_growth_proxy_dn=noise, overshoot_proxy_dn=overshoot,
                texture_loss_proxy_dn=texture_loss, clipped_fraction=clipping)


def optimize(train, holdout, current, pivot, upper, nodata=(), checkpoint=lambda: None):
    reference = np.concatenate([w.reference for w in train])
    normalizer = max(8., float(np.subtract(*np.percentile(reference, [75, 25]))) / 4)
    initial = fit(train, pivot)
    bounds = ((-upper, upper), (-100, 100), (-100, 100))
    cache = {}

    def candidate(params):
        params = tuple(int(np.clip(v, low, high)) for v, (low, high) in zip(params, bounds))
        if params not in cache:
            checkpoint()
            cache[params] = evaluate(train, params, pivot, upper, nodata, normalizer)
        return params

    def score(params):
        quality = cache[params]
        return (quality['score'] if quality else float('inf'), abs(params[1]))

    candidate(NEUTRAL)
    candidate(current)
    for sharpness in (MIN_AUTO_SHARPNESS, -16, -8, 0, 8, 16, 32, 50):
        candidate((initial[0], sharpness, initial[2]))
    for step in (max(2, round(normalizer / 8)), 1):
        center = min(cache, key=score)
        for brightness, sharpness, contrast in product((-step, 0, step), (-4, 0, 4), (-2, 0, 2)):
            candidate((center[0] + brightness, max(MIN_AUTO_SHARPNESS, center[1] + sharpness),
                       center[2] + contrast))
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
            if after is not None and (before is None or after['score'] < before['score']):
                wins += 1
        improved = wins * 2 >= len(holdout)
    if not improved:
        best = current if validation['current_manual'] else NEUTRAL
        validation['recommended'] = validation['current_manual'] or validation['neutral']
    return best, improved, {'fit': {'neutral': cache[NEUTRAL], 'current_manual': cache[current],
                                    'recommended': cache[best]}, 'holdout': validation}


def rpc_grid(pan, nosr):
    """Derive the grid only when both RPCs describe the same sensor model."""
    if not pan or not nosr:
        return None
    try:
        for key in ('LONG', 'LAT', 'HEIGHT'):
            for suffix in ('OFF', 'SCALE'):
                name = key + '_' + suffix
                if not np.isclose(float(pan[name]), float(nosr[name]), rtol=0, atol=1e-10):
                    return None
        for axis, term in product(('LINE', 'SAMP'), ('NUM', 'DEN')):
            key = f'{axis}_{term}_COEFF'
            a, b = ([float(v) for v in rpc[key].split()] for rpc in (pan, nosr))
            if len(a) != 20 or len(b) != 20 or not np.allclose(a, b, rtol=0, atol=1e-12):
                return None
        scale, origin = [], []
        for axis in ('SAMP', 'LINE'):
            ratio = float(pan[axis + '_SCALE']) / float(nosr[axis + '_SCALE'])
            scale.append(ratio)
            # RPC offsets refer to pixel centres. The sampler uses pixel edges.
            origin.append(float(pan[axis + '_OFF']) + .5 - ratio * (float(nosr[axis + '_OFF']) + .5))
        return tuple(scale), tuple(origin)
    except (KeyError, ValueError, ZeroDivisionError):
        return None


def reference_grid(pan, nosr, *, known_gf07_pair=False):
    """Verify the spatial relationship separately from DN calibration."""
    from osgeo import gdal, osr
    if any(ds.RasterCount != 1 or ds.GetRasterBand(1).DataType != gdal.GDT_UInt16
           for ds in (pan, nosr)):
        raise fine_tune.FineTuneConflict('智能调参需要单波段 UInt16 PAN 和 NOSR')
    pw, ph = repair_sr._size(pan)
    nw, nh = repair_sr._size(nosr)
    p, n = pan.GetGeoTransform(can_return_null=True), nosr.GetGeoTransform(can_return_null=True)
    ps, ns = pan.GetProjection(), nosr.GetProjection()
    pan_rpc, nosr_rpc = pan.GetMetadata('RPC'), nosr.GetMetadata('RPC')
    if p and n and ps and ns:
        if not osr.SpatialReference(wkt=ps).IsSame(osr.SpatialReference(wkt=ns)):
            raise fine_tune.FineTuneConflict('NOSR 与 PAN 的坐标参考系不同')
        basis = np.array(((p[1], p[2]), (p[4], p[5])))
        try:
            matrix = np.linalg.solve(basis, ((n[1], n[2]), (n[4], n[5])))
            origin = tuple(np.linalg.solve(basis, (n[0] - p[0], n[3] - p[3])))
        except np.linalg.LinAlgError as exc:
            raise fine_tune.FineTuneConflict('PAN 的仿射变换无效') from exc
        if not np.allclose(matrix, np.diag(matrix.diagonal()), rtol=0, atol=1e-8):
            raise fine_tune.FineTuneConflict('NOSR 与 PAN 的像元轴向不同')
        grid = tuple(matrix.diagonal()), origin
    else:
        grid = rpc_grid(pan_rpc, nosr_rpc)
        # The verified GF07 PAN.tif / PAN_ori.tif pair in the same scene is
        # from the pre-SC stage. The SR writer may omit spatial tags entirely.
        has_geometry = [bool(geo or rpc or ds.GetGCPCount() or ds.GetMetadata('GEOLOCATION'))
                        for ds, geo, rpc in ((pan, p, pan_rpc), (nosr, n, nosr_rpc))]
        if grid is None and known_gf07_pair and (pw, ph) == (2 * nw, 2 * nh) and not all(has_geometry):
            grid = (2., 2.), (0., 0.)
        if grid is None:
            raise fine_tune.FineTuneConflict(
                f'NOSR 与 PAN 缺少可匹配的仿射坐标或同源 RPC（PAN {pw}×{ph}，NOSR {nw}×{nh}）')
    scale, origin = grid
    if not all(np.isfinite((*scale, *origin))) or not all(1 <= value <= 4 for value in scale) or scale == (1., 1.):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的有效像元倍率超出支持范围')
    if any(abs(start) > 2 * step or abs(start + step * count - end) > 2 * step
           for start, step, count, end in zip(origin, scale, (nw, nh), (pw, ph))):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的地面覆盖范围不一致')
    pband, nband = pan.GetRasterBand(1), nosr.GetRasterBand(1)
    bits = tuple(int(b.GetMetadataItem('NBITS', 'IMAGE_STRUCTURE') or 16) for b in (pband, nband))
    if any(not 1 <= value <= 16 for value in bits):
        raise fine_tune.FineTuneConflict('NOSR 或 PAN 的 DN 位深无效')
    if bits[0] != bits[1]:
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的 DN 位深不同')
    if (pband.GetScale() or 1, pband.GetOffset() or 0, pband.GetUnitType()) != (
            nband.GetScale() or 1, nband.GetOffset() or 0, nband.GetUnitType()):
        raise fine_tune.FineTuneConflict('NOSR 与 PAN 的 DN 标定不同')
    return ReferenceGrid(scale, origin, (nw, nh))


def read_windows(pixels, flags, meta, nosr, grid, gdal, checkpoint=lambda: None):
    sx, sy = grid.scale
    bx, by, width, height = meta['box']
    target = (flags & fine_tune.SELECTED) != 0
    detail = np.zeros_like(pixels, dtype=np.float64)
    detail[target] = fine_tune.sharpen_detail(pixels, flags, target)
    edge = 96 if target.sum() >= 32768 else 24
    candidates = []
    for y in range(1, height - 1, edge):
        checkpoint()
        for x in range(1, width - 1, edge):
            w, h = min(edge, width - 1 - x), min(edge, height - 1 - y)
            core = target[y:y+h, x:x+w]
            nx, ny, nw, nh = grid.window(bx + x, by + y, w, h)
            if nw * nh < 32 or core.sum() < 32 * sx * sy - 1e-6:
                continue
            texture = float(np.mean(np.abs(detail[y:y+h, x:x+w][core])))
            boundary = sum(np.count_nonzero(core & ~adjacent) for adjacent in (
                target[y-1:y+h-1, x:x+w], target[y+1:y+h+1, x:x+w],
                target[y:y+h, x-1:x+w-1], target[y:y+h, x+1:x+w+1],
            ))
            candidates.append((x, y, w, h, texture, boundary, (nx, ny, nw, nh)))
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
        x, y, w, h, _, _, lr = candidates[index]
        crop = np.s_[y-1:y+h+1, x-1:x+w+1]
        origin = (grid.origin[0] + lr[0] * sx - (bx + x),
                  grid.origin[1] + lr[1] * sy - (by + y))
        reference = fine_tune.array(band, lr).astype(np.float64)
        if nodata is not None:
            reference[reference == nodata] = np.nan
        if validity is not None:
            reference[fine_tune.array(validity, lr) == 0] = np.nan
        window = make_window(pixels[crop], flags[crop], detail[crop], reference, grid.scale, origin)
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


def known_gf07_pair(body, nosr):
    return nosr == body.parent / 'PAN_ori.tif' and scene_search.gf07_pan_body(body.parent) == body


def check_reference(binding):
    nosr_path, _ = reference_source(binding)
    with fine_tune.raster(binding.body) as pan, fine_tune.raster(nosr_path) as nosr:
        reference_grid(pan, nosr, known_gf07_pair=known_gf07_pair(binding.body, nosr_path))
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
        grid = reference_grid(pan, nosr, known_gf07_pair=known_gf07_pair(binding.body, nosr_path))
        windows = read_windows(pixels, flags, meta, nosr, grid, gdal, checkpoint)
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
