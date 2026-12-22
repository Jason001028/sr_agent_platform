"""Native PAN operations on a frozen, selected crop only."""

import numpy as np
from scipy.ndimage import convolve, gaussian_filter, correlate1d


def scaled_detail(a, mask, target, scale):
    """Separable integer weights shared with fineTuneDn.ts. Normalize only once."""
    weights = {7: [1, 6, 15, 20, 15, 6, 1],
               15: [1, 4, 10, 22, 43, 70, 92, 102, 92, 70, 43, 22, 10, 4, 1]}[scale]

    def filtered(values):
        tmp = correlate1d(values, weights, axis=1, mode='constant', output=np.float64)
        return correlate1d(tmp, weights, axis=0, mode='constant')[target]

    return a[target].astype(float) - filtered(np.where(mask, a, 0)) / filtered(mask)


def active(p):
    return p.get('gamma', 1) != 1 or p.get('midTexture', 0) or p.get('denoise', 0)


def dog(a, mask, scales=(1.0, 3.0)):
    def blur(sigma):
        weights = gaussian_filter(mask.astype(float), sigma, mode='constant')
        signal = gaussian_filter(np.where(mask, a, 0.0), sigma, mode='constant')
        return signal[mask] / weights[mask]  # center always contributes

    band = blur(scales[0]) - blur(scales[1])
    return band - band.mean()


def bilateral(a, mask, radius=2, space=1.5):
    # Unit variance diagonal Haar residual cancels ramps and horizontal edges.
    valid = mask[:-1, :-1] & mask[1:, :-1] & mask[:-1, 1:] & mask[1:, 1:]
    residual = np.diff(np.diff(a, axis=0), axis=1)[valid] / 2
    if not residual.size:
        # A one-pixel strip has no complete 2x2 cell.
        residual = np.concatenate(
            [np.diff(a, axis=0)[mask[1:] & mask[:-1]], np.diff(a, axis=1)[mask[:, 1:] & mask[:, :-1]]]
        ) / np.sqrt(2)
        if not residual.size:
            return np.zeros(mask.sum())
    sigma = 3 * 1.4826 * np.median(np.abs(residual - np.median(residual)))
    if sigma == 0:
        return np.zeros(mask.sum())
    total = np.ones_like(a)
    delta = np.zeros_like(a)
    h, w = a.shape
    # Each pair supplies both pixels.
    for y in range(min(radius + 1, h)):
        for x in range(-radius if y else 1, radius + 1):
            if abs(x) >= w:
                continue
            i = np.s_[: h - y, max(0, -x) : w - max(0, x)]
            j = np.s_[y:, max(0, x) : w - max(0, -x)]
            d = a[j] - a[i]
            weight = np.exp(-0.5 * ((d / sigma) ** 2 + (x * x + y * y) / space**2))
            weight *= mask[i] & mask[j]
            total[i] += weight
            total[j] += weight
            d *= weight
            delta[i] += d
            delta[j] -= d
    return delta[mask] / total[mask]


def curve(values, bounds, gamma, anchor=True):
    lo, hi = bounds
    if hi <= lo or gamma == 1:
        return values
    x = np.clip((values - lo) / (hi - lo), 0.0, 1.0)
    out = values + (hi - lo) * (x**gamma - x)
    if anchor:
        out += np.median(values) - np.median(out)
    return out


def detail(a, mask):
    cross = [[0, 1, 0], [1, 0, 1], [0, 1, 0]]
    count = convolve(mask.astype(float), cross, mode='constant')[mask]
    sums = convolve(np.where(mask, a, 0.0), cross, mode='constant')[mask]
    return (a[mask] * count - sums) / np.maximum(1, count)


def transform(pixels, target, p, cache=None):
    """Cache one immutable (dependency key, result) per stage of one frozen crop."""

    def stage(name, key, compute):
        entry = cache.get(name) if cache is not None else None
        if entry is not None and entry[0] == key:
            return entry[1]
        result = compute()
        if cache is not None:
            cache[name] = key, result
        return result

    rows, cols = [np.flatnonzero(target.any(axis=k)) for k in (1, 0)]
    crop = np.s_[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    mask = target[crop]
    a = pixels[crop].astype(float)
    noise, g, m = p.get('denoise', 0), p.get('gamma', 1), p.get('midTexture', 0)
    if g != 1:
        bounds = stage('bounds', (), lambda: np.percentile(a[mask], [2, 98]))
    if noise:
        a[mask] += noise / 100 * stage('noise', (), lambda: bilateral(a, mask))
    if g != 1:
        a[mask] = stage('gamma', (noise, g), lambda: curve(a[mask], bounds, g))
    if m:
        a[mask] += m / 100 * stage('band', (noise, g), lambda: dog(a, mask))
    scale = p.get('sharpScale', 3)
    high = stage('detail', (noise, g, m, scale),
                 lambda: detail(a, mask) if scale == 3 else scaled_detail(a, mask, mask, scale)) if p['sharpness'] else None
    return a[mask], high
