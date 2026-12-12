"""Read-only calibration for one verified local SR fine-tune session."""
import json
from pathlib import Path
import time

import numpy as np

from SR_code.variants import repair_sr
from SR_code.variants.repair_tuning import (
    KEYS, NEUTRAL, MAX_SAMPLE_WINDOWS, MIN_AUTO_SHARPNESS, Window, ReferenceGrid,
    cell_footprints, make_window, cell_means, fit, evaluate, optimize, rpc_grid, reference_grid,
)
from backend.pathguard import ensure_allowed
from backend.services import fine_tune, scene_search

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
    if binding.receipt is None:
        named = (scene_search.repair_nosr_path(binding.body.parent), scene_search.nosr_path_for(binding.body))
        nosr_path = next((path for path in named if path.is_file()), None)
        if nosr_path is None:
            raise fine_tune.FineTuneConflict('当前场景没有可校验的 NOSR，可继续手动调参')
        nosr_path = ensure_allowed(nosr_path, kind='file')
        if nosr_path == binding.body:
            raise fine_tune.FineTuneConflict('NOSR 与当前 PAN 指向同一文件，可继续手动调参')
        return nosr_path, repair_sr.pan_identity(nosr_path)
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
