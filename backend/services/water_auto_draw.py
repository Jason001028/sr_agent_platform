"""Vectorize safe PAN water, optionally within existing repair candidates."""
import heapq
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from scipy.ndimage import binary_erosion, find_objects, label, minimum_filter

from backend.services import adaptive_polygon, image_diff
from backend.services.mask import MAX_WATER_RUNS, rasterize_polygons, water_run_stats
from backend.services.mss_water import WaterUnavailable
from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io
from backend.services.spatial_annotations import geometry

POLICY = 'water-intersection-v1'
WINDOW = 1024
_water_log = logging.getLogger('uvicorn.error.sr.water')
MIN_AREA = image_diff.DEFAULT_MIN_AREA_PX
#: 整景水域选区的最小连通面积：小于它的水塘、碎斑不进入掩码。
MIN_WATER_COMPONENT_AREA = 2400
MAX_POLYGONS = 256


def _viewer_pixels(points, x, y, width, height, adaptive=False):
    """Integer-centre fill with the same boundary rules as maskgen.rowIntervals."""
    mask = np.zeros((height, width), dtype=bool)

    def fill(row, left, right):
        first = max(0, math.ceil(left - x - 1e-9))
        last = min(width - 1, math.floor(right - x + 1e-9))
        if first <= last:
            mask[row, first:last + 1] = True

    if adaptive:
        first = max(y, min(p[1] for p in points))
        last = min(y + height - 1, max(p[1] for p in points))
        left, right = adaptive_polygon.convex_spans(points, np.arange(first, last + 1))
        for row, (a, b) in enumerate(zip(left, right), first - y):
            if a <= b:
                fill(row, a, b)
        return mask

    edges = list(zip(points, points[1:] + points[:1]))
    for row in range(height):
        r = y + row
        events, crossings = [], []
        for (x0, y0), (x1, y1) in edges:
            if y0 == y1 == r:
                fill(row, min(x0, x1), max(x0, x1))
            elif y0 != y1 and min(y0, y1) <= r <= max(y0, y1):
                edge = x0 + (r - y0) * (x1 - x0) / (y1 - y0)
                events.append(edge)
                if r < max(y0, y1):
                    crossings.append(edge)
        unique = []
        for edge in sorted(events):
            if not unique or edge - unique[-1] > 1e-6:
                unique.append(edge)
                fill(row, edge, edge)
        for left, right in zip(unique, unique[1:]):
            if sum(edge < (left + right) / 2 - 1e-9 for edge in crossings) % 2:
                fill(row, left, right)
    return mask


def _fit(region, count, cancel_check=None):
    h, w = region.shape
    if count == region.size:
        return [(0, 0), (w - 1, 0), (w - 1, h - 1), (0, h - 1)]

    def check_work(_units):
        if cancel_check:
            cancel_check()

    check = check_work if cancel_check else None
    traced = image_diff._trace_outer(region, check)
    if len(traced) >= 3:
        # Straight runs cannot contribute a new RDP extremum. Keep turns
        # and reversals, including the original first vertex.
        points = np.asarray(traced)
        steps = np.roll(points, -1, axis=0) - points
        keep = np.any(steps != np.roll(steps, 1, axis=0), axis=1)
        keep[0] = True
        traced = [tuple(point) for point in points[keep].tolist()]
    options = set()
    for eps in (16, 8, 4, 2, 1, .5, .25, 0):
        points = tuple(image_diff._rdp(traced, eps, check))
        if 3 <= len(points) <= 24 and len(set(points)) == len(points):
            options.add(points)
    best = None
    for points in sorted(options):
        try:
            geometry('polygon', [list(point) for point in points], w - 1, h - 1)
        except ValueError:
            continue
        viewer = _viewer_pixels(points, 0, 0, w, h)
        server = rasterize_polygons(w, h, [points]).astype(bool)
        if np.any((viewer | server) & ~region):
            continue
        area = min(viewer.sum(), server.sum())
        if area < max(MIN_AREA, image_diff.CONTOUR_MIN_IOU * count):
            continue
        score = (4 <= len(points) <= 6, area, -len(points))
        if best is None or score > best[0]:
            best = score, points
    return best[1] if best else None


def _outlines(mask, x, y, depth=0, cancel_check=None):
    labels, _ = label(mask)
    counts = np.bincount(labels.ravel())
    for index, window in enumerate(find_objects(labels), 1):
        if cancel_check and index % 32 == 1:
            cancel_check()
        if counts[index] < MIN_AREA:
            continue
        ys, xs = window
        region = labels[window] == index
        if min(region.shape) < 3 or not binary_erosion(region, np.ones((3, 3), bool)).any():
            continue
        left, top = x + xs.start, y + ys.start
        points = _fit(region, counts[index], cancel_check)
        if points:
            yield [[left + px, top + py] for px, py in points]
        elif depth < 4:
            # Holes and tight bends can require more than one simple polygon.
            h, w = region.shape
            if w >= h:
                yield from _outlines(region[:, :w // 2], left, top, depth + 1, cancel_check)
                yield from _outlines(region[:, w // 2:], left + w // 2, top, depth + 1, cancel_check)
            else:
                yield from _outlines(region[:h // 2], left, top, depth + 1, cancel_check)
                yield from _outlines(region[h // 2:], left, top + h // 2, depth + 1, cancel_check)


def _clipped_outlines(read_safe, width, height, candidates, adaptive, cancel_check=None, selection=None):
    best = set()
    for index, points in enumerate(candidates if candidates is not None else (None,)):
        if selection is not None:
            ranks = selection['ranks'][index]
            if not ranks or (len(best) == selection['limit'] and min(ranks) > max(best)):
                continue
        x0, y0 = map(min, zip(*points)) if points is not None else (0, 0)
        x1, y1 = map(max, zip(*points)) if points is not None else (width - 1, height - 1)
        eligible = False
        for y in range(y0, y1 + 1, WINDOW):
            for x in range(x0, x1 + 1, WINDOW):
                if cancel_check:
                    cancel_check()
                w, h = min(WINDOW, x1 + 1 - x), min(WINDOW, y1 + 1 - y)
                safe = read_safe(x, y, w, h)
                if not safe.any():
                    continue
                if points is not None:
                    safe = safe & _viewer_pixels(points, x, y, w, h, adaptive)
                if w * h >= MIN_AREA and min(w, h) >= 3 and safe.all():
                    outlines = ([[x, y], [x+w-1, y], [x+w-1, y+h-1], [x, y+h-1]],)
                else:
                    outlines = _outlines(safe, x, y, cancel_check=cancel_check)
                for polygon in outlines:
                    if selection is not None and not eligible:
                        best = set(sorted(best.union(ranks))[:selection['limit']])
                        eligible = True
                    yield {'candidate': index, 'points': polygon}


def clip_surface(read_safe, width, height, candidates, adaptive, surface, cancel_check=None, *, selection=None):
    outlines = _clipped_outlines(read_safe, width, height, candidates, adaptive, cancel_check, selection)
    if candidates is None:
        def area(item):
            points = item['points']
            return abs(sum(x * ny - nx * y for (x, y), (nx, ny) in zip(points, points[1:] + points[:1])))

        # Keep the largest pieces without accumulating whole-scene geometry in memory.
        return heapq.nlargest(MAX_POLYGONS + 1, outlines, key=area)
    output = []
    for item in outlines:
        output.append(item)
        if len(output) > MAX_POLYGONS:
            label = '可信陆地' if surface == 'land' else '安全水域'
            raise WaterUnavailable(f'{surface}_fragment_limit', f'{label}裁剪后的区域过多，请缩小分析范围或减少候选')
    return output


def _filter_small_components(rows, min_area):
    """Drop water components smaller than ``min_area`` from row runs.

    Runs in adjacent rows belong to the same 4-connected component when their
    inclusive x intervals overlap. Union-find over runs keeps this exact
    without materialising a full-scene label raster.
    """
    if min_area <= 1:
        return rows
    parent, rank, lengths, previous = [], [], [], []
    for row in rows:
        current = []
        for index in range(0, len(row), 2):
            run = len(parent)
            parent.append(run); rank.append(0)
            lengths.append(row[index + 1] - row[index] + 1)
            current.append((run, row[index], row[index + 1]))
        scan = 0
        for run, left, right in current:
            while scan < len(previous) and previous[scan][2] < left:
                scan += 1
            probe = scan
            while probe < len(previous) and previous[probe][1] <= right:
                other, other_left, other_right = previous[probe]
                if other_right >= left:
                    a, b = _find(parent, run), _find(parent, other)
                    if a != b:
                        if rank[a] < rank[b]:
                            a, b = b, a
                        parent[b] = a
                        if rank[a] == rank[b]:
                            rank[a] += 1
                probe += 1
        previous = current
    sizes = {}
    for run, length in enumerate(lengths):
        root = _find(parent, run)
        sizes[root] = sizes.get(root, 0) + length
    output, run = [], 0
    for row in rows:
        kept = []
        for index in range(0, len(row), 2):
            if sizes[_find(parent, run)] >= min_area:
                kept.extend((row[index], row[index + 1]))
            run += 1
        output.append(kept)
    return output


def _find(parent, index):
    root = index
    while parent[root] != root:
        root = parent[root]
    while parent[index] != index:
        parent[index], index = root, parent[index]
    return root


def _whole_water_selection(band, width, height, radius, cancel_check, *, read_stripe=None):
    """Exact PAN water runs. radius=0 is the P0 fast path: no shoreline inset.

    Reads one full-width stripe per call instead of 1024-wide windows. With
    radius=0 the per-window minimum_filter (the dominant cost of the old 16 px
    path) disappears; with radius>0 it stays only as a stripe-sized filter.
    """
    rows = []
    read = read_stripe or band.ReadAsArray
    runs = 0
    started = time.monotonic()
    read_ms = rows_ms = 0.0
    # 30k 级宽度下 512 行会拆成 60 多次 Warp；32M 像素一条带约 30 次，内存仍在
    # 单条带 32MB 量级。RPC Warp 已在内部多线程，减少调用次数进一步压低固定开销。
    stripe_pixels = 2_000_000 if getattr(band, 'registration', None) else 32_000_000
    stripe_height = max(1, min(2048, stripe_pixels // max(1, width)))
    stripes = (height + stripe_height - 1) // stripe_height
    _water_log.info('water_whole start width=%d height=%d radius=%d stripe_height=%d stripes=%d',
                    width, height, radius, stripe_height, stripes)
    for index, y in enumerate(range(0, height, stripe_height), 1):
        if cancel_check:
            cancel_check()
        h = min(stripe_height, height - y)
        top = max(0, y - radius)
        bottom = min(height, y + h + radius)
        read_started = time.monotonic()
        pixels = read(0, top, width, bottom - top)
        read_ms += (time.monotonic() - read_started) * 1000
        if pixels is None or np.any((pixels != 0) & (pixels != 1) & (pixels != 255)):
            raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：PAN 水体掩膜无效')
        rows_started = time.monotonic()
        water = pixels == 1
        if radius:
            water = minimum_filter(water, size=2 * radius + 1, mode='constant', cval=0)
            water = water[y - top:y - top + h]
        for row in water:
            edges = np.flatnonzero(np.diff(row, prepend=False, append=False))
            runs += len(edges) // 2
            if runs > MAX_WATER_RUNS:
                raise WaterUnavailable('water_run_budget', '水域边界过于复杂，超出整景选区预算')
            edges[1::2] -= 1  # Inclusive PAN pixel coordinates for the mask.
            rows.append(edges.tolist())
        rows_ms += (time.monotonic() - rows_started) * 1000
        if index % 5 == 0 or index == stripes:
            _water_log.info('water_whole stripes=%d/%d elapsed_ms=%.0f read_ms=%.0f rows_ms=%.0f',
                            index, stripes, (time.monotonic() - started) * 1000, read_ms, rows_ms)
    if cancel_check:
        cancel_check()
    filter_started = time.monotonic()
    rows = _filter_small_components(rows, MIN_WATER_COMPONENT_AREA)
    filter_ms = (time.monotonic() - filter_started) * 1000
    stats_started = time.monotonic()
    stats = water_run_stats(width, height, rows)
    _water_log.info('water_whole finish read_ms=%.0f rows_ms=%.0f filter_ms=%.0f stats_ms=%.0f '
                    'runs=%d pixels=%s total_ms=%.0f',
                    read_ms, rows_ms, filter_ms, (time.monotonic() - stats_started) * 1000,
                    runs, stats['pixels'] if stats else 0, (time.monotonic() - started) * 1000)
    return {**stats, 'width': width, 'height': height, 'rows': rows} if stats else None


def clip(band, width, height, candidates, radius, adaptive, cancel_check=None, *, as_runs=False):

    def read_safe(x, y, w, h):
        left, top = max(0, x - radius), max(0, y - radius)
        right, bottom = min(width, x + w + radius), min(height, y + h + radius)
        pixels = band.ReadAsArray(left, top, right - left, bottom - top)
        if pixels is None or np.any((pixels != 0) & (pixels != 1) & (pixels != 255)):
            raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：PAN 水体掩膜无效')
        water = pixels == 1
        if radius:
            water = minimum_filter(water, size=2 * radius + 1, mode='constant', cval=0)
        return water[y-top:y-top+h, x-left:x-left+w]

    if as_runs:
        return _whole_water_selection(band, width, height, radius, cancel_check)
    return clip_surface(read_safe, width, height, candidates, adaptive, 'water', cancel_check)


def clip_product(plan, alignment, candidates, radius, adaptive, cancel_check=None, *, as_runs=False):
    pan, mss = plan[2][:2]
    try:
        gdal = _gdal()
        with _raster_io(gdal, {'GDAL_GEOREF_SOURCES': 'INTERNAL', 'GDAL_PAM_ENABLED': 'NO'}):
            reference = gdal.Open(str(pan))
            width, height = alignment['width'], alignment['height']
            if alignment['status'] == 'rpc_ready':
                from backend.services.pan_water_grid import GridUnavailable
                from backend.services.rpc_water_preview import RpcWaterGrid

                if reference is None or (reference.RasterXSize, reference.RasterYSize) != (width, height):
                    raise WaterUnavailable('invalid_water_mask', 'PAN 原图尺寸已改变，请重新自动绘制')
                try:
                    args = (gdal, pan, mss, plan[1] / 'water.tif', alignment.get('sc_registration'))
                    grid = RpcWaterGrid(*args)
                    if grid.height != alignment['assumed_height_m']:
                        raise GridUnavailable('RPC 假设高程已改变')
                    workers = min(4, os.cpu_count() or 1)
                    if as_runs and grid._band_transformer is not None and width * height >= 2_000_000 and workers > 1:
                        # GDAL transformers cannot be shared across concurrent calls.
                        grids = [grid] + [RpcWaterGrid(*args) for _ in range(workers - 1)]
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            def read_stripe(x, y, w, h):
                                cuts = [y + i*h//workers for i in range(workers + 1)]
                                parts = [pool.submit(g.ReadAsArray, x, a, w, b-a)
                                         for g, a, b in zip(grids, cuts, cuts[1:]) if b > a]
                                return np.concatenate([part.result() for part in parts])

                            return _whole_water_selection(grid, width, height, radius, cancel_check,
                                                          read_stripe=read_stripe)
                    return clip(grid, width, height, candidates, radius, adaptive, cancel_check, as_runs=as_runs)
                except GridUnavailable as exc:
                    raise WaterUnavailable('invalid_water_mask', str(exc)) from exc
            product = gdal.Open(str(plan[1] / 'pan-water.tif'))
            if (product is None or reference is None or product.RasterCount != 1
                    or (product.RasterXSize, product.RasterYSize) != (width, height)
                    or (reference.RasterXSize, reference.RasterYSize) != (width, height)
                    or product.GetGeoTransform() != reference.GetGeoTransform()
                    or not product.GetSpatialRef() or not reference.GetSpatialRef()
                    or not product.GetSpatialRef().IsSame(reference.GetSpatialRef())
                    or product.GetRasterBand(1).GetNoDataValue() != 255):
                raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：PAN 水体掩膜网格不一致')
            return clip(product.GetRasterBand(1), width, height, candidates, radius, adaptive,
                        cancel_check, as_runs=as_runs)
    except (RasterUnavailable, RuntimeError) as exc:
        raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：无法读取 PAN 水体掩膜') from exc
