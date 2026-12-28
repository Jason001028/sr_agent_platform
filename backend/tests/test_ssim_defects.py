import numpy as np
import pytest
from scipy import ndimage as ndi

from backend.services import image_diff


def scene():
    y, x = np.indices((192, 192))
    rng = np.random.default_rng(37)
    return (2400 + 120*np.sin(x*.24) + 80*np.cos(y*.32)
            + 220*ndi.gaussian_filter(rng.normal(size=x.shape), .8)).astype('f')


def run(a, b, **opts):
    return image_diff.analyze_arrays(a, b, method='ssim', blur=False, min_area_px=8,
                                     open_kernel=1, close_kernel=3, **opts)


@pytest.mark.parametrize('kind', ['noise','shot','blur','motion','mixed','sharp','halo',
                                  'offset','blocks','stripes','shift','gain','unchanged'])
def test_screen(kind):
    b = scene()
    n = np.random.default_rng(2).normal(size=b.shape)
    low = ndi.gaussian_filter(b, 2)
    y, x = np.indices(b.shape)
    degraded = dict(noise=b+90*n, shot=b+2*np.sqrt(b)*n, blur=low,
                    motion=ndi.uniform_filter1d(b, 9), mixed=low+45*n,
                    sharp=b+.3*(b-low), halo=b+2*(b-low), offset=b+350,
                    blocks=b+180*((x//8+y//8)%2), stripes=b+150*(x%5==0),
                    shift=ndi.shift(b,(.65,.45),mode='reflect'), gain=2400+.55*(b-2400), unchanged=b)
    a = b.copy()
    a[32:-32,32:-32] = degraded[kind][32:-32,32:-32]
    out = run(a,b, classify_ssim=True)
    d = out['defects']
    mask = image_diff.decode_gray_png(out['binaryMask'])[0] > 0
    assert mask.sum() == d['acceptedPixels']
    if kind in ('shift','blocks','halo','stripes','offset'):
        label = kind if kind in ('shift','offset') else 'artifact'
        assert d['counts'].get(label)
    if kind in ('blur','motion'):
        assert d['acceptedPixels'] > 4000
    else:
        assert d['acceptedPixels'] <= 0.03*128**2
    if kind in ('noise','shot'):
        assert d['counts'].get('noise')
    if kind == 'mixed':
        assert d['counts'].get('mixed')


def test_disabled():
    b = scene()
    a = ndi.gaussian_filter(b,2)
    assert run(a,b)['binaryMask'] == run(a,b,classify_ssim=False)['binaryMask']


def test_area_halo_and_saturation(tmp_path):
    import tifffile
    from backend.services.ssim_defects import read_grid
    path = tmp_path/'test.tif'
    block = (np.indices((197,311)).sum(0)%2*400+1000).astype('uint16')
    block[10,10] = 65535
    block[99,135] = 0
    tifffile.imwrite(path,block,extratags=[(42113,'s',0,'0',False)])
    def read(rows):
        return read_grid(path,311,197,(74,117),native=True,config={'window_rows':rows})
    dn,valid,gradient = read(7)
    for a,b in zip((dn,valid,gradient),read(197)):
        np.testing.assert_allclose(a,b,rtol=1e-5)
    assert not valid[3,3] and not valid[37,50]
    assert np.max(abs(dn[valid]-1200)) < 22


def test_workbench_parity(tmp_path):
    import tifffile
    from backend.services import batch_difference as bd, batch_detector, batch_manifest
    b = scene()
    a = b.copy()
    a[32:-32,32:-32] = ndi.gaussian_filter(b,2)[32:-32,32:-32]
    paths = [tmp_path/'PAN.tif',tmp_path/'scene_NOSR.tif']
    for path, data in zip(paths,[np.repeat(np.repeat(a,2,0),2,1),b]):
        tifffile.imwrite(path,data.astype('uint16'))
    refs = [batch_manifest._image(path) for path in paths]
    specs = [dict(id=i,sourceWidth=r['width'],sourceHeight=r['height'],
                  sourceRevision=r['revision'],pixelKey=str(i)) for i,r in enumerate(refs,1)]
    manual = bd.analyze_workbench(*paths,specs,dict(classifySsim=True,supplementStrongSsim=True))
    assert manual['defects']['acceptedPixels'] > 0
    assert 'supplemental' not in manual['autoMask']
    batch = batch_detector.detect(dict(refs[0],item_id='i'),refs[1],dict(
        mode='diff',method='ssim',version=bd.WORKBENCH_SSIM,classify_ssim=True,
        mask_draw_strategy='fine'))
    assert batch['analysis']['parameters']['defectCounts'] == manual['defects']['counts']
    assert batch['analysis']['differenceMap'] == manual['differenceMap']
    assert len(batch['candidates']) == len(manual['autoMask']['polygons']) > 0


@pytest.mark.parametrize('kind,size', [('blur',8),('blur',64),('blur',128),('blur',176),
                                       ('motion',128),('noise',128),('mixed',128)])
def test_pixel_coverage(kind,size):
    # Exact 2x area model: each target DN occupies a 2x2 native patch.
    b = scene()
    a = b.copy()
    start = (len(b)-size)//2
    box = np.s_[start:start+size,start:start+size]
    if kind in ('blur','mixed'):
        a[box] = ndi.gaussian_filter(b,2)[box]
    if kind == 'motion':
        a[box] = ndi.uniform_filter1d(b,9)[box]
    if kind in ('noise','mixed'):
        a[box] += np.random.default_rng(12).normal(0,70,(size,size))
    native = np.repeat(np.repeat(a,2,0),2,1)
    energy = np.hypot(np.diff(native,axis=0,prepend=native[:1]),
                      np.diff(native,axis=1,prepend=native[:,:1])).reshape(192,2,192,2).mean((1,3))
    out = image_diff.analyze_arrays(a,b,method='ssim',classify_ssim=True,native_gradient=energy,
                                    open_kernel=5,close_kernel=7,min_area_px=64)
    mask = image_diff.decode_gray_png(out['binaryMask'])[0] > 0
    recalled = mask[box].sum()
    print(kind, size, 'inside', recalled, 'outside', mask.sum()-recalled)
    if kind in ('noise','mixed'):
        assert mask.sum() == 0
    elif size in (64,128):
        assert recalled > size**2*.8
    else:
        assert out['defects']['counts'].get('review') and not mask.any()
    assert mask.sum()-recalled < .03*(mask.size-size**2)


@pytest.mark.parametrize('kind',['water','fields','urban','forest'])
def test_normal_detail(kind):
    y,x = np.indices((192,192))
    b = {'water':np.sin(y*.7+np.sin(x*.2)), 'fields':np.sin(.7*x+.3*y),
         'urban':((x%19<12)&(y%17<10)).astype(float),
         'forest':np.random.default_rng(67).normal(size=x.shape)}[kind]
    b = (2500+150*b).astype('f')
    a = b+.55*(b-ndi.gaussian_filter(b,1.5))
    assert run(a,b,classify_ssim=True)['defects']['acceptedPixels'] == 0
