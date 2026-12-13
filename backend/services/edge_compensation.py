"""Local, along-edge DN rollback for inclusive rectangular selections."""
import logging
from dataclasses import dataclass, replace

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from SR_code.variants.repair_samples import VALID, SELECTED


@dataclass(frozen=True)
class Profile:
    version: str = 'rect-v2'
    depth: int = 6
    exterior: int = 8
    span: int = 15
    length: int = 16
    width: int = 3
    noise_floor: float = 2
    max_noise: float = 12
    min_valid: float = .75
    min_support: float = .53
    strong_support: float = .85
    compatible: float = 3
    anomalous: float = 4
    gain: float = 3
    strong_gain: float = 4
    strong_valid: float = .95
    strong_match: float = 1.5
    max_gap: int = 2


PROFILE = Profile()


def reference(values, valid, p):
    # Shift end windows inward, never pad with synthetic observations.
    windows = sliding_window_view(values, p.span, axis=1).transpose(1, 0, 2)
    usable = sliding_window_view(valid, p.span, axis=1).transpose(1, 0, 2)
    rate = usable.mean(axis=(1, 2))
    data = np.where(usable, windows, np.nan)
    data[rate == 0] = 0
    percentile = np.percentile if usable.all() else np.nanpercentile
    lo, q1, median, q3, hi = percentile(data, [10, 25, 50, 75, 90], axis=(1, 2))
    deviations = np.abs(data - median[:, None, None])
    mad = np.nanmedian(deviations, axis=(1, 2))
    sigma = np.maximum(p.noise_floor, 1.4826 * mad)
    # A step parallel to the edge can inflate MAD even with two flat modes.
    sorted_dn = np.sort(data.reshape(len(rate), -1))
    split = np.diff(sorted_dn, axis=1)
    middle = (sorted_dn[:, :-1] >= lo[:, None]) & (sorted_dn[:, 1:] <= hi[:, None])
    separated = np.any(middle & (split > np.maximum(2*p.noise_floor, .8*sigma[:, None])), axis=1)
    # Tolerate a single isolated glint, never a line of outliers.
    outliers = deviations > 6 * sigma[:, None, None]
    stable = (~separated & (rate >= p.min_valid) & (sigma <= 1.5 * p.max_noise)
              & (hi - lo <= 4 * sigma) & (q3 - q1 <= 2.5 * sigma)
              & (outliers.sum(axis=(1, 2)) <= 1))
    index = np.clip(np.arange(values.shape[1]) - p.span // 2, 0, len(rate)-1)
    return [a[index] for a in (median, sigma, stable, rate)]


def detect_overcorrected_edges(before, adjusted, flags, meta, p=PROFILE, *, preclip=None):
    x, y, w, h = meta['region']
    x -= meta['box'][0]
    y -= meta['box'][1]
    levels = np.zeros(before.shape, np.uint8)
    bands, references = [], {}
    for side, start, offset, length, depth in (
        ('top', y, x, w, h), ('bottom', len(before)-y-h, x, w, h),
        ('left', x, y, h, w), ('right', before.shape[1]-x-w, y, h, w)
    ):
        references[side] = 0.
        if start < p.exterior or length < max(p.length, p.span) or depth <= p.depth:
            continue

        def strip(a):
            view = a.T if side in ('left', 'right') else a
            if side in ('bottom', 'right'):
                view = view[::-1]
            return view[start-p.exterior:start+p.depth+1, offset:offset+length]

        raw, bits = strip(before), strip(flags)
        base, sigma, stable, rate = reference(raw[:p.exterior], bits[:p.exterior] & VALID != 0, p)
        stable &= (base > 0) & (base < meta['upper'])
        references[side] = float(stable.mean())
        reliable = stable.copy()
        # Recheck short internal dropouts against a wider sample.
        # Never bridge missing data or extrapolate beyond the ends.
        if preclip is not None and length >= 2*p.span+1 and not stable.all():
            gaps = np.flatnonzero(~stable & (rate >= p.min_valid))
            bridge = np.zeros(length, bool)
            for gap in np.split(gaps, np.flatnonzero(np.diff(gaps) > 1)+1):
                if (0 < len(gap) <= p.max_gap and gap[0] > 0 and gap[-1]+1 < length
                        and stable[gap[0]-1] and stable[gap[-1]+1]):
                    bridge[gap] = True
            if bridge.any():
                center, spread, ok, _ = reference(raw[:p.exterior], bits[:p.exterior] & VALID != 0,
                                                  replace(p, span=2*p.span+1))
                bridge &= ok & (center > 0) & (center < meta['upper']) & (np.abs(center-base) <= spread)
                stable |= bridge
                base[bridge], sigma[bridge] = center[bridge], spread[bridge]
        inner = slice(p.exterior, -1)
        a, b = raw[inner], strip(adjusted)[inner]
        predicted = strip(preclip)[inner] if preclip is not None else b
        old, new = np.abs(a-base), np.abs(predicted-base)
        gain = new-old
        selected = bits[inner] & (VALID | SELECTED) == (VALID | SELECTED)
        eligible = selected & stable & (a != b) & (a > 0) & (a < meta['upper'])
        hit = (eligible & reliable & (sigma <= p.max_noise) & (old <= p.compatible*sigma)
               & (np.abs(b-base) >= old + sigma)
               & (new >= p.anomalous*sigma) & (gain >= p.gain*sigma))
        # A broad matching surface is not evidence of a narrow selection error.
        anchor = ((bits[-1] & SELECTED != 0) & (np.abs(raw[-1]-base) > p.compatible*sigma))
        kernel = np.ones(p.span)
        samples = np.convolve(np.ones(length), kernel, 'same')

        def supported(row):
            return np.convolve(row, kernel, 'same') >= p.min_support*samples

        # A clipped tail may fail the per-pixel test. Only propose it for
        # confirmation inside an independently supported water-like row.
        extra = np.zeros_like(hit)
        links = np.zeros_like(hit)
        if preclip is not None:
            clipped_dn = (b == 0) | (b == meta['upper'])
            matching = eligible & (old <= p.compatible*sigma) & (new > old)
            for i in range(p.depth):
                evidence = matching[i] & (np.abs(predicted[i]-a[i]) >= p.gain*sigma)
                local = supported(evidence) & anchor
                links[i] = evidence & local
                extra[i] = (eligible[i] & clipped_dn[i] & (old[i] <= 5*sigma)
                            & (np.abs(b[i]-base) > old[i]) & local)

        # Follow an 8-connected path from the actual border. A diagonal
        # step accommodates a jagged outline without crossing interior rows.
        # Non-clipped neighbours can support a path to a clipped pixel.
        # They never authorize automatic restoration further inland.
        possible = hit | extra
        connected = np.zeros_like(hit)
        connected[0] = possible[0]
        path = connected[0] | links[0]
        for i in range(1, p.depth):
            previous = hit[i-1]
            adjacent = np.convolve(previous, np.ones(3), 'same') > 0
            # Do not admit a lone interior spot just because the row above
            # is continuous. A zigzag may alternate between adjacent rows.
            repeated = np.convolve(possible[i], np.ones(2*p.max_gap+1), 'same') >= 2
            hit[i] &= repeated
            hit[i] &= adjacent
            reachable = np.convolve(path, np.ones(3), 'same') > 0
            connected[i] = hit[i] | (extra[i] & reachable)
            # Allow a short sideways path around a missing diagonal link.
            for _ in range(p.max_gap):
                neighbours = np.convolve(connected[i], np.ones(3), 'same') > 0
                connected[i] |= extra[i] & neighbours
            path = connected[i] | (links[i] & reachable)
        connected &= supported(connected.any(axis=0))
        # Reject sustained broad surfaces locally, not the whole side.
        broad = supported(connected[p.width:].any(axis=0))
        connected[p.width:] = False
        connected[:, broad] = False
        hit &= connected
        present = connected.any(axis=0)
        positions = np.flatnonzero(present)
        for group in np.split(positions, np.flatnonzero(np.diff(positions) > p.max_gap+1)+1):
            if len(group) < p.length:
                continue
            segment = slice(group[0], group[-1]+1)
            mask = connected[:, segment]
            width = int(np.flatnonzero(mask.any(axis=1))[-1]) + 1
            if anchor[group].mean() < p.min_support:
                continue
            support = len(group)/mask.shape[1]
            score = np.median((gain[:, segment]/sigma[segment])[mask])
            clipped = ((b[:, segment] == 0) | (b[:, segment] == meta['upper']))[mask].mean()
            strong = (hit[:, segment].any(axis=0).mean() >= p.strong_support
                      and rate[group].mean() >= p.strong_valid
                      and anchor[group].mean() >= p.strong_support
                      and np.median((old[:, segment]/sigma[segment])[mask]) <= p.strong_match
                      and score >= p.strong_gain + clipped)
            target = strip(levels)[inner, segment]
            target[mask] = np.maximum(target[mask], 1)
            if strong:
                target[mask & hit[:, segment]] = 2
            bands.append(dict(direction=side, start=int(group[0]), length=mask.shape[1],
                              width=width, support=support, gain=float(np.median(gain[:, segment][mask])),
                              confidence='high' if strong else 'medium'))
    return levels, bands, references


def compensate(before, adjusted, flags, meta, confirm=False, *, preclip=None):
    report = dict(version=PROFILE.version, bands=[], references={}, high=[], medium=[], restored=0)
    try:
        levels, bands, references = detect_overcorrected_edges(before, adjusted, flags, meta, preclip=preclip)
        high, medium = np.flatnonzero(levels == 2), np.flatnonzero(levels == 1)
        restore = levels >= (1 if confirm else 2)
        final = adjusted.copy()
        final[restore] = before[restore]
        report.update(bands=bands, references=references, high=high.tolist(), medium=medium.tolist(),
                      restored=int(restore.sum()))
        return final, report
    except Exception:
        logging.exception('Edge detection failed, retaining adjustment')
        return adjusted, {**report, 'failed': True}
