"""Replay measured backend loading times and illustrate matched zoom paths."""
import logging
import math
from time import perf_counter
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Lock

from PIL import Image
import numpy as np

from . import preview_jpg as preview
from .preview_jpg import build_preview_pixels, scene_dims, source_revision, stretch_equal
from .raster_window import RasterWindowReader, RasterUnavailable

SIZE = (600, 400)
NAMES = ("01_sparse_strip", "02_downsample", "03_progressive")
POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loading-gif")
_pending = {}
_lock = Lock()


def enqueue(source, center=(25, 25), div=4):
    def run():
        while True:
            with _lock:
                current = _pending[source]
            try:
                export(source, *current)
            except Exception:
                logging.exception("Loading GIF export failed for %s", source)
            with _lock:
                if _pending[source] == current:
                    del _pending[source]
                    return

    with _lock:
        previous = _pending.get(source)
        _pending[source] = (center, div)
        if previous is None:
            POOL.submit(run)
        return previous != (center, div)


def _detail(source, box, pixels):
    x, y, right, bottom = box
    try:
        result = RasterWindowReader().read_window(source, x, y, right - x, bottom - y, 480, 320)
        gray = stretch_equal(result.dn, result.info.nodata)
    except RasterUnavailable:
        # Pillow can decode the entire TIFF even for crop(). Limit this fallback.
        if pixels > 4096**2:
            raise
        with Image.open(source) as image:
            dn = np.asarray(image.crop(box)).copy()
            gray = stretch_equal(dn if dn.ndim == 2 else dn[:, :, 0])
    return Image.fromarray(gray).resize(SIZE, Image.BICUBIC)


def _overview(base):
    whole = Image.new("L", SIZE)
    scale = min(SIZE[0] / base.width, SIZE[1] / base.height)
    size = max(1, round(base.width * scale)), max(1, round(base.height * scale))
    left, top = (600 - size[0]) // 2, (400 - size[1]) // 2
    whole.paste(base.resize(size, Image.LANCZOS), (left, top))
    return whole, (left, top, size[0], size[1])


def _crop(base, w, h, center):
    # Rank concentric fields by edge density without extra TIFF reads.
    maximum = max(1, min(w // 12, h // 8))

    def candidate(unit):
        x = max(0, min(w - 3 * unit, round(w * center[0] / 100 - 1.5 * unit)))
        y = max(0, min(h - 2 * unit, round(h * center[1] / 100 - unit)))
        return x, y, x + 3 * unit, y + 2 * unit

    pixels = np.asarray(base)

    def texture(box):
        x, y, r, b = box
        patch = pixels[
            y * base.height // h : b * base.height // h, x * base.width // w : r * base.width // w
        ]
        if min(patch.shape) < 6:
            return 0
        return sum(np.mean(np.abs(np.diff(patch.astype(np.int16), axis=axis))) for axis in (0, 1))

    return max((candidate(min(maximum, n)) for n in (200, 160, 320)), key=texture)


def _sparse(source, edge, events):
    big, endian, offset = preview._parse_tiff_header(source)
    fields, arrays = preview._read_ifd(source, big, endian, offset)

    def completed(first, last, height):
        events.append((perf_counter(), first / height, last / height))

    try:
        return preview.sample_strips(source, endian, fields, arrays, edge, progress=completed)[0]
    except preview.PreviewError as exc:
        if not preview.is_uncompressed_strip_error(str(exc)):
            raise
        logging.info("No native strips for %s; using platform preview fallback", source)
        return build_preview_pixels(source, edge)


def _downsample(source, w, h, edge):
    try:
        dn, nodata = RasterWindowReader().read_preview(source, *preview.preview_dimensions(w, h, edge))
    except RasterUnavailable:
        if w * h > 4096**2:
            return build_preview_pixels(source, edge)
        with Image.open(source) as image:
            band = image if len(image.getbands()) == 1 else image.getchannel(0)
            dn = np.asarray(
                band.convert("F").resize(preview.preview_dimensions(w, h, edge), Image.LANCZOS)
            )
            nodata = None
    return stretch_equal(dn, nodata)


def _load(source, w, h, edge, mode):
    events = []
    start = perf_counter()
    if mode == 0:
        pixels = _sparse(source, edge, events)
    elif mode == 1:
        pixels = _downsample(source, w, h, edge)
    else:
        # Two real preview passes. The tile animation belongs only to the zoom demo.
        coarse = _overview(Image.fromarray(build_preview_pixels(source, min(edge, 320))))[0]
        events.append((perf_counter(), coarse))
        pixels = build_preview_pixels(source, edge)
    base = Image.fromarray(pixels)
    whole, rect = _overview(base)
    elapsed = perf_counter() - start
    return base, whole, rect, start, elapsed, sorted(events)


def _loading_frames(whole, rect, start, elapsed, events):
    # Bound the number of replay frames, never stretch the measured interval.
    duration = max(2, round(elapsed * 100))
    step = max(10, math.ceil(duration / 60))
    frame = Image.new("L", SIZE)
    last = 0
    _, top, _, height = rect
    for when, *event in events:
        # Display rows only after their actual completion. Combine nearby events
        # into one sample without moving them into an earlier frame.
        at = max(2, round((when - start) * 100))
        if len(event) == 2:
            at = math.ceil(at / step) * step
        if at >= duration - 1:
            break
        if at != last:
            yield frame.copy(), (at - last) * 10
            last = at
        if len(event) == 1:
            frame = event[0]
        else:
            y0, y1 = (top + round(f * height) for f in event)
            if y1 > y0:
                frame.paste(whole.crop((0, y0, 600, y1)), (0, y0))
    yield frame, (duration - last) * 10
    yield whole, 2000


def _tiles(low, high, count):
    frame = low.copy()
    for i in range(count):
        x, y = (i % 5) * 120, (i // 5) * 100
        frame.paste(high.crop((x, y, x + 120, y + 100)), (x, y))
    return frame


def _zoom_frames(base, whole, rect, box, w, h, detail):
    yield whole, 2000
    left, top, width, height = rect
    # Express both viewports in preview pixels. Never zoom the 600 x 400 slide.
    initial = (
        -left * base.width / width,
        -top * base.height / height,
        (600 - left) * base.width / width,
        (400 - top) * base.height / height,
    )
    target = tuple(
        min(limit, value * factor)
        for value, factor, limit in zip(box, (base.width / w, base.height / h) * 2, base.size * 2)
    )
    ratio = (target[2] - target[0]) / (initial[2] - initial[0])
    for i in range(1, 11):
        t = (1 - ratio ** (i / 10)) / (1 - ratio) if ratio != 1 else i / 10
        region = tuple(a + (b - a) * t for a, b in zip(initial, target))
        if i == 10:
            frame = base.resize(SIZE, Image.LANCZOS, box=target)
        else:
            frame = base.transform(SIZE, Image.EXTENT, region, Image.BICUBIC)
        yield frame, 100
    if detail is not None:
        for i in range(1, 11):
            yield _tiles(frame, detail, i * 2), 100
        yield detail, 2000
    else:
        yield frame, 3000


def export(source, center=(25, 25), div=4):
    revision = source_revision(source)
    if not revision:
        return
    dims = scene_dims(source, prefer_tiff=True)
    w, h = dims["W"], dims["H"]
    cap = min(
        8192, preview.configured_preview_max_edge(), int(max(w, h) * math.sqrt(32_000_000 / (w * h)))
    )
    edge = preview.preview_target_edge(w, h, div, cap)
    stamp = f"sr-loading-v2:{revision}:div={div}:edge={edge}".encode()
    jobs = {}
    for mode, name in enumerate(NAMES):
        for zoom in (False, True):
            dest = source.with_name(name + ("_zoom.gif" if zoom else ".gif"))
            key = stamp + (f":{center[0]},{center[1]}".encode() if zoom else b"")
            if dest.exists():
                with Image.open(dest) as existing:
                    comment = existing.info.get("comment", b"")
                    if comment.split(b";ms=")[0] == key:
                        continue
                    if not comment.startswith((b"sr-loading-v1:", b"sr-loading-v2:")):
                        raise FileExistsError(dest)
            jobs.setdefault(mode, []).append((dest, zoom, key))
    if not jobs:
        return
    # Always derive the shared crop from the same preview, including partial cache repairs.
    box = None
    with TemporaryDirectory(dir=source.parent, prefix=".loading-") as tmp:
        for mode, outputs in jobs.items():
            base, whole, rect, start, elapsed, events = _load(source, w, h, edge, mode)
            logging.info(
                "Loading GIF %s: request /%d, preview %dx%d, backend %.2f ms",
                NAMES[mode],
                div,
                base.width,
                base.height,
                elapsed * 1000,
            )
            for dest, zoom, key in outputs:
                if zoom:
                    if box is None:
                        reference = base if mode == 0 else Image.fromarray(_sparse(source, edge, []))
                        box = _crop(reference, w, h, center)
                        del reference
                    detail = _detail(source, box, w * h) if mode == 2 else None
                    sequence = _zoom_frames(base, whole, rect, box, w, h, detail)
                else:
                    key += f";ms={elapsed*1000:.2f}".encode()
                    sequence = _loading_frames(whole, rect, start, elapsed, events)
                frames, delays = zip(*sequence)
                frames[0].save(
                    Path(tmp) / dest.name,
                    save_all=True,
                    append_images=frames[1:],
                    duration=list(delays),
                    loop=0,
                    optimize=False,
                    comment=key,
                )
                del frames
            del base
        if source_revision(source) == revision:
            for outputs in jobs.values():
                for dest, _, _ in outputs:
                    (Path(tmp) / dest.name).replace(dest)
