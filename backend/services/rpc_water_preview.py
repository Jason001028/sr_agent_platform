"""Read MSS water in bounded windows of an unrectified PAN pixel grid."""
from io import BytesIO
from math import ceil

import numpy as np
from PIL import Image

from backend.pathguard import ensure_allowed
from backend.services.pan_water_grid import GridUnavailable
from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io
from backend.services import sc_pan_registration as sc

MAX_EDGE = 1024
METHOD = 'paired_rpc_nearest'


def load_registration(pan, cache_root, *, require_verified=True):
    try:
        gdal = _gdal()
        with _raster_io(gdal, sc.GDAL_OPTIONS):
            return sc.registration(gdal, pan, sc.reference_path(pan), cache_root / 'sc-registration',
                                   require_verified=require_verified)
    except (RasterUnavailable, RuntimeError, OSError) as exc:
        raise GridUnavailable(f'无法生成 SC 前后 PAN 配准：{exc}') from exc


def _rpc(source, *, sc_reference=False):
    from osgeo import osr
    from backend.probe_mss_registration import _whole_scene_rpc, _whole_scene_rpc_path
    from backend.services.mss_water import _sidecars, require_tifffile

    try:
        rpc_path = _whole_scene_rpc_path(source)
        sidecars = set(_sidecars(source))
        projection = [p for p in sidecars if p.suffix.lower() == '.prj']
        if len(projection) > 1 or sidecars - {rpc_path, *projection}:
            raise GridUnavailable(f'{source.name} 含其他未核验旁车')
        with require_tifffile().TiffFile(source) as tif:
            page = tif.pages[0]
            if 50844 in page.tags or (not sc_reference and
                                     any(tag in page.tags for tag in (33550, 33922, 34264, 34735))):
                raise GridUnavailable(f'{source.name} 同时声明了内嵌空间参考')
            if 274 in page.tags and page.tags[274].value != 1:
                raise GridUnavailable(f'{source.name} 像素方向与 RPC 网格不一致')
        if projection:
            path = projection[0]
            if path.is_symlink():
                raise GridUnavailable(f'{path.name} 是符号链接')
            with ensure_allowed(path, kind='file').open('rb') as stream:
                raw = stream.read(16385)
            crs = osr.SpatialReference()
            if len(raw) > 16384 or crs.ImportFromWkt(raw.decode('utf-8-sig').strip()) != 0:
                raise GridUnavailable(f'{path.name} 无法核验为 WGS 84')
            wgs84 = osr.SpatialReference()
            if wgs84.ImportFromEPSG(4326) != 0:
                raise GridUnavailable('PROJ 无法加载 EPSG:4326，请检查 API 服务的 proj.db 配置')
            if not crs.IsGeographic() or not crs.IsSameGeogCS(wgs84):
                raise GridUnavailable(f'{path.name} 无法核验为 WGS 84')
        return _whole_scene_rpc(source)
    except (ValueError, OSError, RuntimeError) as exc:
        raise GridUnavailable(f'无法核验 RPC 旁车：{exc}') from exc


def _metadata(rpc, x=0, y=0, sx=1, sy=1):
    fields = dict(rpc)
    for axis, offset, scale in (('SAMP', x, sx), ('LINE', y, sy)):
        fields[axis + '_OFF'] = (fields[axis + '_OFF'] + .5 - offset) * scale - .5
        fields[axis + '_SCALE'] *= scale
    for axis in ('LINE', 'SAMP'):
        for kind in ('NUM', 'DEN'):
            key = f'{axis}_{kind}_COEFF'
            fields[key] = ' '.join(str(fields.pop(f'{key}_{i}')) for i in range(1, 21))
    return {key: str(value) for key, value in fields.items()}


class RpcWaterGrid:
    _band_transformer = None

    def __init__(self, gdal, pan, mss, water_path=None, registration=None):
        self.gdal = gdal
        self.registration = registration
        self.water_path = water_path
        if sc.requires_registration(pan):
            if not registration or not registration['verified']:
                raise GridUnavailable('缺少已验证的 SC 前后 PAN 配准')
            reference = sc.reference_path(pan)
            self.pan_rpc, mss_rpc = _rpc(reference, sc_reference=True), _rpc(mss)
            self.height = self.pan_rpc['HEIGHT_OFF']
            from backend.services.mss_water import require_tifffile

            def size(path):
                with require_tifffile().TiffFile(path) as tif:
                    page = tif.pages[0]
                    if 274 in page.tags and page.tags[274].value != 1:
                        raise GridUnavailable(f'{path.name} 像素方向与 Viewer 网格不一致')
                    return page.imagewidth, page.imagelength

            self.source_size = size(mss)
            if size(pan) != tuple(registration['pre_size']) or size(reference) != tuple(registration['sc_size']):
                raise GridUnavailable('SC 前后 PAN 网格尺寸已改变')
            w, h = registration['sc_size']
            self.source = self._rpc_dataset(*self.source_size, mss_rpc)
            self.destination = self._rpc_dataset(w, h, self.pan_rpc)
            options = ['SRC_METHOD=RPC', 'DST_METHOD=RPC', f'RPC_HEIGHT={self.height}']
            self.transformer = gdal.Transformer(self.source, self.destination, options)
            if self.transformer is None:
                raise GridUnavailable('无法创建成对 RPC 坐标转换')
            if int(gdal.VersionInfo()) >= 3090200:
                self._band_transformer = gdal.Transformer(self.destination, self.source, options)
            return
        self.pan_rpc, mss_rpc = _rpc(pan), _rpc(mss)
        water = gdal.Open(str(water_path))
        self.source = gdal.Translate('', water, format='VRT') if water else None
        if self.source is None or self.source.SetMetadata(_metadata(mss_rpc), 'RPC') != gdal.CE_None:
            raise GridUnavailable('无法打开 MSS RPC 水体栅格')
        self.height = self.pan_rpc['HEIGHT_OFF']
        self.options = gdal.WarpOptions(
            resampleAlg='near', srcNodata=255, dstNodata=255, errorThreshold=0,
            warpMemoryLimit=64,
            # 整景行选区按条带各调一次 Warp；单线程时 30k 级场景会卡满 90 秒预算。
            # 每个 warp 内按 CPU 核并行，保持 nearest 结果不变。
            warpOptions=['INIT_DEST=NO_DATA', 'SKIP_NOSOURCE=NO', 'NUM_THREADS=ALL_CPUS'],
            transformerOptions=['SRC_METHOD=RPC', 'DST_METHOD=RPC', f'RPC_HEIGHT={self.height}'],
        )

    def _rpc_dataset(self, width, height, rpc):
        # A source-less VRT holds RPC metadata without allocating full raster storage.
        dataset = self.gdal.GetDriverByName('VRT').Create('', width, height, 1, self.gdal.GDT_Byte)
        if dataset is None or dataset.SetMetadata(_metadata(rpc), 'RPC') != self.gdal.CE_None:
            raise GridUnavailable('无法设置成对 RPC 空间参考')
        return dataset

    def _mss_points(self, sc_points):
        if self._band_transformer is not None:
            from osgeo import gdal_array

            # The fixed-height RPC pair emits nonfinite XY on failed points.
            # Transform writable Float64 bands in GDAL to avoid per-point Python objects.
            xyz = np.zeros((3, 1, len(sc_points)), dtype=np.float64)
            xyz[:2, 0] = sc_points.T
            coordinates = gdal_array.OpenArray(xyz)
            if self._band_transformer.TransformGeolocations(
                    coordinates.GetRasterBand(1), coordinates.GetRasterBand(2),
                    coordinates.GetRasterBand(3)) == self.gdal.CE_None:
                return xyz[:2, 0].T
        xyz = np.column_stack((sc_points, np.zeros(len(sc_points))))
        pixels, success = self.transformer.TransformPoints(1, xyz.tolist())
        pixels = np.asarray(pixels)[:, :2].copy()
        pixels[~np.asarray(success, dtype=bool)] = np.nan
        return pixels

    def sample(self, values, x, y, w, h, out_w, out_h, fill, cancel_check=None):
        """Compose both mappings on output pixel centres, then sample MSS once."""
        width, height = self.source_size
        sw, sh = self.registration['sc_size']
        result = np.full((out_h, out_w), fill, dtype=values.dtype)
        for start in range(0, result.size, 32768):
            if cancel_check:
                cancel_check()
            row, col = np.divmod(np.arange(start, min(result.size, start + 32768)), out_w)
            points = np.column_stack((x + (col + .5) * w / out_w, y + (row + .5) * h / out_h))
            sc_points = sc.inverse(points, self.registration)
            # Bounds also exclude NaN and infinities. Avoid per-point reductions
            # and copying the coordinates of entirely interior batches.
            u, v = sc_points.T
            inside = np.flatnonzero((u >= 0) & (u < sw) & (v >= 0) & (v < sh))
            if not inside.size:
                continue
            pixels = self._mss_points(sc_points if inside.size == len(sc_points) else sc_points[inside])
            mx, my = pixels.T
            valid = (mx >= 0) & (mx < width) & (my >= 0) & (my < height)
            if inside.size == len(sc_points) and valid.all():
                result.ravel()[start:start + inside.size] = values[my.astype(np.intp), mx.astype(np.intp)]
            else:
                sx, sy = pixels[valid].astype(np.intp).T
                result.ravel()[start + inside[valid]] = values[sy, sx]
        return result

    def ReadAsArray(self, x, y, w, h, out_w=None, out_h=None):
        out_w, out_h = out_w or w, out_h or h
        if self.registration is not None:
            from backend.services.mss_water import require_tifffile

            values = require_tifffile().memmap(self.water_path, mode='r')
            try:
                return self.sample(values, x, y, w, h, out_w, out_h, 255)
            finally:
                values._mmap.close()
        gdal = self.gdal
        destination = gdal.GetDriverByName('MEM').Create('', out_w, out_h, 1, gdal.GDT_Byte)
        if destination is None or destination.SetMetadata(
                _metadata(self.pan_rpc, x, y, out_w / w, out_h / h), 'RPC') != gdal.CE_None:
            raise GridUnavailable('无法设置 PAN RPC 窗口')
        if not gdal.Warp(destination, self.source, options=self.options):
            raise GridUnavailable('成对 RPC 重采样失败')
        return destination.ReadAsArray()


def render(pan, mss, water_path, pan_size, window=None, *, step=1, registration=None):
    """Return PNG bytes and metadata. Windows use integer PAN pixel edges."""
    width, height = pan_size
    if window is None:
        scale = min(1, MAX_EDGE / max(width, height))
        x, y, w, h = 0, 0, width, height
        out_w, out_h = max(1, round(w * scale)), max(1, round(h * scale))
    else:
        x, y, w, h = window
        out_w, out_h = ceil(w / step), ceil(h / step)
    try:
        gdal = _gdal()
        with _raster_io(gdal, {'GDAL_GEOREF_SOURCES': 'INTERNAL', 'GDAL_PAM_ENABLED': 'NO'}):
            args = (gdal, pan, mss, water_path)
            grid = RpcWaterGrid(*args, registration) if registration is not None else RpcWaterGrid(*args)
            assumed_height = grid.height
            pixels = grid.ReadAsArray(x, y, w, h, out_w, out_h)
            if pixels is None or (window is None and not np.any(pixels != 255)):
                raise GridUnavailable('PAN 预览内没有可映射的有效 MSS 像素')
    except (RasterUnavailable, RuntimeError) as exc:
        raise GridUnavailable('GDAL 无法生成 RPC 水体预览') from exc
    rgba = np.zeros((*pixels.shape, 4), dtype=np.uint8)
    rgba[pixels == 1] = (0, 189, 255, 128)
    rgba[pixels == 255] = (118, 103, 84, 110)
    buffer = BytesIO()
    Image.fromarray(rgba).save(buffer, format='PNG')
    return buffer.getvalue(), {
        'status': 'rpc_ready', 'method': METHOD, 'width': width, 'height': height,
        'assumed_height_m': assumed_height, 'resampling': 'nearest',
        'detail': '使用成对 RPC 与固定假设高程映射到 PAN 原始像素网格。',
        **({'sc_registration': registration} if registration is not None else {}),
    }
