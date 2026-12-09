"""Read MSS water in bounded windows of an unrectified PAN pixel grid."""
from io import BytesIO

import numpy as np
from PIL import Image

from backend.pathguard import ensure_allowed
from backend.services.pan_water_grid import GridUnavailable
from backend.services.raster_window import RasterUnavailable, _gdal, _raster_io

MAX_EDGE = 1024
METHOD = 'paired_rpc_nearest'


def _rpc(source):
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
            if any(tag in page.tags for tag in (33550, 33922, 34264, 34735, 50844)):
                raise GridUnavailable(f'{source.name} 同时声明了内嵌空间参考')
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
    def __init__(self, gdal, pan, mss, water_path):
        self.gdal = gdal
        self.pan_rpc, mss_rpc = _rpc(pan), _rpc(mss)
        water = gdal.Open(str(water_path))
        self.source = gdal.Translate('', water, format='VRT') if water else None
        if self.source is None or self.source.SetMetadata(_metadata(mss_rpc), 'RPC') != gdal.CE_None:
            raise GridUnavailable('无法打开 MSS RPC 水体栅格')
        self.height = self.pan_rpc['HEIGHT_OFF']
        self.options = gdal.WarpOptions(
            resampleAlg='near', srcNodata=255, dstNodata=255, errorThreshold=0,
            warpMemoryLimit=64, warpOptions=['INIT_DEST=NO_DATA', 'SKIP_NOSOURCE=NO'],
            transformerOptions=['SRC_METHOD=RPC', 'DST_METHOD=RPC', f'RPC_HEIGHT={self.height}'],
        )

    def ReadAsArray(self, x, y, w, h, out_w=None, out_h=None):
        out_w, out_h = out_w or w, out_h or h
        gdal = self.gdal
        destination = gdal.GetDriverByName('MEM').Create('', out_w, out_h, 1, gdal.GDT_Byte)
        if destination is None or destination.SetMetadata(
                _metadata(self.pan_rpc, x, y, out_w / w, out_h / h), 'RPC') != gdal.CE_None:
            raise GridUnavailable('无法设置 PAN RPC 窗口')
        if not gdal.Warp(destination, self.source, options=self.options):
            raise GridUnavailable('成对 RPC 重采样失败')
        return destination.ReadAsArray()


def render(pan, mss, water_path, pan_size, window=None):
    """Return PNG bytes and metadata. Windows use integer PAN pixel edges."""
    width, height = pan_size
    if window is None:
        scale = min(1, MAX_EDGE / max(width, height))
        x, y, w, h = 0, 0, width, height
        out_w, out_h = max(1, round(w * scale)), max(1, round(h * scale))
    else:
        x, y, w, h = window
        out_w, out_h = w, h
    try:
        gdal = _gdal()
        with _raster_io(gdal, {'GDAL_GEOREF_SOURCES': 'INTERNAL', 'GDAL_PAM_ENABLED': 'NO'}):
            grid = RpcWaterGrid(gdal, pan, mss, water_path)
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
    }
