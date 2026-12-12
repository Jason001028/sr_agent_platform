import numpy as np
import pytest

from backend.services import sc_pan_registration as sc
from backend.services.pan_water_grid import GridUnavailable
from backend.services.rpc_water_preview import RpcWaterGrid


def test_pan_windows_apply_registration_before_nearest_sampling():
    class PairedRpc:
        def TransformPoints(self, reverse, points):
            assert reverse == 1
            points = np.asarray(points)
            points[:, :2] /= 2
            return points, np.ones(len(points), bool)

    grid = RpcWaterGrid.__new__(RpcWaterGrid)
    grid.source_size = (5, 4)
    grid.registration = {'sc_size': [10, 8], 'post_to_pre': [[4, 2], [20, 0], [0, 24]]}
    grid.transformer = PairedRpc()
    source = np.arange(20, dtype=np.uint8).reshape(4, 5)
    full = grid.sample(source, 0, 0, 30, 30, 30, 30, 255)
    expected = np.full((30, 30), 255, np.uint8)
    expected[2:26, 4:24] = source.repeat(6, axis=0).repeat(4, axis=1)
    np.testing.assert_array_equal(full, expected)
    np.testing.assert_array_equal(grid.sample(source, 3, 4, 10, 12, 10, 12, 255), full[4:16, 3:13])
    np.testing.assert_array_equal(grid.sample(source, 0, 0, 30, 30, 15, 15, 255), full[1::2, 1::2])


def test_registered_sampler_with_gdal_rpc():
    gdal = pytest.importorskip('osgeo.gdal')
    from backend.probe_mss_registration import RPC_COEFFICIENTS

    def model(w, h):
        return dict.fromkeys(RPC_COEFFICIENTS, 0) | {
            'LINE_OFF': (h-1)/2, 'SAMP_OFF': (w-1)/2, 'LAT_OFF': 30, 'LONG_OFF': 113,
            'HEIGHT_OFF': 0, 'LINE_SCALE': h/2, 'SAMP_SCALE': w/2,
            'LAT_SCALE': .1, 'LONG_SCALE': .1, 'HEIGHT_SCALE': 100,
            'LINE_NUM_COEFF_3': 1, 'SAMP_NUM_COEFF_2': 1,
            'LINE_DEN_COEFF_1': 1, 'SAMP_DEN_COEFF_1': 1,
        }

    grid = RpcWaterGrid.__new__(RpcWaterGrid)
    grid.gdal = gdal
    grid.source_size = (4, 2)
    grid.registration = {'sc_size': [20, 10], 'post_to_pre': [[3, 2], [40, 0], [0, 20]]}
    mss = grid._rpc_dataset(4, 2, model(4, 2))
    pan = grid._rpc_dataset(20, 10, model(20, 10))
    options = ['SRC_METHOD=RPC', 'DST_METHOD=RPC', 'RPC_HEIGHT=0']
    grid.transformer = gdal.Transformer(mss, pan, options)
    source = np.arange(8, dtype=np.uint8).reshape(2, 4)
    np.testing.assert_array_equal(grid.sample(source, 3, 2, 40, 20, 40, 20, 255),
                                  source.repeat(10, 0).repeat(10, 1))
    reference = grid.sample(source, 0, 0, 45, 24, 45, 24, 255)
    if int(gdal.VersionInfo()) >= 3090200:
        grid._band_transformer = gdal.Transformer(pan, mss, options)
        np.testing.assert_array_equal(grid.sample(source, 0, 0, 45, 24, 45, 24, 255), reference)


def test_registration_cache_tracks_both_pans_and_rejects_unverified(tmp_path, monkeypatch):
    pan, reference = tmp_path / 'PAN.tif', tmp_path / 'scene_PAN.tif'
    pan.touch()
    reference.touch()
    calls = []

    def measure(*args):
        calls.append(args)
        return {'verified': False, 'residual_pan_pixels': {'p95': 100}}

    monkeypatch.setattr(sc, '_measure', measure)
    cache = tmp_path / 'cache'
    assert not sc.registration(None, pan, reference, cache, require_verified=False)['verified']
    with pytest.raises(GridUnavailable, match='p95'):
        sc.registration(None, pan, reference, cache)
    assert len(calls) == 1
    reference.write_bytes(b'new SC revision')
    with pytest.raises(GridUnavailable):
        sc.registration(None, pan, reference, cache)
    assert len(calls) == 2


def test_flat_sc_cells_still_reject_registration(monkeypatch):
    cv = pytest.importorskip('cv2')

    class Flat:
        RasterXSize = RasterYSize = 2000

    monkeypatch.setattr(sc, '_match', lambda *_: None)
    monkeypatch.setattr(sc, '_overview', lambda *_: np.zeros((200, 200), np.uint8))
    with pytest.raises(GridUnavailable, match='精匹配有效 0 个，至少需要 12 个'):
        sc._fit_registration(cv, Flat(), Flat(), np.array([[0., 0.], [1., 0.], [0., 1.]]))


@pytest.mark.parametrize('sparse', [False, True])
def test_pan_registration_beats_independent_axis_scaling(monkeypatch, tmp_path, sparse):
    cv = pytest.importorskip('cv2')
    post = np.random.default_rng(89).integers(0, 255, (820, 1040), dtype=np.uint8)
    post = cv.GaussianBlur(post, (0, 0), 1.6)
    if sparse:
        # Grid centres are flat water, with textured features elsewhere in each cell.
        post = np.full((2400, 2400), 128, dtype=np.uint8)
        rng = np.random.default_rng(12)
        for y in range(10, 2400, 240):
            for x in range(10, 2400, 240):
                patch = rng.integers(0, 255, (68, 68), dtype=np.uint8)
                post[y:y+68, x:x+68] = cv.GaussianBlur(patch, (0, 0), 1.2)
    truth = np.array([[1.11, -.065, 94], [.04, 1.12, 51]])
    pre = cv.warpAffine(post, truth, (2800, 2900) if sparse else (1300, 1100))

    class Raster:
        RasterCount = 1

        def __init__(self, values):
            self.values = values
            self.RasterYSize, self.RasterXSize = values.shape

        def GetRasterBand(self, _):
            return self

        def GetNoDataValue(self):
            return None

        def ReadAsArray(self, x, y, w, h, bw, bh):
            return cv.resize(self.values[y:y+h, x:x+w], (bw, bh))

    class Gdal:
        OF_RASTER = 0

        def OpenEx(self, path, *_args, **_kwargs):
            return Raster({'pre': pre, 'post': post}[path])

    try:
        from osgeo import gdal
    except ImportError:
        monkeypatch.setattr(sc, '_affine_metadata', lambda *_: None)
        report = sc._measure(Gdal(), 'pre', 'post')
    else:
        import tifffile
        from backend.services.raster_window import _raster_io

        pre_path, post_path = tmp_path / 'pre.tif', tmp_path / 'post.tif'
        tifffile.imwrite(pre_path, pre)
        tifffile.imwrite(post_path, post)
        with _raster_io(gdal, sc.GDAL_OPTIONS):
            report = sc._measure(gdal, pre_path, post_path)
    assert report['verified'], report
    assert report['residual_pan_pixels']['p95'] < 1
    assert report['scale_baseline_pan_pixels']['median'] > 10
    actual = np.array([[200., 300.], [450., 610.]])
    expected = (actual - .5) @ truth[:, :2].T + truth[:, 2] + .5
    np.testing.assert_allclose(sc.inverse(expected, report), actual, atol=.5)
