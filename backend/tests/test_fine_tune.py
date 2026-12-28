from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from SR_code.variants import repair_sr
from backend.api import fine_tune
from backend.services import fine_tune as tune
from backend.services.heavy_work import HeavyWork
from backend.services.preview_jpg import source_revision
from backend.tests import allowed_roots_env


@pytest.fixture
def pan_scene(tmp_path, monkeypatch):
    gdal = pytest.importorskip('osgeo.gdal')
    osr = pytest.importorskip('osgeo.osr')
    for name, value in allowed_roots_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    scene = tmp_path / 'scene'
    debug = scene / 'Debug'
    debug.mkdir(parents=True)
    (scene / 'scene_meta.xml').write_text('<SolarAzimuth/>', encoding='utf-8')
    pan, mask, cfg = scene / 'PAN.tif', scene / 'mask.tif', tmp_path / 'sr.xml'
    yy, xx = np.indices((1400, 2376))
    before = (500 + (xx * 3 + yy * 5) % 60000).astype(np.uint16)
    before[610, 610] = 0
    selected = np.zeros(before.shape, dtype=np.uint8)
    selected[420:940, 460:1120] = 255
    driver = gdal.GetDriverByName('GTiff')
    ds = driver.Create(str(pan), before.shape[1], before.shape[0], 1, gdal.GDT_UInt16,
                       options=['BIGTIFF=YES', 'TILED=YES'])
    ds.SetGeoTransform((240000, .5, 0, 3940000, 0, -.5))
    crs = osr.SpatialReference()
    proj_paths = osr.GetPROJSearchPaths()
    if crs.ImportFromEPSG(32650):
        bundled = Path(gdal.__file__).parent / 'data' / 'proj' / 'proj.db'
        if not bundled.is_file():
            pytest.skip('no PROJ database available')
        shutil.copyfile(bundled, tmp_path / 'proj.db')
        osr.SetPROJSearchPaths([str(tmp_path)])
    assert crs.ImportFromEPSG(32650) == 0
    ds.SetProjection(crs.ExportToWkt())
    ds.SetMetadataItem('PRODUCT', 'PAN')
    ds.GetRasterBand(1).SetNoDataValue(0)
    ds.GetRasterBand(1).WriteArray(before)
    ds = None
    ds = driver.Create(str(mask), before.shape[1], before.shape[0], 1, gdal.GDT_Byte)
    ds.GetRasterBand(1).WriteArray(selected)
    ds = None
    cfg.write_text(f'<x><DatarootLQ>{scene}</DatarootLQ><RepairMode>{repair_sr.MODE}</RepairMode>'
                   f'<MaskPath>{mask}</MaskPath></x>', encoding='utf-8')
    receipt = repair_sr.receipt_path(cfg)
    receipt.write_text(json.dumps({'mode': repair_sr.MODE, 'output': str(pan),
                                  'output_signature': repair_sr.signature(pan),
                                  'publication_mask': {'path': str(mask), 'identity': repair_sr.pan_identity(mask)}}),
                       encoding='utf-8')
    row = {'task_id': 5, 'status': 'COMPLETED', 'config_xml': str(cfg), 'params': {'lq_path': str(scene)}}
    store = SimpleNamespace(list_completed_sr_tasks_for_scene=lambda _: [row], get_sr_task_by_id=lambda _: row)
    try:
        yield pan, mask, before, selected, receipt, store
    finally:
        osr.SetPROJSearchPaths(proj_paths)


def test_native_bigtiff_apply_and_undo(pan_scene):
    pan, _, before, selected, receipt, store = pan_scene
    originals = receipt.read_bytes()
    polygon = [(580, 540), (880, 595), (780, 820), (565, 780)]
    binding = tune.bind(store, pan, tune.read_state(pan))
    pixels, flags, meta = tune.frozen_window(binding, (650, 650), polygon)
    assert np.array_equal(tune.adjust(pixels, flags, meta, dict(brightness=0, sharpness=0, contrast=0)), pixels)
    params = dict(brightness=28, sharpness=15, contrast=8)
    expected = tune.adjust(pixels, flags, meta, params)
    with tune.raster(pan) as ds:
        definition = tune.properties(ds)
        assert 'UTM zone 50N' in definition['projection']
    result = tune.transact(binding, (650, 650), polygon, params)
    assert result['changed'] > 0 and result['undo_available']
    with tune.raster(pan) as ds:
        published = ds.ReadAsArray()
        assert tune.properties(ds) == definition
    x, y, w, h = meta['box']
    assert np.array_equal(published[y:y+h, x:x+w], expected)
    assert np.array_equal(published[selected == 0], before[selected == 0])
    assert published[610, 610] == 0
    assert receipt.read_bytes() == originals
    assert repair_sr.signature(pan) != json.loads(originals)['output_signature']
    state = tune.read_state(pan)
    previous = tune.repository(pan) / state['events'][-1]['backup']
    assert not previous.samefile(pan)
    with tune.raster(previous) as ds:
        assert np.array_equal(ds.ReadAsArray(), before)
    undone = tune.transact(tune.bind(store, pan, state), (650, 650), polygon, None, undo=True)
    assert not undone['undo_available']
    assert result['revision'] != undone['revision']
    with tune.raster(pan) as ds:
        assert np.array_equal(ds.ReadAsArray(), before)
    assert receipt.read_bytes() == originals


def test_default_preview_and_apply_cover_mask_outside_viewport(pan_scene):
    pan, _, before, selected, _, store = pan_scene
    binding = tune.bind(store, pan, tune.read_state(pan))
    center = (2000, 1300)
    _, flags, meta = tune.frozen_window(binding, center, None)
    assert meta['mask_complete'] is True
    assert meta['region'] == (460, 420, 660, 520)
    valid_mask = (selected != 0) & (before != 0)
    assert meta['count'] == np.count_nonzero(valid_mask)
    x, y, w, h = meta['box']
    np.testing.assert_array_equal((flags & tune.SELECTED) != 0, valid_mask[y:y+h, x:x+w])

    result = tune.transact(binding, center, None, dict(brightness=8, sharpness=0, contrast=0))
    assert result['changed'] == meta['count']
    with tune.raster(pan) as ds:
        np.testing.assert_array_equal(ds.ReadAsArray(), before + 8 * valid_mask)


def test_mask_region_maps_low_resolution_bounds_and_fits_elongated_mask():
    active = np.zeros((5, 1401), dtype=np.uint8)
    active[1:4, 1:] = 255
    band = SimpleNamespace(ReadAsArray=lambda x, y, w, h: active[y:y+h, x:x+w])
    mask = SimpleNamespace(RasterCount=1, RasterXSize=1401, RasterYSize=5, GetRasterBand=lambda _: band)
    size = (2803, 13)
    native = tune.native_mask(mask, (0, 0, *size), size)
    rows, cols = np.nonzero(native)
    region, complete = tune.mask_region(mask, size, (0, 0))
    assert complete is True
    assert region == (cols.min(), rows.min(), np.ptp(cols) + 1, np.ptp(rows) + 1)


def _memory_mask(active):
    band = SimpleNamespace(ReadAsArray=lambda x,y,w,h: active[y:y+h, x:x+w])
    return SimpleNamespace(RasterCount=1, RasterXSize=active.shape[1], RasterYSize=active.shape[0],
                           GetRasterBand=lambda _: band)


@pytest.mark.parametrize('width,height', [(2000,1600), (6100,320), (320,6100), (4096,4096)])
def test_original_mask_fits_independently_of_viewport(width, height):
    active = np.ones((height,width), dtype=np.uint8)
    mask = _memory_mask(active)
    for center in [(0,0), (width-1,height-1)]:
        assert tune.mask_region(mask, (width,height), center) == ((0,0,width,height),True)


def test_oversized_mask_window_stays_near_the_anchor_and_reports_partial_coverage():
    active = np.zeros((10, 6000), dtype=np.uint8)
    active[0:2, :20] = 255
    active[8:10, -20:] = 255
    band = SimpleNamespace(ReadAsArray=lambda x, y, w, h: active[y:y+h, x:x+w])
    mask = SimpleNamespace(RasterCount=1, RasterXSize=6000, RasterYSize=10, GetRasterBand=lambda _: band)
    (x, y, w, h), complete = tune.mask_region(mask, (6000, 10), (5900, 0))
    assert complete is False
    assert x + w == 6000 and x > 20
    assert y <= 8 < y + h
    assert w * h <= tune.MAX_REGION_PIXELS


def test_full_sr_window_keeps_reference_and_only_adjusts_valid_mask(monkeypatch):
    size = (2300, 1850)
    active = np.zeros(size[::-1], dtype=np.uint8)
    active[120:1720, 150:2150] = 1
    active[450:550, 650:800] = 0
    raw = np.full(active.shape, 1200, np.uint16)
    raw[500, 1600] = 0
    band = SimpleNamespace(ReadAsArray=lambda x,y,w,h: raw[y:y+h,x:x+w],
                           GetNoDataValue=lambda: 0, GetMaskFlags=lambda: 1)
    binding = SimpleNamespace(body=SimpleNamespace(GetRasterBand=lambda _: band), mask=_memory_mask(active))
    monkeypatch.setattr(tune, 'assert_binding', lambda _: None)
    monkeypatch.setattr(tune, 'raster', nullcontext)
    monkeypatch.setattr(tune, '_gdal', lambda: SimpleNamespace(GMF_ALL_VALID=1))
    monkeypatch.setattr(tune, 'properties', lambda _: dict(size=size, bits=12, nodata=0))
    pixels, flags, meta = tune.frozen_window(binding, (170, 140), None)
    assert meta['mask_complete'] and meta['region'] == (150,120,2000,1600)
    assert meta['box'] == (54,24,2192,1792)
    expected = (active != 0) & (raw != 0)
    assert meta['count'] == expected.sum()
    assert np.all(flags[:96] == tune.VALID)
    out = tune.adjust(pixels, flags, meta, dict(brightness=10, sharpness=0, contrast=0))
    assert np.array_equal(out != pixels, expected[24:1816,54:2246])


@pytest.mark.parametrize('size', [(18000, 128), (128, 18000), (4200, 4100)])
def test_native_preview_limits_preserve_anchor_and_context(size):
    active = np.ones(size[::-1], np.uint8)
    cx, cy = size[0]//2, size[1]//2
    region, complete = tune.mask_region(_memory_mask(active), size, (cx,cy))
    x,y,w,h = region
    assert not complete and x <= cx < x+w and y <= cy < y+h
    assert w*h <= tune.MAX_REGION_PIXELS
    assert max(tune.crop_box(size, region, tune.CONTEXT)[2:]) <= tune.MAX_BLOCK_PREVIEW_EDGE


def test_candidate_failure_and_concurrent_write_keep_original(pan_scene):
    pan, _, before, _, _, store = pan_scene
    binding = tune.bind(store, pan, tune.read_state(pan))
    params = dict(brightness=8, sharpness=0, contrast=0)
    entered, released = threading.Event(), threading.Event()

    def fail_candidate(*_):
        entered.set()
        assert released.wait(10)
        raise ValueError('injected candidate verification failure')

    with patch.object(tune, 'verify_tiff', side_effect=fail_candidate), ThreadPoolExecutor() as pool:
        first = pool.submit(tune.transact, binding, (800, 680), None, params)
        try:
            assert entered.wait(10)
            with pytest.raises((BlockingIOError, FileExistsError)):
                tune.transact(binding, (800, 680), None, params)
        finally:
            released.set()
        with pytest.raises(ValueError, match='injected'):
            first.result()
    with tune.raster(pan) as ds:
        assert np.array_equal(ds.ReadAsArray(), before)
    assert tune.read_state(pan)['pending'] is None
    assert repair_sr.pan_identity(pan) == binding.identity


def test_post_replace_verification_failure_restores_independent_backup(pan_scene):
    pan, _, before, _, _, store = pan_scene
    binding = tune.bind(store, pan, tune.read_state(pan))
    with patch.object(tune, 'digest', return_value=hashlib.sha256(b'expected different pixels').hexdigest()) as mock_digest:
        mock_digest.side_effect = [mock_digest.return_value, 'failed']
        with pytest.raises(tune.FineTuneConflict, match='已从独立备份恢复'):
            tune.transact(binding, (800, 680), None, dict(brightness=10, sharpness=0, contrast=0))
    with tune.raster(pan) as ds:
        assert np.array_equal(ds.ReadAsArray(), before)
    state = tune.read_state(pan)
    assert state['events'][-1]['action'] == 'restore' and state['active'] is None
    assert state['pending'] is None


def test_interrupted_publish_recovers_ledger_without_reapplying(pan_scene):
    pan, _, _, _, _, store = pan_scene
    binding = tune.bind(store, pan, tune.read_state(pan))
    sync = tune.sync_directory

    def intermittent_sync(directory):
        if directory == pan.parent:
            raise OSError('injected interruption after replace')
        return sync(directory)

    with patch.object(tune, 'sync_directory', side_effect=intermittent_sync):
        with pytest.raises(tune.FineTuneConflict, match='正式路径已切换'):
            tune.transact(binding, (800, 680), None, dict(brightness=8, sharpness=0, contrast=0))
    state = tune.read_state(pan)
    current = repair_sr.signature(pan)
    assert current == state['pending']['candidate_signature']
    with repair_sr.repair_run_directory(pan.parent / 'Debug', pan):
        tune.recover(pan, state)
    assert state['pending'] is None
    assert state['events'][-1]['action'] == 'apply'
    assert repair_sr.signature(pan) == current


def test_rejects_changed_publication_mask(pan_scene):
    pan, mask, _, _, _, store = pan_scene
    with mask.open('ab') as stream:
        stream.write(b'changed')
    with pytest.raises(tune.FineTuneConflict, match='有效修复掩码'):
        tune.bind(store, pan, tune.read_state(pan))


def test_viewport_probe_checks_visible_mask_polygon_and_pan_validity(monkeypatch):
    pixels = np.full((16, 16), 100, dtype=np.uint16)
    pixels[7, 7] = 0
    mask = np.zeros((16, 16), dtype=np.uint8)
    mask[7, 7] = mask[8, 8] = 255

    def dataset(data):
        band = SimpleNamespace(DataType=2, GetNoDataValue=lambda: 0, GetMaskFlags=lambda: 1,
                               ReadAsArray=lambda x, y, w, h: data[y:y+h, x:x+w])
        return SimpleNamespace(RasterCount=1, RasterXSize=16, RasterYSize=16,
                               GetRasterBand=lambda _: band)

    binding = SimpleNamespace(body='pan', mask='mask')
    monkeypatch.setattr(tune, 'assert_binding', lambda _: None)
    monkeypatch.setattr(tune, '_gdal', lambda: SimpleNamespace(GDT_UInt16=2, GMF_ALL_VALID=1))
    monkeypatch.setattr(tune, 'raster', lambda key: nullcontext(dataset(pixels if key == 'pan' else mask)))
    assert not tune.region_eligible(binding, (8, 8), None, (0, 0, 6, 6))
    assert not tune.region_eligible(binding, (8, 8), None, (7, 7, 8, 8))
    assert tune.region_eligible(binding, (8, 8), None, (8, 8, 9, 9))
    assert not tune.region_eligible(binding, (8, 8), [(6, 6), (9, 6), (6, 9)], (7, 7, 10, 10))
    assert tune.region_eligible(binding, (8, 8), [(6, 6), (12, 6), (6, 12)], (7, 7, 10, 10))


@pytest.mark.parametrize('params,expected_row', [
    (dict(brightness=7, sharpness=50, contrast=10), [50, 27, 79, 80]),
    (dict(brightness=0, sharpness=-50, contrast=0), [50, 38, 60, 80]),
])
def test_worker_compensation_golden_vector(params, expected_row):
    pixels = np.array([[10, 20, 30, 40], [50, 30, 65, 80], [90, 100, 110, 120]], dtype=np.uint16)
    flags = np.array([[1, 3, 1, 1], [3, 7, 7, 3], [1, 1, 1, 1]], dtype=np.uint8)
    meta = {'pivot': 47.5, 'nodata': 0, 'upper': 255}
    np.testing.assert_array_equal(tune.adjust(pixels, flags, meta, params),
                                  [[10, 20, 30, 40], expected_row, [90, 100, 110, 120]])


def test_large_compression_polygon_keeps_full_extent():
    polygon = [(300, 40), (2799, 40), (2799, 59), (300, 59)]
    size = (30000, 15000)
    with pytest.raises(ValueError, match='1280'):
        tune.polygon_region(size, polygon)
    region = tune.polygon_region(size, polygon, compression_block=True)
    assert region == (300, 40, 2500, 20)
    box = tune.crop_box(size, region, 2)
    native = tune.polygon_pixels(box, polygon)
    assert native[2:-2, 2:-2].all()
    assert not native[:2].any() and not native[:, -2:].any()


@pytest.mark.parametrize('width,height', [(4097, 4096), (16384, 20)])
def test_oversized_compression_block_rejected_instead_of_cropped(width, height):
    polygon = [(1, 1), (width, 1), (width, height), (1, height)]
    with pytest.raises(ValueError, match='整块预览'):
        tune.polygon_region((30000, 15000), polygon, compression_block=True)


def test_compression_preview_independent_of_visible_point(pan_scene):
    pan = pan_scene[0]
    store = SimpleNamespace(list_completed_sr_tasks_for_scene=lambda _: [])
    binding = tune.bind_compression_block(store, pan, tune.read_state(pan))
    polygon = [(30, 30), (2000, 30), (2000, 1360), (30, 1360)]
    for center in [(31, 31), (1999, 1359)]:
        _, flags, meta = tune.frozen_window(binding, center, polygon)
        assert meta['region'] == (30, 30, 1971, 1331)
        assert meta['mask_complete'] is True
        expected = np.zeros_like(flags, dtype=bool)
        expected[30:1361, 30:2001] = True
        expected[610, 610] = False
        np.testing.assert_array_equal((flags & tune.SELECTED) != 0, expected)
        assert meta['count'] == expected.sum()


@pytest.mark.parametrize('batch', [False, True])
def test_native_compression_block_apply_and_undo_without_sr_receipt(pan_scene, batch):
    pan, _, before, _, _, _ = pan_scene
    store = SimpleNamespace(list_completed_sr_tasks_for_scene=lambda _: [])
    polygon = [(20, 30), (2019, 30), (2019, 49), (20, 49)]
    center = (30, 40)
    params = dict(brightness=-60, sharpness=0, contrast=0)
    binding = tune.bind_compression_block(store, pan, tune.read_state(pan))
    assert binding.receipt is None and binding.mask is None
    options = {}
    expected = before.copy()
    expected[30:50, 20:2020] -= 60
    if batch:
        other = [(120, 130), (139, 130), (139, 149), (120, 149)]
        options['blocks'] = [(center, polygon), ((130, 140), other)]
        expected[130:150, 120:140] -= 60
    assert tune.transact(binding, center, polygon, params, **options)['changed'] == (40400 if batch else 40000)
    with tune.raster(pan) as dataset:
        np.testing.assert_array_equal(dataset.ReadAsArray(), expected)
    rebound = tune.bind_compression_block(store, pan, tune.read_state(pan))
    tune.transact(rebound, center, polygon, None, undo=True)
    with tune.raster(pan) as dataset:
        np.testing.assert_array_equal(dataset.ReadAsArray(), before)


def test_selected_block_patches_crop_context_and_reject_overlap(monkeypatch):
    raw = np.full((5, 5), 1000, np.uint16)
    flags = np.zeros(raw.shape, np.uint8)
    flags[1:4, 1:4] = tune.SELECTED
    def snapshot(_binding, center, _polygon):
        x, y = center
        return raw, flags, dict(box=(x-1, y-1, 5, 5), region=(x, y, 3, 3),
                                pivot=1000, upper=4095, nodata=None)
    monkeypatch.setattr(tune, 'frozen_window', snapshot)
    binding = SimpleNamespace(polygon_only=True)
    params = dict(brightness=40, sharpness=0, contrast=0)
    patches, changed = tune.prepare_block_patches(binding, [((10, 10), []), ((13, 10), [])], params)
    assert changed == 18
    assert [box for box, _ in patches] == [(10, 10, 3, 3), (13, 10, 3, 3)]
    assert all(data.shape == (3, 3) and (data == 1040).all() for _, data in patches)
    with pytest.raises(ValueError, match='重叠'):
        tune.prepare_block_patches(binding, [((10, 10), []), ((12, 10), [])], params)


def test_compression_block_open_uses_drawn_polygon_without_sr_receipt(tmp_path, monkeypatch):
    for name, value in allowed_roots_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    scene = tmp_path / 'scene'
    scene.mkdir()
    (scene / 'scene_meta.xml').write_text('<SolarAzimuth/>')
    pan = scene / 'PAN.tif'
    pan.write_bytes(b'PAN fixture')
    raw = np.full((144, 256), 1000, dtype=np.uint16)
    raw[42:102, 72:184] -= 120
    raw[42:102, 200:240] -= 120
    dataset = SimpleNamespace(GetRasterBand=lambda _: object())
    monkeypatch.setattr(tune, 'raster', lambda path: nullcontext(dataset) if path == pan else pytest.fail('Unexpected mask file'))
    monkeypatch.setattr(tune, 'properties', lambda _: {'size': (256, 144), 'bits': 16, 'nodata': None})
    monkeypatch.setattr(tune, '_gdal', lambda: None)
    monkeypatch.setattr(tune, 'array', lambda _, box: raw[box[1]:box[1]+box[3], box[0]:box[0]+box[2]])
    monkeypatch.setattr(tune, 'valid_pixels', lambda _band, _box, _gdal, pixels: np.ones(pixels.shape, bool))
    store = SimpleNamespace(list_completed_sr_tasks_for_scene=lambda _: [])

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = store
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune.fine_tune_router(lambda _: pan))
    request = {'scene_id': 'pan', 'revision': source_revision(pan), 'center': [120, 60],
               'polygon': [[72, 42], [183, 42], [183, 101], [72, 101]]}
    with TestClient(app) as client:
        endpoint = '/api/fine-tune/open'
        assert client.post(endpoint, json=request).status_code == 409
        body = {**request, 'compression_block': True}
        assert client.post(endpoint, json={**body, 'revision': 'stale'}).status_code == 409
        assert client.post(endpoint, json={**body, 'polygon': None}).status_code == 422
        response = client.post(endpoint, json=body)
        assert response.status_code == 200, response.text
        length = int.from_bytes(response.content[:4], 'little')
        meta = json.loads(response.content[4:4+length])
        flags = np.frombuffer(response.content, dtype=np.uint8, offset=4+length+raw.size*2).reshape(raw.shape)
        assert meta['count'] == 6720
        adjusted = tune.adjust(raw, flags, meta, dict(brightness=60, contrast=0, sharpness=0))
        expected = raw.copy()
        expected[42:102, 72:184] += 60
        np.testing.assert_array_equal(adjusted, expected)
        availability = '/api/fine-tune/auto-tune/availability'
        def forbidden(*args):
            pytest.fail('compression tuning must not resolve NOSR')
        monkeypatch.setattr(fine_tune.repair_auto_tune, 'reference_source', forbidden)
        monkeypatch.setattr(fine_tune.repair_auto_tune, 'load_samples', forbidden)
        assert client.post(availability, json={'token': meta['token']}).json() == {'available': True}
        auto = dict(token=meta['token'], brightness=0, sharpness=0, contrast=0)
        for data in (None, b'broken', b'other version', raw.tobytes(), (2000-raw).tobytes()):
            if data:
                pan.with_name('PAN_NOSR.tif').write_bytes(data)
            result = client.post('/api/fine-tune/auto-tune', json=auto)
            assert result.json()['recommended']['brightness'] == 120, result.text
        second = {'center': [216, 64], 'polygon': [[200, 42], [239, 42], [239, 101], [200, 101]]}
        def apply_blocks(binding, center, polygon, params, *, blocks, prepared):
            assert binding.polygon_only
            assert [list(anchor) for anchor, _ in blocks] == [request['center'], second['center']]
            assert params == dict(brightness=120, contrast=0, sharpness=0)
            assert prepared[1] == 9120
            assert all((values == 1000).all() for _, values in prepared[0])
            return {'revision': source_revision(pan), 'changed': prepared[1], 'undo_available': True}
        monkeypatch.setattr(tune, 'transact', apply_blocks)
        batch = {'token': meta['token'], 'brightness': 120, 'contrast': 0, 'sharpness': 0,
                 'blocks': [{'center': request['center'], 'polygon': request['polygon']}, second]}
        endpoint = '/api/fine-tune/apply-blocks'
        assert client.post(endpoint, json={**batch, 'brightness': -61}).status_code == 422
        saved = client.post(endpoint, json=batch)
        assert saved.status_code == 200 and saved.json()['changed'] == 9120


def test_fine_tune_eligibility_requires_the_exact_published_revision(tmp_path, monkeypatch):
    for name, value in allowed_roots_env(tmp_path).items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("SR_PREVIEW_ROOTS", raising=False)
    scene = tmp_path / "scene"
    debug = scene / "Debug"
    debug.mkdir(parents=True)
    (scene / "scene_meta.xml").write_text("<root><SolarAzimuth/></root>")
    body, sibling, mask = (scene / name for name in ("PAN.tif", "PAN_sr.tif", "PAN_mask.tif"))
    for path in (body, sibling, mask):
        path.write_bytes(b"fixture")
    config = tmp_path / "run.xml"
    root = ET.Element("config")
    for name, value in (
        ("RepairMode", fine_tune.repair_sr.MODE), ("DatarootLQ", str(scene)), ("MaskPath", str(mask)),
    ):
        ET.SubElement(root, name).text = value
    ET.ElementTree(root).write(config, encoding="utf-8")
    receipt = debug / ("_SRREPAIR_" + hashlib.sha256(config.read_bytes()).hexdigest() + ".json")

    class Store:
        def list_completed_sr_tasks_for_scene(self, directory):
            assert directory == scene
            return [{"status": "COMPLETED", "config_xml": str(config), "task_id": 1,
                     "params": {"lq_path": str(scene)}}]

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.state.store = Store()
    app.state.image_open = SimpleNamespace(asset=lambda path: {"id": path.name, "sourceRev": source_revision(path)})
    sources = {"body": body, "sibling": sibling}
    app.include_router(fine_tune.fine_tune_router(sources.__getitem__))

    def eligible(client, scene_id, revision=None):
        response = client.post("/api/fine-tune/eligibility",
                               json={"scene_id": scene_id, "revision": revision})
        assert response.status_code == 200
        return response.json()["eligible"]

    with TestClient(app) as client:
        assert not eligible(client, "body")
        receipt.write_text(json.dumps({
            "mode": fine_tune.repair_sr.MODE, "output": str(body),
            "output_signature": fine_tune.repair_sr.signature(body),
            "publication_mask": {"path": str(mask), "identity": fine_tune.repair_sr.pan_identity(mask)},
        }), encoding="utf-8")
        assert eligible(client, "body", source_revision(body))
        assert not eligible(client, "body", "stale")
        assert not eligible(client, "sibling")
        probe = {"scene_id": "body", "revision": source_revision(body), "center": [1, 1], "viewport": [0, 0, 3, 3]}
        endpoint = '/api/fine-tune/region-eligibility'
        with patch.object(tune, 'region_eligible', return_value=False) as check:
            assert client.post(endpoint, json=probe).json() == {'eligible': False}
            assert check.call_args.args[1:] == ((1, 1), None, (0, 0, 3, 3))
            check.reset_mock()
            assert client.post(endpoint, json={**probe, 'revision': 'stale'}).json() == {'eligible': False}
            check.assert_not_called()
        compare = "/api/fine-tune/compare"
        request = {"scene_id": "body", "revision": source_revision(body)}
        assert client.post(compare, json={**request, "probe": True}).json() == {"available": False}
        version = "a" * 32
        repository = tune.repository(body)
        repository.mkdir()
        backup = repository / f"{version}.before.tif"
        backup.write_bytes(b"previous PAN")
        ledger = {"schema": 1, "current": {"identity": repair_sr.pan_identity(body)}, "pending": None,
                  "active": version, "events": [{"action": "apply", "id": version,
                  "backup": backup.name, "backup_identity": repair_sr.pan_identity(backup)}]}
        (repository / "versions.json").write_text(json.dumps(ledger))
        assert client.post(compare, json={**request, "probe": True}).json() == {"available": True}
        with monkeypatch.context() as raster:
            raster.setattr(tune, "raster", nullcontext)
            raster.setattr(tune, "properties", lambda _: {"grid": "same"})
            response = client.post(compare, json=request)
            assert response.status_code == 200
            pair = response.json()
            assert pair["before"]["id"] == backup.name and pair["before"]["serverPath"] is None
            assert pair["before"]["sourceRev"] != pair["after"]["sourceRev"] == request["revision"]
            raster.setattr(tune, "properties", lambda path: {"grid": path.name})
            assert client.post(compare, json=request).status_code == 409
        backup.write_bytes(b"changed backup")
        assert client.post(compare, json={**request, "probe": True}).json() == {"available": False}
        (repository / "versions.json").unlink()
        with monkeypatch.context() as pending:
            calls = []

            def recover(path, state):
                assert path == body
                calls.append(threading.current_thread().name)
                state["pending"] = None

            pending.setattr(tune, "read_state", lambda _: {"current": None, "active": None, "pending": {"id": "pending"}})
            pending.setattr(tune, "recover", recover)
            pending.setattr(repair_sr, "repair_run_directory", lambda *_: nullcontext())
            pending.setattr(tune, "frozen_window", lambda *_: (
                np.zeros((1, 1), dtype=np.uint16), np.zeros((1, 1), dtype=np.uint8), {"upper": 4095},
            ))
            assert eligible(client, "body")
            assert not calls
            response = client.post("/api/fine-tune/open", json={"scene_id": "body", "center": [0, 0]})
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/octet-stream"
            assert len(calls) == 1 and calls[0].startswith("raster")
            length = int.from_bytes(response.content[:4], 'little')
            token = json.loads(response.content[4:4+length])['token']
            params = {"token": token, "brightness": 1, "sharpness": -2, "contrast": 3}
            endpoint = "/api/fine-tune/auto-tune"
            assert client.post(endpoint, json={**params, "token": "stale"}).status_code == 409
            assert client.post(endpoint, json={**params, "sharpness": 101}).status_code == 422
            reference = client.post(endpoint + '/availability', json={'token': token})
            assert reference.status_code == 409
            assert 'NOSR' in reference.json()['detail']
            assert client.post(endpoint, json=params).status_code == 409  # Legacy receipt lacks NOSR identity.

            def samples(binding, center, polygon, checkpoint):
                assert (binding.body, binding.mask, center, polygon) == (body, mask, (0, 0), None)
                checkpoint()
                assert threading.current_thread().name.startswith('raster_')
                raw = np.tile(np.arange(34, dtype=np.uint16) * 34 + 550, (34, 1))
                flags = np.full(raw.shape, tune.VALID, dtype=np.uint8)
                flags[1:-1, 1:-1] |= tune.MASK | tune.SELECTED
                reference = raw[1:-1, 1:-1].reshape(16, 2, 16, 2).mean(axis=(1, 3)) + 20
                window = fine_tune.repair_auto_tune.make_window(
                    raw, flags, np.zeros_like(raw), reference, (2, 2))
                return ([window] * 4, {'pivot': 1100, 'upper': 4095, 'nodata': None},
                        body, repair_sr.pan_identity(body), 0)

            score_samples = fine_tune.repair_auto_tune.score_samples

            def score(sample, current, checkpoint):
                assert current == (1, -2, 3)
                assert threading.current_thread().name.startswith('raster-score')
                return score_samples(sample, current, checkpoint)

            pending.setattr(fine_tune.repair_auto_tune, 'load_samples', samples)
            pending.setattr(fine_tune.repair_auto_tune, 'score_samples', score)
            pending.setattr(Store, 'list_completed_sr_tasks_for_scene',
                            lambda *_args, **_kwargs: pytest.fail('AutoTune queried SQLite'))
            response = client.post(endpoint, json=params)
            assert response.status_code == 200
            result = response.json()
            assert result['improved'] is True
            assert result['recommended']['brightness'] == 20
            holdout = result['quality']['holdout']
            assert holdout['recommended']['score'] < holdout['current_manual']['score']
            assert body.read_bytes() == b'fixture'
        mask.write_bytes(b"changed mask")
        assert not eligible(client, "body")


@pytest.mark.parametrize('batch,manual', [(False, False), (True, False), (False, True)])
def test_edge_preview_commit_same_native_pixels(pan_scene, batch, manual):
    pan, _, before, _, _, _ = pan_scene
    blocks = []
    for x in ([150, 450] if batch else [150]):
        blocks.append(dict(center=[x, 200], polygon=[[x, 200], [x+139, 200], [x+139, 339], [x, 339]]))
        before[190:350, x-10:x+150] = 40
        before[202:340, x:x+140] = 95
        if x == 450:
            # A line at depth five has the same DN as water but is part of
            # the biased interior. It must be corrected to 45, not restored.
            before[190:350, x-10:x+150] = 100
            before[202:340, x:x+140] = 155
            before[205, x:x+140] = 100
        if manual:
            before[196, x:x+140] = 0
    expected = before.copy()
    # 0 is declared NoData. Only pixels restored to 40 would otherwise clip to 0.
    for block in blocks:
        x = block['center'][0]
        expected[202:340, x:x+140] -= 55
    with tune.raster(pan, update=True) as ds:
        ds.GetRasterBand(1).WriteArray(before)

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = SimpleNamespace(list_completed_sr_tasks_for_scene=lambda _: [])
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune.fine_tune_router(lambda _: pan))

    def request(action, **body):
        return client.post('/api/fine-tune/'+action, json=body)

    def unpack(response):
        assert response.status_code == 200, response.content[:120]
        offset = 4 + int.from_bytes(response.content[:4], 'little')
        return json.loads(response.content[4:offset]), response.content[offset:]

    with TestClient(app) as client:
        meta, _ = unpack(request('open', scene_id='pan', revision=source_revision(pan),
                                 compression_block=True, **blocks[0]))
        assert meta['rectangle']
        args = dict(token=meta['token'], brightness=-55, sharpness=0, contrast=0)
        if batch:
            args['blocks'] = blocks
        if manual:
            pending, _ = unpack(request('edge-preview', **args))
            assert pending['reports'][0]['invalid'] and len(pending['reports'][0]['medium']) == 280
            assert request('apply', **args, candidate=pending['candidate']).status_code == 409
            args['confirm'] = True
        first, patch1 = unpack(request('edge-preview', **args))
        if not batch:
            overlapping = dict(args, blocks=[blocks[0], blocks[0]])
            assert request('edge-preview', **overlapping).status_code == 422
            assert request('apply', **args, candidate=first['candidate']).status_code == 409
        with patch.object(tune, 'frozen_window', side_effect=AssertionError('reread')):
            unpack(request('edge-preview', **{**args, 'brightness': -51}))
            last, patch2 = unpack(request('edge-preview', **args))
        assert first['reports'] == last['reports'] and patch1 == patch2
        assert all(r['restored'] == 280 for r in last['reports'])
        assert last['changed'] == 138*140*len(blocks)
        action = 'apply-blocks' if batch else 'apply'
        assert request(action, **args, candidate=first['candidate']).status_code == 409
        args['candidate'] = last['candidate']
        assert request(action, **{**args, 'brightness': -56}).status_code == 409
        if batch:
            assert request(action, **{**args, 'blocks': blocks[::-1]}).status_code == 409
        with patch.object(tune, 'adjust', side_effect=AssertionError('recomputed')):
            result = request(action, **args)
        assert result.status_code == 200, result.text
        with tune.raster(pan) as ds:
            written = ds.ReadAsArray()
        np.testing.assert_array_equal(written, expected)
        assert written[200:340, 150:290].tobytes() == patch2
        assert request('apply', **args).status_code == 409
        assert request('undo', token=result.json()['token']).status_code == 200
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), before)


@pytest.mark.parametrize('smart', [False, True])
@pytest.mark.parametrize('batch', [False, True])
def test_pan_only_automatic_large_dn_matches_write(pan_scene, smart, batch):
    pan, _, before, _, receipt, store = pan_scene
    receipt.write_bytes(b'unusable')
    blocks = []
    expected = before.copy()
    for x in ([150, 1050] if batch else [150]):
        before[104:392,x-96:x+672] = 1050
        expected[104:392,x-96:x+672] = 1050
        before[200:296,x:x+576] += 240
        blocks.append(((x,200), [(x,200),(x+575,200),(x+575,295),(x,295)]))
    with tune.raster(pan,update=True) as ds:
        ds.GetRasterBand(1).WriteArray(before)
    with patch.object(tune, 'bind', side_effect=AssertionError('SR lookup')):
        binding = tune.bind_compression_block(store,pan,tune.read_state(pan))
    window = tune.frozen_window(binding,*blocks[0])
    result = fine_tune.block_tuning.suggest(window,dict(brightness=0,sharpness=0,contrast=0),smart)
    params = result['recommended']
    assert params == dict(brightness=-240,sharpness=0,contrast=0)
    options = {}
    if smart:
        patches,changed,_ = tune.edge_preview(binding,blocks,params,False,
                                               lambda c,p: tune.frozen_window(binding,c,p))
        options.update(blocks=blocks,prepared=(patches,changed))
    elif batch:
        patches,changed = tune.prepare_block_patches(binding,blocks,params)
        options.update(blocks=blocks,prepared=(patches,changed))
    else:
        patches = [(window[2]['box'], tune.adjust(*window,params))]
    tune.transact(binding,*blocks[0],params,**options)
    with tune.raster(pan) as ds:
        final = ds.ReadAsArray()
    np.testing.assert_array_equal(final,expected)
    for (x,y,w,h),patch_dn in patches:
        np.testing.assert_array_equal(final[y:y+h,x:x+w],patch_dn)


@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('oversized', [False, True])
def test_adaptive_preview_write_and_undo(pan_scene, batch, oversized):
    pan, _, original, _, _, store = pan_scene
    original[90:420, 80:900] = 1050
    original[200:296, 200:776] = 1290
    expected = original.copy()
    expected[200:296, 200:776] = 1050
    if oversized:
        original[245, 395] = expected[245, 395] = 0
    with tune.raster(pan, update=True) as ds:
        ds.GetRasterBand(1).WriteArray(original)

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = store
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune.fine_tune_router(lambda _: pan))
    source = dict(scene_id='pan', revision=source_revision(pan), compression_block=True)
    drawn = dict(center=[480,250], polygon=[[210,190],[768,190],[768,305],[210,305]])
    if oversized:
        drawn['polygon'] = [[190,190],[785,190],[785,305],[190,305]]
    with TestClient(app) as client:
        def post(action, **body):
            response = client.post('/api/fine-tune/'+action, json=body)
            assert response.status_code == 200, response.content[:200]
            if action in ('open', 'edge-preview'):
                end = 4 + int.from_bytes(response.content[:4], 'little')
                return json.loads(response.content[4:end]), response.content[end:]
            return response.json()

        meta, _ = post('open', **source, **drawn)
        token = meta['token']
        result = post('auto-tune', token=token, adaptive=True, smart=True,
                      brightness=0, contrast=0, sharpness=0, block=drawn if batch else None)
        aligned = result['aligned']
        assert aligned['polygon'] == [[200,200],[775,200],[775,295],[200,295]]
        params = result['recommended']
        meta, _ = post('open', **source, **aligned, token=token if batch else None)
        assert meta['region'] == [200,200,576,96]
        token = meta['token']
        info, patch_dn = post('edge-preview', token=token, **params, block=aligned if batch else None)
        np.testing.assert_array_equal(np.frombuffer(patch_dn, '<u2').reshape(96,576), expected[200:296,200:776])
        payload = dict(**params, candidate=info['candidate'], edge_compensation=True)
        if batch:
            receipt = post('apply-blocks', token=token, blocks=[dict(**aligned, **payload, block_id='01')])
        else:
            receipt = post('apply', token=token, **payload)
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), expected)
        post('undo', token=receipt['token'])
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), original)


def test_independent_block_suggestions_candidates_transaction_and_undo(pan_scene, tmp_path, monkeypatch):
    archive = tmp_path / 'archive'
    monkeypatch.setenv('SR_TRAINING_DIR', str(archive))
    from backend.services import block_tuning
    from scripts.bench_block_tuning import scene

    pan, _, original, _, _, store = pan_scene
    cases = [(120, 'combo'), (-60, 'sharp'), (240, ''), (-120, 'low'), (0, ''), (30, 'blur')]
    blocks = []
    for i, (delta, kind) in enumerate(cases):
        x, y = i % 3 * 768, i // 3 * 288
        sample, _ = scene(delta, kind=kind)
        pixels = sample[0]
        if kind == 'sharp':
            core = pixels[96:192, 96:672]
            core[:] = np.rint(core.mean() + 1.2*(core-core.mean()))
        original[y:y+288, x:x+768] = pixels
        x, y = x+96, y+96
        blocks.append(dict(center=[x, y], polygon=[[x,y], [x+575,y], [x+575,y+95], [x,y+95]]))
    with tune.raster(pan, update=True) as ds:
        ds.GetRasterBand(1).WriteArray(original)
    binding = tune.bind_compression_block(store, pan, tune.read_state(pan))

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = store
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune.fine_tune_router(lambda _: pan))

    def post(action, **body):
        return client.post('/api/fine-tune/'+action, json=body)

    def unpack(response):
        assert response.status_code == 200, response.content[:120]
        end = 4 + int.from_bytes(response.content[:4], 'little')
        return json.loads(response.content[4:end]), response.content[end:]

    with TestClient(app) as client:
        source = dict(scene_id='pan', revision=source_revision(pan), compression_block=True)
        meta, _ = unpack(post('open', **source, **blocks[0]))
        token = meta['token']
        expected = original.copy()
        selected = []
        for i, block in enumerate(blocks):
            smart = i % 2 == 0
            neighbors = [b for b in blocks if b != block]
            args = dict(token=token, block=block, neighbors=neighbors)
            opened, _ = unpack(post('open', **source, token=token, **block))
            assert opened['token'] == token
            sample = tune.frozen_window(binding, block['center'], block['polygon'])
            standalone = block_tuning.suggest(sample, block_tuning.ZERO, smart, [b['polygon'] for b in neighbors])
            response = post('auto-tune', **args, smart=smart, **block_tuning.ZERO)
            params = response.json()['recommended']
            assert params == standalone['recommended']
            assert abs(params['brightness'] + cases[i][0]) <= 2
            if i == 4:
                assert not standalone['improved']
                continue
            if i == 5:  # Leave one distorted block unchecked.
                continue
            x, y = block['center']
            item = dict(**block, **params, block_id=str(i), edge_compensation=smart)
            if smart:
                info, raw = unpack(post('edge-preview', **args, **params))
                item['candidate'] = info['candidate']
                patch_dn = np.frombuffer(raw, '<u2').reshape(96, 576)
            else:
                patch_dn = tune.adjust(*sample, params)[96:192, 96:672]
            expected[y:y+96, x:x+576] = patch_dn
            selected.append(item)

        def apply(items):
            return post('apply-blocks', token=token, blocks=items)

        check = dict(token=token, revision=meta['revision'],
                     candidates=[b['candidate'] for b in selected if 'candidate' in b])
        assert post('quality-check', **check).json() == {'valid': True}
        assert post('quality-check', **dict(check, revision='stale')).status_code == 409
        assert post('quality-check', **dict(check, candidates=['expired'])).status_code == 409
        assert not tune.read_state(pan)['events']
        assert apply([selected[0], dict(selected[2], candidate=selected[0]['candidate'])]).status_code == 409
        assert apply([selected[0], dict(selected[1], sharpness=101)]).status_code == 422
        assert apply([selected[0], dict(selected[0], block_id='duplicate')]).status_code == 422
        assert apply([selected[0], dict(selected[1], brightness=-65535)]).status_code == 422
        with patch.object(tune, 'verify_crops', side_effect=ValueError('injected')):
            assert apply(selected).status_code == 422
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), original)
        with patch.object(tune, 'copy_full', wraps=tune.copy_full) as copy:
            response = apply(selected)
            assert response.status_code == 200, response.text
            assert copy.call_count == 2  # one backup, one candidate
        assert len(tune.read_state(pan)['events']) == 1
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), expected)
        assert apply(selected).status_code == 409
        assert post('quality-check', **check).status_code == 409
        assert post('undo', token=response.json()['token']).status_code == 200
        records = {r['action']: r for r in
                   (json.loads(p.read_bytes()) for p in (archive / 'repairs').glob('*.json'))}
        assert len(records['apply']['windows']) == len(records['undo']['windows']) == len(selected)
        for applied, undone in zip(records['apply']['windows'], records['undo']['windows']):
            assert applied['before'] == undone['after']
            assert applied['after'] == undone['before']
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), original)


@pytest.mark.parametrize('count', [1, 6, 16])
def test_advanced_candidates(pan_scene, count):
    pan, _, original, _, _, store = pan_scene
    blocks = []
    for i in range(count):
        x, y = 600+320*(i%4), 600+160*(i//4)
        blocks.append(dict(center=[x,y], polygon=[[x,y],[x+199,y],[x+199,y+95],[x,y+95]]))
    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = store
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune.fine_tune_router(lambda _: pan))

    def post(action, **body):
        return client.post('/api/fine-tune/'+action, json=body)

    def unpack(response):
        assert response.status_code == 200, response.content[:120]
        end = 4 + int.from_bytes(response.content[:4], 'little')
        return json.loads(response.content[4:end]), response.content[end:]

    with TestClient(app) as client:
        source = dict(scene_id='pan', revision=source_revision(pan), compression_block=True)
        meta, _ = unpack(post('open', **source, **blocks[0]))
        token = meta['token']
        expected = original.copy()
        selected = []
        for i, block in enumerate(blocks):
            p = dict(brightness=3+i, sharpness=5, contrast=2, gamma=1.13,
                     midTexture=65-i, denoise=40+i, edge_compensation=bool(i%2))
            info, raw = unpack(post('edge-preview', token=token, block=block, **p))
            x, y = block['center']
            expected[y:y+96, x:x+200] = np.frombuffer(raw, '<u2').reshape(96, 200)
            selected.append(dict(**block, **p, block_id=str(i), candidate=info['candidate']))
        if count == 1:
            for delta in [dict(gamma=1.12), dict(midTexture=1), dict(denoise=2), dict(edge_compensation=True)]:
                assert post('apply', token=token, **dict(p, candidate=info['candidate'], **delta)).status_code == 409
            assert post('apply', token=token, **p).status_code == 422
            response = post('apply', token=token, candidate=info['candidate'], **p)
        else:
            assert post('apply-blocks', token=token, blocks=[dict(selected[0], gamma=1.2)]).status_code == 409
            response = post('apply-blocks', token=token, blocks=selected)
        assert response.status_code == 200, response.text
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), expected)
        assert post('undo', token=response.json()['token']).status_code == 200
        with tune.raster(pan) as ds:
            np.testing.assert_array_equal(ds.ReadAsArray(), original)


def test_training_archive_after_apply(pan_scene, tmp_path, monkeypatch):
    pan, _, _, _, _, store = pan_scene
    archive = tmp_path / 'training'
    monkeypatch.setenv('SR_TRAINING_DIR', str(archive))
    binding = tune.bind(store, pan, tune.read_state(pan))
    polygon = [(580, 540), (880, 595), (780, 820), (565, 780)]
    pixels, flags, meta = tune.frozen_window(binding, (650, 650), polygon)
    params = dict(brightness=28, sharpness=15, contrast=8)
    expected = tune.adjust(pixels, flags, meta, params)
    tune.transact(binding, (650, 650), polygon, params)
    record, = (archive / 'repairs').glob('*.json')
    window, = json.loads(record.read_bytes())['windows']
    for key, data in [('before', pixels), ('after', expected), ('flags', flags)]:
        assert np.array_equal(np.load(archive / 'assets' / window[key], allow_pickle=False), data)

    tune.transact(tune.bind(store, pan, tune.read_state(pan)), (650, 650), polygon, None, undo=True)
    undo, = [json.loads(p.read_bytes()) for p in (archive / 'repairs').glob('*.json') if p != record]
    assert undo['windows'][0]['after'] == window['before']
    assert undo['windows'][0]['before'] == window['after']
    with patch('backend.services.training_capture.capture_repair', side_effect=RuntimeError):
        result = tune.transact(tune.bind(store, pan, tune.read_state(pan)), (650, 650), polygon, params)
        assert result['changed'] > 0
