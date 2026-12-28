"""Bounded native-DN preview and transactional publication of PAN fine-tunes."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
import uuid
import xml.etree.ElementTree as ET

import numpy as np

from SR_code.variants import repair_sr
from backend.services.edge_compensation import compensate
from SR_code.variants.repair_samples import VALID, MASK, SELECTED, FineTuneConflict, array, sharpen_detail
from backend.pathguard import ensure_allowed, is_preview_only
from backend.services import block_advanced, scene_search
from backend.services.mask import rasterize_polygons
from backend.services.preview_jpg import source_revision
from backend.services.raster_window import _gdal, _raster_io

MAX_REGION_EDGE = 1280
NATIVE_WINDOW_SIDE = 4096
MAX_BLOCK_PIXELS = NATIVE_WINDOW_SIDE ** 2
MAX_BLOCK_PREVIEW_EDGE = 16384
CONTEXT = 96
# Original SR masks use the native preview budget. MAX_REGION_EDGE applies
# only to an explicitly supplied local polygon.
MAX_REGION_PIXELS = MAX_BLOCK_PIXELS
MAX_MASK_WINDOW_EDGE = MAX_BLOCK_PREVIEW_EDGE - 2 * CONTEXT
BLOCK = 1024


def published_body(source):
    source = ensure_allowed(source, kind='file')
    if is_preview_only(source):
        raise FineTuneConflict('当前影像仅供预览')
    pinned = 'PAN.tif' if scene_search.gf07_pan_body(source.parent) == source else None
    _, body = repair_sr.repair_body(source.parent, pinned)
    if body != source:
        raise FineTuneConflict('请打开已完成局部 SR 的正式 PAN')
    return body


@dataclass(frozen=True)
class Binding:
    body: Path
    mask: Path | None
    identity: list
    mask_identity: list | None
    receipt: Path | None
    receipt_identity: list | None
    task_id: int | None
    polygon_only: bool = False


def repository(body):
    folder = body.parent / 'Debug' / '.sr-fine-tune'
    if folder.is_symlink():
        raise FineTuneConflict('微调版本目录不能指向其他位置')
    return folder


def read_state(body):
    path = repository(body) / 'versions.json'
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'active': None, 'current': None, 'events': [], 'pending': None}
    if state.get('schema') != 1:
        raise FineTuneConflict('微调版本记录无法识别')
    return state


def bind(store, body, state):
    identity = repair_sr.pan_identity(body)
    saved = state['current']
    if saved and (identity != saved['identity'] or saved['task_id'] is None):
        saved = None
    rows = [store.get_sr_task_by_id(saved['task_id'])] if saved else store.list_completed_sr_tasks_for_scene(body.parent)
    for task in rows:
        if not task or task['status'] != 'COMPLETED' or not task['config_xml']:
            continue
        params = task.get('params') or {}
        if not params.get('lq_path') or Path(params['lq_path']).resolve() != body.parent:
            continue
        config = Path(task['config_xml'])
        try:
            content = config.read_bytes()
            root = ET.fromstring(content)
            if root.findtext('RepairMode') != repair_sr.MODE:
                continue
            if Path(root.findtext('DatarootLQ')).resolve() != body.parent:
                continue
            receipt = body.parent / 'Debug' / ('_SRREPAIR_' + hashlib.sha256(content).hexdigest() + '.json')
            receipt_identity = repair_sr.pan_identity(receipt)
            result = json.loads(receipt.read_text(encoding='utf-8'))
            if result['mode'] != repair_sr.MODE or Path(result['output']).resolve() != body:
                continue
            if saved:
                if receipt_identity != saved['receipt_identity']:
                    raise FineTuneConflict('原 SR 回执已变化')
            elif result['output_signature'] != repair_sr.signature(body):
                continue
            mask = ensure_allowed(Path(root.findtext('MaskPath')), kind='file')
            if mask == body:
                continue
            mask_identity = repair_sr.pan_identity(mask)
            proof = result.get('publication_mask')
            if proof:
                verified = Path(proof['path']).resolve() == mask and proof['identity'] == mask_identity
            else:
                # Legacy queued configs pinned size, mtime and inode. Some
                # older configurations have no proof and must be rebound.
                revision = json.loads(root.findtext('RepairRevision') or '{}')
                verified = revision.get('mask') == repair_sr.signature(mask)
                land = result.get('land_constraint')
                if land:
                    repair_sr.verify_land_mask(land, mask)
                    verified = True
            if verified and (not saved or mask_identity == saved.get('mask_identity')):
                return Binding(body, mask, identity, mask_identity, receipt, receipt_identity, task['task_id'])
        except FineTuneConflict:
            raise
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError):
            continue
    raise FineTuneConflict('找不到与正式 PAN 版本匹配的已完成局部 SR 和有效掩码，请重新绑定有效修复掩码')


def bind_compression_block(store, body, state):
    return Binding(body, None, repair_sr.pan_identity(body), None, None, None, None, polygon_only=True)


def assert_binding(binding):
    changes = ((binding.body, binding.identity), (binding.mask, binding.mask_identity),
               (binding.receipt, binding.receipt_identity))
    if any(path is not None and repair_sr.pan_identity(path) != identity for path, identity in changes):
        raise FineTuneConflict('PAN、掩码或 SR 回执已变化，请重新打开微调')


@contextmanager
def raster(path, update=False):
    gdal = _gdal()
    with _raster_io(gdal, {}):
        ds = repair_sr._open(gdal, path, update)
        try:
            # A single atomic rename can publish a self-contained TIFF.
            if ds.GetDriver().ShortName != 'GTiff' or any(
                Path(file).resolve() != path.resolve() for file in ds.GetFileList()
            ):
                raise FineTuneConflict('当前 TIFF 依赖外部辅助文件，无法安全原子发布')
            yield ds
        finally:
            if hasattr(ds, 'Close'):
                ds.Close()
            else:
                ds.FlushCache()


def properties(ds):
    gdal = _gdal()
    band = ds.GetRasterBand(1)
    if ds.RasterCount != 1 or band.DataType != gdal.GDT_UInt16:
        raise FineTuneConflict('微调支持单波段 UInt16 PAN')
    fields = {key: value for key, value in band.GetMetadata().items()
              if not key.startswith('STATISTICS_')}
    bits = int(band.GetMetadataItem('NBITS', 'IMAGE_STRUCTURE') or 16)
    if not 1 <= bits <= 16:
        raise FineTuneConflict('当前 TIFF 位深无效')
    levels = [(band.GetOverview(i).XSize, band.GetOverview(i).YSize)
              for i in range(band.GetOverviewCount())]
    return {
        'size': (ds.RasterXSize, ds.RasterYSize), 'type': band.DataType, 'bits': bits,
        'geo': ds.GetGeoTransform(), 'projection': ds.GetProjection(),
        'gcps': (ds.GetGCPProjection(), [(p.GCPPixel, p.GCPLine, p.GCPX, p.GCPY, p.GCPZ)
                                        for p in (ds.GetGCPs() or ())]),
        'rpc': ds.GetMetadata('RPC'), 'geolocation': ds.GetMetadata('GEOLOCATION'),
        'nodata': band.GetNoDataValue(), 'mask_flags': band.GetMaskFlags(),
        'scale': band.GetScale(), 'offset': band.GetOffset(), 'unit': band.GetUnitType(),
        'color': band.GetColorInterpretation(), 'band': fields, 'dataset': ds.GetMetadata(),
        'overviews': levels,
    }


def native_mask(mask, box, size):
    x, y, w, h = box
    if mask.RasterCount != 1:
        raise FineTuneConflict('原修复掩码不是单波段')
    mw, mh = mask.RasterXSize, mask.RasterYSize
    if (mw, mh) == size:
        return array(mask.GetRasterBand(1), box) != 0
    if mw > size[0] or mh > size[1]:
        raise FineTuneConflict('原修复掩码与 PAN 网格不匹配')
    # Inverse pixel-center mapping from the adapter's nearest GDAL expansion.
    cols = ((2 * np.arange(x, x + w) + 1) * mw) // (2 * size[0])
    rows = ((2 * np.arange(y, y + h) + 1) * mh) // (2 * size[1])
    left, top = int(cols[0]), int(rows[0])
    data = array(mask.GetRasterBand(1), (left, top, int(cols[-1]) - left + 1,
                                        int(rows[-1]) - top + 1))
    return data[np.ix_(rows - top, cols - left)] != 0


def crop_box(size, region, padding=0):
    x, y, w, h = region
    left, top = max(0, x - padding), max(0, y - padding)
    right, bottom = min(size[0], x + w + padding), min(size[1], y + h + padding)
    return left, top, right - left, bottom - top


def polygon_region(size, polygon, *, compression_block=False):
    if len(polygon) < 3 or len(polygon) > 512 or any(
            len(point) != 2 or any(type(v) is not int for v in point)
            or not (0 <= point[0] < size[0] and 0 <= point[1] < size[1]) for point in polygon):
        raise ValueError('ROI 顶点超出 PAN 范围')
    xs, ys = zip(*polygon)
    x, y = min(xs), min(ys)
    w, h = max(xs) - x + 1, max(ys) - y + 1
    if compression_block:
        # The visible hit only chooses a block. Preview and writes need the same full extent.
        preview = crop_box(size, (x, y, w, h), CONTEXT)
        if w * h > MAX_BLOCK_PIXELS or max(preview[2:]) > MAX_BLOCK_PREVIEW_EDGE:
            raise ValueError('压缩块超出整块预览范围，请拆分掩码后再修复')
    elif max(w, h) > MAX_REGION_EDGE:
        raise ValueError(f'请选择边长不超过 {MAX_REGION_EDGE} 像素的局部 ROI')
    return x, y, w, h


def polygon_pixels(region, polygon):
    x, y, w, h = region
    return rasterize_polygons(w, h, [[(px - x, py - y) for px, py in polygon]]) != 0


def valid_pixels(band, box, gdal, pixels=None):
    nodata = band.GetNoDataValue()
    valid = np.ones((box[3], box[2]), dtype=bool)
    if nodata is not None:
        valid &= (pixels if pixels is not None else array(band, box)) != nodata
    if not band.GetMaskFlags() & gdal.GMF_ALL_VALID:
        valid &= array(band.GetMaskBand(), box) != 0
    return valid


def region_eligible(binding, center, polygon, viewport):
    """Check the visible part of the same edit window that /open will use."""
    assert_binding(binding)
    gdal = _gdal()
    with raster(binding.body) as pan, raster(binding.mask) as mask:
        size = pan.RasterXSize, pan.RasterYSize
        band = pan.GetRasterBand(1)
        if pan.RasterCount != 1 or band.DataType != gdal.GDT_UInt16:
            return False
        left, top, right, bottom = viewport
        if not (0 <= left < right <= size[0] and 0 <= top < bottom <= size[1]):
            return False
        (x, y, w, h), _ = edit_region(mask, size, center, polygon)
        x0, y0, x1, y1 = max(x, left), max(y, top), min(x + w, right), min(y + h, bottom)
        if x1 <= x0 or y1 <= y0:
            return False
        visible = x0, y0, x1 - x0, y1 - y0
        selected = native_mask(mask, visible, size)
        if polygon:
            selected &= polygon_pixels(visible, polygon)
        if not selected.any():
            return False
        eligible = bool((selected & valid_pixels(band, visible, gdal)).any())
    assert_binding(binding)
    return eligible


def mask_region(mask, size, center):
    if mask.RasterCount != 1:
        raise FineTuneConflict('原修复掩码不是单波段')
    mw, mh = mask.RasterXSize, mask.RasterYSize
    if mw > size[0] or mh > size[1]:
        raise FineTuneConflict('原修复掩码与 PAN 网格不匹配')
    cx, cy = center
    if not (0 <= cx < size[0] and 0 <= cy < size[1]):
        raise ValueError('视野中心超出 PAN 范围')

    def edges(indices, mask_size, pan_size):
        # First PAN pixel mapped to each mask column/row by native_mask.
        return (2 * indices * pan_size + mask_size - 1) // (2 * mask_size)

    x_edges = edges(np.arange(mw + 1, dtype=np.int64), mw, size[0])
    y_edges = edges(np.arange(mh + 1, dtype=np.int64), mh, size[1])
    x_near = np.clip(cx, x_edges[:-1], x_edges[1:] - 1)
    y_near = np.clip(cy, y_edges[:-1], y_edges[1:] - 1)
    x_distance, y_distance = (x_near - cx) ** 2, (y_near - cy) ** 2
    occupied_x = np.zeros(mw, dtype=bool)
    occupied_y = np.zeros(mh, dtype=bool)
    band = mask.GetRasterBand(1)
    left, top, right, bottom = size[0], size[1], 0, 0
    nearest = None
    best_distance = float('inf')
    for y in range(0, mh, BLOCK):
        for x in range(0, mw, BLOCK):
            w, h = min(BLOCK, mw - x), min(BLOCK, mh - y)
            active = array(band, (x, y, w, h)) != 0
            rows = np.flatnonzero(active.any(axis=1))
            if not rows.size:
                continue
            cols = np.flatnonzero(active.any(axis=0))
            occupied_x[x + cols] = True
            occupied_y[y + rows] = True
            left = min(left, int(x_edges[x + cols[0]]))
            right = max(right, int(x_edges[x + cols[-1] + 1]))
            top = min(top, int(y_edges[y + rows[0]]))
            bottom = max(bottom, int(y_edges[y + rows[-1] + 1]))
            dx, dy = x_distance[x:x + w], y_distance[y:y + h]
            if dx.min() + dy.min() < best_distance:
                distances = np.where(active, dy[:, None] + dx, np.iinfo(np.int64).max)
                row, col = np.unravel_index(distances.argmin(), active.shape)
                if distances[row, col] < best_distance:
                    best_distance = distances[row, col]
                    nearest = int(x_near[x + col]), int(y_near[y + row])
    if nearest is None:
        raise FineTuneConflict('原修复掩码中没有可微调的像元')

    width, height = right - left, bottom - top
    if max(width, height) <= NATIVE_WINDOW_SIDE and width*height <= MAX_REGION_EDGE**2:
        return (left, top, width, height), True

    # Do not turn distant islands into a single long edit across empty PAN.
    # Keep a continuous stripe intact even when it spans many mask tiles.
    def span(occupied, edges, anchor):
        indices = np.flatnonzero(occupied)
        gaps = np.flatnonzero(edges[indices[1:]] - edges[indices[:-1]+1] >= 2*CONTEXT)
        starts = edges[indices[np.r_[0, gaps+1]]]
        ends = edges[indices[np.r_[gaps, len(indices)-1]]+1]
        k = np.searchsorted(ends, anchor, side='right')
        return int(starts[k]), int(ends[k])

    left, right = span(occupied_x, x_edges, nearest[0])
    top, bottom = span(occupied_y, y_edges, nearest[1])
    complete = right-left == width and bottom-top == height
    width, height = right-left, bottom-top
    if max(width,height) <= MAX_MASK_WINDOW_EDGE and width*height <= MAX_REGION_PIXELS:
        if complete:
            return (left, top, width, height), True
        w, h = width, height
    else:
        # Preserve the short axis whenever possible. The long axis must
        # leave room for the native scoring halo on both sides.
        w = min(width, MAX_MASK_WINDOW_EDGE, MAX_REGION_PIXELS // min(height,NATIVE_WINDOW_SIDE))
        h = min(height, MAX_MASK_WINDOW_EDGE, MAX_REGION_PIXELS // w)
    x = min(max(left, nearest[0] - w // 2), right - w)
    y = min(max(top, nearest[1] - h // 2), bottom - h)
    # X/Y projections can include other islands. Remove empty margins so
    # the scoring denominator follows the actual local mask.
    local = native_mask(mask, (x,y,w,h), size)
    cols = np.flatnonzero(local.any(axis=0))
    rows = np.flatnonzero(local.any(axis=1))
    return (x+int(cols[0]), y+int(rows[0]), int(np.ptp(cols))+1, int(np.ptp(rows))+1), False


def edit_region(mask, size, center, polygon):
    if polygon:
        return polygon_region(size, polygon), False
    return mask_region(mask, size, center)


def frozen_window(binding, center, polygon):
    assert_binding(binding)
    polygon_only = getattr(binding, 'polygon_only', False)
    if polygon_only and not polygon:
        raise ValueError('请选择一个可见的压缩块掩码')
    with raster(binding.body) as pan, (nullcontext() if polygon_only else raster(binding.mask)) as mask:
        spec = properties(pan)
        size = spec['size']
        if polygon_only:
            region = polygon_region(size, polygon, compression_block=True)
            complete = True
        else:
            region, complete = edit_region(mask, size, center, polygon)
        box = crop_box(size, region, CONTEXT)
        x, y, w, h = box
        rx, ry, rw, rh = region
        band = pan.GetRasterBand(1)
        pixels = array(band, box)
        valid = valid_pixels(band, box, _gdal(), pixels)
        native = polygon_pixels(box, polygon) if polygon_only else native_mask(mask, box, size)
        flags = valid.astype(np.uint8) * VALID | native.astype(np.uint8) * MASK
        core = np.s_[ry - y:ry - y + rh, rx - x:rx - x + rw]
        included = valid[core] & native[core]
        if polygon and not polygon_only:
            included &= polygon_pixels(region, polygon)
        flags[core] |= included.astype(np.uint8) * SELECTED
        if not included.any():
            raise FineTuneConflict('所选范围没有有效修复像元，请在 Viewer 选中原修复区域附近的 ROI')
        pivot = float(pixels[core][included].mean(dtype=np.float64))
        black, white = np.percentile(pixels[valid], [2, 98])
        white = max(black + 1, white)
    assert_binding(binding)
    upper = (1 << spec['bits']) - 1
    return pixels, flags, {
        'box': box, 'region': region, 'pivot': pivot, 'black': float(black), 'white': float(white),
        'nodata': spec['nodata'], 'upper': upper, 'count': int(included.sum()),
        'mask_complete': complete,
        'rectangle': bool(polygon_only and len(polygon) == 4 and native[core].all()),
        'brightness_step': max(16, min(512, int((white - black) * .18))),
    }


def previous_window(binding, box, *, compression=False):
    state = read_state(binding.body)
    if not state['current'] or state['current']['identity'] != binding.identity:
        return None
    for event in reversed(state['events']):
        if event['id'] != state['active'] or event['action'] != 'apply':
            continue
        if compression and (event.get('task_id') is not None or not event.get('polygon')
                            or event.get('source_path') != str(binding.body)
                            or isinstance(event.get('parameters'), dict) and
                            ('residual' in event['parameters'] or 'history' in event['parameters'])):
            return None
        path = repository(binding.body) / event['backup']
        if (not re.fullmatch(r'[a-f0-9]{32}\.before\.tif', event['backup'])
                or path.is_symlink() or not path.is_file()
                or repair_sr.pan_identity(path) != event['backup_identity']):
            return None
        with raster(path) as ds:
            band = ds.GetRasterBand(1)
            prior = array(band, box).astype(float)
            prior[~valid_pixels(band, box, _gdal(), prior)] = np.nan
        if repair_sr.pan_identity(path) == event['backup_identity']:
            return prior
    return None


def adjust(pixels, flags, meta, params, *, check_nodata=True, preclip=None, cache=None):
    target = (flags & SELECTED) != 0
    if block_advanced.active(params):
        original, detail = block_advanced.transform(pixels, target, params, cache)
    else:
        original = pixels[target]
        detail = None
        if params['sharpness']:
            scale = params.get('sharpScale', 3)
            if scale == 3:
                detail = sharpen_detail(pixels, flags, target)
            else:
                valid = (flags & (MASK | VALID)) == (MASK | VALID)
                detail = block_advanced.scaled_detail(pixels, valid, target, scale)

    def capture(values):
        preclip[target] = values

    result, _, _ = repair_sr.compensate_dn(original, detail, meta['pivot'], params['brightness'],
                                           params['sharpness'], params['contrast'], 0, meta['upper'],
                                           capture=capture if preclip is not None else None)
    if check_nodata and meta['nodata'] is not None and np.any(result == meta['nodata']):
        raise ValueError('当前参数会把有效像元变为 NoData，请调整参数')
    output = pixels.copy()
    output[target] = result
    return output


def sync_directory(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def sync_file(path):
    with path.open('rb+') as stream:
        os.fsync(stream.fileno())


def save(body, state):
    folder = repository(body)
    temp = folder / 'versions.tmp'
    with temp.open('w', encoding='utf-8') as stream:
        json.dump({**state, 'schema': 1}, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, folder / 'versions.json')
    sync_directory(folder)


def same_bytes(src, dst):
    with src.open('rb') as original, dst.open('rb') as copy:
        while True:
            before = original.read(8 * 1024 ** 2)
            if before != copy.read(8 * 1024 ** 2):
                return False
            if not before:
                return True


def copy_full(src, dst):
    shutil.copyfile(src, dst)
    shutil.copymode(src, dst)
    sync_file(dst)


def write_crop(candidate, box, data):
    write_crops(candidate, [(box, data)])


def write_crops(candidate, patches):
    with raster(candidate, update=True) as dst:
        band = dst.GetRasterBand(1)
        for box, data in patches:
            if band.WriteArray(data, box[0], box[1]) not in (None, 0):
                raise ValueError('微调候选写入失败')
        for key in tuple(band.GetMetadata()):
            if key.startswith('STATISTICS_'):
                band.SetMetadataItem(key, None)
        if band.GetOverviewCount():
            levels = [round(dst.RasterXSize / band.GetOverview(i).XSize)
                      for i in range(band.GetOverviewCount())]
            if dst.BuildOverviews('NEAREST', levels) not in (None, 0):
                raise ValueError('无法更新 TIFF 内部金字塔')
    sync_file(candidate)


def verify_tiff(before, candidate, box, expected):
    verify_crops(before, candidate, [(box, expected)])


def verify_crops(before, candidate, patches):
    with raster(before) as src, raster(candidate) as dst:
        if properties(src) != properties(dst):
            raise ValueError('候选 TIFF 的尺寸、位深、地理参考或元数据发生变化')
        width, height = src.RasterXSize, src.RasterYSize
        first, second = src.GetRasterBand(1), dst.GetRasterBand(1)
        for y in range(0, height, 256):
            for x in range(0, width, BLOCK):
                w, h = min(BLOCK, width - x), min(256, height - y)
                want = array(first, (x, y, w, h))
                for (bx, by, bw, bh), expected in patches:
                    left, top, right, bottom = max(x, bx), max(y, by), min(x + w, bx + bw), min(y + h, by + bh)
                    if left < right and top < bottom:
                        want[top-y:bottom-y, left-x:right-x] = expected[top-by:bottom-by, left-bx:right-bx]
                if not np.array_equal(want, array(second, (x, y, w, h))):
                    raise ValueError('候选 TIFF 包含计划外的 DN 变化')
                if not first.GetMaskFlags() & _gdal().GMF_ALL_VALID:
                    window = x, y, w, h
                    if not np.array_equal(array(first.GetMaskBand(), window), array(second.GetMaskBand(), window)):
                        raise ValueError('候选 TIFF 的有效像元掩码发生变化')


def digest(data):
    return hashlib.sha256(np.asarray(data, dtype='<u2').tobytes()).hexdigest()


def finish(body, state, action):
    pending = state['pending']
    record = dict(pending)
    record['action'] = action
    record['finished_at'] = time.time()
    record['result_identity'] = repair_sr.pan_identity(body)
    current = {key: record[key] for key in ('task_id', 'receipt_identity', 'mask_identity')}
    current['identity'] = record['result_identity']
    committed = {**state, 'current': current, 'pending': None,
                 'active': record['next_active'] if action in ('apply', 'undo') else state['active'],
                 'events': [*state['events'], record]}
    save(body, committed)
    state.update(committed)


def recover(body, state):
    pending = state['pending']
    if not pending:
        return
    version = pending['id']
    if (not re.fullmatch(r'[a-f0-9]{32}', version)
            or pending['candidate'] != version + '.candidate.tif'
            or pending['backup'] != version + '.before.tif'):
        raise FineTuneConflict('未完成发布的版本路径无法验证')
    folder = repository(body)
    candidate = folder / pending['candidate']
    backup = folder / pending['backup']
    current = repair_sr.signature(body)
    if current == pending['old_signature']:
        candidate.unlink(missing_ok=True)
        backup.unlink(missing_ok=True)
        state['pending'] = None
        save(body, state)
        return
    if current == pending['backup_signature']:
        finish(body, state, 'restore')
        return
    if current != pending['candidate_signature']:
        raise FineTuneConflict('检测到未完成发布和外部 PAN 变化，请核对版本记录')
    if backup.is_symlink() or repair_sr.pan_identity(backup) != pending['backup_identity']:
        raise FineTuneConflict('正式路径已切换，独立备份版本无法核验')
    try:
        with raster(body) as published, raster(backup) as previous:
            checks = pending.get('patch_checks') or [(pending['box'], pending['digest'])]
            if properties(published) != properties(previous) or any(
                    digest(array(published.GetRasterBand(1), box)) != expected for box, expected in checks):
                raise ValueError('正式 TIFF 发布后未通过校验')
    except (OSError, RuntimeError, ValueError):
        if repair_sr.pan_identity(backup) != pending['backup_identity']:
            raise FineTuneConflict('正式 TIFF 校验失败，备份身份无法验证')
        with raster(backup) as previous:
            properties(previous)
        os.replace(backup, body)
        sync_directory(body.parent)
        sync_directory(folder)
        finish(body, state, 'restore')
        raise FineTuneConflict('正式 TIFF 发布后未通过校验，已从独立备份恢复')
    sync_directory(body.parent)
    sync_directory(folder)
    finish(body, state, pending['action'])


def describe(body, state):
    saved = state['current']
    active = state['active'] if saved and saved['identity'] == repair_sr.pan_identity(body) else None
    return {'revision': source_revision(body), 'undo_available': active is not None, 'version': active}


def prepare_block_patches(binding, blocks, params, *, independent=None):
    minimum = 1 if independent is not None else 2
    if not binding.polygon_only or not minimum <= len(blocks) <= 16:
        raise ValueError('请选择 2–16 个压缩块')
    patches = []
    changed = 0
    for index, (center, polygon) in enumerate(blocks):
        current, cached = independent[index] if independent is not None else (params, None)
        if cached is not None:
            (region, patch), count = cached
        else:
            pixels, flags, meta = frozen_window(binding, center, polygon)
            adjusted = adjust(pixels, flags, meta, current)
            count = int(np.count_nonzero(adjusted != pixels))
            region = meta['region']
            x, y, w, h = region
            ox, oy = meta['box'][:2]
            patch = adjusted[y-oy:y-oy+h, x-ox:x-ox+w].copy()
        x, y, w, h = region
        if any(x < bx+bw and bx < x+w and y < by+bh and by < y+h for (bx, by, bw, bh), _ in patches):
            raise ValueError('选中块的修复窗口重叠，请分批应用')
        patches.append((region, patch))
        changed += count
    return patches, changed


def edge_preview(binding, blocks, params, confirm, snapshot, cache=None):
    if not binding.polygon_only or not 1 <= len(blocks) <= 16:
        raise ValueError('请选择 1–16 个压缩块')
    patches, reports, changed = [], [], 0
    used = 0
    for center, polygon in blocks:
        pixels, flags, meta = snapshot(center, polygon)
        x, y, w, h = meta['region']
        used += w*h*2
        if used > 128*1024**2:
            raise ValueError('候选超过 128 MiB，请分批预览')
        if any(x < bx+bw and bx < x+w and y < by+bh and by < y+h for (bx, by, bw, bh), _ in patches):
            raise ValueError('选中块的修复窗口重叠，请分批应用')
        ox, oy = meta['box'][:2]
        core = np.s_[y-oy:y-oy+h, x-ox:x-ox+w]
        advanced = block_advanced.active(params)
        smart = params.get('edge_compensation', True)
        preclip = pixels.astype(float if advanced else np.float32) if advanced or meta['rectangle'] else None
        first = adjust(pixels, flags, meta, params, check_nodata=False, preclip=preclip,
                       cache=cache if len(blocks) == 1 and w*h <= 1024**2 else None)
        if smart and meta['rectangle']:
            # Other selected blocks cannot supply independent background samples.
            if len(blocks) > 1:
                flags = flags.copy()
            for _, other in blocks:
                if other != polygon:
                    flags[polygon_pixels(meta['box'], other)] &= np.uint8(255-VALID)
            final, report = compensate(pixels, first, flags, meta, confirm, preclip=preclip)
        else:
            final = first
            report = dict(bands=[], references={}, high=[], medium=[], restored=0, skipped=True)
        if advanced:
            rounded = np.rint(preclip[core])
            clipped = ((rounded < 0) & (final[core] == 0)) | ((rounded > meta['upper']) & (final[core] == meta['upper']))
            report['clipped'] = int(np.count_nonzero(clipped & (final[core] != pixels[core])))
            report['disabled'] = not smart
        del preclip
        if params.get('regions'):
            from backend.services.local_restore import blend
            if not meta['rectangle'] or len(blocks) != 1:
                raise ValueError('请对每个矩形块独立设置局部还原')
            final, report['local'] = blend(pixels, final, (flags & VALID) != 0,
                                            meta['box'], params['regions'], meta['nodata'])
            report['disabled'] = not smart
        report['invalid'] = bool(meta['nodata'] is not None and
                                 np.any(final[flags & SELECTED != 0] == meta['nodata']))
        changed += int(np.count_nonzero(final != pixels))
        patches.append((meta['region'], final[core].copy()))
        reports.append({**report, 'box': meta['box']})
    assert_binding(binding)
    return patches, changed, reports


def transact(binding, center, polygon, params, *, undo=False, blocks=None, prepared=None):
    body = binding.body
    with repair_sr.repair_run_directory(body.parent / 'Debug', body):
        folder = repository(body)
        folder.mkdir(exist_ok=True)
        if folder.stat().st_dev != body.stat().st_dev:
            raise FineTuneConflict('PAN 与微调版本目录不在同一文件系统')
        sync_directory(folder.parent)
        state = read_state(body)
        recover(body, state)
        assert_binding(binding)
        if state['current'] and state['current']['identity'] != binding.identity:
            state['active'] = None
        patch_checks = None
        region = None
        if undo:
            previous = next((event for event in reversed(state['events'])
                             if event['action'] == 'apply' and event['id'] == state['active']), None)
            if previous is None:
                raise FineTuneConflict('没有可撤销的微调版本')
            restore = folder / previous['backup']
            if (not re.fullmatch(r'[a-f0-9]{32}\.before\.tif', previous['backup'])
                    or restore.is_symlink() or repair_sr.pan_identity(restore) != previous['backup_identity']):
                raise FineTuneConflict('备份文件版本已变化，无法撤销')
            box = previous['box']
        elif blocks is not None:
            patches, changed = prepared if prepared is not None else prepare_block_patches(binding, blocks, params)
            if not changed:
                return {**describe(body, state), 'changed': 0}
            box = patches[0][0]
            patch_checks = [(window, digest(values)) for window, values in patches]
        else:
            pixels, flags, meta = frozen_window(binding, center, polygon)
            box = meta['box']
            region = meta['region']
            adjusted = adjust(pixels, flags, meta, params)
            changed = int(np.count_nonzero(adjusted != pixels))
            if not changed:
                return {**describe(body, state), 'changed': 0}
        if shutil.disk_usage(folder).free < binding.identity[2] * 2:
            raise ValueError('盘阵空间不足，无法同时保留完整候选和独立备份')
        version = uuid.uuid4().hex
        candidate = folder / (version + '.candidate.tif')
        backup = folder / (version + '.before.tif')
        pending = {
            'id': version, 'action': 'undo' if undo else 'apply', 'recorded_at': time.time(),
            'parent': state['active'], 'next_active': previous['parent'] if undo else version,
            'task_id': binding.task_id, 'receipt_identity': binding.receipt_identity,
            'receipt_path': str(binding.receipt) if binding.receipt is not None else None, 'source_path': str(body),
            'mask_identity': binding.mask_identity, 'mask_path': str(binding.mask) if binding.mask is not None else None,
            'old_signature': repair_sr.signature(body), 'candidate_signature': None, 'backup_signature': None,
            'candidate': candidate.name, 'backup': backup.name, 'box': box,
            'parameters': params, 'region': region, 'polygon': polygon,
            'changed': None if undo else changed,
        }
        if blocks is not None:
            pending['blocks'] = blocks
        state['pending'] = pending
        save(body, state)
        try:
            copy_full(body, backup)
            if not same_bytes(body, backup):
                raise ValueError('独立备份校验失败')
            copy_full(restore if undo else body, candidate)
            if undo:
                with raster(candidate) as dst, raster(backup) as src:
                    if properties(dst) != properties(src) or not same_bytes(restore, candidate):
                        raise ValueError('撤销候选校验失败')
                    adjusted = array(dst.GetRasterBand(1), box)
                    if previous.get('patch_checks'):
                        patch_checks = [(window, digest(array(dst.GetRasterBand(1), window)))
                                        for window, _ in previous['patch_checks']]
            elif blocks is not None:
                write_crops(candidate, patches)
                verify_crops(backup, candidate, patches)
            else:
                write_crop(candidate, box, adjusted)
                verify_tiff(backup, candidate, box, adjusted)
            prior_stamp = body.stat().st_mtime_ns
            stamp = max(time.time_ns(), prior_stamp + 1)
            os.utime(candidate, ns=(stamp, stamp))
            if candidate.stat().st_mtime_ns == prior_stamp:
                stamp = prior_stamp + 1_000_000_000
                os.utime(candidate, ns=(stamp, stamp))
            if candidate.stat().st_mtime_ns == prior_stamp:
                raise ValueError('文件系统未能生成独立 PAN 版本时间戳')
            sync_file(candidate)
            pending.update(candidate_signature=repair_sr.signature(candidate),
                           backup_signature=repair_sr.signature(backup),
                           backup_identity=repair_sr.pan_identity(backup),
                           digest=patch_checks[0][1] if patch_checks else digest(adjusted))
            if patch_checks:
                pending['patch_checks'] = patch_checks
            save(body, state)
            assert_binding(binding)
            if (repair_sr.signature(candidate) != pending['candidate_signature']
                    or repair_sr.pan_identity(backup) != pending['backup_identity']):
                raise FineTuneConflict('候选或备份已发生变化')
            os.replace(candidate, body)
            recover(body, state)
        except BaseException as exc:
            if state['pending']:
                if repair_sr.signature(body) == pending['old_signature']:
                    recover(body, state)
                elif isinstance(exc, OSError):
                    raise FineTuneConflict('正式路径已切换，提交记录待核对。请重新打开微调以恢复事务状态') from exc
            raise
        if os.getenv('SR_TRAINING_DIR'):
            try:
                from backend.services.training_capture import capture_repair

                def windows():
                    with raster(backup) as src, raster(body) as dst:
                        for window, _ in patch_checks or [(box, None)]:
                            yield window, array(src.GetRasterBand(1), window), array(dst.GetRasterBand(1), window)

                single = not undo and blocks is None
                capture_repair(state['events'][-1], windows, flags if single else None,
                               meta if single else None)
            except Exception as exc:
                logging.getLogger(__name__).warning("Training capture failed root=%s error=%s",
                                                    os.getenv("SR_TRAINING_DIR"), type(exc).__name__)
        return {**describe(body, state), 'changed': pending['changed']}
