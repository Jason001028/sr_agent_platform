"""Run from project root: python -m scripts.bench_block_tuning."""
from types import SimpleNamespace
from time import perf_counter

import numpy as np

from backend.services import block_tuning as bt, fine_tune as ft, repair_auto_tune as old


def scene(delta=0, shift=0, phase=0, trend=False, kind='', offset=(0, 0)):
    y, x = np.indices((288, 768))
    rng = np.random.default_rng(6)
    clean = 1000+2*((x//8)%12)+2*(((y+phase)//8)%10)+rng.integers(-12, 13, x.shape)
    if trend:
        clean += np.rint(60*np.exp(-((y-143.5)/52)**2)).astype(int)
    if kind == 'flat':
        clean[:] = 1000
    if kind == 'noise':
        clean += rng.integers(-80, 81, x.shape)
    if kind == 'diagonal':
        clean += np.rint(30*np.sin((x+y)/8)).astype(int)
    if kind == 'land':
        clean[y >= 96] += 150
    if kind == 'spots':
        clean[::13, ::17] += 700
        clean[::17, ::23] -= 500
    clean += shift
    p = clean.copy()
    mask = (x>=96)&(x<672)&(y>=96)&(y<192)
    segment = ((x-96)//72).clip(0,7)
    if kind == 'partial':
        p[mask & (segment < 6)] += 120
    elif kind == 'mixed':
        p[mask] += np.where(segment[mask] < 4, 120, -120)
    elif kind == 'ramp':
        p[mask] += 40+segment[mask]*15
    if kind in ('blur','sharp','combo','low','high'):
        a = clean.astype(float)
        detail = a-sum(np.roll(a,d,axis) for d in (-1,1) for axis in (0,1))/4
        gain = dict(low=.8, high=1.2, combo=.8).get(kind,1)
        s = dict(blur=-.35, sharp=.35, combo=-.35).get(kind,0)
        pivot = a[mask].mean()
        p[mask] = np.rint(pivot+(a[mask]-pivot+s*detail[mask])*gain)
    p[mask] += delta
    if kind == 'neighbor':
        p[32:94,96:672] += 180
    if kind == 'saturated':
        p[mask] = 4095
    if kind == 'peaks':
        p[mask & (x%40==0)] = 4095
    if kind == 'nodata':
        p[:,180:200] = clean[:,180:200] = 0
    if kind == 'border':
        p, clean = p[96:], clean[96:]
        offset = (0,-96)
    i,j = 96+offset[0],96+offset[1]
    flags = (p!=0).astype('uint8')
    flags[j:j+96,i:i+576] *= 7
    meta = dict(region=(i,j,576,96),box=(0,0,p.shape[1],p.shape[0]), rectangle=True,
                upper=4095,nodata=0,pivot=float(p[flags==7].mean()))
    return (p.astype('uint16'),flags,meta),clean


def baseline(sample, clean):
    # Synthetic legacy NOSR fixture. The new estimator never receives it.
    p,flags,meta = sample
    lr = np.rint(clean.reshape(len(clean)//2,2,384,2).mean((1,3))).astype('uint16')
    band = SimpleNamespace(GetNoDataValue=lambda:0, GetMaskFlags=lambda:1,
                           ReadAsArray=lambda i,j,w,h:lr[j:j+h,i:i+w])
    grid = old.ReferenceGrid((2,2),(0,0),(384,len(lr)))
    windows = old.read_windows(p,flags,meta,SimpleNamespace(GetRasterBand=lambda _:band),grid,
                               SimpleNamespace(GMF_ALL_VALID=1))
    params = old.score_samples((windows,meta,None,None,0),old.NEUTRAL,lambda:None)['recommended']
    return params['brightness'], int(np.clip(params['brightness'],-60,60))


def run():
    print('case old/ui old_ms B S C bias mae mae_S0 sample_ms total_ms status')
    for kind,delta in ([('',d) for d in [0,10,-10,30,-30,60,-60,61,-61,120,-120,240,-240,300,-300]]+
                       [(k,120) for k in ('trend','diagonal','spots','neighbor','nodata','flat','noise','border','peaks')]+
                       [(k,0) for k in ('trend','partial','mixed','ramp','land','saturated','low','high','blur','sharp')]+
                       [(k,30) for k in ('low','blur','combo')]):
        sample,clean = scene(delta,trend=kind=='trend',kind=kind)
        p,f,m = sample
        start = perf_counter()
        old_b, ui = baseline(sample,clean)
        ms = (perf_counter()-start)*1000
        neighbors = [[(96,32),(671,32),(671,93),(96,93)]] if kind=='neighbor' else []
        result = bt.suggest(sample,bt.ZERO,True,neighbors)
        params = result['recommended']
        def error(sharp):
            pre = p.astype('float32')
            out = ft.adjust(*sample,dict(params,sharpness=sharp),preclip=pre)
            out,_ = ft.compensate(p,out,f,m,False,preclip=pre)
            return (out-clean)[f==7]
        err = error(params['sharpness'])
        print(kind+str(delta), f'{old_b}/{ui}', round(ms), *(params[k] for k in old.KEYS),
              np.median(err),round(abs(err).mean(),3),round(abs(error(0)).mean(),3),
              result['quality'].get('sample_ms'),result['optimize_ms'],result['message'][:4],flush=True)


if __name__ == '__main__':
    run()
    for delta in (0,120):
        estimates = [bt.suggest(scene(delta,phase=i)[0],bt.ZERO) for i in range(80)]
        residuals = [abs(r['recommended']['brightness']+delta) for r in estimates]
        changes = sum(r['improved'] for r in estimates)
        print('phase sweep',delta,'changed',changes,'median/worst',np.median(residuals),max(residuals))
        assert changes == (80 if delta else 0)
        assert max(residuals) <= 12

