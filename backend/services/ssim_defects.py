"""Conservative SSIM screening. Scores are evidence indices, not probabilities."""
from collections import Counter

import numpy as np
from scipy import ndimage as ndi

from SR_code.variants.repair_effect_metrics import _paired_edges


def score(x):
    return round(100 * min(1., max(0., float(x))))


def mad(x):
    return float(1.4826 * np.median(np.abs(x - np.median(x))))


def classify(pan, ref, valid, raw, native=None, check=None):
    from backend.services.image_diff import _b64_png, _ssim_map, _shared_normalize

    # Convolve on the bounded common grid before partitioning into review cells.
    usable = ndi.minimum_filter(valid, 31, mode='constant')
    accepted = np.zeros_like(raw)
    classes = np.zeros(raw.shape, np.uint8)
    names = ('blur', 'noise', 'artifact', 'offset', 'shift', 'enhanced', 'mixed', 'review')
    counts = Counter()
    records = []
    p, r = _shared_normalize(pan, ref, valid)
    maps = {w: 1 - _ssim_map(p, r, w, False) for w in (7, 15, 31) if w <= min(raw.shape)}
    smooth = 1 - _ssim_map(ndi.gaussian_filter(p, 1), ndi.gaussian_filter(r, 1), 7, False)
    del p, r
    pl, rl = [ndi.gaussian_filter(x, 1) for x in (pan, ref)]
    pm, rm = [x - ndi.gaussian_filter(x, 2) for x in (pl, rl)]
    gy, gx = np.gradient(rl)
    py, px = np.gradient(pl)
    h, w = raw.shape
    # Compare native PAN gradients only across bright/dark and texture peers.
    # Pool once per 8px patch; annuli never use the candidate or its guard band.
    if native is not None:
        centres = np.s_[4::8, 4::8]
        def pooled(a):
            return ndi.uniform_filter(a, 8)[centres].copy()
        brightness = pooled(ref)
        texture = np.sqrt(np.maximum(0, pooled(rm*rm)))
        detail = pooled(native)
        clean = ndi.minimum_filter(usable, 8)[centres] & (pooled(raw.astype('f')) < .05)

        def neighbours(y, x, level, density, scale):
            i, j = y//8, x//8
            window = np.s_[max(i-12,0):i+15, max(j-12,0):j+15]
            iy, ix = np.ogrid[max(i-12,0):min(i+15,clean.shape[0]),
                              max(j-12,0):min(j+15,clean.shape[1])]
            distance = np.maximum(abs(iy-i-1), abs(ix-j-1))
            peers = (clean[window] & (distance >= 3)
                     & (abs(brightness[window]-level) < scale)
                     & (abs(texture[window]-density) < .4*density))
            near = peers & (distance <= 5)
            chosen = near if near.sum() >= 8 else peers
            if chosen.sum() < 8:
                return None, int(chosen.sum())
            return float(np.median(detail[window][chosen])), int(chosen.sum())
    for y in range(0, h, 24):
        if check:
            check()
        for x in range(0, w, 24):
            sl = np.s_[y:y+24, x:x+24]
            core = raw[sl]
            if not core.any():
                continue
            ok = usable[sl]
            hit = core & ok
            metrics = {'valid': int(ok.sum()), 'pixels': int(core.sum())}
            kind = 'review'
            if hit.sum() >= 6 and ok.sum() >= 80:
                # Include immediate context for sparse edges, exclude unrelated terrain.
                m = ndi.maximum_filter(hit, 5) & ok

                def samples(a):
                    return a[sl][m]

                def rms(a):
                    return float(np.sqrt(np.mean(a*a)))

                base = samples(rm)
                scale = max(float(np.std(samples(ref))), 1e-5)
                eps = scale * .005
                mid = rms(samples(pm)) / (rms(base) + eps)
                gradient = rms(np.hypot(samples(px), samples(py))) / (
                    rms(np.hypot(samples(gx), samples(gy))) + eps)
                high = samples(pan) - samples(pl)
                before = samples(ref) - samples(rl)
                hf = (mad(high)+eps)/(mad(before)+eps)
                delta = samples(pan) - samples(ref)
                offset = float(np.median(delta))
                # Fit radiometry on the actual footprint, not the surrounding
                # unchanged context. Proportional attenuation can mimic blur.
                reference = ref[sl][hit]
                target = pan[sl][hit]
                centred_ref = reference-reference.mean()
                centred_pan = target-target.mean()
                gain = float(np.mean(centred_ref*centred_pan))/max(float(np.var(reference)),eps**2)
                gain_error = rms(centred_pan-gain*centred_ref)/scale
                residual = high - before
                # How much of the centred residual is explained by a translation?
                basis = np.column_stack((samples(gx), samples(gy)))
                centred = samples(pl) - samples(rl)
                centred -= centred.mean()
                motion = np.linalg.lstsq(basis, centred, rcond=1e-5)[0]
                shift = 1-rms(centred-basis@motion)/(rms(centred)+eps)
                differences = [max(0., float(a[sl][hit].mean())) for a in maps.values()]
                recovery = differences[0] - float(smooth[sl][hit].mean())
                noise = mad(residual)/(scale+eps)
                # Coherent row/column offsets suggest stripes or block discontinuities.
                patch = pan[sl]-ref[sl]
                line = max(float(np.std(patch.mean(axis=i))) for i in (0,1))/(float(patch.std())+eps)
                # Bound profile fitting on dense texture. Select strong reference
                # gradients across the cell, leaving quiet and noisy flats alone.
                peaks = np.where(hit, np.hypot(gx[sl], gy[sl]), 0)
                strong = (peaks >= np.partition(peaks.ravel(), -6)[-6]) & (peaks > .12*scale)
                edges = _paired_edges(ref[sl], pan[sl], valid[sl], strong, 2*scale) if strong.any() else []
                width = float(np.median(edges[:,1,0]/edges[:,0,0])) if len(edges)>=3 else None
                halo = float(np.median(edges[:,1,1]-edges[:,0,1])) if width else None
                confidence = score(min(1, m.sum()/100) * min(1, rms(base)/(scale*.12)) *
                                   (1-min(1, max(0., shift))))
                blur = score(1.6*(1-min(mid, gradient)) + .5*(1-max(mid, gradient)))
                metrics.update(gain=gain, gainError=gain_error, ssimLoss=differences, recovery=recovery, midRatio=mid,
                               gradientRatio=gradient, hfRatio=hf, residualMad=mad(residual),
                               offsetDN=offset, shiftFit=shift, shiftXY=motion.tolist(),
                               edgePairs=len(edges), widthRatio=width, haloGain=halo,
                               lineRatio=line, structure=score(np.mean(differences)), blur=blur,
                               noise=score(noise), artifact=score(max(line-.25, gradient-1.3, halo or 0)),
                               offset=score(abs(offset)/scale), confidence=confidence)
                native_ratio = None
                if native is not None:
                    detail_dn = float(np.mean(samples(native)))
                    baseline, n = neighbours(y,x,float(samples(ref).mean()),rms(base),scale)
                    if baseline and baseline > eps:
                        native_ratio = detail_dn/baseline
                    metrics.update(nativeGradientDN=detail_dn, referencePatches=n, nativeRatio=native_ratio)
                # Diagonal wavelet detail survives additive noise even when blur
                # suppresses the scene's overall high-frequency energy.
                hh = np.diff(np.diff(pan[sl], axis=0), axis=1) * .5
                white = mad(hh[m[1:,1:]]) / scale if m[1:,1:].sum() > 8 else 0.
                metrics['diagonalNoise'] = white
                periodic = any(
                    np.std(patch[:, k:] - patch[:, :-k]) < .18 * patch.std()
                    and np.std(patch[k:] - patch[:-k]) < .18 * patch.std()
                    for k in (4, 8, 16) if min(patch.shape) >= k+6)
                if rms(delta-offset) < abs(offset)*.12 or (gain_error < .07 and 0 < gain < .9):
                    kind = 'offset'
                elif periodic and patch.std() > .1*scale:
                    kind = 'artifact'
                    metrics['artifact'] = 100
                elif shift > .34 and np.linalg.norm(motion) > .18:
                    kind = 'shift'
                elif mid < .85 and gradient < .85 and (blur >= 47 or (width and width > 1.4)):
                    if native_ratio is not None and native_ratio > 1.25:
                        kind = 'mixed'
                    elif white > .14 or hf > 1.1 or (noise > .45 and hf > .74):
                        kind = 'mixed'
                    elif (confidence >= 65 and hf < .92 and (width is None or width > 1.03)
                          and sum(d > .06 for d in differences) >= 2
                          and (native is None or (native_ratio is not None and native_ratio < .9)
                               or (width is not None and width > 1.35))):
                        kind = 'blur'
                elif gradient > 1.6 or line > .72 or (halo or 0) > .15:
                    kind = 'artifact'
                elif hf > 1.15 and noise > .2 and recovery > .04 and mid < 1.35:
                    kind = 'noise'
                elif mid >= 1 and gradient >= 1 and hf >= 1:
                    kind = 'enhanced'
            counts[kind] += 1
            classes[sl][core] = names.index(kind)+1
            if kind == 'blur':
                # Preserve the existing closing operation inside approved cells.
                # The caller intersects this gate with the morphology result.
                accepted[sl] = ok
            if len(records) < 512:
                reason = kind
                if kind == 'review':
                    reason = ('invalid' if 'confidence' not in metrics else
                              'noPeers' if metrics.get('referencePatches', 8) < 8 else 'inconclusive')
                records.append(dict(x=x, y=y, kind=kind, reason=reason, **metrics))
    return accepted, dict(counts=dict(counts), cells=records, cellSize=24,
                          truncated=sum(counts.values()) > len(records),
                          rawPixels=int(raw.sum()), rawMask=_b64_png(raw.astype('uint8')*255),
                          classes=list(names), classMap=_b64_png(classes))


def area_weights(length, size):
    """Exact overlap of source pixel intervals with each output footprint."""
    from scipy.sparse import csr_matrix
    boundaries = np.unique(np.r_[np.arange(length+1, dtype=np.int64)*size,
                                 np.arange(size+1, dtype=np.int64)*length])
    start = boundaries[:-1]
    return csr_matrix(((np.diff(boundaries)/length).astype('f'),
                       (start//length, start//size)), shape=(size, length))


def read_grid(path, width, height, shape, check=None, *, native=False, config=None):
    from backend.services import batch_detector as reader, batch_contracts as contracts
    layout = reader._read_strip_layout(path, width, height)
    rows = min(reader._window_rows(config, width), max(1, (1 << 21)//width))
    horizontal = area_weights(width, shape[1])
    vertical = area_weights(height, shape[0])
    total, invalid, energy = [np.zeros(shape, 'f') for _ in range(3)]
    start = 0
    last = None
    for block in reader._iter_windows(path, layout, width, height, rows):
        if check:
            check()
        end = start + len(block)
        lo, hi = start*shape[0]//height, (end*shape[0]+height-1)//height
        weights = vertical[lo:hi, start:end]

        def reduce_rows(data):
            return weights @ (horizontal @ data.T).T

        ok = np.isfinite(block)
        if layout.get('nodata') is not None:
            ok &= block != layout['nodata']
        if block.dtype.kind == 'u':
            ok &= block != np.iinfo(block.dtype).max
        dn = np.where(ok, block, 0).astype('f')
        total[lo:hi] += reduce_rows(dn)
        invalid[lo:hi] += reduce_rows((~ok).astype('f'))
        if native:
            # Backward differences require exactly one halo row.
            dy = np.diff(dn, axis=0, prepend=last if last is not None else dn[:1])
            dx = np.diff(dn, axis=1, prepend=dn[:, :1])
            energy[lo:hi] += reduce_rows(np.hypot(dx, dy))
            last = dn[-1:].copy()
        start = end
    if start != height:
        raise contracts.DetectionError('源 TIFF 行数与头信息不一致')
    return total, invalid == 0, energy if native else None
