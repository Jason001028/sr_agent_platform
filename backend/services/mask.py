"""Mask generation: rasterize ROI polygons to a full-resolution binary mask.

The HTML viewer draws ROI polygons on the (downsampled) preview, maps vertex
coordinates back to original-image pixels, and hands them off as vector data.
This module turns that vector into the two artifacts `run_sr` consumes:

  掩码.tif        — uint8 grayscale TIFF (0/255, Deflate), same WxH as source.
  掩膜中心点坐标.txt — centroid dot-matrix, reference format (see below).

Rasterization uses Pillow (already a dev dep). The intranet SR bundle ships
cv2, so `cv2.fillPoly` can replace `ImageDraw.polygon` later if it proves
faster on multi-hundred-MP masks.

Vector mask format (provisional, produced by the HTML viewer):

    {"width": W, "height": H,
     "polygons": [{"label": "roi", "points": [[x, y], ...]}, ...]}

where x = column (0..W-1), y = row (0..H-1), in original-image pixels.

Fill convention: vertices are pixel centers; the fill is inclusive of the
boundary (a square [2,2]..[7,7] covers columns 2..7 and rows 2..7).

The 掩膜中心点坐标 txt follows the reference file
SR_code/JL1KF02B03_..._mask.txt (UTF-8, CRLF, full-width header):

    ＃掩膜中心点坐标（X，Y）
    ＃掩膜编号，X坐标，Y坐标
    1,25413.59,10197.36
    ...

i.e. one row per mask region: 序号,质心X(列),质心Y(行), centroids to 2dp.
`run_sr` reads the mask via util.read_img + cv2.threshold(>0), so 0/255 and
0/1 are equivalent to it.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
import uuid
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

# 参考格式头两行（全角字符、CRLF）——与 tif_viewer/maskgen.js MASK_TXT_HEADER 一致。
MASK_TXT_HEADER = "＃掩膜中心点坐标（X，Y）\r\n＃掩膜编号，X坐标，Y坐标\r\n"
MAX_WATER_RUNS = 1_000_000


def water_run_stats(width, height, rows):
    if not isinstance(rows, list) or len(rows) != height:
        raise ValueError("水域选区行数与 PAN 高度不一致")
    left, top, right, bottom = width, height, -1, -1
    count = sum_x = sum_y = runs = 0
    for y, row in enumerate(rows):
        if not isinstance(row, list) or len(row) % 2:
            raise ValueError("水域选区行格式无效")
        previous = -1
        for x0, x1 in zip(row[::2], row[1::2]):
            runs += 1
            if runs > MAX_WATER_RUNS:
                raise ValueError("水域边界过于复杂，超出整景选区预算")
            if type(x0) is not int or type(x1) is not int or not previous < x0 <= x1 < width:
                raise ValueError("水域选区坐标无效")
            previous = x1
            n = x1 - x0 + 1
            count += n
            sum_x += (x0 + x1) * n
            sum_y += y * n
        if row:
            left, right = min(left, row[0]), max(right, row[-1])
            top, bottom = min(top, y), y
    if not count:
        return None
    return {"bounds": [left, top, right, bottom], "pixels": count,
            "center": [sum_x / (2 * count), sum_y / count]}


def rasterize_polygons(width, height, polygons):
    """Rasterize a list of polygons into a binary mask (uint8 0/1).

    width/height — original-image size in pixels (mask output size).
    polygons     — list of polygons; each is a list of [x, y] vertices.
    Returns a (height, width) uint8 ndarray, 0=background, 1=inside a polygon.
    """
    img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(img)
    for poly in polygons:
        pts = [(int(x), int(y)) for x, y in poly]
        if len(pts) >= 3:
            draw.polygon(pts, fill=1)
    return np.asarray(img, dtype=np.uint8)


def polygon_centroid(poly):
    """Area centroid (cx, cy) of a polygon (list of [x, y]).

    Matches maskgen.js polygonCentroid: degenerate (colinear/point) input
    falls back to the bounding-box center.
    """
    n = len(poly)
    x = [float(p[0]) for p in poly]
    y = [float(p[1]) for p in poly]
    area = 0.0
    cx = cy = 0.0
    for i in range(n):
        j = (i + 1) % n
        cross = x[i] * y[j] - x[j] * y[i]
        area += cross
        cx += (x[i] + x[j]) * cross
        cy += (y[i] + y[j]) * cross
    area *= 0.5
    if abs(area) < 1e-12:
        return (min(x) + max(x)) / 2.0, (min(y) + max(y)) / 2.0
    return cx / (6 * area), cy / (6 * area)


def write_mask_tif(mask, path):
    """Write the mask as a uint8 0/255 grayscale TIFF (Deflate)."""
    arr = np.asarray(mask, dtype=np.uint8)
    if arr.max() <= 1:  # 0/1 → 0/255（与前端 maskgen.js buildTiff 一致）
        arr = arr * 255
    target = Path(path)
    temporary = target.with_name(f'.mask-{uuid.uuid4().hex}.tmp')
    try:
        Image.fromarray(arr).save(temporary, format='TIFF', compression='tiff_deflate')
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            pass
        else:
            temporary.chmod(mode)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def write_mask_centroid_txt(polygons, path, water_center=None):
    """Write 掩膜中心点坐标 txt in the reference format.

    polygons — list of [x, y] vertex lists. One row per polygon (regardless of
    rasterization, matching maskgen.js buildMaskTxt): 序号,质心X,质心Y (2dp).
    """
    lines = [MASK_TXT_HEADER]
    for i, poly in enumerate(polygons):
        cx, cy = polygon_centroid(poly)
        lines.append("{},{:.2f},{:.2f}\r\n".format(i + 1, cx, cy))
    if water_center is not None:
        lines.append("{},{:.2f},{:.2f}\r\n".format(len(polygons) + 1, *water_center))
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("".join(lines))


def load_polygons_json(path):
    """Load the vector mask JSON emitted by the HTML viewer.

    Returns (width, height, polygons) with polygons = list of [x, y] lists.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    width = int(data["width"])
    height = int(data["height"])
    polygons = [p["points"] for p in data["polygons"]]
    return width, height, polygons


def generate_mask(width, height, polygons, tif_path, txt_path):
    """Rasterize polygons and write both 掩码.tif and 掩膜中心点坐标.txt."""
    mask = rasterize_polygons(width, height, polygons)
    write_mask_tif(mask, tif_path)
    write_mask_centroid_txt(polygons, txt_path)
    save_geometry(tif_path,width,height,polygons)
    return mask


def generate_water_mask(width, height, polygons, rows, tif_path, txt_path, *, check_source=None,
                        timings=None):
    from backend.services.batch_mask import _write_strips

    started = time.perf_counter()
    water = water_run_stats(width, height, rows)
    if timings is not None:
        timings["validate_rows_ms"] = round((time.perf_counter() - started) * 1000)
    if not water:
        raise ValueError("整景未找到安全水域")
    target = Path(tif_path)
    temporary = target.with_name(f'.mask-{uuid.uuid4().hex}.tmp')
    try:
        result = _write_strips(
            temporary, width=width, height=height, rows_per_strip=max(1, min(128, 4_000_000 // width)),
            candidates=[{"kind": "polygon", "points": [[int(x), int(y)] for x, y in poly]} for poly in polygons],
            overlay_max_edge=0, overlay_path=None, water_rows=rows,
            water_pixels=None if polygons else water["pixels"], timings=timings)
        if target.exists():
            temporary.chmod(stat.S_IMODE(target.stat().st_mode))
        if check_source:
            check_source()
        published = time.perf_counter()
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    write_mask_centroid_txt(polygons, txt_path, water["center"])
    # A vector sidecar cannot describe the raster part of this mask.
    target.with_suffix(target.suffix + '.geometry.json').unlink(missing_ok=True)
    if timings is not None:
        timings["publish_ms"] = round((time.perf_counter() - published) * 1000)
    return result["foreground_pixels"]


def save_geometry(tif_path, width, height, polygons):
    """Freeze final vectors beside the saved mask; never infer them from pixels."""
    import hashlib
    from backend.services.preview_jpg import source_revision
    path=Path(tif_path)
    sha=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):sha.update(chunk)
    regions=[]
    for index,points in enumerate(polygons):
        key=hashlib.sha256(json.dumps([index,points],sort_keys=True).encode()).hexdigest()[:24]
        xs=[p[0] for p in points];ys=[p[1] for p in points]
        regions.append({'candidate_id':'manual-'+key,'kind':'polygon','points':points,
                        'bbox':[min(xs),min(ys),max(xs),max(ys)],'score':None,'label':'manual'})
    document={'schema_version':'mask-geometry.v1','width':width,'height':height,
              'mask_revision':source_revision(path),'mask_sha256':sha.hexdigest(),'regions':regions}
    temp=path.with_name('.geometry-'+uuid.uuid4().hex+'.json')
    try:
        temp.write_text(json.dumps(document,ensure_ascii=False,allow_nan=False),encoding='utf-8')
        os.replace(temp,path.with_suffix(path.suffix+'.geometry.json'))
    finally:
        temp.unlink(missing_ok=True)


def saved_geometry(path):
    from backend.services.preview_jpg import source_revision
    path=Path(path);sidecar=path.with_suffix(path.suffix+'.geometry.json')
    if not sidecar.is_file():return None
    if sidecar.stat().st_size>1024*1024:raise ValueError('mask_geometry_budget')
    value=json.loads(sidecar.read_text(encoding='utf-8'))
    if value.get('schema_version')!='mask-geometry.v1' or value.get('mask_revision')!=source_revision(path):
        raise ValueError('mask_geometry_stale')
    return value


if __name__ == "__main__":
    # Usage: python -m backend.services.mask <polygons.json> <out.tif> <out.txt>
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    w, h, polys = int(data["width"]), int(data["height"]), [p["points"] for p in data["polygons"]]
    if "water_rows" in data:
        count = generate_water_mask(w, h, polys, data["water_rows"], sys.argv[2], sys.argv[3])
    else:
        count = int(generate_mask(w, h, polys, sys.argv[2], sys.argv[3]).sum())
    print("mask {}x{} roi={}px -> {} / {}".format(
        w, h, count, sys.argv[2], sys.argv[3]))
