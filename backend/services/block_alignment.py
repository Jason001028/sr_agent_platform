"""Native PAN edge alignment and independent three-side brightness checks."""
import time

import numpy as np

from backend.services import block_tuning as bt, fine_tune as ft

LIMIT = 10


def faces(sample, neighbors):
    pixels, flags, meta = sample
    x, y, w, h = meta['region']
    x -= meta['box'][0]
    y -= meta['box'][1]
    valid = bt.exclude_neighbors(flags, meta, neighbors)
    # Rows run from exterior to interior. Row zero of the interior is the
    # first selected pixel. Avoid corners that may themselves be misaligned.
    for name, a, ok, j, i, length in (
        ('上', pixels, valid, y, x, w),
        ('下', pixels[::-1], valid[::-1], len(pixels)-y-h, x, w),
        ('左', pixels.T, valid.T, x, y, h),
        ('右', pixels.T[::-1], valid.T[::-1], pixels.shape[1]-x-w, y, h),
    ):
        pad = min(LIMIT, length//4)
        cols = np.linspace(i+pad, i+length-pad-1, min(513, length-2*pad), dtype=int)
        yield name, a, ok, j, cols


def locate(sample, neighbors):
    pixels, flags, meta = sample
    x, y, w, h = meta['region']
    if not meta.get('rectangle') or min(w, h) < 12:
        return
    offsets = {}
    for name, a, ok, j, cols in faces(sample, neighbors):
        candidates = []
        for shift in range(-LIMIT, LIMIT+1):
            k = j + shift
            if k < 4 or k+4 > len(a):
                continue
            good = ok[k-4:k+4, cols].all(axis=0)
            if good.mean() < .7:
                continue
            band = a[k-4:k+4, cols[good]].astype(float)
            grad = np.diff(band, axis=0)
            step = np.median(grad[3])
            noise = np.median(np.abs(grad[[0,1,2,4,5,6]]))
            plateau = np.median(band[4:], axis=0) - np.median(band[:4], axis=0)
            if abs(step) >= max(5, 3*noise) and np.mean((grad[3]/step > .35) & (plateau/step > .55)) >= .7:
                candidates.append((abs(step), shift, step))
            elif shift >= 0 and len(plateau) >= 32 and abs(step) >= max(5, 5*noise/np.sqrt(len(plateau))):
                # Texture can hide a coherent step in individual transects.
                # Only pool evidence for the drawn edge or an inward move.
                sections = np.array_split(np.stack((grad[3], plateau)), 5, axis=1)
                votes = [np.all(np.median(part, axis=1)/step > .35) for part in sections]
                if sum(votes) >= 4:
                    candidates.append((abs(step), shift, step))
        candidates.sort(reverse=True)
        # Two adjacent, same-sign steps can be a single anti-aliased edge.
        # Only resolve the pair inside the drawn rectangle. At exactly half
        # contrast retain the transition pixel, as in rectangle selection.
        if len(candidates) >= 2:
            first, second = candidates[:2]
            if (min(first[1], second[1]) >= 0 and abs(first[1]-second[1]) == 1
                    and first[2]*second[2] > 0 and second[0] >= .6*first[0]
                    and (len(candidates) == 2 or candidates[2][0] < .6*first[0])):
                offsets[name] = first if first[0] > second[0] else second
                continue
        if candidates and (len(candidates) == 1 or candidates[1][0] < .6*candidates[0][0]):
            offsets[name] = candidates[0]
    if len(offsets) < 3 or len({np.sign(v[2]) for v in offsets.values()}) != 1:
        return
    # Positive distances in the UI always mean outward.
    shifts = {name: -v[1] for name, v in offsets.items() if v[1]}
    if not shifts:
        return
    l, t = x-shifts.get('左', 0), y-shifts.get('上', 0)
    r, b = x+w-1+shifts.get('右', 0), y+h-1+shifts.get('下', 0)
    if min(r-l+1, b-t+1) < 12 or (r-l+1)*(b-t+1) > ft.MAX_BLOCK_PIXELS:
        return
    ox, oy = meta['box'][:2]
    if any(d > 0 for d in shifts.values()):
        valid = bt.exclude_neighbors(flags, meta, neighbors)
        # Existing holes remain unselected in the re-opened native window.
        valid[y-oy:y-oy+h, x-ox:x-ox+w] = True
        if not valid[t-oy:b-oy+1, l-ox:r-ox+1].all():
            return
    return dict(center=((l+r)//2, (t+b)//2), polygon=[(l,t),(r,t),(r,b),(l,b)], shifts=shifts)


def suggest(sample, current, smart, neighbors, checkpoint):
    start = time.perf_counter()
    pixels, flags, meta = sample
    if not meta.get('rectangle') or min(meta['region'][2:]) < 12:
        return bt.suggest(sample, current, smart, neighbors, checkpoint)
    refs = {}
    directions = {}
    for name, a, ok, j, cols in faces(sample, neighbors):
        checkpoint()
        if j < 10 or len(a)-j < 10:
            continue
        good = ok[j-10:j+10, cols].all(axis=0)
        if good.mean() < .65 or good.sum() < 6:
            continue
        cols = cols[good]
        band = a[j-10:j+10, cols].astype(float)
        outer, inner = band[:8], band[12:]
        delta = np.median(outer, axis=0) - np.median(inner, axis=0)
        bias = float(np.median(delta[::2]))
        noise = np.median(np.abs(np.diff(outer, axis=0)))
        seam = np.median(band[9]-band[10])
        if abs(bias) > max(6, 2*noise) and abs(seam) < .35*abs(bias):
            continue
        if np.ptp(np.median(outer, axis=1)) > max(12, 4*noise):
            continue
        directions[name] = round(bias, 2)
        refs[name] = (cols, delta)

    selected = (flags & ft.SELECTED) != 0

    def finish(message, params=None):
        return dict(recommended=params or current, improved=params is not None, message=message,
                    directions=directions, windows=len(refs), sample_pixels=int(selected.sum()),
                    optimize_ms=round((time.perf_counter()-start)*1000, 2))

    if len(refs) < 3:
        return finish(f'参考不足，可靠参考仅 {len(refs)} 侧，至少需要三侧，请核对边界。')
    if len(refs) == 4:
        result = bt.suggest(sample, current, smart, neighbors, checkpoint)
        if result['message'] != bt.INSUFFICIENT:
            result['directions'] = directions
            return result

    # Each direction has one vote. Reserve alternating transects for validation.
    bias = round(float(np.median(list(directions.values()))))
    if any(abs(v-bias) > max(6, .25*abs(bias)) for v in directions.values()):
        return finish(bt.MIXED)
    if abs(bias) < 4 or abs(current['brightness']-bias) <= 1:
        return finish(bt.NORMAL)
    params = dict(current, brightness=bias)
    raw = pixels[selected]
    if np.mean((raw == 0) | (raw == meta['upper'])) > .12:
        return finish(bt.CLIPPED)
    pre = np.empty_like(pixels, dtype=np.float32)
    out = ft.adjust(*sample, params, check_nodata=False, preclip=pre)
    if smart:
        clean = flags.copy()
        clean[~bt.exclude_neighbors(flags, meta, neighbors)] = 0
        out, _ = ft.compensate(pixels, out, clean, meta, False, preclip=pre)
    rounded = np.rint(pre[selected])
    if np.any((rounded < 0) | (rounded > meta['upper'])):
        return finish(bt.CLIPPED)
    if meta['nodata'] is not None and np.any(out[selected] == meta['nodata']):
        return finish('建议会产生 NoData，请手动调整。')
    for name, a, _, j, _ in faces((out, flags, meta), neighbors):
        checkpoint()
        if name not in refs:
            continue
        cols, delta = refs[name]
        held = a[j-10:j+10, cols[1::2]].astype(float)
        remaining = np.median(held[:8], axis=0)-np.median(held[12:], axis=0)
        if (np.median(abs(remaining)) > .6*np.median(abs(delta[1::2]))
                or np.mean(abs(remaining) > abs(delta[1::2])+2) > .15
                or abs(np.median(held[9]-held[10])) > max(6, .5*abs(bias))):
            return finish(bt.MIXED)
    return finish(f'{len(refs)} 侧参考，亮度 {bias:+d} DN，保留对比度和锐度。', params)
