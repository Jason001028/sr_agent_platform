"""Register the full production PAN to the pre-SC repair raster."""
import hashlib
import json
import os
import tempfile
from pathlib import Path

import numpy as np

from backend.services.pan_water_grid import GridUnavailable
from backend.services.spatial_identity import resource_identity

VERSION = 'sc-pan.v2'
GDAL_OPTIONS = {'GDAL_GEOREF_SOURCES': 'INTERNAL', 'GDAL_PAM_ENABLED': 'NO'}


def requires_registration(pan):
    satellite = pan.parent.name.split('_')[0].split(' ')[0].upper()
    return satellite.startswith(('GF07', 'JXGF07')) and pan.stem.casefold() != pan.parent.name.casefold()


def reference_path(pan):
    from backend.services.mss_water import _exact_files

    hits = _exact_files(pan.parent, [pan.parent.name + ext for ext in ('.tif', '.TIF', '.tiff', '.TIFF')])
    if len(hits) != 1:
        raise GridUnavailable('需要唯一的同景完整生产序列号 PAN TIFF 作为 SC 网格')
    return hits[0]


def _size(ds):
    return ds.RasterXSize, ds.RasterYSize


def _affine_metadata(pre, post):
    from backend.services.pan_water_grid import _grid

    try:
        a, b = _grid(pre), _grid(post)
    except GridUnavailable:
        return None
    if not pre.GetSpatialRef().IsSame(post.GetSpatialRef()):
        return None
    x, ax, ay, y, bx, by = a['transform']
    u, au, av, v, bu, bv = b['transform']
    return np.linalg.solve([[ax, ay], [bx, by]], [[u-x, au, av], [v-y, bu, bv]]).T


def _terms(points, size, quadratic):
    x, y = (np.asarray(points) / size).T
    fields = [np.ones_like(x), x, y]
    if quadratic:
        fields.extend((x*x, x*y, y*y))
    return np.column_stack(fields)


def transform(points, size, coefficients):
    return _terms(points, size, len(coefficients) == 6) @ coefficients


def inverse(points, report):
    size = np.asarray(report['sc_size'])
    c = np.asarray(report['post_to_pre'])
    linear_inverse = np.linalg.inv(c[1:3])
    uv = (points - c[0]) @ linear_inverse
    if len(c) == 6:
        for _ in range(5):
            residual = transform(uv, (1, 1), c) - points
            u, v = uv.T[:, :, None]
            dx = c[1] + 2*u*c[3] + v*c[4]
            dy = c[2] + u*c[4] + 2*v*c[5]
            det = dx[:, 0]*dy[:, 1] - dx[:, 1]*dy[:, 0]
            uv -= np.column_stack((residual[:, 0]*dy[:, 1] - residual[:, 1]*dy[:, 0],
                                   dx[:, 0]*residual[:, 1] - dx[:, 1]*residual[:, 0])) / det[:, None]
        failed = np.linalg.norm(transform(uv, (1, 1), c) - points, axis=1) > .1
        uv[failed] = np.nan
    return uv * size


def _read(ds, box, size):
    x, y, w, h = box
    band = ds.GetRasterBand(1)
    pixels = band.ReadAsArray(x, y, w, h, *size)
    if pixels is None:
        raise GridUnavailable('无法读取 SC 配准窗口')
    values = pixels.astype(np.float32)
    invalid = ~np.isfinite(values) | (values == band.GetNoDataValue())
    values[invalid] = 0
    return values


def _overview(ds, edge):
    w, h = _size(ds)
    size = tuple(max(1, round(n * min(1, edge / max(w, h)))) for n in (w, h))
    values = _read(ds, (0, 0, w, h), size)
    low, high = np.percentile(values, [2, 98])
    return np.uint8(np.clip((values - low) * (255 / max(high - low, 1e-6)), 0, 255))


def _coarse(cv, pre, post):
    sift = cv.SIFT_create(nfeatures=6000)
    matcher = cv.BFMatcher(cv.NORM_L2)
    for edge in (1536, 3072):
        a, b = _overview(pre, edge), _overview(post, edge)
        ka, da = sift.detectAndCompute(a, None)
        kb, db = sift.detectAndCompute(b, None)
        if da is None or db is None:
            continue
        pairs = [m for pair in matcher.knnMatch(db, da, k=2) if len(pair) == 2
                 for m, n in [pair] if m.distance < .72 * n.distance]
        if len(pairs) < 12:
            continue
        src = np.array([kb[m.queryIdx].pt for m in pairs]) + .5
        dst = np.array([ka[m.trainIdx].pt for m in pairs]) + .5
        model, inliers = cv.estimateAffine2D(src, dst, ransacReprojThreshold=3)
        if model is not None and inliers.sum() >= 12:
            model[:, :2] *= np.array(b.shape[::-1]) / _size(post)
            model *= (np.array(_size(pre)) / a.shape[::-1])[:, None]
            if abs(np.linalg.det(model[:, :2])) > 1e-6:
                return model
    raise GridUnavailable('SC 前后 PAN 概览缺少足够的同名特征')


def _match(cv, pre, post, model, point, step):
    radius, search = 40, 24
    center = np.round(point - .5).astype(int)
    start = center - radius * step
    span = 2 * radius * step + 1
    if np.any(start < 0) or np.any(start + span > _size(post)):
        return None
    # Sample on exact pixel centres at each level, including in the search image.
    patch = _read(post, (*map(int, start), span, span), (span, span))[::step, ::step]
    offset = np.arange(-radius-search, radius+search+1) * step
    xx, yy = np.meshgrid(center[0] + offset + .5, center[1] + offset + .5)
    px, py = (model @ np.array([xx.ravel(), yy.ravel(), np.ones(xx.size)])).reshape(2, *xx.shape) - .5
    left, top = int(px.min()) - 1, int(py.min()) - 1
    right, bottom = int(px.max()) + 3, int(py.max()) + 3
    if left < 0 or top < 0 or right > _size(pre)[0] or bottom > _size(pre)[1]:
        return None
    if (right-left)*(bottom-top) > 8_000_000 or not patch.std():
        return None
    native = _read(pre, (left, top, right-left, bottom-top), (right-left, bottom-top))
    image = cv.remap(native, (px-left).astype('float32'), (py-top).astype('float32'), cv.INTER_LINEAR)
    score = cv.matchTemplate(image, patch, cv.TM_CCOEFF_NORMED)
    _, peak, _, (ix, iy) = cv.minMaxLoc(score)
    if peak < .65 or not (0 < ix < score.shape[1]-1 and 0 < iy < score.shape[0]-1):
        return None
    neighbours = score.copy()
    neighbours[max(0, iy-4):iy+5, max(0, ix-4):ix+5] = -1
    if peak - neighbours.max() < .04:
        return None

    def subpixel(a, b):
        return .5 * (a-b) / min(-1e-6, a + b - 2*peak)

    shift = np.array([ix-search + subpixel(score[iy, ix-1], score[iy, ix+1]),
                      iy-search + subpixel(score[iy-1, ix], score[iy+1, ix])]) * step
    return center + .5, model @ np.r_[center + .5 + shift, 1]


def _metrics(errors):
    return {'median': float(np.median(errors)), 'p95': float(np.percentile(errors, 95)),
            'max': float(np.max(errors))}


def _measure(gdal, pan, reference):
    pre, post = (gdal.OpenEx(str(path), gdal.OF_RASTER, sibling_files=[])
                 for path in (pan, reference))
    if pre is None or post is None or pre.RasterCount != 1 or post.RasterCount != 1:
        raise GridUnavailable('无法读取 SC 前后单波段 PAN')
    try:
        import cv2 as cv
    except ImportError as exc:
        raise GridUnavailable('SC 配准需要 opencv-python-headless') from exc
    metadata = _affine_metadata(pre, post)
    if metadata is not None:
        try:
            report = _fit_registration(cv, pre, post, metadata)
            if report['verified']:
                return report
        except GridUnavailable:
            pass  # Approximate embedded metadata still needs pixel-level verification.
    return _fit_registration(cv, pre, post, None)


def _fit_registration(cv, pre, post, metadata):
    pre_size, post_size = _size(pre), _size(post)
    model = metadata[[1, 2, 0]].T if metadata is not None else _coarse(cv, pre, post)
    sites = [(i, j, np.asarray(post_size) * [(i+.5)/10, (j+.5)/10])
             for j in range(10) for i in range(10)]
    train = [p for i, j, p in sites if (i+j) % 2 == 0]

    corners = None

    def textured_site(point):
        # Keep training and held-out cells disjoint. Only inspect the SC image.
        nonlocal corners
        if corners is None:
            corners = cv.cornerMinEigenVal(_overview(post, 1536), blockSize=5)
        scale = np.asarray(corners.shape[::-1]) / post_size
        margin = np.asarray(post_size) * .04
        x, y = np.floor((point - margin) * scale).astype(int)
        right, bottom = np.ceil((point + margin) * scale).astype(int)
        _, strength, _, location = cv.minMaxLoc(corners[y:bottom, x:right])
        if strength > 0:
            return (np.array([x, y]) + location + .5) / scale

    def matches(points, refine, stage):
        pairs = []
        missed = []

        def match(point):
            local = model
            coarse = _match(cv, pre, post, model, point, 4)
            if coarse is None and metadata is None:
                coarse = _match(cv, pre, post, model, point, 16)
            if refine and coarse is not None:
                local = model.copy()
                local[:, 2] += coarse[1] - model @ np.r_[coarse[0], 1]
            return _match(cv, pre, post, local, point, 1) if refine else coarse

        for point in points:
            result = match(point)
            if result is not None:
                pairs.append(result)
            else:
                missed.append(point)
        if len(pairs) < 12:
            for point in missed:
                candidate = textured_site(point)
                if candidate is not None:
                    result = match(candidate)
                    if result is not None:
                        pairs.append(result)
        if len(pairs) < 12:
            raise GridUnavailable(f'SC 配准缺少足够的局部匹配点（{stage}有效 {len(pairs)} 个，至少需要 12 个）')
        return np.ascontiguousarray(np.asarray(pairs).transpose(1, 0, 2))

    if metadata is None:
        src, dst = matches(train, False, '粗匹配')
        fitted, inlier = cv.estimateAffine2D(src, dst, ransacReprojThreshold=12)
        if fitted is not None and inlier.sum() >= 12:
            model = fitted
    src, dst = matches(train, True, '精匹配')
    control, observed = matches([p for i, j, p in sites if (i+j) % 2], True, '独立验证')
    quadrants = (control[:, 0] > post_size[0]/2) + 2*(control[:, 1] > post_size[1]/2)
    covered = (np.min(np.bincount(quadrants, minlength=4)) >= 3
               and np.all(np.ptp(control, axis=0) >= np.asarray(post_size)*.65))
    affine = _terms(src, post_size, False)
    fitted, inlier = cv.estimateAffine2D(src, dst, ransacReprojThreshold=3)
    good = inlier.ravel().astype(bool) if fitted is not None and inlier.sum() >= 12 else np.ones(len(src), bool)
    coefficients = np.linalg.lstsq(affine[good], dst[good], rcond=None)[0]
    method = 'affine'
    if metadata is not None:
        coefficients = metadata * np.array([1, *post_size])[:, None]
        method = 'embedded_affine'
    elif np.percentile(np.linalg.norm(affine @ coefficients - dst, axis=1), 75) > 2:
        method = 'quadratic'
        coefficients = np.linalg.lstsq(_terms(src, post_size, True), dst, rcond=None)[0]
    residuals = np.linalg.norm(transform(control, post_size, coefficients) - observed, axis=1)
    errors = _metrics(residuals)
    baseline = _metrics(np.linalg.norm(control * (np.asarray(pre_size) / post_size) - observed, axis=1))
    return {'method': method, 'pre_size': list(pre_size), 'sc_size': list(post_size),
            'post_to_pre': coefficients.tolist(), 'control_count': len(control),
            'residual_pan_pixels': errors, 'scale_baseline_pan_pixels': baseline,
            'control_points': [{'sc_xy': p.tolist(), 'pan_xy': q.tolist(), 'residual_pan_pixels': float(error)}
                               for p, q, error in zip(control, observed, residuals)],
            'verified': bool(covered and errors['p95'] <= 2 and errors['max'] <= 4)}


def registration(gdal, pan, reference, cache, *, require_verified=True):
    def identity():
        return [VERSION, resource_identity(pan), resource_identity(reference)]

    inputs = identity()
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    product = cache / (key + '.json')
    if product.is_file():
        report = json.loads(product.read_text(encoding='utf-8'))
    else:
        report = _measure(gdal, pan, reference)
        if identity() != inputs:
            raise GridUnavailable('SC 前后 PAN 在配准期间已改变')
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as directory:
            staged = Path(directory) / product.name
            staged.write_text(json.dumps(report, allow_nan=False), encoding='utf-8')
            os.replace(staged, product)
    if require_verified and not report['verified']:
        raise GridUnavailable('SC 配准未通过独立特征验证：' + json.dumps(report['residual_pan_pixels']))
    return report
