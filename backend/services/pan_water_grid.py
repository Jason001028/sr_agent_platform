"""Project the classified MSS mask into an existing PAN affine grid."""
import math

import numpy as np
from PIL import Image

from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io


class GridUnavailable(ValueError):
    pass


def _grid(dataset):
    transform = dataset.GetGeoTransform(can_return_null=True)
    crs = dataset.GetSpatialRef()
    if (transform is None or not all(map(math.isfinite, transform))
            or transform[1] * transform[5] == transform[2] * transform[4]
            or crs is None or crs.Validate() != 0 or dataset.GetGCPCount()
            or dataset.GetMetadata('RPC')):
        raise GridUnavailable('缺少可信的内嵌仿射变换或 CRS')
    width, height = dataset.RasterXSize, dataset.RasterYSize
    x, a, b, y, d, e = transform
    corners = [(x + a * col + b * row, y + d * col + e * row)
               for col, row in ((0, 0), (width, 0), (0, height), (width, height))]
    xs, ys = zip(*corners)
    return {'width': width, 'height': height, 'transform': list(transform),
            'crs': crs.ExportToWkt(), 'bounds': [min(xs), min(ys), max(xs), max(ys)]}


def render_pan_water(pan, target, radius):
    try:
        gdal = _gdal()
        with _raster_io(gdal, {'GDAL_GEOREF_SOURCES': 'INTERNAL', 'GDAL_PAM_ENABLED': 'NO'}):
            return _render(gdal, pan, target, radius)
    except RasterUnavailable:
        detail = '服务缺少可用的 GDAL RasterIO'
    except GridUnavailable as exc:
        detail = str(exc)
    except RuntimeError:
        detail = 'GDAL 无法完成 PAN 网格映射'
    # Release GDAL handles retained by the traceback before staged files are removed on Windows.
    raise GridUnavailable(detail)


def _render(gdal, pan, target, radius):
    source = gdal.Open(str(target / 'water.tif'))
    reference = gdal.Open(str(pan))
    if source is None or reference is None or reference.RasterCount != 1:
        raise GridUnavailable('无法读取 MSS 水体掩膜或单波段 PAN')
    source_grid, grid = _grid(source), _grid(reference)
    width, height = grid['width'], grid['height']

    def create(name):
        dataset = gdal.GetDriverByName('GTiff').Create(
            str(target / name), width, height, 1, gdal.GDT_Byte,
            options=['TILED=YES', 'COMPRESS=LZW', 'BIGTIFF=IF_SAFER'])
        if dataset is None:
            raise GridUnavailable('无法创建 PAN 水体 GeoTIFF')
        if any(code != gdal.CE_None for code in (
            dataset.SetGeoTransform(grid['transform']), dataset.SetProjection(grid['crs']),
            dataset.GetRasterBand(1).SetNoDataValue(255),
        )):
            raise GridUnavailable('无法写入 PAN 空间参考')
        return dataset

    output = create('pan-water.tif')
    options = gdal.WarpOptions(resampleAlg='near', srcNodata=255, dstNodata=255,
                               errorThreshold=0, warpMemoryLimit=64,
                               transformerOptions=['SRC_METHOD=GEOTRANSFORM', 'DST_METHOD=GEOTRANSFORM'],
                               warpOptions=['INIT_DEST=NO_DATA', 'SKIP_NOSOURCE=NO',
                                            'NUM_THREADS=ALL_CPUS'])
    if not gdal.Warp(output, source, options=options):
        raise GridUnavailable('最近邻映射失败')
    band = output.GetRasterBand(1)
    protected = create('pan-shoreline.tif') if radius else None
    protected_band = protected.GetRasterBand(1) if protected else None
    if radius:
        from scipy.ndimage import maximum_filter

    valid = 0
    for row in range(0, height, 512):
        for col in range(0, width, 512):
            w, h = min(512, width - col), min(512, height - row)
            x, y = max(0, col - radius), max(0, row - radius)
            pixels = band.ReadAsArray(x, y, min(width, col + w + radius) - x,
                                     min(height, row + h + radius) - y)
            if pixels is None:
                raise GridUnavailable('无法读取 PAN 水体掩膜分块')
            core = np.s_[row-y:row-y+h, col-x:col-x+w]
            values = pixels[core]
            valid += int(np.count_nonzero(values != 255))
            if protected_band is not None:
                expanded = maximum_filter(pixels == 1, size=2 * radius + 1, mode='constant')[core]
                if protected_band.WriteArray(np.where(values == 255, 255, expanded).astype('uint8'),
                                             col, row) != gdal.CE_None:
                    raise GridUnavailable('无法写入岸线保护掩膜')
    if not valid:
        raise GridUnavailable('PAN 网格内没有可映射的有效 MSS 像素')

    scale = min(1, 1024 / max(width, height))
    preview = band.ReadAsArray(buf_xsize=max(1, round(width * scale)),
                               buf_ysize=max(1, round(height * scale)),
                               resample_alg=gdal.GRIORA_NearestNeighbour)
    if preview is None:
        raise GridUnavailable('无法生成 PAN 水体叠加预览')
    for dataset in (output, protected) if protected is not None else (output,):
        if dataset.FlushCache() not in (None, gdal.CE_None):
            raise GridUnavailable('无法保存 PAN 水体产物')
    rgba = np.zeros((*preview.shape, 4), dtype=np.uint8)
    rgba[preview == 1] = (0, 189, 255, 128)
    rgba[preview == 255] = (118, 103, 84, 110)
    Image.fromarray(rgba).save(target / 'overlay.png')
    protected_band = band = None
    protected = output = None
    return {'status': 'aligned', 'method': 'gdal_affine_nearest', **grid,
            'source_grid': source_grid, 'valid_pixels': valid, 'resampling': 'nearest',
            'shoreline_radius_pan_pixels': radius, 'shoreline_kernel': 'square',
            'nodata': 255}
