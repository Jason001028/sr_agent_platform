"""Run python -m scripts.bench_local_restore from the project root."""
import csv
from pathlib import Path
from time import perf_counter
import numpy as np
from scipy.ndimage import distance_transform_edt
from backend.services import fine_tune, local_restore

ROOT = Path('docs/planning/block-local-restore')
ROOT.mkdir(parents=True, exist_ok=True)
y, x = np.indices((160,160))
block = (x>=24)&(x<136)&(y>=24)&(y<136)


def scene(test='T01', bias=240, size=32, shape='rect', pos='center', error=0, pad=4):
    a,b = dict(center=(80,80),edge=(40,80),corner=(40,40),cross=(24,80))[pos]
    l,t = a-size//2,b-size//2
    inside = (x>=l)&(x<l+size)&(y>=t)&(y<t+size)
    d = np.hypot(x-a,y-b)
    if shape=='circle':
        inside &= d<size/2
    if shape=='ring':
        inside &= (d<size/2)&(d>size/4)
    if shape=='blob':
        inside &= d<size*(.4+.1*np.cos(5*np.arctan2(y-b,x-a)))
    clean = np.full(x.shape,100 if test=='T03' else 1000,'uint16')
    if test=='T02':
        clean[79:81,79:82]=4500
    if test=='T04':
        clean = np.rint(1000+18*np.sin(.6*x+.32*y)+8*np.cos(.17*x-.21*y)).astype('uint16')
    original = clean.copy()
    original[block&~inside] += bias
    flags = (1+block.astype('uint8')*fine_tune.SELECTED)
    params = dict(brightness=-bias,contrast=0,sharpness=0,gamma=1.,midTexture=0,denoise=0)
    current = fine_tune.adjust(original,flags,dict(pivot=1000,upper=65535,nodata=None),params)
    r = dict(x=l-error,y=t-error,width=size+2*error,height=size+2*error,padding=pad,strength=100)
    return clean,original,current,r,inside


def evaluate(case, plot=False, **kwargs):
    clean,o,c,r,inside = scene(case[:3],**kwargs)
    core = (x>=r['x'])&(x<r['x']+r['width'])&(y>=r['y'])&(y<r['y']+r['height'])
    pad = (~core)&(distance_transform_edt(~core)<=r['padding'])
    images = [c]
    for version in range(4):
        def run():
            if not version:
                return c
            return local_restore.blend(o,c,x>=0,(0,0,160,160),
                [dict(r,padding=0) if version==1 else r],cosine=version==2)[0]
        samples=[]
        for _ in range(12):
            start=perf_counter()
            out=run()
            samples.append((perf_counter()-start)*1000)
        if version:
            images.append(out)
            assert np.array_equal(out[core],o[core])
        diff=out.astype(float)-clean
        halo=diff[pad] if pad.any() else np.array([0])
        gradients=[np.diff(out.astype(float),axis=i) for i in (0,1)]
        jump=np.concatenate([np.abs(g[np.diff(core,axis=i)]) for i,g in enumerate(gradients)])
        changed=int(np.count_nonzero((out!=c)&~(pad|core)))
        assert changed==0
        if case=='T01' and version==3:
            assert not np.any(diff)
        if case=='T02' and version==3:
            assert np.array_equal(clean,out)
        yield [case,'V'+str(version),np.abs(diff[core]).mean(),np.abs(halo).mean(),
               jump.mean(),halo.max(initial=0),halo.min(initial=0),
               sum((g*g).mean() for g in gradients),abs(float(out.max())-clean.max()),changed,
               np.abs(diff[inside]).mean(),*np.percentile(samples,[50,95])]
    if plot:
        import matplotlib.pyplot as plt
        fig,axes=plt.subplots(3,3,figsize=(11,9),layout='constrained')
        names=['Clean','Injected PAN','V0 | tuned','V1 | copy','V2 | cosine','V3 | residual','Default | V3']
        for ax,title,img in zip(axes.flat,names,[clean,o,*images,images[-1]]):
            ax.imshow(img[48:112,48:112],cmap='gray',vmin=0 if case=='T03' else 725,
                      vmax=4500 if case=='T02' else 1300,interpolation='nearest')
            ax.set_title(title)
            ax.axis('off')
        ax=axes[2,1]
        fig.colorbar(ax.imshow(diff[48:112,48:112],cmap='RdBu_r',vmin=-240,vmax=240),ax=ax)
        ax.set_title('V3 minus clean (DN)')
        ax=axes[2,2]
        for img,label in zip([clean,*images],['Clean','V0','V1','V2','V3']):
            ax.plot(np.arange(48,112),img[80,48:112],label=label)
        ax.set_title('DN profile | y = 80')
        ax.legend(fontsize=7)
        fig.savefig(ROOT/(case+'.png'),dpi=125)
        plt.close(fig)


if __name__=='__main__':
    rows=[]
    for i in range(1,5):
        rows.extend(evaluate('T0'+str(i),True))
    for err in [-4,-3,-2,-1,1,2,3,4]:
        rows.extend(evaluate('T05_'+str(err),err in [-1,1],error=err))
    for key,values in dict(bias=[30,60,120,240,300],size=[3,8,16,32,64],
                           shape=['rect','circle','ring','blob'],pos=['center','edge','corner','cross'],
                           pad=[0,1,2,4,6,8,12,16]).items():
        for v in values:
            rows.extend(evaluate(key+'_'+str(v),**{key:v}))
    with (ROOT/'metrics.csv').open('w',newline='') as f:
        writer=csv.writer(f)
        writer.writerow('case version coreMAE paddingMAE jump maxLight minDark gradientEnergy peakError outsideChanged trueMAE p50ms p95ms'.split())
        writer.writerows(rows)
    timings=[]
    for n in (64,256):
        data=np.full((n+32,n+32),1000,'uint16')
        valid=data>0
        times=[]
        for _ in range(101):
            start=perf_counter()
            local_restore.blend(data,data-240,valid,(0,0,n+32,n+32),
                                [dict(x=16,y=16,width=n,height=n,padding=4,strength=100)])
            times.append((perf_counter()-start)*1000)
        timings.append([n,*np.percentile(times[1:],[50,95])])
        print(*timings[-1])
    with (ROOT/'timing.csv').open('w',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['size','p50ms','p95ms'])
        writer.writerows(timings)

