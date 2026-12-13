import hashlib
import io
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest
from scipy.ndimage import gaussian_filter
import tifffile

from backend.services.structured_corruption import Options, detect, mask_window
from backend.tests.test_smart_compare_api import client


def scene():
    """Deterministic terrain surrogate with cloud and ordinary axis-aligned features."""
    rng = np.random.default_rng(17)
    yy, xx = np.ogrid[:1100, :1350]
    cloud = 13500*np.exp(-(((xx-180)/93)**2 + ((yy-705)/58)**2))
    image = 2100 + rng.integers(-52, 53, (1100, 1350)) + 400*np.sin(xx/75)*np.cos(yy/65) + cloud
    image[80:240, 880:1200] += 160   # Field
    image[118:151, 915:982] += 250   # Roof
    image[158:216, 1000:1080] -= 100
    road = abs(yy-(xx/3+380)) < 4
    image[road] += 220
    image = gaussian_filter(image, .55).round().astype('uint16')
    defects = [
        ('rectangle', (80, 110, 230, 135), lambda dn: 65535),
        ('rectangle', (450, 430, 530, 390), lambda dn: 0),
        ('rectangle', (520, 250, 114, 70), lambda dn: dn+1200),
        ('rectangle', (720, 850, 130, 90), lambda dn: 9000+dn//4),
        ('horizontal_line', (170, 478, 63, 1), lambda dn: 10000),
        ('vertical_line', (958, 820, 1, 48), lambda dn: 9000),
    ]
    damaged = image.copy()
    for _, (x, y, w, h), operation in defects:
        damaged[y:y+h, x:x+w] = operation(damaged[y:y+h, x:x+w])
    return image, damaged, [(kind, box) for kind, box, _ in defects]


def read_array(dn):
    def read(x, y, w, h):
        assert 0 < w <= 512 and 0 < h <= 512
        return dn[y:y+h, x:x+w]
    return read


def dense_scene(side, block):
    rng = np.random.default_rng(731)
    dn = rng.integers(1950, 2050, (side, side), dtype=np.uint16)
    y, x = np.ogrid[:side, :side]
    dn[(y % (block*2) < block) & (x % (block*2) < block)] += 1000
    return dn


@pytest.mark.parametrize('block', [4, 8])
@pytest.mark.parametrize('sensitivity', ['low', 'standard', 'high'])
def test_dense_texture_limits_allow_complete_roi(block, sensitivity):
    dn = dense_scene(2048, block)
    options = Options(sensitivity=sensitivity, minLineLength=512, minRectangleArea=65_536,
                      statisticsThreshold=20)
    diagnostics = {}
    assert detect(read_array(dn), (0, 0, 2048, 2048), options, diagnostics=diagnostics) == []
    assert diagnostics['fragments'] > (250_000 if block == 4 else 60_000)
    assert diagnostics['retainedSpans'] < diagnostics['fragments'] // 10
    assert diagnostics['verifiedPairs'] == 0


@pytest.mark.parametrize('block,core', [(4, 480), (8, 371)])
def test_dense_texture_preserves_large_box_and_cross_tile_lines(block, core):
    dn = dense_scene(2048, block)
    dn[314:1359, 223:1109] = 0
    dn[1490, 950:1575] = 12400
    dn[1100:1780, 1603] = 12400
    expected = [{'bbox': [223, 314, 886, 1045]}, {'bbox': [950, 1490, 625, 1]},
                {'bbox': [1603, 1100, 1, 680]}]
    result = detect(read_array(dn), (0, 0, 2048, 2048), Options(), core=core)
    np.testing.assert_array_equal(mask_window(result, 0, 0, 2048, 2048),
                                  mask_window(expected, 0, 0, 2048, 2048))


@pytest.mark.parametrize('core', [240, 371, 480])
def test_pixel_metrics_and_seams(core):
    _, dn, defects = scene()
    height, width = dn.shape
    candidates = detect(read_array(dn), (0, 0, width, height), Options(), core=core)
    assert {(item['type'], tuple(item['bbox'])) for item in candidates} == set(defects)
    assert len(candidates) == len(defects)
    for kind, bbox in defects:
        expected = mask_window([{'bbox': bbox}], 0, 0, width, height).astype(bool)
        matching = [r for r in candidates if r['type'] == kind and tuple(r['bbox']) == bbox]
        detected = mask_window(matching, 0, 0, width, height).astype(bool)
        overlap = np.count_nonzero(expected & detected)
        assert overlap / detected.sum() == overlap / expected.sum() == overlap / (expected | detected).sum() == 1


def test_negatives_and_nodata():
    clean, _, _ = scene()
    height, width = clean.shape
    assert detect(read_array(clean), (0, 0, width, height), Options()) == []
    clean[10:60, 50:100] = 0
    assert detect(read_array(clean), (0, 0, width, height), Options(), nodata=0) == []


def test_final_geometry_and_statistics_thresholds_filter_their_candidates():
    _, dn, _ = scene()
    height, width = dn.shape
    bounds = (0, 0, width, height)
    larger = detect(read_array(dn), bounds, Options(minLineLength=64, minRectangleArea=30_000))
    assert {tuple(item['bbox']) for item in larger} == {(80, 110, 230, 135), (450, 430, 530, 390)}
    stringent = detect(read_array(dn), bounds, Options(statisticsThreshold=20))
    assert (520, 250, 114, 70) not in {tuple(item['bbox']) for item in stringent}


def test_single_window_matches_multiple_cores():
    rng = np.random.default_rng(1)
    dn = rng.integers(1000, 1050, (350, 400), dtype=np.uint16)
    dn[65:305, 80:320] += 1500
    dn[50, 50:150] = 9000
    bounds = (0, 0, 400, 350)
    reference = detect(read_array(dn), bounds, Options())
    assert len(reference) == 2
    assert detect(read_array(dn), bounds, Options(), core=120) == reference


@pytest.mark.parametrize('workers', [2, 4])
def test_parallel_windows_preserve_candidate_order_and_mask(workers):
    _, dn, _ = scene()
    height, width = dn.shape
    bounds = (0, 0, width, height)
    expected = detect(read_array(dn), bounds, Options(), core=240)
    with ThreadPoolExecutor(workers) as executor:
        actual = detect(read_array(dn), bounds, Options(), core=240, executor=executor, in_flight=2*workers)
    assert actual == expected
    np.testing.assert_array_equal(mask_window(actual, 0, 0, width, height),
                                  mask_window(expected, 0, 0, width, height))


def test_defects_on_flat_dn_background():
    dn = np.full((500, 510), 1500, dtype=np.uint16)
    dn[20:190, 100:300] = 0
    dn[350, 200:250] = 6000
    dn[220:225, 30:47] = 7300
    dn[260:300, :27] = 0
    bounds = (0, 0, 510, 500)
    result = detect(read_array(dn), bounds, Options(), core=120)
    assert {(r['type'], tuple(r['bbox'])) for r in result} == {
        ('rectangle', (100, 20, 200, 170)), ('horizontal_line', (200, 350, 50, 1)),
        ('horizontal_line', (30, 220, 17, 5)), ('rectangle', (0, 260, 27, 40)),
    }


def test_native_strip_seek_above_four_gibibytes(monkeypatch):
    from backend.services import raster_window

    class StripStream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def seek(self, offset):
            assert type(offset) is int
            assert offset == 65536 + (45000*50000 + 123)*2

        def read(self, length):
            assert length == 2
            return np.array([63344], dtype='<u2').tobytes()

    monkeypatch.setattr(raster_window, 'open', lambda *_a, **_kw: StripStream(), raising=False)
    strips = raster_window.SparseStrips(np.dtype('<u2'), 50000, np.array([65536]),
                                       np.array([5_000_000_000], dtype=np.int64))
    info = SimpleNamespace(dtype='uint16', width=50000, nodata=None)
    dn = strips.read('PAN.tif', info, np.int32(123), 45000, 1, 1, 1, 1)
    assert dn.tolist() == [[63344]]


@pytest.mark.parametrize('layout', ['contiguous', 'padded', 'sparse'])
def test_full_scene_strip_windows_match_existing_reader(tmp_path, layout):
    from backend.services.raster_window import SparseStrips
    from backend.services.structured_corruption import NativeStripWindows

    width, height, rows_per_strip = 4300, 990, 256
    pixels = np.arange(width*height, dtype='uint16').reshape(height, width).astype('>u2')
    path = tmp_path / 'PAN.tif'
    offsets, lengths = [], []
    with path.open('wb') as stream:
        stream.write(b'TIFF')
        for y in range(0, height, rows_per_strip):
            if layout == 'sparse' and y == rows_per_strip:
                offsets.append(0)
                lengths.append(0)
                continue
            offsets.append(stream.tell())
            data = pixels[y:y+rows_per_strip].tobytes()
            lengths.append(len(data))
            stream.write(data)
            if layout == 'padded':
                stream.write(b'padding')
    strips = SparseStrips(pixels.dtype, rows_per_strip, np.array(offsets), np.array(lengths))
    info = SimpleNamespace(dtype='uint16', width=width, nodata=17)
    reader = NativeStripWindows(path, info, strips, lambda: None, full_scene=True)
    with reader:
        handle = reader.stream
        for x, y, w, h in [(0, 0, 488, 488), (3816, 0, 484, 488), (4250, 0, 50, 488), (0, 472, 488, 496),
                           (431, 961, 103, 29)]:
            actual = reader(x, y, w, h)
            expected = strips.read(path, info, x, y, w, h, w, h)
            np.testing.assert_array_equal(actual, expected)
        if layout == 'contiguous':
            assert reader.row_band is not None
    assert handle.closed
    if layout == 'contiguous':
        def stop():
            raise RuntimeError('cancelled')

        reader.checkpoint = stop
        with pytest.raises(RuntimeError, match='cancelled'), reader:
            handle = reader.stream
            reader(0, 0, 488, 488)
        assert handle.closed


@pytest.mark.parametrize('mode', ['mock-tiled', 'strip', 'gdal-tiled'])
def test_pan_api_caching_mask_and_source_identity(client, tmp_path, monkeypatch, mode):
    if mode == 'gdal-tiled':
        pytest.importorskip('osgeo.gdal_array')
    from backend.api.paths import scene_id_abs
    from backend.api import structured_corruption as api
    from backend.services.preview_jpg import source_revision

    _, dn, defects = scene()
    height, width = dn.shape
    path = tmp_path / 'PAN.tif'
    tifffile.imwrite(path, dn, tile=(128, 128) if mode != 'strip' else None)
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setenv('SR_IMAGE_CACHE_ROOT', str(tmp_path / 'cache'))
    if mode == 'mock-tiled':
        monkeypatch.setattr(api.RasterWindowReader, 'info', lambda *_a, **_kw:
                            SimpleNamespace(width=width, height=height, band_count=1, nodata=None, dtype='uint16'))
        monkeypatch.setattr(api.RasterWindowReader, 'read_window', lambda _self, _path, x, y, w, h, **_kw:
                            SimpleNamespace(dn=read_array(dn)(x, y, w, h)))

    source = dict(sceneId=scene_id_abs(path), sourceRevision=source_revision(path), sourceWidth=width, sourceHeight=height)
    body = dict(strategy='structured_corruption', image=source)
    response = client.post('/api/diff/analyze', json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'running'
    status = '/api/diff/structured/' + result['id']
    deadline = time.monotonic() + 15
    while result['status'] == 'running' and time.monotonic() < deadline:
        time.sleep(.025)
        result = client.get(status).json()
    assert result['status'] == 'completed', result
    assert len(result['regions']) == 6
    assert all(r['maskEligible'] is False for r in result['regions'])
    published = '/api/diff/structured/' + result['id']
    tile = client.get(published+'/mask/1/1')
    assert tile.status_code == 200
    pixels = np.array(Image.open(io.BytesIO(tile.content)))
    assert pixels.max() == 1
    truth = np.zeros_like(dn, dtype=np.uint8)
    for _, (x, y, w, h) in defects:
        truth[y:y+h, x:x+w] = 1
    np.testing.assert_array_equal(pixels, truth[512:1024, 512:1024])
    assert client.get(published+'/mask/3/0').status_code == 404
    assert client.post('/api/diff/analyze', json=body).json() == result
    roi = client.post('/api/diff/analyze', json={**body, 'roi': dict(x=60, y=80, w=280, h=190)})
    assert roi.status_code == 200, roi.text
    assert roi.json()['regions'][0]['bbox'] == [80, 110, 230, 135]
    assert client.post('/api/diff/analyze', json={**body, 'image_b': source}).status_code == 400
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original
    with path.open('ab') as f:
        f.write(b'changed')
    assert client.get(status).status_code == 409


@pytest.mark.parametrize('presence', [False, True])
def test_cancelled_job_cannot_publish_and_other_request_can_complete(client, tmp_path, monkeypatch, presence):
    from backend.api.paths import scene_id_abs
    from backend.services import structured_corruption as detector
    from backend.services.preview_jpg import source_revision

    path = tmp_path / 'PAN.tif'
    dn = np.full((64, 64), 2000, dtype='uint16')
    dn[12:44, 7:31] = 12000
    tifffile.imwrite(path, dn)
    cache = tmp_path / 'cache'
    monkeypatch.setenv('SR_IMAGE_CACHE_ROOT', str(cache))
    entered, resume = Event(), Event()
    original = detector.detect_steps

    def hold_first(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert resume.wait(10)
        return (yield from original(*args, **kwargs))

    monkeypatch.setattr(detector, 'detect_steps', hold_first)
    body = dict(strategy='structured_corruption', image=dict(sceneId=scene_id_abs(path),
                sourceRevision=source_revision(path), sourceWidth=64, sourceHeight=64))
    body['presenceOnly'] = presence
    first = client.post('/api/diff/analyze', json=body).json()['id']
    try:
        assert entered.wait(5)
        second = client.post('/api/diff/analyze', json=body).json()['id']
        assert first != second
        assert client.delete('/api/diff/structured/'+first).status_code == 204
        assert not list(cache.rglob('*.json'))
    finally:
        resume.set()
    deadline = time.monotonic() + 8
    statuses = ['running', 'running']
    while 'running' in statuses and time.monotonic() < deadline:
        statuses = [client.get('/api/diff/structured/'+ident).json()['status'] for ident in (first, second)]
        time.sleep(.025)
    if presence:
        assert statuses == ['INCONCLUSIVE', 'FOUND']
        stopped, found = [client.get('/api/diff/structured/'+i).json() for i in (first, second)]
        assert stopped['reason'] == 'cancelled' and stopped['has_suspected_blocks'] is None
        assert found['first_candidate']['bbox'] == [7, 12, 31, 44]
        assert 'regions' not in found and 'mask' not in found
        assert not list(cache.rglob('*.json'))
        return
    assert statuses == ['cancelled', 'completed']
    assert len(list(cache.rglob('*.json'))) == 1

@pytest.mark.parametrize('x,y,w,h', [(430, 50, 50, 25), (8, 8, 8, 12), (479, 479, 8, 12), (470, 470, 530, 510),
                                    (450, 200, 100, 1), (474, 479, 12, 1), (479, 476, 1, 12), (468, 468, 12, 12)])
def test_presence_seams(x, y, w, h):
    dn = np.full((1100, 1200), 100, np.uint16)
    dn[y:y+h, x:x+w] = 9000
    result = detect(read_array(dn), (0, 0, 1200, 1100), Options(), presence=True)
    assert result['status'] == 'FOUND'
    assert result['first_candidate']['bbox'] == [x, y, x+w, y+h]
    if x == 8:
        assert result['scan_coverage'] == 480**2 / dn.size
        assert result['early_stopped']


def test_presence_negative_and_uncertain():
    clean, _, _ = scene()
    bounds = (0, 0, 1350, 1100)
    for nodata in (None, 0):
        if nodata is not None:
            clean[:180, :200] = 0
        result = detect(read_array(clean), bounds, Options(), presence=True, nodata=nodata)
        assert result['status'] == 'NOT_FOUND'
        assert result['scan_coverage'] == 1
    clean[300:400, 300:400] = 65535
    clean[299, 300:320] = 0
    result = detect(read_array(clean), bounds, Options(), presence=True, nodata=0)
    assert result['has_suspected_blocks'] is not True


@pytest.mark.parametrize('failure,reason', [(TimeoutError, 'timeout'), (OSError, 'read_failed')])
def test_presence_interrupted(client, tmp_path, monkeypatch, failure, reason):
    from backend.api.paths import scene_id_abs
    from backend.services import structured_corruption as detector
    from backend.services.preview_jpg import source_revision

    path = tmp_path / 'PAN.tif'
    tifffile.imwrite(path, np.full((512, 800), 100, np.uint16))
    original = detector.NativeStripWindows.__call__

    def fail_second(self, x, *args):
        if x:
            raise failure()
        return original(self, x, *args)

    monkeypatch.setattr(detector.NativeStripWindows, '__call__', fail_second)
    body = dict(strategy='structured_corruption', presenceOnly=True, image=dict(sceneId=scene_id_abs(path),
                sourceRevision=source_revision(path), sourceWidth=800, sourceHeight=512))
    ident = client.post('/api/diff/analyze', json=body).json()['id']
    for _ in range(100):
        result = client.get('/api/diff/structured/'+ident).json()
        if result['status'] != 'running':
            break
        time.sleep(.01)
    assert result['status'] == 'INCONCLUSIVE' and result['reason'] == reason
    assert result['scan_coverage'] == 480**2/(512*800)
    assert result['has_suspected_blocks'] is None


def test_presence_weak_then_strong():
    dn = np.full((500, 800), 100, np.uint16)
    dn[40:80, :100] = 1000
    bounds = (0, 0, 800, 500)
    weak = detect(read_array(dn), bounds, Options(), presence=True)
    assert weak['status'] == 'INCONCLUSIVE' and weak['reason'] == 'insufficient_evidence'
    assert weak['has_suspected_blocks'] is None
    dn[40:80, 600:700] = 1000
    found = detect(read_array(dn), bounds, Options(), presence=True)
    assert found['first_candidate']['bbox'] == [600, 40, 700, 80]


def test_presence_slow_reads_yield_to_foreground():
    import asyncio
    from backend.services.heavy_work import HeavyWork
    from backend.services.structured_corruption import advance, detect_steps

    async def exercise():
        work = HeavyWork()
        entered = Event()
        counts = dict(active=0, peak=0, reads=0)

        def slow_read(x, y, w, h):
            counts['active'] += 1
            counts['peak'] = max(counts['peak'], counts['active'])
            entered.set()
            time.sleep(.005)
            counts['reads'] += 1
            counts['active'] -= 1
            return np.full((h, w), 100, np.uint16)

        async def scan():
            steps = detect_steps(slow_read, (0, 0, 1920, 1440), Options(), presence=True)
            result = None
            while result is None:
                result = await work.run(advance, steps, background=True)
            assert result['status'] == 'NOT_FOUND'

        try:
            tasks = [asyncio.create_task(scan()) for _ in range(4)]
            assert await asyncio.to_thread(entered.wait, 5)
            ahead = await work.run(lambda: counts['reads'])
            await asyncio.gather(*tasks)
            assert ahead < 12 and counts == dict(active=0, peak=1, reads=48)
        finally:
            await work.close()

    asyncio.run(exercise())
