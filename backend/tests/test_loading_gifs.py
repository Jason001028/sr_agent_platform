from PIL import Image, ImageSequence
import numpy as np

from backend.services.loading_gifs import export


def test_loading_gifs(tmp_path):
    source = tmp_path / "PAN.tif"
    data = np.random.default_rng(42).integers(0, 65535, (1200, 1600), dtype=np.uint16)
    Image.fromarray(data).save(source)
    original = source.read_bytes()
    export(source)
    files = list(tmp_path.glob("*.gif"))
    assert len(files) == 6
    times = [p.stat().st_mtime_ns for p in files]
    for path in files:
        with Image.open(path) as gif:
            assert gif.size == (600, 400) and gif.info["loop"] == 0
            durations = [frame.info["duration"] for frame in ImageSequence.Iterator(gif)]
            assert durations[-1] >= 2000
            if "_zoom" in path.name:
                assert durations[0] >= 2000 and sum(durations) == 6000
            else:
                gif.seek(0)
                ms = float(gif.info["comment"].split(b";ms=")[1])
                assert abs(sum(durations) - 2000 - ms) <= 20
                assert b"div=4:edge=400" in gif.info["comment"]
    export(source)
    assert times == [p.stat().st_mtime_ns for p in files]
    export(source, (100, 0))
    for path, old in zip(files, times):
        zoom = path.stem.endswith("_zoom")
        assert (path.stat().st_mtime_ns != old) == zoom
        if zoom:
            with Image.open(path) as gif:
                assert gif.info["comment"].endswith(b":100,0")
    times = [p.stat().st_mtime_ns for p in files]
    assert source.read_bytes() == original
    Image.fromarray(data[::-1]).save(source)
    export(source)
    assert all(p.stat().st_mtime_ns != t for p, t in zip(files, times))


def test_latest_position_while_exporting(monkeypatch, tmp_path):
    from backend.services import loading_gifs as gifs

    calls = []

    def render(source, center, div):
        calls.append(center)
        if len(calls) == 1:
            gifs.enqueue(source, (50, 50))
            gifs.enqueue(source, (0, 100))

    monkeypatch.setattr(gifs, "export", render)
    gifs.enqueue(tmp_path / "PAN.tif")
    gifs.POOL.submit(lambda: None).result(timeout=5)
    assert calls == [(25, 25), (0, 100)]


def test_crop_positions():
    from backend.services import loading_gifs as gifs

    base = Image.new("L", (900, 600))
    assert gifs._crop(base, 6000, 4000, (25, 25)) == (1200, 800, 1800, 1200)
    assert gifs._crop(base, 6000, 4000, (100, 0)) == (5400, 0, 6000, 400)
    assert gifs._crop(base, 6000, 4000, (0, 100)) == (0, 3600, 600, 4000)


def test_loading_clock_and_zoom_detail():
    from backend.services import loading_gifs as gifs

    base = Image.fromarray(np.tile(np.arange(2400, dtype=np.uint8), (1600, 1)))
    whole, rect = gifs._overview(base)
    steps = list(gifs._loading_frames(whole, rect, 10, 1.37, [(10.24, 0, 0.5), (11.1, 0.5, 1)]))
    assert sum(ms for _, ms in steps) == 3370
    assert steps[0][0].getbbox() is None
    assert steps[1][0].getbbox()[3] == 200
    zoom = list(gifs._zoom_frames(base, whole, rect, (400, 400, 1000, 800), 2400, 1600, None))
    assert np.array_equal(np.asarray(zoom[-1][0]), np.asarray(base)[400:800, 400:1000])


def test_preview_level_invalidates_old_export(tmp_path):
    path = tmp_path / "PAN.tif"
    Image.fromarray(np.arange(960 * 640, dtype=np.uint16).reshape(640, 960)).save(path)
    dest = tmp_path / "01_sparse_strip.gif"
    Image.new("L", (2, 2)).save(dest, comment=b"sr-loading-v1:old")
    for div in (2, 4):
        export(path, div=div)
        for gif in tmp_path.glob("*.gif"):
            with Image.open(gif) as image:
                assert f"div={div}:edge={960//div}".encode() in image.info["comment"]
