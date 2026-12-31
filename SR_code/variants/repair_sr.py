#!/usr/bin/env python
"""PAN repair adapter. Python 3.6 compatible; GDAL stays in the SR environment.

Inference runs in a private scene with an independent NOSR copy. Original PAN,
NOSR and metadata are untouched until a validated candidate is published.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
import errno
from pathlib import Path
import re
import runpy
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from xml.dom import Node, minidom

MODE = 'pan-nosr-v1'
REPAIR_BRIGHTNESS_DN_LIMIT = 65535
_GF07_SCENE_RE = re.compile(r'(?:JX)?GF07[A-Z0-9]*_', re.IGNORECASE)
_MTFC_SCENE_RE = re.compile(r'(?:(?:JX)?GF|(?:JL\d+)?KF)\d[A-Z0-9]*[_\s]', re.IGNORECASE)


def prepare_mtfc(scene):
    """Return original bytes, updated bytes and receipt data for a missing tag."""
    if not _MTFC_SCENE_RE.match(scene.name):
        return None
    meta = scene / (scene.name + '_meta.xml')
    if meta.is_symlink():
        raise ValueError('Cannot update symlinked scene metadata')
    original = meta.read_bytes()
    document = minidom.parseString(original)
    sections = document.getElementsByTagName('ProcessInfo')
    if sections:
        section = sections[0]
    else:
        section = document.createElement('ProcessInfo')
        document.documentElement.appendChild(section)
    children = [node for node in section.childNodes if node.nodeType == Node.ELEMENT_NODE]
    if any(node.tagName == 'MtfCompensation' for node in children):
        return None
    bias = next((node for node in children if node.tagName == 'AbsCalibrationBias'), None)
    geometry = next((node for node in children if node.tagName == 'GeometricCalibrationInfo'), None)
    tag = document.createElement('MtfCompensation')
    tag.appendChild(document.createTextNode('NO'))
    if bias is not None:
        following = bias.nextSibling
        if following is not None and following.nodeType == Node.TEXT_NODE and not following.data.strip():
            section.insertBefore(following.cloneNode(False), following)
        section.insertBefore(tag, following)
    else:
        section.insertBefore(tag, geometry)
        if geometry is not None and tag.previousSibling is not None:
            whitespace = tag.previousSibling
            if whitespace.nodeType == Node.TEXT_NODE and not whitespace.data.strip():
                section.insertBefore(whitespace.cloneNode(False), geometry)
    updated = document.toxml(encoding=document.encoding or 'utf-8')
    return original, updated, {
        'original': base64.b64encode(original).decode('ascii'),
        'updated_sha256': hashlib.sha256(updated).hexdigest(),
    }


def replace_scene_meta(path, content):
    """Replace metadata atomically on the scene filesystem."""
    with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix='.mtfc-', delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_bytes(content)
        shutil.copymode(str(path), str(temporary))
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            temporary.unlink()

#: Inference card, fixed. Slurm injects an integer CUDA_VISIBLE_DEVICES without
#: binding the device, so every job lands on card 0, where the LLM service
#: lives; the SR model then gets the leftovers and a tile's forward OOMs.
#: Card 1 is kept free of the LLM service.
INFERENCE_GPU = 1


def repair_gpu_index(environ=None, platform=None, executor=None):
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    executor = executor or environ.get('SR_EXECUTOR')
    if not (platform.startswith('linux') and executor == 'local'):
        return INFERENCE_GPU
    try:
        gpu = int(environ.get('SR_REPAIR_GPU', str(INFERENCE_GPU)))
    except ValueError:
        gpu = -1
    if gpu < 0:
        raise ValueError('SR_REPAIR_GPU must be a nonnegative GPU index')
    return gpu

#: Model-side markers for a swallowed per-tile failure. The bundle's
#: `test()` catches RuntimeError, leaves `fake_H` from the previous tile and
#: keeps running, so an OOM would otherwise publish a stale block as success.
INFERENCE_ERROR_MARKERS = ('out of memory', 'runtimeerror', 'exception is')

# Linux FICLONE creates a separate inode while sharing the source's data extents.
FICLONE = 0x40049409
CLONE_UNAVAILABLE = {errno.EINVAL, errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS,
                     errno.EXDEV, errno.EPERM}
COMPOSE_WIDTH, COMPOSE_HEIGHT = 1024, 256


def signature(path):
    st = os.stat(str(path))
    return [st.st_size, st.st_mtime_ns, st.st_ino]


def verify_land_constraint(proof, body, nosr, mask):
    if not isinstance(proof, dict) or proof.get('version') != 'land-constraint.v1':
        raise ValueError('Unsupported land constraint proof')
    sources = proof.get('sources')
    if not isinstance(sources, dict) or not {'pan', 'nosr', 'mss', 'xml'} <= set(sources):
        raise ValueError('Incomplete land constraint sources')
    for role, identity in sources.items():
        if (not isinstance(identity, dict) or not isinstance(identity.get('path'), str)
                or type(identity.get('size')) is not int or type(identity.get('mtime_ns')) is not int):
            raise ValueError('Invalid land constraint source: ' + role)
        path = Path(identity['path']).resolve()
        if (role == 'pan' and path != body.resolve()) or (role == 'nosr' and path != nosr):
            raise ValueError('Land constraint identifies a different repair input: ' + role)
        stat = path.stat()
        actual = {'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
                  'inode': stat.st_ino, 'ctime_ns': stat.st_ctime_ns}
        if any(value != identity[key] for key, value in actual.items() if key in identity):
            raise ValueError('Land constraint source changed: ' + role)
        if 'sha256' in identity and file_sha256(path) != identity['sha256']:
            raise ValueError('Land constraint source content changed: ' + role)
    absent = proof.get('sidecars_absent', [])
    if not isinstance(absent, list) or any(not isinstance(path, str) for path in absent):
        raise ValueError('Invalid land constraint sidecars')
    if any(Path(path).exists() or Path(path).is_symlink() for path in absent):
        raise ValueError('A spatial or validity sidecar appeared after land constraint preparation')
    verify_land_mask(proof, mask)


def verify_land_mask(proof, mask):
    if file_sha256(mask) != proof.get('mask_sha256'):
        raise ValueError('Land constraint mask hash changed')


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def receipt_path(config):
    config = Path(config)
    scene = Path(ET.parse(str(config)).getroot().findtext('DatarootLQ'))
    digest = hashlib.sha256(config.read_bytes()).hexdigest()
    return scene / 'Debug' / ('_SRREPAIR_' + digest + '.json')


def repair_body(scene, pinned_name=None):
    """Current body raster: RC -> PAN.tif, SC -> <scene>.tif.

    Mirrors util.check_sr_previous_step: an empty <SolarAzimuth> means the
    previous step was RC, a value means SC. The detector must agree with the
    SR script, because the body is the raster this repair replaces. Repairing
    an SC scene against PAN.tif (the old hardcoded name) both compares the mask
    with the wrong grid and would publish into an unrelated file.
    """
    scene = Path(scene)
    meta = scene / (scene.name + '_meta.xml')
    if not meta.is_file():
        raise ValueError('Missing repair input: ' + str(meta))
    try:
        root = ET.parse(str(meta)).getroot()
    except ET.ParseError as exc:
        raise ValueError('Cannot parse ' + str(meta) + ': ' + str(exc))
    # Descendant search, not root.findall: production meta.xml nests the tag
    # (minidom getElementsByTagName walks the whole tree). ElementTree's
    # findall only looks at direct children, which made real scenes look like
    # they had no SolarAzimuth at all.
    node = next(root.iter('SolarAzimuth'), None)
    if node is None:
        raise ValueError('meta.xml has no SolarAzimuth; cannot choose the repair body')
    step = 'RC' if node.text is None else 'SC'
    if pinned_name is not None:
        if pinned_name != 'PAN.tif' or not _GF07_SCENE_RE.match(scene.name):
            raise ValueError('Invalid pinned GF07 repair body')
        return step, scene / pinned_name
    name = 'PAN.tif' if step == 'RC' else scene.name + '.tif'
    return step, scene / name


def _open(gdal, path, update=False):
    ds = gdal.Open(str(path), gdal.GA_Update if update else gdal.GA_ReadOnly)
    if ds is None:
        raise ValueError('Cannot open raster: ' + str(path))
    if ds.RasterCount != 1:
        raise ValueError('PAN repair requires single-band rasters: ' + str(path))
    return ds


def _size(ds):
    return ds.RasterXSize, ds.RasterYSize


def _reduce_byte_mask_2x(src, out, width, height, constrained):
    import numpy as np

    # Read up to 128 source rows at once, bounded by the width of the mask.
    rows_per_batch = max(1, min(64, (8 * 1024 * 1024) // (4 * width)))
    selected = False
    for top in range(0, height, rows_per_batch):
        rows = min(rows_per_batch, height - top)
        data = src.ReadAsArray(0, top * 2, width * 2, rows * 2)
        if constrained and np.any((data != 0) & (data != 255)):
            raise ValueError('Land constraint requires a binary 0/255 publication mask')
        mapped = data[::2, ::2] | data[1::2, ::2] | data[::2, 1::2] | data[1::2, 1::2]
        if not constrained:
            # Legacy byte masks treat every nonzero value as selected.
            mapped = (mapped != 0).astype('uint8') * 255
        selected = selected or bool(np.any(mapped))
        out.WriteArray(mapped, 0, top)
    return selected


def reduce_mask(gdal, source, destination, width, height, *, constrained=False):
    """Conservative area mapping: a selected high-resolution pixel is not lost."""
    import numpy as np
    src = _open(gdal, source)
    sw, sh = _size(src)
    if width > sw or height > sh:
        raise ValueError('Mask must be in PAN or NOSR coordinates')
    out = gdal.GetDriverByName('GTiff').Create(str(destination), width, height, 1, gdal.GDT_Byte)
    if out is None:
        raise ValueError('Cannot create mapped mask')
    if sw == width * 2 and sh == height * 2 and src.GetRasterBand(1).DataType == gdal.GDT_Byte:
        selected = _reduce_byte_mask_2x(src.GetRasterBand(1), out.GetRasterBand(1), width, height, constrained)
    else:
        selected = 0
        # One LR row at a time: memory scales with width, not full PAN area.
        left = np.floor(np.arange(width) * sw / width).astype(int)
        right = np.ceil((np.arange(width) + 1) * sw / width).astype(int)
        for row in range(height):
            top = int(math.floor(row * sh / height))
            bottom = int(math.ceil((row + 1) * sh / height))
            data = src.GetRasterBand(1).ReadAsArray(0, top, sw, bottom - top)
            if constrained and np.any((data != 0) & (data != 255)):
                raise ValueError('Land constraint requires a binary 0/255 publication mask')
            columns = np.any(data != 0, axis=0)
            cumulative = np.concatenate(([0], np.cumsum(columns)))
            mask = ((cumulative[right] - cumulative[left]) > 0).astype('uint8') * 255
            selected += int(np.count_nonzero(mask))
            out.GetRasterBand(1).WriteArray(mask.reshape(1, width), 0, row)
    out.FlushCache()
    out = src = None
    if not selected:
        raise ValueError('Repair mask is empty')


def copy_candidate(source, destination):
    if sys.platform.startswith('linux'):
        import fcntl

        with source.open('rb') as src, destination.open('wb') as dst:
            try:
                fcntl.ioctl(dst.fileno(), FICLONE, src.fileno())
                return 'reflink'
            except OSError as exc:
                if exc.errno not in CLONE_UNAVAILABLE:
                    raise
    shutil.copyfile(str(source), str(destination))
    return 'copy'


def pan_identity(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def pan_cache():
    configured = os.environ.get('SR_PAN_CACHE_DIR')
    if configured and sys.platform.startswith('linux'):
        return Path(configured).resolve()


@contextmanager
def pan_cache_lock(cache, wait=False, name='.lock'):
    import fcntl

    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (cache / name).open('ab') as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def pan_cache_slot(cache, source, identity):
    key = hashlib.sha256(json.dumps([str(source), identity]).encode('utf-8')).hexdigest()
    return cache / key


def discard_pan_slot(slot):
    for name in ('source.json', 'pan.tif'):
        try:
            (slot / name).unlink()
        except FileNotFoundError:
            pass
    slot.rmdir()


def ready_pan_slot(slot):
    if slot.is_symlink() or (slot / 'pan.tif').is_symlink() or (slot / 'source.json').is_symlink():
        return None
    try:
        state = json.loads((slot / 'source.json').read_text(encoding='utf-8'))
        if (time.time() - state['ready_at'] < 180
                and pan_identity(Path(state['source'])) == state['identity']
                and pan_identity(slot / 'pan.tif') == state['copy']):
            return state
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _purge_pan_slots(cache):
    for slot in cache.iterdir():
        if not re.fullmatch('[a-f0-9]{64}', slot.name) or slot.is_symlink() or not slot.is_dir():
            continue
        with pan_cache_lock(cache / '.slots', name=slot.name) as acquired:
            if acquired and slot.is_dir() and ready_pan_slot(slot) is None:
                discard_pan_slot(slot)


def purge_pan_cache():
    cache = pan_cache()
    if cache is not None and cache.is_dir():
        with pan_cache_lock(cache) as acquired:
            if acquired:
                _purge_pan_slots(cache)


def prepare_pan_candidate(source, identity):
    cache = pan_cache()
    if cache is None:
        return 'unavailable'
    requested_at = time.time()
    with pan_cache_lock(cache) as acquired:
        if not acquired:
            return 'busy'
        _purge_pan_slots(cache)
        slot = pan_cache_slot(cache, source, identity)
        with pan_cache_lock(cache / '.slots', name=slot.name) as admitted:
            if not admitted:
                return 'busy'
            if (cache.stat().st_dev != identity[0] or pan_identity(source) != identity
                    or slot.is_symlink() or (source.parent / 'Debug' / '_SRREPAIR.lock').exists()):
                return 'unavailable'
            if slot.is_dir():
                if ready_pan_slot(slot) is not None:
                    return 'ready'
                discard_pan_slot(slot)
            if shutil.disk_usage(str(cache)).free < identity[2] or sum(
                    bool(re.fullmatch('[a-f0-9]{64}', p.name)) for p in cache.iterdir()) >= 4:
                return 'busy'
            slot.mkdir(mode=0o700)
            target = slot / 'pan.tif'
            try:
                started = time.monotonic()
                method = copy_candidate(source, target)
                copied = pan_identity(target)
                if (copied[2] != identity[2] or copied[:2] == identity[:2]
                        or pan_identity(source) != identity):
                    raise ValueError('PAN changed during speculative copy')
                (slot / 'source.json').write_text(json.dumps({
                    'source': str(source), 'identity': identity, 'copy': copied,
                    'requested_at': requested_at, 'ready_at': time.time(),
                }), encoding='utf-8')
                repair_timing('precopy_candidate', started, ' method=' + method)
                return 'ready'
            except BaseException:
                discard_pan_slot(slot)
                raise


def build_pan_candidate(source, identity, target):
    started = time.monotonic()
    cache = pan_cache()
    if cache is not None:
        slot = pan_cache_slot(cache, source, identity)
        locks = cache / '.slots'
        try:
            if cache.stat().st_dev == identity[0] and ((locks / slot.name).is_file() or slot.is_dir()):
                # A submitted job waits only for a copy of its own revision.
                with pan_cache_lock(locks, wait=True, name=slot.name):
                    state = ready_pan_slot(slot)
                    if state is not None and state['identity'] == identity and state['source'] == str(source):
                        os.replace(str(slot / 'pan.tif'), str(target))
                        try:
                            discard_pan_slot(slot)
                        except OSError as exc:
                            print('Cannot discard PAN cache slot: ' + str(exc), file=sys.stderr)
                        repair_timing('copy_candidate', started, ' method=prebuilt')
                        return state.get('requested_at')
        except OSError:
            if target.is_file():
                raise
    method = copy_candidate(source, target)
    if (pan_identity(source) != identity or target.stat().st_size != identity[2]):
        raise ValueError('PAN changed while preparing the candidate')
    repair_timing('copy_candidate', started, ' method=' + method)


def repair_timing(stage, started, detail=''):
    repair_elapsed(stage, time.monotonic() - started, detail)


def repair_elapsed(stage, elapsed, detail=''):
    print('[REPAIR TIMING] {}: {:.3f}s{}'.format(stage, elapsed, detail), flush=True)


def window_manifest(model):
    return Path(str(model) + '.windows.json')


class WindowOutput:
    """Accept the same slice assignments as the wrapped SR array, on disk."""

    def __init__(self, gdal, path, width, height, left, top, clip_bounds):
        self.path = path
        self.width, self.height = width, height
        self.left, self.top = left, top
        self.clip_bounds = clip_bounds
        self.windows = []
        self.dataset = gdal.GetDriverByName('GTiff').Create(
            str(path), width, height, 1, gdal.GDT_UInt16,
            options=['BIGTIFF=IF_SAFER', 'TILED=YES', 'SPARSE_OK=YES'])
        self.band = self.dataset.GetRasterBand(1)

    def __setitem__(self, slices, pixels):
        import numpy as np

        rows, cols = slices
        x, y = cols.start - self.left, rows.start - self.top
        w, h = cols.stop - cols.start, rows.stop - rows.start
        if pixels.shape != (h, w):
            raise ValueError('SR tile does not match its output window')
        left, top = max(0, x), max(0, y)
        right, bottom = min(self.width, x + w), min(self.height, y + h)
        if right <= left or bottom <= top:
            raise ValueError('SR tile is outside the output grid')
        samples = pixels[top - y:bottom - y, left - x:right - x].astype('uint16', copy=False)
        if self.clip_bounds is not None:
            samples = np.clip(samples, *self.clip_bounds)
        if self.band.WriteArray(samples, left, top) not in (None, 0):
            raise ValueError('Failed to write SR output window')
        self.windows.append((left, top, right, bottom))

    def finish(self, expected_windows):
        if not expected_windows or len(self.windows) != expected_windows:
            raise ValueError('Inference did not write all selected SR windows')
        self.dataset.FlushCache()
        self.band = self.dataset = None
        window_manifest(self.path).write_text(json.dumps(self.windows), encoding='utf-8')
        print('[REPAIR WINDOW OUTPUT] {} windows written'.format(expected_windows), flush=True)


def model_window_index(model):
    manifest = window_manifest(model)
    if not manifest.is_file():
        return None
    index = {}
    for left, top, right, bottom in json.loads(manifest.read_text(encoding='utf-8')):
        for y in range(top // COMPOSE_HEIGHT, (bottom - 1) // COMPOSE_HEIGHT + 1):
            for x in range(left // COMPOSE_WIDTH, (right - 1) // COMPOSE_WIDTH + 1):
                index.setdefault((x, y), []).append((left, top, right, bottom))
    return index


def compensate_dn(values, detail, pivot, brightness, sharpness, contrast, lower, upper, *, capture=None):
    """Sharpen, contrast about a fixed pivot, brighten, ties-to-even, clip."""
    import numpy as np

    shifted = values.astype(np.float64)
    if sharpness:
        shifted += detail * (sharpness / 100)
    if contrast:
        shifted = pivot + (shifted - pivot) * (1 + contrast / 100)
    shifted += brightness
    if capture is not None:
        capture(shifted)
    np.rint(shifted, out=shifted)
    low = int(np.count_nonzero(shifted < lower))
    high = int(np.count_nonzero(shifted > upper))
    np.clip(shifted, lower, upper, out=shifted)
    return shifted.astype(values.dtype), low, high


def _row_sample(sample, x, y, baseline, generated, roi, replacement):
    """Retain one bounded, aligned crop. Never mutate composition buffers."""
    import numpy as np
    count = int(np.count_nonzero(roi))
    if count <= sample.get('count', 0):
        return
    # Anchor on an actual selected pixel, even on narrow or disconnected masks.
    histogram = roi.sum(axis=1)
    cy = int(histogram.argmax())
    cols = np.flatnonzero(roi[cy])
    cx = int(cols[len(cols) // 2])
    h, w = roi.shape
    size = min(640, h, w)
    left = min(max(0, cx - size // 2), w - size)
    top = min(max(0, cy - size // 2), h - size)
    area = (slice(top, top + size), slice(left, left + size))
    before = baseline[area].copy()
    mask = roi[area].copy()
    raw = before.copy()
    raw[mask] = generated[area][mask]
    final = before.copy()
    # Replacement values are packed in row-major mask order.
    selected = np.zeros_like(roi)
    selected[area] = mask
    final[mask] = replacement[selected[roi]]
    sample.update(count=count, x=x + left, y=y + top, before=before,
                  raw=raw, final=final, mask=mask)


def _save_repair_row(directory, scene, sample):
    """Self-contained SVG with lossless PNG tiles; no plotting stack on SR nodes."""
    import numpy as np
    import struct
    import zlib
    from xml.sax.saxutils import escape
    from uuid import uuid4

    def chunk(kind, payload):
        return (struct.pack('>I', len(payload)) + kind + payload +
                struct.pack('>I', zlib.crc32(kind + payload) & 0xffffffff))

    def png(rgb):
        h, w = rgb.shape[:2]
        pixels = b''.join(b'\0' + row.tobytes() for row in rgb)
        data = (b'\x89PNG\r\n\x1a\n' +
                chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) +
                chunk(b'IDAT', zlib.compress(pixels, 2)) + chunk(b'IEND', b''))
        return base64.b64encode(data).decode('ascii')

    before, raw, final, mask = (sample[k] for k in ('before', 'raw', 'final', 'mask'))
    lo, hi = np.percentile(np.stack([before, raw, final]), [2, 98])
    if hi <= lo:
        lo, hi = float(before.min()), max(float(before.max()), float(final.max()), float(raw.max()))
    hi = max(hi, lo + 1)

    def gray(a):
        u = np.clip((a.astype(float) - lo) * 255 / (hi - lo), 0, 255).astype('uint8')
        return np.repeat(u[:, :, None], 3, axis=2)

    overlay = gray(before)
    overlay[mask] = overlay[mask] * 0.45 + np.array([10, 174, 156]) * 0.55
    delta = np.abs(final.astype(float) - before.astype(float))
    peak = float(delta.max())
    heat = np.clip(delta / max(1, peak), 0, 1)
    heat = (np.stack([np.minimum(1, 2 * heat), heat ** 2, heat ** 4], axis=2) * 255).astype('uint8')
    tiles = [gray(before), overlay, np.repeat(mask[:, :, None], 3, axis=2).astype('uint8') * 255,
             gray(raw), gray(final), heat]
    labels = ['Original PAN', 'Write region', 'Applied mask', 'SR before compensation',
              'Published PAN', 'Absolute change / DN']
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="3960" height="850" font-family="Arial,sans-serif">',
             '<rect width="100%" height="100%" fill="#F5F8FA"/>',
             '<text x="30" y="47" font-size="30" fill="#152C46">%s</text>' % escape(scene[:150])]
    for i, (label, tile) in enumerate(zip(labels, tiles)):
        x = 30 + i * 652
        parts.append('<text x="%d" y="100" font-size="27" fill="#152C46"><tspan fill="#0AAE9C" font-weight="bold">%02d</tspan>   %s</text>' % (x, i + 1, label))
        parts.append('<image x="%d" y="122" width="640" height="640" xlink:href="data:image/png;base64,%s"/>' % (x, png(tile)))
    parts.append('<text x="30" y="816" fill="#152C46" font-size="26">ROI  (%d, %d)   /   %d px square      |      Shared stretch  %.2f - %.2f DN      |      Mask  %d px      |      Changed  %d px      |      Heat  0 - %.0f DN</text></svg>' %
                 (sample['x'], sample['y'], len(mask), lo, hi, mask.sum(), np.count_nonzero(delta), peak))
    folder = Path(directory) / time.strftime('%Y%m%d')
    folder.mkdir(parents=True, exist_ok=True)
    name = time.strftime('%H%M%S_') + re.sub('[^A-Za-z0-9_-]', '_', scene)[:100] + '_' + uuid4().hex[:12]
    with tempfile.NamedTemporaryFile(dir=str(folder), delete=False) as file:
        try:
            file.write(''.join(parts).encode('utf8'))
            file.close()
            os.replace(file.name, str(folder / (name + '.svg')))
        finally:
            if os.path.exists(file.name):
                os.unlink(file.name)


def compose(gdal, pan, nosr, mask, model, destination, work, *, constrained=False,
            brightness_dn=0, sharpness_pct=0, contrast_pct=0, candidate_ready=False,
            quality_pivot=False, verified_pivot=None, quality_mask_samples=False, verification_pool=None, row_sample=None):
    """Compose bounded blocks and verify the candidate.

    With verification_pool, return (stats, future). The caller must join the
    comparison before tuning or publishing. Otherwise return verified stats.
    """
    import numpy as np
    current = _open(gdal, pan)
    original = _open(gdal, nosr)
    inferred = _open(gdal, model)
    model_nodata = inferred.GetRasterBand(1).GetNoDataValue()
    dtype = current.GetRasterBand(1).DataType
    if inferred.GetRasterBand(1).DataType != dtype or original.GetRasterBand(1).DataType != dtype:
        raise ValueError('PAN, NOSR and model output sample types differ')
    compression = (current.GetMetadata('IMAGE_STRUCTURE') or {}).get('COMPRESSION', 'NONE')
    if compression.upper() != 'NONE':
        raise ValueError('Exact byte-size repair requires an uncompressed PAN TIFF')
    width, height = _size(current)
    window_index = model_window_index(model)
    if _size(inferred) != (width, height):
        if window_index is not None:
            raise ValueError('Windowed model output must match the PAN grid')
        started = time.monotonic()
        # SC scenes need not sit on an integer multiple of NOSR: the field case
        # is 30831x30948 from 15730x15790 (x1.96), while SRScale=2 produces
        # 31460x31580. Refuse only a gross mismatch (wrong scale), otherwise
        # resample the model output onto the body grid before composing.
        iw, ih = _size(inferred)
        if not 0.9 <= iw / float(width) <= 1.1 or not 0.9 <= ih / float(height) <= 1.1:
            raise ValueError('Model output is off the body grid: %dx%d vs %dx%d'
                             % (iw, ih, width, height))
        resampled = Path(work) / 'inferred_body.tif'
        inferred = None
        ds = gdal.Translate(str(resampled), str(model), format='GTiff',
                            width=width, height=height, resampleAlg='cubic',
                            outputType=dtype,
                            creationOptions=['BIGTIFF=IF_SAFER', 'COMPRESS=NONE'])
        if ds is None:
            raise ValueError('Cannot resample the model output onto the body grid')
        ds = None
        inferred = _open(gdal, resampled)
        repair_timing('resample_model', started)
    selection = _open(gdal, mask)
    if _size(selection) != (width, height):
        raise ValueError('Publication mask must match current PAN dimensions')
    if not candidate_ready:
        started = time.monotonic()
        copy_method = copy_candidate(Path(pan), Path(destination))
        repair_timing('copy_candidate', started, ' method=' + copy_method)
    current_band = current.GetRasterBand(1)
    model_band = inferred.GetRasterBand(1)
    current_nodata = current_band.GetNoDataValue()
    nodata_values = tuple(value for value in (current_nodata, model_nodata) if value is not None)
    compensate = brightness_dn or sharpness_pct or contrast_pct
    packed_bits = (current_band.GetMetadata('IMAGE_STRUCTURE') or {}).get('NBITS') if compensate else None
    target = _open(gdal, destination, update=True)
    target_band = target.GetRasterBand(1)
    selection_band = selection.GetRasterBand(1)
    validity_band = (None if current_band.GetMaskFlags() & gdal.GMF_ALL_VALID
                     else current_band.GetMaskBand())

    def selected_pixels(x, y, w, h):
        selected = selection_band.ReadAsArray(x, y, w, h)
        if constrained and np.any((selected != 0) & (selected != 255)):
            raise ValueError('Land constraint requires a binary 0/255 publication mask')
        return selected != 0

    def allowed_pixels(selected, before, x, y, w, h):
        allowed = selected & np.isfinite(before)
        if current_nodata is not None:
            allowed &= before != current_nodata
        if validity_band is not None:
            allowed &= validity_band.ReadAsArray(x, y, w, h) != 0
        return allowed

    def windows():
        for y in range(0, height, COMPOSE_HEIGHT):
            for x in range(0, width, COMPOSE_WIDTH):
                yield x, y, min(COMPOSE_WIDTH, width - x), min(COMPOSE_HEIGHT, height - y)

    def valid_model(values):
        valid = np.isfinite(values)
        for value in nodata_values:
            valid &= values != value
        return valid

    # Use one pivot for the whole repair so changing the TIFF block size cannot
    # change regional tone. The extra bounded pass is only needed for contrast.
    pivot = verified_pivot if verified_pivot is not None else 0.0
    mask_samples = []
    total = count = seen = 0
    if quality_mask_samples:
        import random
        rng = random.Random(0)

    def observe_model(values, roi, x, y, w):
        nonlocal total, count, seen
        total += values.sum(dtype=np.float64)
        count += values.size
        if not quality_mask_samples:
            return
        point = np.flatnonzero(roi.ravel())[values.size // 2]
        cy, cx = divmod(int(point), w)
        sample = {"candidate_id": f"mask-{seen + 1}", "mask_domain": True,
                  "bbox": [x + cx - 64, y + cy - 64, x + cx + 63, y + cy + 63]}
        seen += 1
        slot = rng.randrange(seen)
        if len(mask_samples) < 24:
            mask_samples.append(sample)
        elif slot < len(mask_samples):
            mask_samples[slot] = sample

    if contrast_pct and verified_pivot is None:
        started = time.monotonic()
        for x, y, w, h in windows():
            selected = selected_pixels(x, y, w, h)
            if not selected.any():
                continue
            before = current_band.ReadAsArray(x, y, w, h)
            roi = allowed_pixels(selected, before, x, y, w, h)
            if roi.any():
                values = model_band.ReadAsArray(x, y, w, h)[roi]
                if not valid_model(values).all():
                    raise ValueError('Model returned invalid samples inside the publication mask')
                observe_model(values, roi, x, y, w)
        if count:
            pivot = total / count
        repair_timing('compensation_contrast_pivot', started)

    def sharpen(values, roi, x, y, w, h):
        # Read a one-pixel halo across compose blocks. Only valid pixels inside
        # the publication mask contribute, including for sparse model output.
        left, top = max(0, x - 1), max(0, y - 1)
        right, bottom = min(width, x + w + 1), min(height, y + h + 1)
        bw, bh = right - left, bottom - top
        model_data = model_band.ReadAsArray(left, top, bw, bh)
        selected = selected_pixels(left, top, bw, bh)
        before = current_band.ReadAsArray(left, top, bw, bh)
        valid = allowed_pixels(selected, before, left, top, bw, bh) & valid_model(model_data)
        padding = ((int(y == 0), int(y + h == height)), (int(x == 0), int(x + w == width)))
        model_data = np.pad(model_data, padding)
        valid = np.pad(valid, padding)
        difference = np.zeros(values.shape, dtype=np.float64)
        neighbors = np.zeros(values.shape, dtype=np.uint8)
        for dx, dy in ((0, 1), (2, 1), (1, 0), (1, 2)):
            use = valid[dy:dy+h, dx:dx+w][roi]
            samples = model_data[dy:dy+h, dx:dx+w][roi]
            difference[use] += values[use] - samples[use]
            neighbors += use
        return difference / np.maximum(neighbors, 1)

    started = time.monotonic()
    empty_windows = written_windows = 0
    clipped_low = clipped_high = 0
    selection_time = model_read_time = replacement_time = write_time = 0.0
    rewritten_blocks = []
    written_bytes = 0
    for y in range(0, height, COMPOSE_HEIGHT):
        h = min(COMPOSE_HEIGHT, height - y)
        for x in range(0, width, COMPOSE_WIDTH):
            w = min(COMPOSE_WIDTH, width - x)
            block_start = time.monotonic()
            selected = selected_pixels(x, y, w, h)
            if not selected.any():
                empty_windows += 1
                selection_time += time.monotonic() - block_start
                continue
            baseline = current_band.ReadAsArray(x, y, w, h)
            roi = allowed_pixels(selected, baseline, x, y, w, h)
            if not roi.any():
                selection_time += time.monotonic() - block_start
                continue
            if window_index is not None:
                uncovered = roi.copy()
                key = (x // COMPOSE_WIDTH, y // COMPOSE_HEIGHT)
                for left, top, right, bottom in window_index.get(key, ()):
                    uncovered[max(0, top - y):bottom - y, max(0, left - x):right - x] = False
                if uncovered.any():
                    raise ValueError('SR output windows do not cover the publication mask')
            read_start = time.monotonic()
            selection_time += read_start - block_start
            generated = model_band.ReadAsArray(x, y, w, h)
            replacement_start = time.monotonic()
            model_read_time += replacement_start - read_start
            replacement = generated[roi]
            if not valid_model(replacement).all():
                raise ValueError('Model returned invalid samples inside the publication mask')
            if quality_pivot and not contrast_pct and verified_pivot is None:
                observe_model(replacement, roi, x, y, w)
            if compensate:
                sample_type = baseline.dtype
                if sample_type.kind not in ('u', 'i') or sample_type.itemsize > 4:
                    raise ValueError('Repair compensation requires integer PAN samples up to 32 bits')
                limits = np.iinfo(sample_type)
                lower, upper = limits.min, limits.max
                if packed_bits is not None:
                    bits = int(packed_bits)
                    if not 1 <= bits <= limits.bits:
                        raise ValueError('Invalid PAN NBITS for repair compensation')
                    upper = (1 << (bits - (sample_type.kind == 'i'))) - 1
                    lower = -upper - 1 if sample_type.kind == 'i' else 0
                detail = sharpen(replacement.astype(np.float64), roi, x, y, w, h) if sharpness_pct else None
                replacement, low, high = compensate_dn(replacement, detail, pivot, brightness_dn,
                                                      sharpness_pct, contrast_pct, lower, upper)
                clipped_low += low
                clipped_high += high
                if any(np.any(replacement == value) for value in nodata_values):
                    raise ValueError('Repair compensation produced NoData inside the publication mask')
            if row_sample is not None and not row_sample.get('failed'):
                try:
                    _row_sample(row_sample, x, y, baseline, generated, roi, replacement)
                except Exception as exc:
                    row_sample.clear()
                    row_sample['failed'] = True
                    print('Repair row capture skipped:', type(exc).__name__, file=sys.stderr)
            baseline[roi] = replacement
            write_start = time.monotonic()
            replacement_time += write_start - replacement_start
            if target_band.WriteArray(baseline, x, y) not in (None, 0):
                raise ValueError('Failed to write candidate PAN block')
            write_time += time.monotonic() - write_start
            written_windows += 1
            written_bytes += baseline.nbytes
            if verified_pivot is not None:
                rewritten_blocks.append((x, y, w, h))
    flush_start = time.monotonic()
    target.FlushCache()
    target_band = target = None
    flushed = time.monotonic()
    repair_timing('compose', started, ' empty_windows={} written_windows={}'.format(
        empty_windows, written_windows))
    for stage, elapsed in (('compose_select_and_read_pan', selection_time),
                           ('compose_read_model', model_read_time),
                           ('compose_validate_and_replace', replacement_time),
                           ('compose_write_blocks', write_time),
                           ('compose_flush', flushed - flush_start)):
        repair_elapsed(stage, elapsed)

    if quality_pivot and not contrast_pct and verified_pivot is None and count:
        pivot = total / count
    stats = {'repair_brightness_dn': brightness_dn,
            'repair_sharpness_pct': sharpness_pct, 'repair_contrast_pct': contrast_pct,
            'brightness_clipped_low': clipped_low, 'brightness_clipped_high': clipped_high,
            **({'quality_contrast_pivot': pivot} if quality_pivot else {}),
            **({'quality_mask_samples': mask_samples} if quality_mask_samples else {})}
    args = (gdal, pan, destination, mask, constrained, rewritten_blocks if verified_pivot is not None else None)
    if verification_pool is not None:
        return stats, verification_pool.submit(_verify_candidate, *args)
    verified_bytes = _verify_candidate(*args)
    if verified_pivot is not None:
        stats['quality_recomposition_io'] = {'candidate_written_bytes': written_bytes,
                                             'pan_comparison_read_bytes': verified_bytes,
                                             'mask_scan_pixels': width * height}
    return stats


def _verify_candidate(gdal, pan, destination, mask, constrained, rewritten_blocks):
    # Open independent read-only handles: first QC may sample the same files concurrently.
    import numpy as np

    started = time.monotonic()
    current = _open(gdal, pan)
    staged = _open(gdal, destination)
    selection = _open(gdal, mask)
    width, height = _size(current)
    if _size(staged) != (width, height) or _size(selection) != (width, height):
        raise ValueError('Candidate or publication mask dimensions changed')
    current_band = current.GetRasterBand(1)
    selection_band = selection.GetRasterBand(1)
    current_nodata = current_band.GetNoDataValue()
    validity_band = (None if current_band.GetMaskFlags() & gdal.GMF_ALL_VALID
                     else current_band.GetMaskBand())
    staged_band = staged.GetRasterBand(1)
    block_width, block_height = current_band.GetBlockSize()
    # Read full strips or adjacent tiles in one call, targeting ~1M samples
    # per window while keeping complete native blocks together.
    read_width = min(width, block_width * max(1, 4096 // block_width))
    read_height = block_height * max(1, (1024 * 1024) // (read_width * block_height))
    verification_read_time = verification_compare_time = 0.0
    # The first candidate passed a full comparison. A second composition writes
    # only these blocks on that same file, so untouched blocks need no reread.
    to_verify = rewritten_blocks if rewritten_blocks is not None else (
        (x, y, min(read_width, width - x), min(read_height, height - y))
        for y in range(0, height, read_height) for x in range(0, width, read_width))
    verified_bytes = 0
    for x, y, w, h in to_verify:
        read_start = time.monotonic()
        before = current_band.ReadAsArray(x, y, w, h)
        after = staged_band.ReadAsArray(x, y, w, h)
        verified_bytes += before.nbytes + after.nbytes
        compare_start = time.monotonic()
        verification_read_time += compare_start - read_start
        # Equal windows need no mask decompression or validity reads.
        if not np.array_equal(before.view(np.uint8), after.view(np.uint8)):
            selected = selection_band.ReadAsArray(x, y, w, h)
            if constrained and np.any((selected != 0) & (selected != 255)):
                raise ValueError('Land constraint requires a binary 0/255 publication mask')
            allowed = (selected != 0) & np.isfinite(before)
            if current_nodata is not None:
                allowed &= before != current_nodata
            if validity_band is not None:
                allowed &= validity_band.ReadAsArray(x, y, w, h) != 0
            after[allowed] = before[allowed]
            if not np.array_equal(before.view(np.uint8), after.view(np.uint8)):
                raise ValueError('Candidate PAN changed pixels outside the publication mask')
        verification_compare_time += time.monotonic() - compare_start
    if os.path.getsize(str(destination)) != os.path.getsize(str(pan)):
        raise ValueError('Candidate byte size differs from current PAN; nothing published')
    repair_timing('verify_candidate', started)
    repair_elapsed('verify_read_pan_and_candidate', verification_read_time)
    repair_elapsed('verify_mask_and_compare', verification_compare_time)
    return verified_bytes


def inference_errors(private):
    """Lines in the private SRLOG that mark a swallowed per-tile failure."""
    found = []
    for log in sorted(Path(private).rglob('*_SRLOG.txt')):
        text = log.read_text(errors='replace')
        for line in text.splitlines():
            lowered = line.lower()
            if any(marker in lowered for marker in INFERENCE_ERROR_MARKERS):
                found.append(log.name + ': ' + line.strip()[:200])
    return found


def cleanup_render_inputs(debug, work_name=None):
    """Reclaim only files named by an owned run while its scene guard is held."""
    marker = debug / '_SRREPAIR.lock'
    if not marker.exists():
        return
    try:
        data = json.loads(marker.read_text(encoding='utf-8'))
        name, body = data['work'], data['body']
        if (not re.fullmatch(r'\.repair-[a-z0-9_]+', name)
                or body not in ('PAN.tif', debug.parent.name + '.tif')):
            raise ValueError('invalid repair owner')
    except (ValueError, TypeError, KeyError):
        raise ValueError('Scene has a legacy or unrecognized repair lock: ' + str(marker))
    if work_name is not None and name != work_name:
        return
    work = debug / name
    private = work / debug.parent.name
    if work.is_symlink() or private.is_symlink():
        raise ValueError('Unsafe repair work directory: ' + str(work))
    for path in (work / (Path(body).stem + '_repaired.tif'), work / (Path(body).stem + '_tuned.tif'),
                 work / 'nosr-input.tif',
                 private / 'PAN.tif', private / (debug.parent.name + '.tif')):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    marker.unlink()


@contextmanager
def repair_run_directory(debug, body):
    marker = debug / '_SRREPAIR.lock'
    if not sys.platform.startswith('linux'):
        fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            yield Path(tempfile.mkdtemp(prefix='.repair-', dir=str(debug)))
        finally:
            marker.unlink()
        return

    # The child inherits the same open flock. The pipe closes when the
    # adapter dies, even for SIGKILL. If a scheduler kills both, the next
    # owner can reclaim the journal after taking the released flock.
    import fcntl

    with (debug / '.sr-repair-guard').open('ab') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cleanup_render_inputs(debug)
        work = Path(tempfile.mkdtemp(prefix='.repair-', dir=str(debug)))
        owner = work / 'owner.json'
        owner.write_text(json.dumps({'work': work.name, 'body': body.name}), encoding='utf-8')
        os.link(str(owner), str(marker))
        watcher = None
        try:
            watcher = subprocess.Popen([
                sys.executable, str(Path(__file__).resolve()), '--cleanup-run',
                str(debug), work.name,
            ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(guard.fileno(),), start_new_session=True)
            yield work
        finally:
            try:
                cleanup_render_inputs(debug, work.name)
            finally:
                if watcher is not None:
                    watcher.stdin.close()
                    watcher.wait()


def run(config, sr_script, gdal=None, execute=None, gpu_note=None, warm_idle=0):
    if gdal is None:
        from osgeo import gdal
    if hasattr(gdal, 'UseExceptions'):
        gdal.UseExceptions()
    config = Path(config).resolve()
    tree = ET.parse(str(config))
    root = tree.getroot()
    if root.findtext('RepairMode') != MODE:
        raise ValueError('Missing supported RepairMode')
    def compensation_value(tag, minimum, maximum):
        text = root.findtext(tag, '0').strip()
        if not re.fullmatch(r'[+-]?[0-9]+', text):
            raise ValueError(tag + ' must be an integer')
        value = int(text)
        if not minimum <= value <= maximum:
            raise ValueError(tag + ' is outside the supported range')
        return value

    limit = REPAIR_BRIGHTNESS_DN_LIMIT
    brightness_dn = compensation_value('RepairBrightnessDN', -limit, limit)
    sharpness_pct = compensation_value('RepairSharpnessPct', 0, 100)
    contrast_pct = compensation_value('RepairContrastPct', -100, 100)
    scene = Path(root.findtext('DatarootLQ')).resolve()
    _, body = repair_body(scene, root.findtext('RepairBody'))
    body_stem = body.stem
    # 新旧顺序：<完整生产名>_old（上一轮产物）→ <本体 stem>_old_latest（本次修复前）
    # → 本体（修复后）。旧平台写过的 PAN_old_2 只做只读兼容，不再新写。
    backup = scene / (body_stem + '_old_latest.tif')
    legacy_backups = (scene / (body_stem + '_old_2.tif'),)
    raw_nosr = root.findtext('RepairNOSR')
    if not raw_nosr:
        raise ValueError('RepairNOSR is required; never infer from the current body')
    nosr = Path(raw_nosr).resolve()
    gf07_alias = nosr.name == 'PAN_ori.tif' and _GF07_SCENE_RE.match(scene.name)
    if nosr.parent != scene or nosr == body or not (nosr.stem.endswith('_NOSR') or gf07_alias):
        raise ValueError('RepairNOSR must identify a same-scene _NOSR raster or GF07 PAN_ori.tif')
    mask = Path(root.findtext('MaskPath') or '').resolve()
    for path in (body, nosr, mask, scene / (scene.name + '_meta.xml')):
        if not path.is_file():
            raise ValueError('Missing repair input: ' + str(path))
    if os.path.samefile(str(body), str(nosr)):
        raise ValueError('NOSR must not alias the current body')
    existing_backup = next((p for p in (backup,) + legacy_backups if p.exists()), None)
    if existing_backup is not None:
        raise ValueError('Backup exists; refusing to overwrite ' + str(existing_backup))
    expected = json.loads(root.findtext('RepairRevision') or '{}')
    stage_node = root.find('RepairNOSRStage')
    stage = json.loads(stage_node.text or '{}') if stage_node is not None else None
    if stage_node is not None and not stage:
        raise ValueError('Missing NOSR staging descriptor')
    proof_node = root.find('LandConstraint')
    proof = json.loads(proof_node.text or '{}') if proof_node is not None else None
    if proof_node is not None:
        started = time.monotonic()
        expires_at = proof.get('expires_at') if isinstance(proof, dict) else None
        if expires_at is not None and (type(expires_at) not in (int, float)
                                       or not math.isfinite(expires_at) or time.time() >= expires_at):
            raise ValueError('Land constraint confirmation expired')
        verify_land_constraint(proof, body, nosr, mask)
        repair_timing('verify_land_inputs', started)
    for key, path in (('mask', mask), ('nosr', nosr)):
        if key in expected and signature(path)[:2] != expected[key][:2]:
            raise ValueError('Queued repair input changed: ' + str(path))
    debug = scene / 'Debug'
    debug.mkdir(exist_ok=True)
    lifetime = ExitStack()
    aliases = []
    local_copy = None
    copy_pool = None
    tuned_candidate = None
    try:
        work = lifetime.enter_context(repair_run_directory(debug, body))
        candidate = work / (body_stem + '_repaired.tif')
        body_identity = pan_identity(body)
        body_sig, nosr_sig, mask_sig = signature(body), signature(nosr), signature(mask)
        mask_identity = pan_identity(mask)
        quality_spec = root.findtext('RepairQuality')
        quality = None
        if quality_spec:
            # The Slurm/local adapter launches this file by absolute path.
            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            from SR_code.variants import repair_quality as sr_quality

            spec = json.loads(quality_spec)
            quality_path = sr_quality.journal_path(config)
            if (spec['version'] != sr_quality.VERSION or spec['baseline'] != body_identity[1:]
                    or quality_path.exists()):
                raise ValueError('Quality job already started or frozen PAN changed; reconcile this job')
            quality = {**spec, 'state': 'inference_started', 'body': str(body)}
            sr_quality.save(quality_path, quality)
        nosr_ctime = nosr.stat().st_ctime_ns
        p, n, m = _open(gdal, body), _open(gdal, nosr), _open(gdal, mask)
        pw, ph = _size(p)
        nw, nh = _size(n)
        if (p.GetMetadata('IMAGE_STRUCTURE') or {}).get('COMPRESSION', 'NONE').upper() != 'NONE':
            raise ValueError('Exact byte-size repair requires an uncompressed body TIFF')
        if p.GetRasterBand(1).DataType != n.GetRasterBand(1).DataType:
            raise ValueError('Body and NOSR sample types differ')
        if not (pw >= nw and ph >= nh and (pw, ph) != (nw, nh)):
            raise ValueError('NOSR must have lower resolution than the current body')
        if _size(m) not in ((pw, ph), (nw, nh)):
            raise ValueError('Mask dimensions match neither body nor NOSR')
        mask_is_body = _size(m) == (pw, ph)
        if proof is not None and (not mask_is_body or m.GetRasterBand(1).DataType != gdal.GDT_Byte):
            raise ValueError('Land constraint requires a byte mask in the PAN pixel grid')
        p = n = m = None
        frozen_source = nosr
        started = time.monotonic()
        if stage:
            source_copy = Path(stage['path'])
            # A Slurm sandbox may contain a separate copy of the same scene.
            frozen_source = Path(stage.get('source_path') or raw_nosr).resolve(strict=True)
            if (source_copy.resolve(strict=True) != source_copy or not source_copy.is_file()
                    or os.path.samefile(str(source_copy), str(nosr))
                    or os.path.samefile(str(source_copy), str(frozen_source))
                    or os.path.samefile(str(source_copy), str(body))
                    or frozen_source.name != nosr.name
                    or stage['source_signature'] != signature(frozen_source)
                    or stage['source_ctime_ns'] != frozen_source.stat().st_ctime_ns
                    or stage['source_signature'][:2] != nosr_sig[:2]
                    or signature(source_copy) != stage['signature'] or stage['signature'][0] != nosr_sig[0]):
                raise ValueError('Staged NOSR or original revision changed')
        else:
            # Direct repair and already queued legacy configs still isolate the original inode.
            local_copy = source_copy = work / 'nosr-input.tif'
            shutil.copyfile(str(nosr), str(source_copy))
            if signature(nosr) != nosr_sig or nosr.stat().st_ctime_ns != nosr_ctime:
                raise ValueError('Original NOSR changed while copying')
        repair_timing('stage_nosr', started, ' method=' + ('staged' if stage else 'copy'))
        copy_sig = signature(source_copy)
        private = work / scene.name
        private.mkdir()
        # Both production names refer to the copy, including across mounts.
        for filename in dict.fromkeys(('PAN.tif', scene.name + '.tif')):
            alias = private / filename
            try:
                os.link(str(source_copy), str(alias))
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                os.symlink(str(source_copy), str(alias))
            aliases.append(alias)
        copy_ctime = source_copy.stat().st_ctime_ns
        meta = scene.name + '_meta.xml'
        shutil.copyfile(str(scene / meta), str(private / meta))
        lr_mask = work / 'mask_lr.tif'
        full_mask = mask
        if proof is not None:
            started = time.monotonic()
            full_mask = work / 'frozen_pan_mask.tif'
            shutil.copyfile(str(mask), str(full_mask))
            verify_land_mask(proof, full_mask)
            repair_timing('freeze_mask', started)
        started = time.monotonic()
        reduce_mask(gdal, full_mask, lr_mask, nw, nh, constrained=proof is not None)
        repair_timing('reduce_mask', started)
        if not mask_is_body:
            started = time.monotonic()
            full_mask = work / 'mask_body.tif'
            ds = gdal.Translate(str(full_mask), str(mask), format='GTiff', width=pw, height=ph,
                                resampleAlg='nearest')
            if ds is None:
                raise ValueError('Cannot map NOSR mask to the body grid')
            ds = None
            repair_timing('expand_publication_mask', started)
        for tag, text in (('DatarootLQ', str(private)), ('MaskPath', str(lr_mask)),
                          ('Suffix', root.findtext('Suffix') or '260318'), ('DeleteOriTifNeeded', 'False')):
            node = root.find(tag)
            if node is None:
                node = ET.SubElement(root, tag)
            node.text = text
        # Repair tags belong to the adapter, not the legacy inference program.
        for tag in ('RepairMode', 'RepairBody', 'RepairNOSR', 'RepairRevision', 'RepairNOSRStage',
                    'RepairBrightnessDN', 'RepairSharpnessPct', 'RepairContrastPct', 'LandConstraint',
                    'RepairQuality'):
            node = root.find(tag)
            if node is not None:
                root.remove(node)
        stage_config = work / 'inference.xml'
        tree.write(str(stage_config), encoding='utf-8', xml_declaration=True)
        copy_pool = ThreadPoolExecutor(max_workers=1)
        pending_candidate = copy_pool.submit(build_pan_candidate, body, body_identity, candidate)
        started = time.monotonic()
        sr_started = started
        try:
            script = Path(sr_script).resolve()
            if not (warm_idle and execute is None
                    and warm_inference(script, stage_config, [pw, ph], warm_idle)):
                with ExitStack() as inference:
                    if warm_idle and execute is None:
                        inference.enter_context(gpu_execution_lease())
                    (execute or subprocess.check_call)([
                        sys.executable, str(Path(__file__).resolve()), '--infer',
                        '--sr-script', str(script), '--pan-size', str(pw), str(ph),
                        '-f', str(stage_config)])
        finally:
            repair_timing('inference_subprocess', started)
        started = time.monotonic()
        # The model wrapper swallows per-tile RuntimeError and keeps the previous
        # tile's result, so an out-of-memory run still exits 0 with a full output.
        # Refuse it here: a stale block must never be published as a repair.
        errors = inference_errors(private)
        if errors:
            raise ValueError('Inference reported errors: ' + '; '.join(errors))
        # Reuse the ordinary verifier before trusting a silent exit(0).
        from verify_sr_run import check_contract
        verdict = check_contract(str(stage_config), 0)
        if not verdict.ok or verdict.skip:
            raise ValueError('Inference produced no verified repair: ' + verdict.reason_text)
        repair_timing('verify_intermediate', started)
        if signature(source_copy) != copy_sig or source_copy.stat().st_ctime_ns != copy_ctime:
            raise ValueError('Staged NOSR changed during inference')
        started = time.monotonic()
        first_mask_at = pending_candidate.result()
        repair_timing('wait_candidate', started)
        if pan_identity(body) != body_identity:
            raise ValueError('PAN changed before composition; nothing published')
        # Read the original in the compositor so GDAL sees its existing sidecars.
        row_dir = os.getenv('SR_REPAIR_ROW_DIR')
        if row_dir is None and os.path.isdir('/DiskArray/tmp/wangrz'):
            row_dir = '/DiskArray/tmp/wangrz/trajectory/repair-rows'
        sample = {} if row_dir else None
        composition = compose(gdal, body, nosr, full_mask, verdict.output, candidate, work,
                               constrained=proof is not None, brightness_dn=brightness_dn,
                               sharpness_pct=sharpness_pct, contrast_pct=contrast_pct,
                               candidate_ready=True, row_sample=sample, **({'quality_pivot': True,
                                   'quality_mask_samples': not quality['regions'],
                                   'verification_pool': copy_pool} if quality is not None else {}))
        publish_candidate = candidate
        if quality is None:
            compensation = composition
        else:
            compensation, verification = composition
            quality['sr_elapsed_seconds'] = round(time.monotonic() - sr_started, 3)
            initial_pivot = compensation['quality_contrast_pivot']

            def recompose(params):
                nonlocal tuned_candidate
                tuned_candidate = work / (body_stem + '_tuned.tif')
                copy_candidate(candidate, tuned_candidate)
                if sample is not None:
                    sample.clear()
                adjusted = compose(gdal, body, nosr, full_mask, verdict.output, tuned_candidate, work,
                                   constrained=proof is not None, brightness_dn=params[0],
                                   sharpness_pct=params[1], contrast_pct=params[2], candidate_ready=True,
                                   quality_pivot=True, row_sample=sample, verified_pivot=initial_pivot)
                return tuned_candidate, adjusted

            passed, assessed_compensation = sr_quality.assess_candidate(
                gdal, quality_path, quality, body, nosr, full_mask, verdict.output,
                candidate, compensation, recompose, verification=verification)
            if not passed:
                raise ValueError("Automatic quality check failed before publication")
            compensation = assessed_compensation
            if tuned_candidate is not None:
                publish_candidate = tuned_candidate
            quality['publication_version'] = 'base_sr' if publish_candidate == candidate else 'tuned'
            sr_quality.save(quality_path, quality)
        started = time.monotonic()
        if (pan_identity(body) != body_identity or pan_identity(mask) != mask_identity
                or [signature(body), signature(nosr), signature(mask)] != [body_sig, nosr_sig, mask_sig]
                or nosr.stat().st_ctime_ns != nosr_ctime or signature(source_copy) != copy_sig):
            raise ValueError('Repair input changed during inference; nothing published')
        if stage and (signature(frozen_source) != stage['source_signature']
                      or frozen_source.stat().st_ctime_ns != stage['source_ctime_ns']):
            raise ValueError('Original NOSR changed during inference; nothing published')
        if proof is not None:
            verify_land_constraint(proof, body, nosr, mask)
            verify_land_mask(proof, full_mask)
        existing_backup = next((p for p in (backup,) + legacy_backups if p.exists()), None)
        if existing_backup is not None:
            raise ValueError('Backup appeared during inference; nothing published: '
                             + str(existing_backup))
        repair_timing('verify_publish_inputs', started)
        mtfc = prepare_mtfc(scene)
        meta_path = scene / meta
        # Reserve backup without overwriting, then atomically replace the body.
        started = time.monotonic()
        os.link(str(body), str(backup))
        try:
            os.replace(str(publish_candidate), str(body))
        except BaseException:
            backup.unlink()
            raise
        repair_timing('publish_pan', started)
        if first_mask_at is not None:
            repair_elapsed('first_mask_to_publish', max(0, time.time() - first_mask_at))
        started = time.monotonic()
        receipt = {'mode': MODE, 'output': str(body), 'backup': str(backup), 'nosr': str(nosr),
                   'output_signature': signature(body), 'backup_signature': body_sig,
                   'nosr_signature': nosr_sig, 'width': pw, 'height': ph,
                   'size_bytes': body_sig[0]}
        receipt['publication_mask'] = {'path': str(mask), 'identity': mask_identity}
        if quality is not None:
            receipt.update(quality_verdict='PASSED' if passed else 'NOT_PASSED',
                           publication_version=quality['publication_version'])
        receipt.update(compensation)
        if proof is not None:
            receipt['land_constraint'] = proof
        target = receipt_path(config)
        temporary = work / 'receipt.json'
        meta_written = False
        try:
            if mtfc is not None:
                original, updated, receipt['mtfc'] = mtfc
                if meta_path.read_bytes() != original:
                    raise ValueError('Scene metadata changed before publication')
                replace_scene_meta(meta_path, updated)
                meta_written = True
            temporary.write_text(json.dumps(receipt), encoding='utf-8')
            os.replace(str(temporary), str(target))
        except BaseException:
            if meta_written:
                replace_scene_meta(meta_path, original)
            os.replace(str(backup), str(body))
            raise
        # The success log is written only after publication and receipt persistence.
        log = debug / (body_stem + '_SRLOG.txt')
        note = ('Repair GPU: ' + gpu_note + '\n') if gpu_note else ''
        log.write_text('Repair from NOSR; mask SR, outside mask unchanged.\n' + note
                       + 'RepairBrightnessDN={repair_brightness_dn} '
                         'clipped_low={brightness_clipped_low} clipped_high={brightness_clipped_high}\n'.format(
                             **compensation)
                       + 'RepairSharpnessPct={repair_sharpness_pct} RepairContrastPct={repair_contrast_pct}\n'.format(
                             **compensation)
                       + 'Run finished.\n', encoding='utf-8')
        repair_timing('write_receipt_and_log', started)
        if sample and 'before' in sample:
            try:
                _save_repair_row(row_dir, body_stem, sample)
            except Exception as exc:
                print('Repair row export skipped:', type(exc).__name__, file=sys.stderr)
        return receipt
    finally:
        # Retain diagnostics and results while releasing private input aliases.
        try:
            if copy_pool is not None:
                copy_pool.shutdown(wait=True)
                for unused in (candidate, tuned_candidate):
                    if unused is None:
                        continue
                    try:
                        unused.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        print('Cannot remove unused PAN candidate: ' + str(exc), file=sys.stderr)
            for path in aliases + ([local_copy] if local_copy else []):
                if path.exists() or path.is_symlink():
                    path.unlink()
        finally:
            lifetime.close()


def repair_model_key(yaml_path, options):
    try:
        weights = options['path']['pretrain_model_G']
        if not weights:
            return None
        yaml_path, weights = Path(yaml_path).resolve(), Path(weights).resolve()
        return (hashlib.sha256(yaml_path.read_bytes()).digest(), str(weights), pan_identity(weights))
    except (KeyError, OSError, TypeError):
        return None


def run_inference(script, config, pan_size, cache=None):
    print('[REPAIR INFER START] {:.6f}'.format(time.time()), flush=True)
    # The production file-size heuristic classifies some valid NOSR
    # inputs as already SRed. Selection is explicit inside this private
    # scene, so bypass that heuristic without editing production util.
    # The application variant runs from the production bundle working directory.
    if script == Path(__file__).resolve().with_name('code_0817_prod_slurm.py') and os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    if str(script.parent) not in sys.path:
        sys.path.insert(0, str(script.parent))
    import utils.util as util
    def select_input(directory, file_type, previous_step):
        name = 'PAN.tif' if previous_step == 'RC' else Path(directory).name + file_type
        path = Path(directory) / name
        if not path.is_file():
            raise ValueError('Missing staged NOSR input: ' + str(path))
        return str(path)
    util.get_l1_pan_tif_rcsc = select_input

    def repair_window_output(path, tl_obj, scale, clip_bounds):
        width = tl_obj['ori_wd'] * scale
        height = tl_obj['ori_ht'] * scale
        if pan_size != [width, height]:
            return None
        from osgeo import gdal

        gdal.UseExceptions()
        return WindowOutput(gdal, path, width, height,
                            tl_obj['wrap_lt'] * scale, tl_obj['wrap_top'] * scale,
                            clip_bounds)

    sys.argv = [str(script), '-f', str(config)]
    runpy.run_path(str(script), run_name='__main__',
                   init_globals={'repair_window_output': repair_window_output,
                               'repair_model_cache': cache, 'repair_model_key': repair_model_key})


def warm_socket_path():
    # A short, private local path avoids Unix socket length limits and keeps
    # the worker scoped to the service account and the selected physical GPU.
    directory = Path('/tmp') / ('sr-warm-%d' % os.getuid())
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Unsafe SR warm socket directory')
    return directory / ('gpu-%d.sock' % int(os.environ['CUDA_VISIBLE_DEVICES']))


@contextmanager
def gpu_execution_lease(endpoint=None):
    cold_fallback = endpoint is None
    with ExitStack() as guard:
        try:
            endpoint = endpoint or warm_socket_path()
            guard.enter_context(pan_cache_lock(endpoint.parent, wait=True,
                                              name=endpoint.with_suffix('.execution').name))
        except (OSError, ValueError):
            if not cold_fallback:
                raise
            # An unusable warm directory does not disable the local executor.
        yield


def warm_inference(script, config, size, idle):
    if b"globals().get('repair_model_cache')" not in script.read_bytes():
        return False
    try:
        endpoint = warm_socket_path()
    except (OSError, ValueError) as exc:
        print('GPU warm startup unavailable; using cold inference: ' + str(exc), flush=True)
        return False
    adapter = Path(__file__).resolve()
    revision = [sys.executable, str(adapter), pan_identity(adapter), str(script), pan_identity(script)]
    request = {'revision': revision, 'config': str(config), 'size': size, 'idle': idle}
    daemon_command = [sys.executable, str(adapter), '--warm-worker', str(idle)]
    deadline = time.monotonic() + 10
    launch = None
    while time.monotonic() < deadline:
        dispatched = False
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(max(0.01, deadline - time.monotonic()))
                try:
                    connection.connect(str(endpoint))
                except (FileNotFoundError, ConnectionRefusedError):
                    if launch is None:
                        launch = subprocess.Popen(daemon_command, stdin=subprocess.DEVNULL,
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                  start_new_session=True)
                        threading.Thread(target=launch.wait, daemon=True).start()
                    time.sleep(0.05)
                    continue
                with connection.makefile('rb') as reply:
                    if reply.readline() != b'ready\n':
                        time.sleep(0.05)
                        continue
                    connection.settimeout(None)
                    # A failed send can still have delivered some or all of
                    # the request. Past this point only an explicit rejection
                    # can authorize another attempt.
                    dispatched = True
                    connection.sendall(json.dumps(request).encode('utf-8') + b'\n')
                    status = reply.readline().strip()
        except OSError as exc:
            if dispatched:
                raise RuntimeError('GPU warm inference outcome is unknown') from exc
            print('GPU warm startup unavailable; using cold inference: ' + str(exc), flush=True)
            return False
        if status == b'restart':
            # The worker has explicitly declined the request before inference.
            launch = None
            time.sleep(0.05)
            continue
        trace = config.with_name('inference-worker.log')
        if trace.is_file():
            with trace.open(encoding='utf-8', errors='replace') as log:
                shutil.copyfileobj(log, sys.stdout)
        if status != b'ok':
            raise RuntimeError('GPU warm inference did not complete successfully')
        return True
    print('GPU warm startup timed out; using cold inference', flush=True)
    return False


def watch_warm_client(connection, done):
    while not done.is_set():
        if select.select([connection], [], [], 0.2)[0]:
            if not done.is_set():
                # The adapter was cancelled or killed. Tear down the CUDA
                # context so the next adapter can start with clean state.
                os._exit(1)
            return


def warm_job(connection, request, cache):
    config = Path(request['config'])
    script = Path(request['revision'][3])
    done = threading.Event()
    watcher = threading.Thread(target=watch_warm_client, args=(connection, done), daemon=True)
    watcher.start()
    outputs = [os.dup(fd) for fd in (1, 2)]
    try:
        with config.with_name('inference-worker.log').open('wb') as log:
            for fd in (1, 2):
                os.dup2(log.fileno(), fd)
            try:
                try:
                    run_inference(script, config, request['size'], cache)
                except SystemExit as exc:
                    if exc.code not in (None, 0):
                        raise
                import torch

                torch.cuda.synchronize()
                torch.cuda.empty_cache()
                print('[REPAIR GPU MEMORY] allocated={} reserved={}'.format(
                    torch.cuda.memory_allocated(), torch.cuda.memory_reserved()), flush=True)
                private = Path(ET.parse(str(config)).getroot().findtext('DatarootLQ'))
                errors = inference_errors(private)
                if errors:
                    print('Inference reported errors: ' + '; '.join(errors), file=sys.stderr)
                return not errors
            except BaseException:
                traceback.print_exc()
                return False
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
    finally:
        for fd, saved in enumerate(outputs, 1):
            os.dup2(saved, fd)
            os.close(saved)
        done.set()
        watcher.join()


def serve_warm_gpu(idle):
    import fcntl

    endpoint = warm_socket_path()
    with endpoint.with_suffix('.lock').open('ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if endpoint.exists():
            endpoint.unlink()
        revision = None
        cache = {}
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(endpoint))
            listener.listen()
            try:
                while True:
                    listener.settimeout(idle)
                    try:
                        connection, _ = listener.accept()
                    except socket.timeout:
                        return
                    with connection:
                        try:
                            connection.settimeout(5)
                            connection.sendall(b'ready\n')
                            with connection.makefile('rb') as incoming:
                                line = incoming.readline(8192)
                            request = json.loads(line.decode('utf-8'))
                            if revision is not None and request['revision'] != revision:
                                connection.sendall(b'restart\n')
                                return
                            revision = request['revision']
                            idle = request['idle']
                            connection.settimeout(None)
                            with gpu_execution_lease(endpoint):
                                ok = warm_job(connection, request, cache)
                            if not ok:
                                try:
                                    connection.sendall(b'failed\n')
                                except OSError:
                                    pass
                                return
                            connection.sendall(b'ok\n')
                        except (OSError, ValueError):
                            continue
            finally:
                endpoint.unlink()


def main():
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-f', '--config', required=True)
    parser.add_argument('--sr-script', required=True)
    parser.add_argument('--infer', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--pan-size', nargs=2, type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.infer:
            run_inference(Path(args.sr_script).resolve(), args.config, args.pan_size)
            return 0
        # Pin the card in the parent, before any CUDA import; the --infer child
        # inherits CUDA_VISIBLE_DEVICES. This deliberately overrides the integer
        # Slurm injects, which points every job at the LLM service's card.
        local_linux = sys.platform.startswith('linux') and os.environ.get('SR_EXECUTOR') == 'local'
        gpu = repair_gpu_index()
        os.environ['CUDA_VISIBLE_DEVICES'] = str(gpu)
        gpu_note = 'card %d (fixed)' % gpu
        print('Repair inference GPU: ' + gpu_note, flush=True)
        warm_idle = 0
        if local_linux:
            warm_idle = int(os.environ.get('SR_GPU_WARM_IDLE_SEC', '0'))
        run(args.config, args.sr_script, gpu_note=gpu_note, warm_idle=max(0, warm_idle))
        return 0
    except Exception as exc:
        print('PAN repair failed: ' + str(exc), file=sys.stderr)
        return 1
    finally:
        if not args.infer:
            repair_timing('adapter_wall', started)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--warm-worker':
        serve_warm_gpu(int(sys.argv[2]))
    elif len(sys.argv) == 4 and sys.argv[1] == '--cleanup-run':
        sys.stdin.buffer.read()
        cleanup_render_inputs(Path(sys.argv[2]), sys.argv[3])
    else:
        sys.exit(main())
