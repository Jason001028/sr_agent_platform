"""Run from repository root with python -m scripts.bench_residual_band."""
import csv
from pathlib import Path
from time import perf_counter

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
from scipy.ndimage import binary_erosion, gaussian_filter, uniform_filter

from backend.services.residual_band import detect, blend
from backend.tests.test_residual_band import scene, CASES, BOX

OUT = Path('docs/planning/residual-band')
ROI = np.s_[16:144,16:240]


def reference(image, mask, vertical, offset):
    # Give these baselines the true support and orientation.
    a, m = (image.T, mask.T) if vertical else (image, mask)
    out = a.copy()
    for j in np.flatnonzero(m.any(0)):
        i = np.flatnonzero(m[:,j])
        out[i,j] = np.interp(i, np.flatnonzero(~m[:,j]), a[~m[:,j],j])
    if offset and mask.any():
        out[m] = a[m]+np.median(out[m]-a[m])
    return out.T if vertical else out


def evaluate(case,width,delta):
    truth, raw, mask = scene(case,width,delta)
    a = raw.astype(float)
    def filtered(fn):
        b = a.copy()
        b[ROI] = fn(a)[ROI]
        return b

    def combined():
        d = detect(raw,truth>0,BOX,original=truth if case==16 else None)
        return blend(raw,d,100,None)[0]

    methods = dict(unchanged=lambda:a, mean=lambda:filtered(lambda z:uniform_filter(z,5)),
                   gaussian=lambda:filtered(lambda z:gaussian_filter(z,1.3)),
                   directional=lambda:reference(a,mask,case==3,False),
                   offset=lambda:reference(a,mask,case==3,True),
                   original=lambda:truth, combined=combined)
    results = {}
    for name, method in methods.items():
        start = perf_counter()
        out = np.rint(method()).astype(float)
        ms = (perf_counter()-start)*1000
        results[name] = out
        err = abs(out-truth)
        changed = out != a
        hit = (changed & mask).sum()
        edge = mask & ~binary_erosion(mask)
        features = (truth>1200) | (truth<800)
        def mean(v):
            return v.mean() if v.size else None
        def ratio(n,d):
            return n/d if d else None
        axis = 0 if case==3 else 1
        pairs = np.diff(mask.astype(int),axis=axis)==0
        both = pairs & (np.take(mask,range(mask.shape[axis]-1),axis=axis))
        segments = [mean(e[m]) for e,m in zip(np.split(err,16,axis=axis),np.split(mask,16,axis=axis)) if m.any()]
        yield dict(case=f'T{case:02}',width=width,delta=delta,method=name,precision=ratio(hit,changed.sum()),
                   recall=ratio(hit,mask.sum()),normal_change=mean(changed[ROI][~mask[ROI]]),
                   mae=mean(err[mask]),edge_before=mean(abs(a-truth)[edge]),edge_after=mean(err[edge]),
                   worst=max(segments,default=None),texture_error=mean(abs(np.diff(out-truth,axis=axis))[both]),
                   feature_retention=mean(~changed[features]) if case in (11,12) else None,ms=ms)
    if case in (2,4,10):
        final = results['combined']
        fig, axes = plt.subplots(2,3,figsize=(12,4.8),layout='constrained')
        for ax,z,title in zip(axes.flat,[truth,a,final!=a,results['gaussian'],final,abs(final-truth)],
                              ['Clean PAN','Injected','Detected','Gaussian','Recovered','Absolute error (0–10 DN)']):
            heat = title.startswith('Absolute')
            ax.imshow(z[ROI],cmap='inferno' if heat else 'gray',interpolation='nearest',
                      **({} if title=='Detected' else dict(vmin=0 if heat else 970,vmax=10 if heat else 1030)))
            ax.set_title(title)
            ax.axis('off')
        fig.savefig(OUT/f'T{case:02}.png',dpi=140)
        plt.close(fig)


if __name__ == '__main__':
    OUT.mkdir(exist_ok=True)
    rows = [row for args in CASES for row in evaluate(*args)]
    fig, axes = plt.subplots(3,3,figsize=(12,7),layout='constrained')
    for case,ax,label in zip((11,12,14),axes,('Boat and point','Shore and road','Water')):
        truth,raw,_ = scene(case)
        final = blend(raw,detect(raw,truth>0,BOX),100,None)[0]
        for panel,data,title in zip(ax,(raw,final,raw!=final),(label,'Recovered','Changed pixels')):
            panel.imshow(data[ROI],cmap='gray',vmin=0 if data.dtype==bool else 965,vmax=1 if data.dtype==bool else 1035)
            panel.set_title(title)
            panel.axis('off')
    fig.savefig(OUT/'controls.png',dpi=135)
    plt.close(fig)
    with (OUT/'metrics.csv').open('w',newline='') as fp:
        writer = csv.DictWriter(fp, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    fig, axes = plt.subplots(4,2,figsize=(10,9),layout='constrained')
    for width, ax in enumerate(axes.flat,1):
        truth, raw, _ = scene(5,width,120 if width%2 else -120)
        final = blend(raw,detect(raw,truth>0,BOX),100,None)[0]
        for image,name in [(raw,'Injected'),(truth,'Truth'),(final,'Recovered')]:
            ax.plot(range(68,98),image[68:98,100],label=name,ls='--' if name=='Recovered' else '-')
        ax.set_ylabel(f'{width} px / DN')
    axes[0,0].legend(fontsize=8)
    fig.savefig(OUT/'profiles.png',dpi=140)
