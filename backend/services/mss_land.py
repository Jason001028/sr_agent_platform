"""Execution constraints on verified embedded GeoTIFF or registered GF07 grids."""
import hashlib
import json
import math
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path

import numpy as np
from PIL import Image

from backend.pathguard import PathDeniedError
from backend.services import batch_mask, mss_water
from backend.services import sc_pan_registration as sc
from backend.services.pan_water_grid import GridUnavailable
from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io
from backend.services.rpc_water_preview import RpcWaterGrid, load_registration

VERSION = 'mss-land.v4'
METHOD = 'exact_embedded_geotiff_footprint'
SC_METHOD = 'paired_rpc_sc_nearest'
LAND, WATER, UNCERTAIN = 0, 1, 2
WaterUnavailable = mss_water.WaterUnavailable


def _profile(satellite, sensor, method=METHOD):
    try:
        path = Path(os.environ['SR_MSS_EXEC_PROFILE']).resolve(strict=True)
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError('profile too large')
        profile = json.loads(raw)
        for key in ('profile_id', 'verification_ref'):
            if not isinstance(profile[key], str) or not profile[key].strip():
                raise ValueError(key)
        if (profile['satellite'], profile['sensor'], profile['registration_method']) != (
                satellite, sensor, method):
            raise ValueError('profile scope mismatch')
        fields = ('land_threshold', 'water_threshold', 'shoreline_pan_pixels',
                  'registration_error_pan_pixels')
        for key in fields:
            value = profile[key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(key)
        if not -1 <= profile['land_threshold'] < profile['water_threshold'] <= 1:
            raise ValueError('threshold ordering')
        if any(not 0 <= profile[key] <= 256 for key in fields[2:]):
            raise ValueError('buffer outside supported range')
        profile = {key: profile[key] for key in (*fields, 'profile_id', 'verification_ref',
                                                  'satellite', 'sensor', 'registration_method')}
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise WaterUnavailable('execution_profile', '缺少适用且经验证的 MSS 执行 Profile') from exc
    return profile, {'path': str(path), 'size': stat.st_size,
                     'mtime_ns': stat.st_mtime_ns, 'sha256': hashlib.sha256(raw).hexdigest()}


def _preflight(pan_path):
    tifffile = mss_water.require_tifffile()

    plan = mss_water.plan_water(pan_path)
    key, _, paths, sources, _ = plan
    pan, mss, xml, satellite, sensor = paths
    bands, gain, bias, identity = mss_water.read_calibration(xml, satellite, sensor, mss.parent.name)
    if not all(identity.values()):
        raise WaterUnavailable('xml_identity', 'MSS 执行要求 XML 明确声明同景 SceneID 和 ProductType')
    with tifffile.TiffFile(mss) as mss_tif, tifffile.TiffFile(pan) as pan_tif:
        mss_page, pan_page = mss_tif.pages[0], pan_tif.pages[0]
        alignment = mss_water._alignment(pan, mss_page, mss_water.external_spatial_metadata(sources['mss']))
        if alignment.get('method') != METHOD:
            if not sc.requires_registration(pan):
                raise WaterUnavailable('registration_required', 'MSS 与 PAN 缺少可信执行级配准')
            profile, profile_source = _profile(satellite, sensor, SC_METHOD)
            pan_plan, _ = mss_water.plan_pan_water(pan)
            registration = load_registration(pan, pan_plan[1].parent)
            gdal = _gdal()
            with _raster_io(gdal, sc.GDAL_OPTIONS):
                rpc_grid = RpcWaterGrid(gdal, pan, mss, registration=registration)
            if registration['residual_pan_pixels']['max'] > profile['registration_error_pan_pixels']:
                raise WaterUnavailable('registration_required', 'SC 配准最大残差超出执行 Profile')
            alignment = {'method': SC_METHOD, 'width': pan_page.imagewidth, 'height': pan_page.imagelength,
                         'sc_registration': registration, 'pan_water_revision': pan_plan[0],
                         'assumed_height_m': rpc_grid.height}
        else:
            profile, profile_source = _profile(satellite, sensor)
        if (len(pan_tif.pages) != 1 or pan_page.subifds or pan_page.is_tiled
                or int(pan_page.photometric) != 1 or pan_page.extrasamples
                or pan_page.dtype is None or pan_page.dtype.kind not in 'uif'):
            raise WaterUnavailable('pan_validity', 'PAN 栅格或有效性掩膜不受支持')
        mss_water._read_nodata(pan_page)
        if len(mss_tif.pages) != 1 or mss_page.subifds:
            raise WaterUnavailable('registration_required', 'MSS 含有不支持的附加网格')
        mss_water._read_nodata(mss_page)
        with mss.open('rb') as stream:
            next(mss_water._mss_rows(mss_page, stream))
        ratios = (pan_page.imagewidth / mss_page.imagewidth, pan_page.imagelength / mss_page.imagelength)
        margin = profile['shoreline_pan_pixels'] + profile['registration_error_pan_pixels']
        # Use a rectangular envelope covering the entire MSS pixel plus the
        # declared error and shoreline margin, rounded outwards on each axis.
        radius = [math.ceil(ratio + margin) for ratio in ratios]
        if max(radius) > 512 or (2 * radius[1] + 1) * pan_page.imagewidth > 8_000_000:
            raise WaterUnavailable('registration_required', 'MSS 像元与配准保护距离超出处理预算')
        alignment.update({'mss_width': mss_page.imagewidth, 'mss_height': mss_page.imagelength,
                          'radius_pan_pixels': radius, 'resampling': 'nearest_pixel_center'})
    for role, path in (('pan', pan), ('mss', mss), ('xml', xml)):
        st = path.stat()
        sources[role].update(path=str(path), size=st.st_size, mtime_ns=st.st_mtime_ns,
                             inode=st.st_ino, ctime_ns=st.st_ctime_ns)
    sources['profile'] = profile_source
    if (mss_water.plan_water(pan_path)[0] != key or
            (alignment['method'] == SC_METHOD and
             mss_water.plan_pan_water(pan_path)[0][0] != alignment['pan_water_revision'])):
        raise WaterUnavailable('source_changed', 'MSS 或 PAN 在预检期间变化')
    evidence = {'version': VERSION, 'sources': sources, 'p0_revision': key, 'profile': profile,
                'alignment': alignment, 'xml_identity': identity,
                'band_mapping': {'green': 2, 'nir': 4, 'bands': bands, 'gain': gain, 'bias': bias}}
    evidence = json.loads(json.dumps(evidence, allow_nan=False))
    evidence['revision'] = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    return evidence, plan


def preflight(pan_path):
    try:
        return _preflight(pan_path)[0]
    except WaterUnavailable:
        raise
    except (GridUnavailable, RasterUnavailable, RuntimeError) as exc:
        raise WaterUnavailable('registration_required', str(exc)) from exc
    except (PathDeniedError, OSError, ValueError, TypeError, IndexError, StopIteration) as exc:
        raise WaterUnavailable('execution_input', '无法验证执行级 MSS 输入') from exc


def _artifact(path, *, contents=True):
    stat = path.stat()
    fact = {'path': str(path.resolve()), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
            'inode': stat.st_ino, 'ctime_ns': stat.st_ctime_ns}
    if contents:
        fact['sha256'] = batch_mask._sha256(path)
    return fact


def verify(pan_path, evidence, *, contents=True):
    current = preflight(pan_path)
    if evidence.get('version') != VERSION:
        raise WaterUnavailable('source_changed', 'MSS 陆地校验规则已变化，请重新准备计划')
    if any(current[key] != evidence.get(key) for key in current):
        raise WaterUnavailable('source_changed', 'MSS、PAN 或执行 Profile 已变化')
    if 'candidate_mask' in evidence or 'final_mask' in evidence:
        try:
            for key in ('candidate_mask', 'final_mask', 'classification', 'preview'):
                asset = evidence[key]
                if key == 'candidate_mask' and asset is None:
                    continue
                current_asset = _artifact(Path(asset['path']), contents=contents)
                if any(value != asset.get(name) for name, value in current_asset.items()):
                    raise ValueError(key)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise WaterUnavailable('mask_changed', 'MSS 执行掩膜或其证据已变化') from exc
    return current


def _open_array(stack, tifffile, path, temporary, name, shape):
    try:
        pixels = tifffile.memmap(path, mode='r')
    except ValueError:
        tif = stack.enter_context(tifffile.TiffFile(path))
        page = tif.pages[0]
        if (page.shape != shape or page.is_tiled
                or page.rowsperstrip * shape[1] * page.dtype.itemsize > 128 * 1024**2):
            raise WaterUnavailable('execution_raster', '栅格布局超出执行掩膜读取预算')
        if shutil.disk_usage(temporary).free < page.dtype.itemsize * shape[0] * shape[1]:
            raise WaterUnavailable('storage_budget', '执行掩膜暂存空间不足')
        pixels = page.asarray(out=str(temporary / name), maxworkers=1)
    if pixels.shape != shape:
        pixels._mmap.close()
        raise WaterUnavailable('execution_raster', '执行栅格尺寸不匹配')
    stack.callback(pixels._mmap.close)
    return pixels


def _nearest(source, target):
    return (2 * np.arange(target, dtype=np.int64) + 1) * source // (2 * target)


def _read_ndwi(stack, staged, mss_path, shape, calibration, water_profile):
    tifffile = mss_water.require_tifffile()
    ndwi = np.memmap(staged / 'ndwi.raw', mode='w+', dtype='<f4', shape=shape)
    stack.callback(ndwi._mmap.close)
    # Recompute from the frozen source instead of trusting the advisory cache.
    with tifffile.TiffFile(mss_path) as tif, mss_path.open('rb') as stream:
        page = tif.pages[0]
        nodata = mss_water._read_nodata(page)
        for index, (green, nir) in enumerate(mss_water._mss_rows(page, stream)):
            ndwi[index] = mss_water.ndwi_window(
                green, nir, nodata, calibration['gain'], calibration['bias'], water_profile)[0]
    return ndwi


def _classify(values, samples, nodata, profile, water_profile, radius, core):
    from scipy.ndimage import maximum_filter

    rx, ry = radius
    water = values >= min(water_profile.threshold, profile['water_threshold'])
    land = (values <= profile['land_threshold']) & ~water
    window = (2 * ry + 1, 2 * rx + 1)
    safe_land = ~maximum_filter(~land, size=window, mode='constant', cval=1)[core]
    safe_water = ~maximum_filter(~water, size=window, mode='constant', cval=1)[core]
    classes = np.full(samples.shape, UNCERTAIN, np.uint8)
    classes[safe_land] = LAND
    classes[safe_water] = WATER
    valid = np.isfinite(samples)
    if nodata is not None:
        valid &= samples != nodata
    classes[~valid] = UNCERTAIN
    return classes


def _execution_rpc(stack, pan, mss, grid):
    if grid['method'] != SC_METHOD:
        return None
    try:
        gdal = _gdal()
        stack.enter_context(_raster_io(gdal, sc.GDAL_OPTIONS))
        return RpcWaterGrid(gdal, pan, mss, registration=grid['sc_registration'])
    except (GridUnavailable, RuntimeError, RasterUnavailable) as exc:
        raise WaterUnavailable('registration_required', str(exc)) from exc


def clip_candidates(pan_path, source_revision, candidates, adaptive, cancel_check=None, *, selection=None):
    """Intersect Viewer polygons with the execution classification in PAN windows."""
    from backend.services.water_auto_draw import clip_surface

    try:
        evidence, plan = _preflight(pan_path)
    except (GridUnavailable, RasterUnavailable, RuntimeError) as exc:
        raise WaterUnavailable('registration_required', str(exc)) from exc
    if source_revision != evidence['sources']['pan']['preview_revision']:
        raise WaterUnavailable('source_changed', 'PAN 版本已改变，请重新加载影像并分析')
    grid = evidence['alignment']
    width, height = grid['width'], grid['height']
    if any(not (0 <= x < width and 0 <= y < height) for poly in candidates for x, y in poly):
        raise WaterUnavailable('candidate_bounds', '陆地裁剪候选超出 PAN 原图范围')
    mw, mh = grid['mss_width'], grid['mss_height']
    rx, ry = grid['radius_pan_pixels']
    rows, cols = _nearest(mh, height), _nearest(mw, width)
    pan_path, mss_path = plan[2][:2]
    tifffile = mss_water.require_tifffile()
    with tempfile.TemporaryDirectory(prefix='mss-land-clip-') as temporary, ExitStack() as stack:
        staged = Path(temporary)
        mss = stack.enter_context(tifffile.TiffFile(mss_path)).pages[0]
        ndwi_row = mss_water._mss_row_reader(mss, stack.enter_context(mss_path.open('rb')))
        mss_nodata = mss_water._read_nodata(mss)
        mapping = evidence['band_mapping']
        if cancel_check:
            cancel_check()
        pan = _open_array(stack, tifffile, pan_path, staged, 'pan.raw', (height, width))
        with tifffile.TiffFile(pan_path) as tif:
            nodata = mss_water._read_nodata(tif.pages[0])
        rpc = _execution_rpc(stack, pan_path, mss_path, grid)
        if rpc is not None:
            ndwi_source = _read_ndwi(stack, staged, mss_path, (mh, mw), mapping, plan[4])

        def read_embedded(left, top, right, bottom):
            # Match the full NDWI raster exactly, at the MSS pixels reached
            # by this PAN window and its shoreline halo.
            source_rows, inverse = np.unique(rows[top:bottom], return_inverse=True)
            source_cols = cols[left:right]
            first, last = int(source_cols[0]), int(source_cols[-1]) + 1
            values = np.empty((len(source_rows), right - left), np.float32)
            for index, source_row in enumerate(source_rows):
                if cancel_check and index % 32 == 0:
                    cancel_check()
                green, nir = ndwi_row(int(source_row), first, last)
                ndwi = mss_water.ndwi_window(green, nir, mss_nodata, mapping['gain'], mapping['bias'], plan[4])[0]
                values[index] = ndwi[source_cols - first]
            return values[inverse]

        def read_safe(x, y, w, h):
            left, top = max(0, x - rx), max(0, y - ry)
            right, bottom = min(width, x + w + rx), min(height, y + h + ry)
            ww, hh = right - left, bottom - top
            values = (rpc.sample(ndwi_source, left, top, ww, hh, ww, hh, np.nan, cancel_check)
                      if rpc is not None else read_embedded(left, top, right, bottom))
            core = (slice(y - top, y - top + h), slice(x - left, x - left + w))
            classes = _classify(values.astype(np.float64), pan[y:y+h, x:x+w], nodata,
                                evidence['profile'], plan[4], (rx, ry), core)
            return classes == LAND

        polygons = clip_surface(read_safe, width, height, candidates, adaptive, 'land', cancel_check=cancel_check, selection=selection)
    if cancel_check:
        cancel_check()
    verify(pan_path, evidence)
    return evidence['revision'], polygons


def _render(staged, candidate, candidates, evidence, pan_path, mss_path, water_profile):
    tifffile = mss_water.require_tifffile()

    grid, profile = evidence['alignment'], evidence['profile']
    width, height = grid['width'], grid['height']
    shape = height, width
    mw, mh = grid['mss_width'], grid['mss_height']
    rx, ry = grid['radius_pan_pixels']
    cols, rows = _nearest(mw, width), _nearest(mh, height)
    edge = min(1, 1024 / max(shape))
    ph, pw = max(1, round(height * edge)), max(1, round(width * edge))
    preview = np.zeros((ph, pw, 4), np.uint8)
    preview_rows, preview_cols = _nearest(height, ph), _nearest(width, pw)
    palette = np.array([(0, 0, 0, 0), (0, 189, 255, 150), (245, 158, 11, 150)], np.uint8)
    candidates, _ = batch_mask._normalized_candidates(candidates, width, height)
    boxes = [(item['bbox'][1], item['bbox'][3]) for item in candidates]
    counts = np.zeros((len(candidates), 2), np.int64)
    candidate_pixels = final_pixels = 0
    with tifffile.TiffFile(pan_path) as tif:
        page = tif.pages[0]
        nodata, spatial = mss_water._read_nodata(page), mss_water._tags(page)
        needed = (page.dtype.itemsize + 3) * width * height + 4 * mw * mh + 32 * 1024**2
    if shutil.disk_usage(staged).free < needed:
        raise WaterUnavailable('storage_budget', '执行掩膜暂存空间不足')
    block = max(1, min(128, 2_000_000 // width))
    with ExitStack() as stack:
        ndwi = _read_ndwi(stack, staged, mss_path, (mh, mw), evidence['band_mapping'], water_profile)
        rpc = _execution_rpc(stack, pan_path, mss_path, grid)
        pan = _open_array(stack, tifffile, pan_path, staged, 'pan.raw', shape)
        selected = (_open_array(stack, tifffile, candidate, staged, 'candidate.raw', shape)
                    if candidate is not None else None)
        classification = mss_water._create_tiff(stack, staged / 'classification.tif', shape, 'u1', spatial, None)
        final = mss_water._create_tiff(stack, staged / 'final.tif', shape, 'u1', spatial, None)
        for y in range(0, height, block):
            stop = min(y + block, height)
            upper, lower = max(0, y - ry), min(height, stop + ry)
            halo = slice(y - upper, stop - upper)
            hh = lower - upper
            values = (rpc.sample(ndwi, 0, upper, width, hh, width, hh, np.nan)
                      if rpc is not None else ndwi[np.ix_(rows[upper:lower], cols)])
            classes = _classify(values.astype(np.float64), pan[y:stop], nodata, profile, water_profile, (rx, ry), halo)
            proposed = (selected[y:stop] == 255 if selected is not None
                        else np.zeros(classes.shape, dtype=bool))
            execute = proposed & (classes == LAND)
            classification.write(classes.tobytes())
            final.write((execute.astype(np.uint8) * 255).tobytes())
            candidate_pixels += int(np.count_nonzero(proposed))
            final_pixels += int(np.count_nonzero(execute))
            for index, item in enumerate(candidates):
                if boxes[index][1] < y or boxes[index][0] >= stop:
                    continue
                geometry = np.asarray(batch_mask._strip_image(width, stop - y, [item], y)) != 0
                counts[index] += (np.count_nonzero(geometry & proposed), np.count_nonzero(geometry & execute))
            keep = (preview_rows >= y) & (preview_rows < stop)
            sample = np.ix_(preview_rows[keep] - y, preview_cols)
            pixels = palette[classes[sample]]
            proposed_only = proposed[sample] & ~execute[sample]
            hatch = (np.flatnonzero(keep)[:, None] + np.arange(pw)) % 2 == 0
            pixels[proposed_only & hatch] = (187, 96, 247, 210)
            pixels[execute[sample]] = (42, 209, 110, 200)
            preview[keep] = pixels
    if candidate is not None and not candidate_pixels:
        raise WaterUnavailable('execution_mask', '原始候选掩膜为空')
    Image.fromarray(preview).save(staged / 'preview.png')
    details = [{'candidate_id': item['candidate_id'], 'candidate_pixels': int(before),
                'executable_pixels': int(after), 'state': (
                    'excluded' if not after else 'clipped' if after < before else 'retained')}
               for item, (before, after) in zip(candidates, counts)]
    return {'candidates': len(details), 'excluded': sum(d['state'] == 'excluded' for d in details),
            'clipped': sum(d['state'] == 'clipped' for d in details),
            'executable': sum(d['state'] != 'excluded' for d in details),
            'candidate_pixels': candidate_pixels, 'executable_pixels': final_pixels, 'details': details}


def build(pan_path, candidate_mask_path, output_dir, candidates):
    """Publish a content-bound constraint bundle after rechecking its inputs."""
    try:
        evidence, plan = _preflight(pan_path)
        candidate = Path(candidate_mask_path) if candidate_mask_path is not None else None
        output = Path(output_dir)
        candidate_fact = _artifact(candidate) if candidate is not None else None
        grid = evidence['alignment']
        if candidate is not None:
            batch_mask.verify_mask(candidate, width=grid['width'], height=grid['height'],
                                   sha256=candidate_fact['sha256'])
        elif candidates:
            raise WaterUnavailable('execution_mask', '候选区域缺少原始候选掩膜')
        geometry_sha256 = hashlib.sha256(
            json.dumps(candidates, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()

        def reuse():
            current = json.loads((output / 'evidence.json').read_text(encoding='utf-8'))
            comparable = {**current}
            for key in ('final_mask', 'classification', 'preview'):
                asset = comparable.get(key, {})
                if all(asset.get(field) == evidence[key][field] for field in ('path', 'sha256')):
                    comparable[key] = evidence[key]
            if comparable != evidence:
                raise WaterUnavailable('mask_changed', '已发布 MSS 执行产物与当前证据不一致')
            verify(pan_path, current)
            return current

        mss_water.generate_water(plan)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.mss-land-', dir=output.parent) as temp:
            base = Path(temp)
            staged = base / 'bundle'
            staged.mkdir()
            evidence['stats'] = _render(staged, candidate, candidates, evidence, plan[2][0], plan[2][1], plan[4])
            verify(pan_path, evidence)
            if candidate is not None and _artifact(candidate) != candidate_fact:
                raise WaterUnavailable('mask_changed', '生成期间原始候选掩膜变化')
            evidence['candidate_mask'] = candidate_fact
            evidence['geometry_sha256'] = geometry_sha256
            for key, name in (('final_mask', 'final.tif'), ('classification', 'classification.tif'), ('preview', 'preview.png')):
                evidence[key] = {**_artifact(staged / name), 'path': str((output / name).resolve())}
            evidence['encoding'] = {'LAND': LAND, 'WATER': WATER, 'UNCERTAIN': UNCERTAIN}
            (staged / 'evidence.json').write_text(json.dumps(evidence, ensure_ascii=False), encoding='utf-8')
            # Decode scratch arrays may reside beside the artifacts. Never
            # publish them as part of the execution bundle.
            for scratch in staged.glob('*.raw'):
                scratch.unlink()
            try:
                staged.rename(output)
            except OSError:
                if not output.is_dir():
                    raise
                return reuse()
        verify(pan_path, evidence)
        return evidence
    except WaterUnavailable:
        raise
    except (PathDeniedError, OSError, ValueError, TypeError, IndexError, StopIteration, RuntimeError) as exc:
        raise WaterUnavailable('execution_raster', '无法生成 MSS 约束的最终执行掩膜') from exc
