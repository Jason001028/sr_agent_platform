"""Native PAN rectangles. All corrections refer to the same immutable candidate."""
import statistics

import numpy as np

VERSION = 'boundary-v1'


def median(values):
    # Short sides dominate interactive previews. Avoid NumPy partition setup.
    return statistics.median(values.tolist()) if values.size <= 256 else np.median(values)


def blend(original, current, valid, box, regions, nodata=None, cosine=False):
    ox, oy, w, h = box
    out = current.copy()
    weight = np.zeros(current.shape, np.float32)
    core = np.zeros(current.shape, bool)
    before = []
    slices = []
    for r in sorted(regions, key=lambda a: tuple(a[k] for k in ('x','y','width','height','strength','padding'))):
        x, y = r['x']-ox, r['y']-oy
        b, t = x+r['width'], y+r['height']
        if x < 0 or y < 0 or b > w or t > h:
            raise ValueError('????????????')
        if not r['strength']:
            continue
        core[y:t,x:b] = True
        slices.append((x,y,b,t,r['strength']/100,r['padding']))
    usable = valid & np.isfinite(original)
    for x,y,b,t,s,p in slices:
        roi = np.s_[y:t,x:b]
        use = usable[roi] & (weight[roi] < s)
        weight[roi][use] = s
        src = original[roi][use]
        dst = current[roi][use]
        out[roi][use] = src if s == 1 else np.rint(dst+s*(src.astype(float)-dst))
        # Paired side medians suppress isolated targets. At corners interpolate
        # the two normal corrections, then decay by Euclidean distance.
        sides = [(np.s_[y:t,x],np.s_[y:t,x-1],x>0),
                 (np.s_[y:t,b-1],np.s_[y:t,min(b,w-1)],b<w),
                 (np.s_[y,x:b],np.s_[y-1,x:b],y>0),
                 (np.s_[t-1,x:b],np.s_[min(t,h-1),x:b],t<h)]
        delta, reference = [], []
        far = [np.s_[y:t,max(0,x-p-1)], np.s_[y:t,min(w-1,b+p)],
               np.s_[max(0,y-p-1),x:b], np.s_[min(h-1,t+p),x:b]]
        for (i,j,ok), k in zip(sides,far):
            pairs = usable[i] & usable[j] & ~core[j] if ok else None
            if ok and pairs.any():
                a = original[i][pairs].astype(float)
                z = current[j][pairs]
                d = median(a-z)
                before.append((i,j,pairs))
                delta.append(d if abs(d)>2 else 0)
                # A too-wide rectangle can include corrupt bright pixels.
                # Require the outer repaired band to support the correction.
                keep = usable[k] & ~core[k]
                outer = median(current[k][keep]) if keep.any() else median(z)
                reference.append((min if d>0 else max)(median(a),outer))
            else:
                delta.append(0)
                reference.append(0)
        if p <= 1:
            continue
        left, top = max(0,x-p), max(0,y-p)
        area = np.s_[top:min(h,t+p),left:min(w,b+p)]
        if not cosine and not any(delta):
            continue
        # Work on the narrow ring only, even for a large core.
        yy, xx = np.nonzero(~core[area] & usable[area])
        yy += top
        xx += left
        dx = np.maximum(0, np.maximum(x-xx, xx-b+1))
        dy = np.maximum(0, np.maximum(y-yy, yy-t+1))
        dist = np.hypot(dx, dy)
        gain = (s*.5*(1+np.cos(np.pi*dist/p))).astype(np.float32)
        mask = (dist<p) & (gain>weight[yy,xx])
        at = yy[mask], xx[mask]
        diff = original[at].astype(float)-current[at]
        if not cosine:
            def interpolate(values):
                horizontal = np.where(xx<x, values[0], values[1])
                vertical = np.where(yy<y, values[2], values[3])
                return ((dx*horizontal+dy*vertical)/(dx+dy))[mask]
            gap = interpolate(reference)-current[at]
            residual = np.clip(interpolate(delta), np.minimum(gap,0), np.maximum(gap,0))
            # Never push a repaired pixel past its source or away from it.
            diff = np.clip(residual,np.minimum(diff,0),np.maximum(diff,0))
        weight[at] = gain[mask]
        out[at] = np.rint(current[at]+gain[mask]*diff)
    if nodata is not None:
        bad = out == nodata
        out[bad] = current[bad]
    def jump(data):
        values = [median(data[i][m].astype(float)-data[j][m]) for i,j,m in before]
        return round(float(np.mean(np.abs(values))),2) if values else 0
    changed = out != current
    return out, dict(core=int((core & changed).sum()), padding=int((~core & changed).sum()),
                     missing=int((core & ~usable).sum()), before=jump(current), after=jump(out),
                     algorithm=VERSION)
