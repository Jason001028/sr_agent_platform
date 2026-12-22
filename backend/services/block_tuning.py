"""PAN-only radiometric matching across a rectangular selection."""
import time
import warnings
from functools import partial

import numpy as np

from backend.services import fine_tune as ft

ZERO = dict(brightness=0, sharpness=0, contrast=0)
INSUFFICIENT = '周围有效样本不足，请检查修复区域。'
MIXED = '选区内亮度偏差不一致，建议分块调整。'
NORMAL = '当前区域与周围亮度接近，无需进一步调整。'
CLIPPED = '部分区域存在亮度截断，可能无法完整恢复纹理。'


def exclude_neighbors(flags, meta, neighbors):
    valid = (flags & ft.VALID) != 0
    x, y, w, h = meta['box']
    for poly in neighbors:
        if len(poly) < 3:
            continue
        xs, ys = zip(*poly)
        if max(xs) >= x and min(xs) < x+w and max(ys) >= y and min(ys) < y+h:
            valid[ft.polygon_pixels(meta['box'], poly)] = False
    return valid | ((flags & ft.SELECTED) != 0)


def intercept(rows):
    # Row medians suppress isolated peaks. Fit at the half-pixel boundary.
    t = np.arange(len(rows), dtype=float) + .5
    keep = np.isfinite(rows) & (t > 2)
    if keep.sum() < 4:
        return np.nan, np.nan
    x, y = t[keep], rows[keep]
    dx = x - x.mean()
    slope = dx @ (y - y.mean()) / (dx @ dx)
    a = np.median(y - slope*x)
    return a, np.median(abs(y - a - slope*x))


def texture(a):
    # Remove local trend before measuring spread and relative high frequencies.
    h, w = a.shape
    if min(h, w) < 5 or np.isfinite(a).mean() < .8:
        return np.zeros(4)
    a = np.where(np.isfinite(a), a, np.nanmedian(a))
    m = a[1:-1, 1:-1]
    detail = m - (a[:-2, 1:-1]+a[2:, 1:-1]+a[1:-1, :-2]+a[1:-1, 2:])*.25
    smooth = (a[:-2, :-2]+a[2:, :-2]+a[:-2, 2:]+a[2:, 2:]+m)/5
    spread = np.subtract(*np.percentile(m - np.median(m, axis=1, keepdims=True), [90, 10]))
    return np.array([spread, np.median(abs(detail)), np.std(np.diff(smooth, axis=1)),
                     np.percentile(abs(detail), 99.5)])


def profile(out, inside):
    ext, core = np.nanmedian(out, axis=1), np.nanmedian(inside[:16], axis=1)
    jumps, residuals, noise = [], [], []
    for width in (8, 12, 16):
        a, r = intercept(ext[:width])
        b, s = intercept(core[:width])
        if np.isfinite(a+b):
            jumps.append(a-b)
            residuals.append(r+s)
        for k in (24, 48, 76):
            if k+width <= len(ext):
                left, _ = intercept(ext[k-width:k][::-1])
                right, _ = intercept(ext[k:k+width])
                if np.isfinite(left+right):
                    noise.append(abs(left-right))
    if not jumps or not np.isfinite(np.r_[ext[:5], core[:5]]).all():
        return None
    near = np.r_[ext[:5][::-1], core[:5]]
    diff = np.diff(near)
    pos = int(np.argmax(np.nan_to_num(abs(diff)))) - 4
    strength = float(np.nan_to_num(diff[pos+4]))
    return dict(jump=float(np.median(jumps)), fit=float(np.median(residuals)),
                noise=noise, offset=pos, strength=strength, rows=near)


def strips(data, meta, *, main_count=None):
    x, y, w, h = meta['region']
    x -= meta['box'][0]
    y -= meta['box'][1]
    for vertical in (w < h, w >= h):
        a, i, j, length, depth = (data.T, y, x, h, w) if vertical else (data, x, y, w, h)
        count = max(2, round(length / 72))
        if main_count and vertical == (w < h):
            count = main_count
        # The short ends of a strip are auxiliary checks, not extra training data.
        bounds = np.linspace(i+2, i+length-2, count+1, dtype=int)
        for index, (l, r) in enumerate(zip(bounds, bounds[1:])):
            band = a[:, l:r]
            yield vertical, index, band[j:j+depth], (band[:j][::-1][:96], band[j+depth:][:96])


def analyze(data, meta, checkpoint, split=strips):
    segments = []
    for vertical, index, core, sides in split(data, meta):
        checkpoint()
        if min(core.shape) < 5:
            continue
        faces = [profile(out, inner) for out, inner in zip(sides, (core, core[::-1]))]
        if not all(faces) or np.isfinite(core).mean() < .5:
            continue
        if not np.isfinite(core[2:-2]).any():
            continue
        mid = np.nanmedian(core[2:-2])
        scales = []
        for width in (8, 16, 32, 64, 94):
            bands = [v[2:2+width] for v in sides]
            if any(len(v) < width or np.isfinite(v).mean() < .6 for v in bands):
                continue
            scales.append(float(np.mean([np.nanmedian(v) for v in bands])-mid))
        if not scales:
            continue
        jumps = [f['jump'] for f in faces]
        primary = vertical == (meta['region'][2] < meta['region'][3])
        ext = np.mean([texture(v[2:34]) for v in sides], axis=0) if primary else None
        segments.append(dict(vertical=vertical, index=index, faces=faces, mid=mid,
                             jump=np.mean(jumps), scales=scales, outer=np.median(scales),
                             spread=np.ptp(scales), ext=ext, inner=texture(core[2:-2]) if primary else None))
    return segments


def suggest(sample, current, smart=False, neighbors=(), checkpoint=lambda: None):
    return _suggest(sample, current, smart, neighbors, checkpoint)


def _suggest(sample, current, smart=False, neighbors=(), checkpoint=lambda: None, *,
             sequential=None, fine=True, legacy=None):
    from backend.services.block_spectrum import optimize
    start = time.perf_counter()
    pixels, flags, meta = sample
    selected = (flags & ft.SELECTED) != 0
    stats = {}
    segments = []

    def finish(message, best=None):
        return dict(recommended=best or current, improved=best is not None, message=message,
                    sample_pixels=int(selected.sum()), windows=len(segments), quality=stats,
                    optimize_ms=round((time.perf_counter()-start)*1000, 2))

    if not meta.get('rectangle'):
        return finish('一键调参需要完整矩形，请用矩形工具重新框选。')
    w, h = meta['region'][2:]
    if min(w, h) < 12:
        return finish('一键调参要求矩形宽和高均至少为 12 像素。')
    valid = exclude_neighbors(flags, meta, neighbors)
    data = np.where(valid, pixels, np.nan)
    edge_flags = flags.copy()
    edge_flags[~valid] = 0
    split = strips
    original_checks = []
    n = max(2, round(max(w, h)/72))
    with warnings.catch_warnings():
        warnings.filterwarnings('ignore', message='All-NaN slice encountered')
        segments = analyze(data, meta, checkpoint)
        main = [s for s in segments if s['vertical'] == (w < h)]
        # Pool nearby samples once for localized gaps. Still require both
        # faces on every strip and use the same partition through validation.
        if n >= 3 and 0 < n - len(main) <= max(1, n // 4):
            stats['initial_coverage'] = len(main)/n
            original_checks = main
            n = (n + 1) // 2
            split = partial(strips, main_count=n)
            segments = analyze(data, meta, checkpoint, split)
            main = [s for s in segments if s['vertical'] == (w < h)]
    stats['coverage'] = len(main)/n
    if len(main) != n:
        return finish(INSUFFICIENT)
    train = [s for s in main if s['index'] % 3 != 1]
    test = [s for s in main if s['index'] % 3 == 1]
    if not train or not test:
        return finish(INSUFFICIENT)
    virtual = [v for s in train for f in s['faces'] for v in f['noise']]
    rough = np.median([f['fit'] for s in train for f in s['faces']])
    noise = max(1., rough, np.median(virtual) if virtual else 0.)
    tol = max(2., 2.4*noise)
    for s in segments + original_checks:
        # A periodic step on only one face biases the intercept. Prefer a stable
        # surround when the two faces disagree, never a scale-dependent hump.
        gap = abs(s['faces'][0]['jump']-s['faces'][1]['jump'])
        stable = len(s['scales']) >= 3 and s['spread'] < tol
        prefer_outer = stable and (s['spread'] < tol/2 or gap > 3*tol or abs(s['outer']-s['jump']) < tol)
        s['target'] = s['outer'] if prefer_outer else s['jump']
    base = np.array([s['target'] for s in main])
    b = float(np.median([s['target'] for s in train]))
    stats.update(before=base.tolist(), tolerance=float(tol), noise=float(noise), fit_mad=float(np.median(abs(base-b))),
                 segments=[dict(jump=float(s['jump']), outer=s['scales'], target=float(s['target']),
                                offsets=[f['offset'] for f in s['faces']], vertical=s['vertical'],
                                index=s['index']) for s in segments],
                 sample_ms=round((time.perf_counter()-start)*1000, 2))
    raw = pixels[selected]
    saturated = np.mean((raw == meta['upper']) | (raw == 0))
    if saturated > .12:
        return finish(CLIPPED)
    active = abs(b) > tol
    if not active:
        b = 0.
    # Check both faces, including short ends and segments excluded from fitting.
    for s in segments + original_checks:
        if s['vertical'] == (w < h) and abs(s['faces'][0]['jump']-s['faces'][1]['jump']) > max(7*tol, .6*abs(b)):
            return finish(MIXED)
        if abs(s['target']-b) > max(3*tol, .45*abs(b)):
            return finish(MIXED)
        for f in s['faces']:
            if active and (s['vertical'] == (w < h) or max(w,h) < 2*min(w,h)) and abs(f['jump']-b) > max(4*tol, .7*abs(b)):
                return finish(MIXED)
            if active and f['offset'] and -f['strength']*np.sign(b) > max(3*tol, .55*abs(b)):
                return finish('边界与亮度跳变位置不一致，请核对选区。')
    stats['estimate'] = b
    train_ids = [s['index'] for s in train]
    test_ids = [s['index'] for s in test]
    outside = np.array([s['ext'] for s in main])
    original = np.array([s['inner'] for s in main])
    stats['candidates'] = []

    # Opposing short ends cancel a linear trend along a stripe. Only use
    # this higher precision mean when it agrees with the robust segment fit.
    end_bias = None
    if active and fine and not sequential and not legacy and max(w,h)>=2*min(w,h):
        x,y = (meta['region'][i]-meta['box'][i] for i in (0,1))
        a,i,j,length,depth = (data,x,y,w,h) if w>=h else (data.T,y,x,h,w)
        band = a[j:j+depth]
        width = min(96, i, a.shape[1]-i-length, length//3)
        if width >= 8:
            ends = np.concatenate((band[:,i:i+width],band[:,i+length-width:i+length]),axis=1)
            outer = np.concatenate((band[:,i-width:i],band[:,i+length:i+length+width]),axis=1)
            if np.isfinite(outer).all() and np.isfinite(ends).all():
                estimate = outer.mean()-ends.mean()
                if abs(estimate-b) <= 2*tol:
                    end_bias = estimate
                    end_offset = ends.mean()-meta['pivot']
    validate = None
    if not sequential:
        gain, high = np.median((outside[train_ids]+.1)/(original[train_ids]+.1),axis=0)[:2]
        seed = tuple(map(int,np.clip(np.rint([100*(gain-1),75*(high/gain-1)]),-100,100)))
        pairs,validate = optimize(data,meta,split,seed,checkpoint,stats,fine,legacy)
        stats['search_ms'] = round((time.perf_counter()-start)*1000-stats['sample_ms'],2)
    del data

    def simulate(params):
        checkpoint()
        pre = np.empty_like(pixels, dtype=np.float32)
        out = ft.adjust(pixels, flags, meta, params, check_nodata=False, preclip=pre)
        if smart and any(params.values()):
            out, _ = ft.compensate(pixels, out, edge_flags, meta, False, preclip=pre)
        result = out[selected]
        rounded = np.rint(pre[selected])
        clipped = int(np.count_nonzero(((rounded < 0) | (rounded > meta['upper'])) & (result != raw)))
        del pre, rounded
        invalid = int(np.count_nonzero(result == meta['nodata'])) if meta['nodata'] is not None else 0
        y = np.where(valid, out, np.nan)
        change, seams, features, lines = [], [], [], []
        # Ends are safety checks only. Their samples overlap the long-axis
        # segments, so they must not contribute to the validation score.
        indexed = {(s['vertical'], s['index']): s for s in segments}
        for vertical, idx, core, _ in split(y, meta):
            checkpoint()
            s = indexed.get((vertical, idx))
            if s is None:
                continue
            errors = []
            for inner, f in zip((core, core[::-1]), s['faces']):
                rows = np.nanmedian(inner[:5], axis=1)
                errors.append(f['jump']-np.nanmedian(rows[2:]-f['rows'][7:]))
                lines.append(float(np.nanmax(abs(rows[:3]-np.nanmedian(rows[3:])))))
            if vertical == (w < h):
                seams.append(max(abs(e) for e in errors))
                change.append(float(np.nanmedian(core[2:-2])-s['mid']))
                features.append(texture(core[2:-2]))
        remaining = base-np.array(change)
        worse = abs(remaining)-abs(base)
        reverse = np.where(remaining*base < 0, abs(remaining), 0.)
        damaged = worse > tol
        run = longest = 0
        for bad in damaged:
            run = run+1 if bad else 0
            longest = max(run, longest)
        features = np.array(features)
        ratios = abs(np.log((features+1)/(outside+1)))
        contrast, detail = np.mean(ratios[test_ids], axis=0)[:2]
        seam = float(np.mean(np.array(seams)[test_ids]))
        center = float(np.mean(abs(remaining[test_ids])))
        entry = dict(params=params, before=base.tolist(), after=remaining.tolist(),
                     absolute=abs(remaining).tolist(), worsening=worse.tolist(), reverse=reverse.tolist(),
                     normal_change=np.where(abs(base)<=tol, abs(np.array(change)), 0.).tolist(),
                     longest_run=longest, damaged_fraction=float(damaged.mean()), worst=float(max(abs(remaining))),
                     max_worse=float(max(worse)), center=center, seam=seam, line=max(lines),
                     contrast=float(contrast), detail=float(detail), peak=float(np.median(features[:,3])),
                     clipped=clipped, nodata=invalid, outside=int(np.count_nonzero(out[~selected]!=pixels[~selected])))
        if validate:
            entry['frequency'] = validate(y,params)
        stats['candidates'].append(entry)
        return entry, float(np.median(remaining[train_ids]))

    baseline, _ = simulate(ZERO)
    manual = baseline if current == ZERO else simulate(current)[0]
    best = baseline

    def safe(item):
        return (not (item['clipped'] or item['nodata'] or item['outside'])
                and item['max_worse'] <= tol and max(item['reverse']) <= 2*tol
                and item['line'] <= baseline['line']+2*tol
                and item['peak'] <= max(baseline['peak'], np.median(outside[:,3]))*1.25+2
                and item['center'] <= best['center']+1 and item['seam'] <= best['seam']+tol)

    def candidate(c, sharp):
        delta = np.median([s['target']-(s['mid']-meta['pivot'])*c/100 for s in train])
        if end_bias is not None:
            # Account for contrast about the fixed pivot on the paired ends.
            delta = end_bias-end_offset*c/100
        params = dict(brightness=round(float(delta)) if active else 0, contrast=c, sharpness=sharp)
        params['brightness'] = max(-meta['upper'], min(meta['upper'], params['brightness']))
        item, error = simulate(params)
        if active and end_bias is None and abs(error) >= 1 and abs(params['brightness']+round(error)) <= meta['upper'] and safe(item):
            trial, _ = simulate(dict(params, brightness=params['brightness']+round(error)))
            if safe(trial) and trial['center']+trial['seam'] < item['center']+item['seam']:
                item = trial
        return item

    if active:
        item = candidate(0, 0)
        if not safe(item) or item['center'] > .5*baseline['center'] or item['seam'] > .75*baseline['seam']:
            if item['nodata']:
                return finish('建议会产生 NoData，请检查选区或手动调整。')
            if item['clipped']:
                return finish('建议会造成新的亮度截断，请分块调整。')
            return finish(MIXED)
        best = item
    if sequential:
        best = sequential(outside, original, train_ids, candidate, safe, best)
    elif validate:
        def score(item):
            if legacy:
                return item['contrast']+item['detail']
            return item['frequency']
        for c, sharp in pairs:
            if not (c or sharp):
                continue
            item = candidate(c, sharp)
            if safe(item) and score(item) < score(best):
                best = item
    stats['validation_ms'] = round((time.perf_counter()-start)*1000-stats['sample_ms']-stats.get('search_ms',0), 2)
    if best is baseline:
        return finish(NORMAL)
    if (manual is not baseline and safe(manual)
            and manual['center']+manual['seam'] <= best['center']+best['seam']+.5
            and (not validate or legacy or manual['frequency'] <= best['frequency'])
            and manual['detail']+manual['contrast'] <= best['detail']+best['contrast']+.02):
        return finish(NORMAL)
    params = best['params']
    result = finish(f"已根据周边影像完成调参，亮度 {params['brightness']:+d} DN。" + (CLIPPED if saturated else ''), params)
    if validate and not legacy:
        scaled = []
        if meta.get('searchScales'):
            for scale in (7, 15):
                strengths = (params['sharpness'], round(params['sharpness']/2)) if params['sharpness'] else (-8, 8)
                trials = [simulate(dict(params, sharpScale=scale, sharpness=s))[0]
                          for s in dict.fromkeys(strengths) if s]
                eligible = [row for row in trials if safe(row) and score(row) <= score(best)*1.05
                            and score(row) < score(baseline) and row['center'] <= best['center']+.5
                            and row['seam'] <= best['seam']+.5]
                if eligible:
                    scaled.append(min(eligible, key=score)['params'])
        result['alternatives'] = scaled + [
            row['params'] for row in sorted(stats['candidates'], key=score)
            if 'sharpScale' not in row['params'] and row['params'] not in (ZERO, current, params) and safe(row)
            and score(row) <= score(best) * 1.05 and score(row) < score(baseline)
            and row['center'] <= best['center'] + .5 and row['seam'] <= best['seam'] + .5
        ][:3]
    return result



def check_batch(sample, patch, neighbors):
    """Reject a shared adjustment that damages individual near-boundary segments."""
    pixels, flags, meta = sample
    valid = exclude_neighbors(flags, meta, neighbors)
    target = (flags & ft.SELECTED) != 0
    x, y, w, h = meta['region']
    x -= meta['box'][0]
    y -= meta['box'][1]
    after = pixels.copy()
    after[y:y+h,x:x+w] = patch
    if np.any(after[~target] != pixels[~target]):
        raise ValueError(MIXED)
    if meta['rectangle']:
        if min(w,h) < 12:
            raise ValueError(INSUFFICIENT)
        a = np.where(valid, pixels.astype(float), np.nan)
        b = np.where(valid, after.astype(float), np.nan)
        checks = 0
        for (vertical, _, core, sides), (_, _, new, _) in zip(strips(a, meta), strips(b, meta)):
            if vertical != (w < h):
                break
            refs = [v[2:9] for v in sides]
            if any(not v.size or np.isfinite(v).mean() < .6 for v in refs):
                raise ValueError(INSUFFICIENT)
            ref = np.mean([np.nanmedian(v) for v in refs])
            before = np.nanmedian(core[2:-2])-ref
            remaining = np.nanmedian(new[2:-2])-ref
            if not np.isfinite(before+remaining) or abs(remaining) > abs(before)+2 or (
                    abs(before-remaining)>4 and (abs(remaining) >= abs(before) or
                                                 before*remaining < 0 and abs(remaining)>max(3, .25*abs(before)))):
                raise ValueError(MIXED)
            # A substantial texture change also needs local support, even
            # when brightness is unchanged.
            original = texture(core[2:-2])
            changed = texture(new[2:-2])
            if np.any(abs(changed[:2]-original[:2]) > np.maximum(2, .12*original[:2])):
                reference = np.mean([texture(v[2:34]) for v in sides], axis=0)
                if np.any(abs(changed[:2]-reference[:2]) > abs(original[:2]-reference[:2])+1):
                    raise ValueError(MIXED)
            checks += 1
        if not checks:
            raise ValueError(INSUFFICIENT)
    else:
        # Compare adjacent valid pairs for irregular masks.
        for axis in (0, 1):
            seam = np.diff(target, axis=axis) & ~np.diff(valid, axis=axis)
            if seam.any() and np.median(abs(np.diff(after.astype(float), axis=axis)[seam])) > (
                    np.median(abs(np.diff(pixels.astype(float), axis=axis)[seam]))+2):
                raise ValueError(MIXED)
