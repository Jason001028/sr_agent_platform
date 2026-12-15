import numpy as np
import pytest
import tifffile
from scipy.ndimage import binary_erosion

from backend.services import batch_mask, water_auto_draw
from backend.tests.test_mss_water import geo, scene, write_mss


def test_ranked_land_skips_windows_after_quota_and_keeps_tied_parts():
    starts = [0, 32, 64, 96, 128]
    candidates = [[[x, 0], [x+23, 0], [x+23, 23], [x, 23]] for x in starts]
    visits = []
    def read_land(x, y, w, h):
        visits.append(x)
        return np.full((h, w), x != 0, dtype=bool)
    result = water_auto_draw.clip_surface(read_land, 160, 24, candidates, False, 'land',
                                          selection={'ranks': [[1], [2, 8], [3], [3], [4]], 'limit': 2})
    assert visits == starts[:4]
    assert {piece['candidate'] for piece in result} == {1, 2, 3}


class ArrayBand:
    def __init__(self, data):
        self.data = data

    def ReadAsArray(self, x, y, w, h):
        return self.data[y:y+h, x:x+w]


def test_parallel_rpc_rows_match_serial_with_shoreline_and_short_tail(tmp_path, monkeypatch):
    pytest.importorskip('osgeo.gdal')
    from backend.services import rpc_water_preview

    width, height = 2000, 1001
    pixels = np.ones((height, width), dtype=np.uint8)
    pixels[245:530, 300:800] = 0
    pixels[970:, 900:1100] = 255
    pan = tmp_path / 'PAN.tif'
    tifffile.imwrite(pan, pixels)
    plan = ('revision', tmp_path, (pan, None))
    alignment = dict(status='rpc_ready', width=width, height=height, assumed_height_m=0)

    class Grid(ArrayBand):
        registration = {'verified': True}
        _band_transformer = object()
        height = 0

        def __init__(self, *args):
            super().__init__(pixels)

    monkeypatch.setattr(rpc_water_preview, 'RpcWaterGrid', Grid)
    for radius in (0, 3):
        monkeypatch.setattr(water_auto_draw.os, 'cpu_count', lambda: 1)
        serial = water_auto_draw.clip_product(plan, alignment, None, radius, False, as_runs=True)
        monkeypatch.setattr(water_auto_draw.os, 'cpu_count', lambda: 4)
        parallel = water_auto_draw.clip_product(plan, alignment, None, radius, False, as_runs=True)
        assert parallel == serial


FULL = [[0, 0], [127, 0], [127, 111], [0, 111]]


@pytest.mark.parametrize('shape', ['water', 'shore', 'land', 'narrow', 'islands', 'bend', 'curve', 'hole', 'fragment'])
def test_water_geometry_is_contained_in_both_export_rasters(shape):
    y, x = np.indices((112, 128))
    water = {
        'water': np.ones(x.shape, bool),
        'shore': x < 55,
        'land': np.zeros(x.shape, bool),
        'narrow': (y >= 10) & (y < 20),
        'islands': ((x < 37) & (y < 58)) | ((x > 75) & (y > 55)),
        'bend': ((x < 42) & (y < 100)) | ((y > 63) & (x < 101)),
        'curve': (x >= 10) & (x <= 114) & (abs(y - 55 - 20 * np.sin(x / 26)) <= 15),
        'hole': ((x >= 10) & (x < 110) & (y >= 5) & (y < 105))
                & (((x - 56)**2 + (y - 55)**2) > 19**2),
        'fragment': (x >= 20) & (x < 32) & (y >= 20) & (y < 32),
    }[shape]
    pixels = np.where(water, 1, np.where(x > 78, 255, 0)).astype('uint8')
    points = [[3, 3], [121, 12], [109, 108], [3, 103]] if shape == 'shore' else FULL
    safe = binary_erosion(water, np.ones((5, 5), dtype=bool))
    expected = safe & water_auto_draw._viewer_pixels(points, 0, 0, 128, 112, adaptive=True)
    result = water_auto_draw.clip(ArrayBand(pixels), 128, 112, [points], 2, True)
    if shape in ('land', 'fragment'):
        assert not result
        return
    assert result
    if shape in ('islands', 'hole'):
        assert len(result) >= 2
    browser = np.zeros_like(water)
    for poly in result:
        vertices = poly['points']
        assert 3 <= len(vertices) <= 24
        browser |= water_auto_draw._viewer_pixels(vertices, 0, 0, 128, 112)
    candidates = [{'kind': 'polygon', 'points': poly['points']} for poly in result]
    # Exercise the strip rasterizer with different strip origins.
    server = np.concatenate([np.asarray(batch_mask._strip_image(128, 16, candidates, row))
                             for row in range(0, 112, 16)]).astype(bool)
    assert np.count_nonzero((browser | server) & ~expected) == 0
    assert np.count_nonzero(browser) >= .75 * np.count_nonzero(expected)


def test_erosion_uses_water_across_window_seams(monkeypatch):
    monkeypatch.setattr(water_auto_draw, 'WINDOW', 64)
    pixels = np.ones((112, 128), dtype='uint8')
    result = water_auto_draw.clip(ArrayBand(pixels), 128, 112, [FULL], 2, False)
    combined = np.zeros_like(pixels, dtype=bool)
    for poly in result:
        combined |= water_auto_draw._viewer_pixels(poly['points'], 0, 0, 128, 112)
    np.testing.assert_array_equal(combined, binary_erosion(pixels, np.ones((5, 5), dtype=bool)))


def test_whole_scene_uses_only_safe_water_sorted_by_area(monkeypatch):
    monkeypatch.setattr(water_auto_draw, 'WINDOW', 64)
    pixels = np.zeros((112, 128), dtype=np.uint8)
    pixels[3:25, 4:26] = 1
    pixels[70:111, 65:126] = 1
    pixels[65:76, 5:16] = 1  # Too small.
    pixels[31:55, 4:35] = 255
    result = water_auto_draw.clip(ArrayBand(pixels), 128, 112, None, 2, False)
    assert len(result) == 2
    actual = [water_auto_draw._viewer_pixels(item['points'], 0, 0, 128, 112) for item in result]
    assert actual[0].sum() > actual[1].sum() >= water_auto_draw.MIN_AREA
    assert not np.any(np.logical_or.reduce(actual) & ~binary_erosion(pixels == 1, np.ones((5, 5), dtype=bool)))


def test_whole_water_selection_exports_exact_pixels_across_windows(monkeypatch, tmp_path):
    from PIL import Image
    from backend.services.mask import generate_water_mask, rasterize_polygons

    monkeypatch.setattr(water_auto_draw, 'WINDOW', 64)
    pixels = np.zeros((150, 200), np.uint8)
    pixels[3:146, 7:185] = 1
    pixels[38:92, 52:93] = 0
    pixels[124:135, 119:141] = 255
    pixels[5:10, 191:196] = 1
    expected = binary_erosion(pixels == 1, np.ones((5, 5), bool))
    expected[5:10, 191:196] = False  # 5×5 碎斑低于 2400 px，不进入掩码
    selection = water_auto_draw.clip(ArrayBand(pixels), 200, 150, None, 2, False, as_runs=True)
    assert selection['pixels'] == int(expected.sum())
    assert selection['rows'][100] == [9, 182]
    assert selection['rows'][7] == [9, 182]
    manual = [[(0, 0), (2, 0), (2, 4), (0, 4)]]
    tif, txt = tmp_path / 'mask.tif', tmp_path / 'mask.txt'
    count = generate_water_mask(200, 150, manual, selection['rows'], tif, txt)
    expected |= rasterize_polygons(200, 150, manual).astype(bool)
    with Image.open(tif) as exported:
        np.testing.assert_array_equal(np.asarray(exported), expected.astype(np.uint8) * 255)
    assert count == int(expected.sum())
    assert len(txt.read_text(encoding='utf-8').splitlines()) == 4


def test_whole_water_selection_without_shoreline_inset(monkeypatch):
    monkeypatch.setattr(water_auto_draw, 'MIN_WATER_COMPONENT_AREA', 1)
    pixels = np.zeros((60, 80), np.uint8)
    pixels[5:30, 7:40] = 1
    pixels[35:40, 5:10] = 1
    pixels[45:50, 50:70] = 255
    selection = water_auto_draw.clip(ArrayBand(pixels), 80, 60, None, 0, False, as_runs=True)
    assert selection['pixels'] == int((pixels == 1).sum())
    assert selection['bounds'] == [5, 5, 39, 39]
    assert selection['rows'][5] == [7, 39]
    assert selection['rows'][36] == [5, 9]
    assert selection['rows'][45] == []
    assert len(selection['rows']) == 60


def test_whole_water_selection_drops_components_below_2400_px():
    pixels = np.zeros((120, 170), np.uint8)
    pixels[10:58, 10:60] = 1     # 48×50 = 2400，保留
    pixels[70:118, 100:148] = 1  # 48×48 = 2304，删除
    selection = water_auto_draw.clip(ArrayBand(pixels), 170, 120, None, 0, False, as_runs=True)
    assert selection['pixels'] == 2400
    assert selection['bounds'] == [10, 10, 59, 57]
    assert selection['rows'][10] == [10, 59]
    assert selection['rows'][70] == []
    assert len(selection['rows']) == 120


def test_api_accepts_zero_water_radius_and_rejects_out_of_range(scene, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from backend.api.app import create_app
    from backend.api.paths import scene_id_abs
    from backend.services.preview_jpg import source_revision

    monkeypatch.setenv('SR_AGENT_DB', str(tmp_path / 'test.db'))
    monkeypatch.setenv('SR_SLURM_FAKE', '1')
    monkeypatch.setenv('SR_LLM_MOCK', '1')
    pan, _, _ = scene
    endpoint = '/api/scenes/' + scene_id_abs(pan) + '/mss-water/clip'
    body = {'source_revision': source_revision(pan), 'adaptive': False,
            'candidates': [[[0, 0], [1, 0], [1, 1], [0, 1]]]}
    with TestClient(create_app()) as client:
        assert client.post(endpoint, json={**body, 'radius': -1}).status_code == 422
        assert client.post(endpoint, json={**body, 'radius': 17}).status_code == 422
        # Zero is valid; the request reaches the water plan instead of the
        # parameter guard (the tiny fixture has no usable product).
        assert client.post(endpoint, json={**body, 'radius': 0}).status_code != 422


def test_api_clips_current_pan_product_and_refuses_missing_or_unaligned_product(scene, monkeypatch, tmp_path):
    pytest.importorskip('osgeo.gdal')
    from fastapi.testclient import TestClient
    from backend.api.app import create_app
    from backend.api.paths import scene_id_abs
    from backend.services.mss_water import plan_pan_water
    from backend.services.preview_jpg import source_revision

    monkeypatch.setenv('SR_AGENT_DB', str(tmp_path / 'test.db'))
    monkeypatch.setenv('SR_SLURM_FAKE', '1')
    monkeypatch.setenv('SR_LLM_MOCK', '1')
    pan, mss, _ = scene
    tifffile.imwrite(pan, np.zeros((128, 256), dtype='uint8'), extratags=geo(1), metadata=None)
    write_mss(mss, spatial=geo(64))
    endpoint = '/api/scenes/' + scene_id_abs(pan) + '/mss-water'
    request = {'source_revision': source_revision(pan), 'radius': 2, 'adaptive': False,
               'candidates': [[[0, 0], [110, 0], [110, 55], [0, 55]]]}
    with TestClient(create_app()) as client:
        result = client.post(endpoint + '/clip', json=request).json()
        assert result['status'] == 'ready', result
        assert len(result['polygons']) == 1
        assert set(map(tuple, result['polygons'][0]['points'])) == {(2, 2), (61, 2), (61, 55), (2, 55)}
        whole = client.post(endpoint + '/clip', json={**request, 'whole_scene': True, 'candidates': None}).json()
        assert whole['status'] == 'ready'
        assert set(map(tuple, whole['polygons'][0]['points'])) == {(2, 2), (61, 2), (61, 61), (2, 61)}
        assert client.post(endpoint + '/clip', json={**request, 'whole_scene': True}).status_code == 422
        runs = client.post(endpoint + '/clip', json={
            **request, 'whole_scene': True, 'candidates': None, 'radius': 0,
            'selection_format': 'pan-runs-v1',
        }).json()
        assert runs['status'] == 'ready', runs
        assert runs['selection']['width'] == 256
        assert runs['selection']['height'] == 128
        assert runs['selection']['pixels'] == 64 * 64
        assert runs['selection']['rows'][0] == [0, 63]
        assert client.post(endpoint + '/clip', json={**request, 'radius': -1}).status_code == 422
        assert client.post(endpoint + '/clip', json={**request, 'radius': 17}).status_code == 422
        asset = endpoint + '/' + result['water_revision'] + '/pan-water.tif'
        assert client.head(asset).status_code == 200
        plan, _ = plan_pan_water(pan)
        (plan[1] / 'pan-water.tif').unlink()
        assert client.head(asset).status_code == 404
        assert client.post(endpoint + '/clip', json=request).json()['status'] == 'unavailable'
        write_mss(mss, spatial=[])
        assert client.post(endpoint + '/clip', json=request).json()['status'] == 'unavailable'
        assert client.post(endpoint + '/clip', json={**request, 'source_revision': 'stale'}).json()['status'] == 'unavailable'
