"""Vectorize safe PAN water, optionally within existing repair candidates."""
import heapq
import math

import numpy as np
from scipy.ndimage import binary_erosion, find_objects, label

from backend.services import adaptive_polygon, image_diff
from backend.services.mask import rasterize_polygons
from backend.services.mss_water import WaterUnavailable
from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io
from backend.services.spatial_annotations import geometry

POLICY = 'water-intersection-v1'
WINDOW = 1024
MIN_AREA = image_diff.DEFAULT_MIN_AREA_PX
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


def _fit(region, count):
    traced = image_diff._trace_outer(region)
    h, w = region.shape
    options = set()
    for eps in (16, 8, 4, 2, 1, .5, .25, 0):
        points = tuple(image_diff._rdp(traced, eps))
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


def _outlines(mask, x, y, depth=0):
    labels, _ = label(mask)
    counts = np.bincount(labels.ravel())
    for index, window in enumerate(find_objects(labels), 1):
        if counts[index] < MIN_AREA:
            continue
        ys, xs = window
        region = labels[window] == index
        if min(region.shape) < 3 or not binary_erosion(region, np.ones((3, 3), bool)).any():
            continue
        left, top = x + xs.start, y + ys.start
        points = _fit(region, counts[index])
        if points:
            yield [[left + px, top + py] for px, py in points]
        elif depth < 4:
            # Holes and tight bends can require more than one simple polygon.
            h, w = region.shape
            if w >= h:
                yield from _outlines(region[:, :w // 2], left, top, depth + 1)
                yield from _outlines(region[:, w // 2:], left + w // 2, top, depth + 1)
            else:
                yield from _outlines(region[:h // 2], left, top, depth + 1)
                yield from _outlines(region[h // 2:], left, top + h // 2, depth + 1)


def _clipped_outlines(read_safe, width, height, candidates, adaptive):
    for index, points in enumerate(candidates if candidates is not None else (None,)):
        x0, y0 = map(min, zip(*points)) if points is not None else (0, 0)
        x1, y1 = map(max, zip(*points)) if points is not None else (width - 1, height - 1)
        for y in range(y0, y1 + 1, WINDOW):
            for x in range(x0, x1 + 1, WINDOW):
                w, h = min(WINDOW, x1 + 1 - x), min(WINDOW, y1 + 1 - y)
                safe = read_safe(x, y, w, h)
                if not safe.any():
                    continue
                if points is not None:
                    safe = safe & _viewer_pixels(points, x, y, w, h, adaptive)
                elif w * h >= MIN_AREA and min(w, h) >= 3 and safe.all():
                    yield {'candidate': index, 'points': [[x, y], [x+w-1, y], [x+w-1, y+h-1], [x, y+h-1]]}
                    continue
                for polygon in _outlines(safe, x, y):
                    yield {'candidate': index, 'points': polygon}


def clip_surface(read_safe, width, height, candidates, adaptive, surface):
    outlines = _clipped_outlines(read_safe, width, height, candidates, adaptive)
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


def clip(band, width, height, candidates, radius, adaptive):
    structure = np.ones((2 * radius + 1, 2 * radius + 1), dtype=bool)

    def read_safe(x, y, w, h):
        left, top = max(0, x - radius), max(0, y - radius)
        right, bottom = min(width, x + w + radius), min(height, y + h + radius)
        pixels = band.ReadAsArray(left, top, right - left, bottom - top)
        if pixels is None or np.any((pixels != 0) & (pixels != 1) & (pixels != 255)):
            raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：PAN 水体掩膜无效')
        return binary_erosion(pixels == 1, structure)[y-top:y-top+h, x-left:x-left+w]

    return clip_surface(read_safe, width, height, candidates, adaptive, 'water')


def clip_product(plan, alignment, candidates, radius, adaptive):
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
                    grid = RpcWaterGrid(gdal, pan, mss, plan[1] / 'water.tif')
                    if grid.height != alignment['assumed_height_m']:
                        raise GridUnavailable('RPC 假设高程已改变')
                    return clip(grid, width, height, candidates, radius, adaptive)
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
            return clip(product.GetRasterBand(1), width, height, candidates, radius, adaptive)
    except (RasterUnavailable, RuntimeError) as exc:
        raise WaterUnavailable('invalid_water_mask', '仅修复水面不可用：无法读取 PAN 水体掩膜') from exc
