"""Sparse directional PAN seam detection. Coordinates are window-local, half open."""
import numpy as np


def mad(a, axis=None):
    return 1.4826 * np.median(np.abs(a - np.median(a, axis=axis, keepdims=True)), axis=axis)


def runs(mask):
    rows, cols = np.nonzero(mask)
    cuts = np.flatnonzero((np.diff(rows) != 0) | (np.diff(cols) > 5)) + 1
    for ids in np.split(np.arange(len(rows)), cuts):
        if len(ids) >= 10:
            yield rows[ids[0]], cols[ids]


def detect(pixels, valid, box, direction='auto', sensitivity=50, width=8,
           upper=65535, original=None):
    x, y, w, h = box
    image = pixels.astype(np.float32)
    restored = image.copy()
    predicted = image.copy()
    bands = []
    segments = [[], []]
    for vertical in (False, True):
        if direction == ('horizontal' if vertical else 'vertical'):
            continue
        a, ok, out, target = [(p.T if vertical else p) for p in (image, valid, restored, predicted)]
        old = original.T if vertical and original is not None else original
        left, top, length, depth = (y, x, h, w) if vertical else box
        # Virtual boundaries in the surrounding water estimate ordinary DN steps.
        area = np.s_[max(0, top-24):top+depth+24, left:left+length]
        grad = np.diff(a[area], axis=0)
        good = ok[area]
        steps = grad[good[1:] & good[:-1]]
        if not steps.size:
            continue
        noise = max(1., mad(steps)/np.sqrt(2))
        threshold = max(3., noise*(5.2-.04*sensitivity))
        lo, end = max(top, 5), min(top+depth, len(a)-5)
        if end <= lo:
            continue
        edges = np.diff(a[lo-1:end+1, left:left+length], axis=0)
        for size in range(1, min(width, end-lo)+1):
            first, last = edges[:-size], edges[size:]
            pairs = (first*last < 0) & (np.minimum(abs(first), abs(last)) > threshold*.55)
            for row, columns in runs(pairs):
                if len(columns) < max(10, size*3) or len(columns) < .65*np.ptp(columns):
                    continue
                r, c = lo+row, left+columns
                core = np.s_[r:r+size, c]
                ref = np.r_[r-5:r, r+size:r+size+5]
                usable = ok[r-5:r+size+5, c].all(0) & (out[core] == a[core]).all(0)
                if usable.sum() < 10:
                    continue
                c = c[usable]
                sides = a[ref[:, None], c]
                low, high = np.median(sides[:5], 0), np.median(sides[5:], 0)
                t = (np.arange(size)[:, None]+3)/(size+5)
                estimate = low + t*(high-low)
                values = a[r:r+size, c]
                residual = values-estimate
                delta = np.median(residual)
                spread = max(noise, np.median(mad(sides[:5], 0)), np.median(mad(sides[5:], 0)))
                # Compare the near profile against virtual edges farther from the seam.
                if r >= 16 and r+size+16 <= len(a):
                    far = np.r_[r-16:r-8, r+size+8:r+size+16]
                    sample = a[far[:, None], c]
                    usable = ok[far[:, None], c].all(0)
                    if usable.any():
                        variation = np.diff(sample[:, usable].reshape(2, 8, -1), axis=1)
                        spread = max(spread, min(noise*2, mad(variation)/np.sqrt(2)))
                if abs(delta) < max(threshold, spread*(4-.03*sensitivity)):
                    continue
                # Reject steps, mixed signs, and textured objects crossing the seam.
                keep = (np.sign(delta)*residual > max(threshold*.45, abs(delta)*.4)).all(0)
                keep &= (abs(residual-delta) < max(4*spread, .42*abs(delta))).all(0)
                keep &= abs(high-low) < max(6*spread, abs(delta)*.8)
                if keep.sum() < max(10, .65*len(columns)):
                    continue
                c, values, estimate = c[keep], values[:, keep], estimate[:, keep]
                # Protect through-going bright roads in auto mode. A manual direction overrides this.
                if (direction == 'auto' and delta > 0 and not np.all(values >= upper)
                        and left >= 8 and left+length+8 <= a.shape[1]):
                    ext = np.r_[left-8:left, left+length:left+length+8]
                    outside = a[r:r+size, ext].mean(0)-(a[r-1, ext]+a[r+size, ext])/2
                    if np.count_nonzero(outside*np.sign(delta) > abs(delta)*.6) >= 14:
                        continue
                methods = []
                for ids in np.array_split(np.arange(len(c)), max(1, len(c)//24)):
                    j = c[ids]
                    index = np.s_[r:r+size, j]
                    v, normal = values[:, ids], estimate[:, ids]
                    before, after = a[r-1, j], a[r+size, j]
                    # Interpolate between the two 5-pixel median references.
                    # Immediate neighbours only measure the actual boundary jump.
                    choices = {'interpolate': normal}
                    if not np.any((v == 0) | (v >= upper)):
                        choices['offset'] = v - np.median(v-normal)
                    if old is not None:
                        prior = old[index].astype(float)
                        if np.all(abs(prior-normal) < np.maximum(5*spread, abs(v-normal)*.45)):
                            choices['original'] = prior

                    def loss(p):
                        err = abs(p-normal)
                        jump = (abs(p[0]-before)+abs(p[-1]-after)).mean()/2
                        texture = abs(np.diff(p, axis=1)-np.diff(v, axis=1)).mean()
                        # Penalize a new reverse seam even if the mean residual is small.
                        reverse = np.maximum(0, (normal-p)*np.sign(delta)-3*spread).mean()
                        return err.mean()+.3*err.max()+.35*jump+.85*texture+reverse

                    costs = {k: loss(p) for k, p in choices.items()}
                    best = min(costs.values())
                    if best >= loss(v)*.85:
                        continue
                    # The interpolant matches the scoring reference exactly.
                    # Allow natural texture variation in the offset candidate.
                    method = next(k for k in ('original', 'offset', 'interpolate')
                                  if k in costs and costs[k] <= best+(3 if k == 'offset' else 1.5)*spread)
                    out[index] = np.clip(np.rint(choices[method]), 0, upper)
                    target[index] = normal
                    methods.append(method)
                if methods:
                    bands.append((int(size), methods))
                    segments[vertical].append((r, size, c[0], c[-1], delta, spread))
    # At a corner or crossing both profiles can be contaminated. Only bridge
    # confirmed perpendicular runs with compatible signed offsets.
    for row, rh, left, right, dy, sy in segments[0]:
        for col, cw, top, bottom, dx, sx in segments[1]:
            if not (left-cw <= col <= right+1 and top-rh <= row <= bottom+1):
                continue
            if dx*dy <= 0 or abs(dx-dy) > max(sx, sy)*3:
                continue
            if not (x <= col and col+cw <= x+w and y <= row and row+rh <= y+h):
                continue
            iy = np.r_[row-2:row, row+rh:row+rh+2]
            ix = np.r_[col-2:col, col+cw:col+cw+2]
            corners = np.ix_(iy, ix)
            if not valid[corners].all():
                continue
            level = np.median(image[corners])
            region = np.s_[row:row+rh, col:col+cw]
            v = image[region]
            delta = (dx+dy)/2
            keep = valid[region] & (restored[region] == v) & (abs(v-level-delta) < min(abs(delta)*.4, 5*max(sx, sy)))
            restored[region][keep] = np.clip(np.rint(v[keep]-delta), 0, upper)
            predicted[region][keep] = level
    return restored, predicted, bands


def texture_fill(pixels, valid, box, detection, stamps, include_detected, upper):
    """Replace low frequency seams and borrow attenuated texture from clean PAN.

    Coordinates are crop-local. Each preview starts from the frozen input.
    """
    from scipy.ndimage import (binary_closing, binary_dilation, distance_transform_edt,
                               gaussian_filter)

    x, y, w, h = box
    region = np.s_[y:y+h, x:x+w]
    selected = np.zeros_like(valid)
    bands = detection[2] if include_detected else []
    if include_detected:
        hits = detection[0] != pixels
        # Bridge short gaps along either direction, then cover residual edges.
        hits = hits | binary_closing(hits, np.ones((1, 7))) | binary_closing(hits, np.ones((7, 1)))
        selected[region] = binary_dilation(hits, iterations=2)[region]
    for cx, cy, radius in stamps:
        if not (0 <= cx < pixels.shape[1] and 0 <= cy < pixels.shape[0] and 1 <= radius <= 48):
            raise ValueError('笔刷坐标或半径超出范围')
        l, r = max(x, cx-radius), min(x+w, cx+radius+1)
        t, b = max(y, cy-radius), min(y+h, cy+radius+1)
        if r <= l or b <= t:
            continue
        yy, xx = np.ogrid[t:b, l:r]
        selected[t:b, l:r] |= (xx-cx)**2 + (yy-cy)**2 <= radius**2
    selected &= valid
    restored = pixels.astype(np.float32)
    if not selected.any():
        return restored, restored, bands
    # Keep the distance transform and large-kernel work local to the strokes.
    # Four sigma of the widest kernel is the full Gaussian filter support.
    rows = np.flatnonzero(selected.any(axis=1))
    cols = np.flatnonzero(selected.any(axis=0))
    crop = np.s_[max(0, rows[0]-96):rows[-1]+97, max(0, cols[0]-96):cols[-1]+97]
    selected = selected[crop]
    valid = valid[crop]
    src = restored[crop]
    # Never use a painted pixel or NoData as a donor. Normalize the Gaussian
    # against available pixels so missing samples cannot darken the fill.
    donor = valid & ~selected
    if not donor.any():
        raise ValueError('周围缺少有效参考，请缩小笔刷范围')
    def background(sigma):
        weight = gaussian_filter(donor.astype(np.float32), sigma, mode='constant')
        total = gaussian_filter(np.where(donor, src, 0), sigma, mode='constant')
        return total / np.maximum(weight, 1e-7), weight

    low, support = background(2)
    target = low.copy()
    for sigma in (5, 12, 24):
        missing = selected & (support < .08)
        if not missing.any():
            break
        broader, weight = background(sigma)
        target[missing] = broader[missing]
        support[missing] = weight[missing]
    if np.any(selected & (support < .01)):
        raise ValueError('平滑范围过宽，缺少邻域纹理，请缩小笔刷范围')
    # Reflect across the nearest clean boundary. Fall back to its first
    # valid pixel where reflection would sample a hole or another stroke.
    nearest = distance_transform_edt(~donor, return_distances=False, return_indices=True)
    yy, xx = np.nonzero(selected)
    ny, nx = nearest[:, yy, xx]
    ry = np.clip(2*ny-yy, 0, src.shape[0]-1)
    rx = np.clip(2*nx-xx, 0, src.shape[1]-1)
    ok = donor[ry, rx]
    ry, rx = np.where(ok, ry, ny), np.where(ok, rx, nx)
    texture = src[ry, rx] - low[ry, rx]
    # Taper on the inside only. Narrow strokes retain enough opacity to
    # remove a one-pixel stripe, without spilling beyond the user's ROI.
    opacity = np.minimum(1., .55 + .9*gaussian_filter(selected.astype(np.float32), 1)[selected])
    fill = target[selected] + .55*texture
    src[selected] += opacity*(np.clip(fill, 0, upper)-src[selected])
    predicted = pixels.astype(np.float32)
    predicted[crop] = target
    return restored, predicted, bands


def blend(pixels, detection, strength, nodata):
    restored, target, bands = detection
    result = np.rint(pixels+(restored-pixels)*(strength/100)).astype(pixels.dtype)
    if nodata is not None:
        result[result == nodata] = pixels[result == nodata]
    mask = result != pixels
    def error(data):
        return float(abs(data[mask]-target[mask]).mean()) if mask.any() else 0.
    return result, dict(count=len(bands), width=max((s for s, _ in bands), default=0),
                        before=error(pixels), after=error(result), changed=int(mask.sum()))
