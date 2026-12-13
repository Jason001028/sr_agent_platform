import numpy as np
import pytest

from scripts.bench_block_tuning import scene
from backend.services import block_tuning as bt, fine_tune as ft


@pytest.mark.parametrize('d', [0]+[sign*k for k in (10,30,60,61,120,240,300) for sign in (-1,1)])
def test_translation_and_repeat(d):
    fixed = None
    for shift in (-300,0,300):
        sample, clean = scene(d, shift)
        p, flags, meta = sample
        result = bt.suggest(sample, bt.ZERO, True)
        params = result['recommended']
        assert abs(params['brightness']+d) <= 2
        assert params['contrast'] == params['sharpness'] == 0
        assert result['improved'] == bool(d)
        out = ft.adjust(p, flags, meta, params)
        np.testing.assert_array_equal(out[flags==1], p[flags==1])
        assert np.max(abs(out-clean)) <= 2
        if fixed is not None:
            assert params == fixed
        fixed = params
    assert bt.suggest(sample, fixed, True)['recommended'] == fixed


@pytest.mark.parametrize('d', [-300,-61,-10,0,10,61,300])
def test_constant_and_transposed(d):
    (p,f,m),_ = scene(d,kind='flat')
    sample = p.T,f.T,dict(m,box=(0,0,288,768),region=(96,96,96,576))
    assert bt.suggest(sample,bt.ZERO)['recommended'] == dict(bt.ZERO,brightness=-d)


@pytest.mark.parametrize('kind', ['partial','mixed','ramp','land','border','saturated'])
def test_protect_normal(kind):
    manual = dict(bt.ZERO,brightness=-3)
    result = bt.suggest(scene(kind=kind)[0],manual)
    assert not result['improved']
    assert result['recommended'] == manual
    if kind == 'partial':
        assert max(abs(x) for x in result['quality']['before'][-2:]) < 4


@pytest.mark.parametrize('dx,dy', [(d,0) for d in (-3,-2,-1,1,2,3)]+[(0,d) for d in (-3,-2,-1,1,2,3)])
def test_offset(dx,dy):
    result = bt.suggest(scene(120,offset=(dx,dy))[0],bt.ZERO,True)
    assert not result['improved']


@pytest.mark.parametrize('kind', ['diagonal','noise','spots','nodata','peaks','trend'])
def test_bright_stripe(kind):
    sample,_ = scene(120,trend=kind=='trend',kind=kind)
    r = bt.suggest(sample,bt.ZERO,True)
    assert abs(r['recommended']['brightness']+120) <= 5
    assert r['recommended']['sharpness'] == 0
    assert not any(c['outside'] or c['nodata'] for c in r['quality']['candidates'])
    if kind == 'peaks':
        assert bt.CLIPPED in r['message']


@pytest.mark.parametrize('kind', ['low','high','sharp','blur','combo'])
def test_texture_benefit(kind):
    sample,clean = scene(30,kind=kind)
    params = bt.suggest(sample,bt.ZERO,True)['recommended']
    err = abs(ft.adjust(*sample,params)-clean).mean()
    if kind in ('low','high'):
        assert params['sharpness'] == 0
        assert err < abs(ft.adjust(*sample,dict(params,contrast=0))-clean).mean()
    else:
        assert err < abs(ft.adjust(*sample,dict(params,sharpness=0))-clean).mean()


def test_known_neighbor_and_batch_protection():
    sample,_ = scene(120,kind='neighbor')
    other = [(96,32),(671,32),(671,93),(96,93)]
    assert bt.suggest(sample,bt.ZERO,neighbors=[other])['message'] == bt.INSUFFICIENT
    for d in (0,-120,120):
        sample,_ = scene(d)
        patch = ft.adjust(*sample,dict(bt.ZERO,brightness=-120))[96:192,96:672]
        if d == 120:
            bt.check_batch(sample,patch,[])
        else:
            with pytest.raises(ValueError):
                bt.check_batch(sample,patch,[])


def test_square_and_no_new_nodata():
    p = np.full((288,288),500,np.uint16)
    f = np.ones_like(p,np.uint8)
    f[96:192,96:192] = 7
    p[f==7] += 240
    m = dict(region=(96,96,96,96),box=(0,0,288,288),rectangle=True,upper=4095,nodata=0,pivot=740)
    r = bt.suggest((p,f,m),bt.ZERO,True)
    assert r['recommended']['brightness'] == -240
    p[120,120] = 240
    assert not bt.suggest((p,f,m),bt.ZERO,True)['improved']


@pytest.mark.parametrize("gain,detail", [(g,s) for g in (.8,1.2) for s in (-.35,.35)])
@pytest.mark.parametrize("delta", [0,120,240,-120])
def test_joint_texture_and_batch(gain, detail, delta):
    from scripts.texture_cases import fixture
    sample, clean = fixture(gain,detail,delta)
    result = bt.suggest(sample,bt.ZERO,True)
    q = result["recommended"]
    assert result["quality"]["search_count"] >= 361
    assert q["contrast"]*(1-gain)>0 and q["sharpness"]*detail<0
    assert abs(q["brightness"]+delta)<=1
    out = ft.adjust(*sample,q)
    bt.check_batch(sample,out[96:192,96:672],[])
    assert abs(out-clean)[sample[1]==7].mean()<1
    assert bt.suggest(fixture(gain,detail,delta+300)[0],bt.ZERO,True)["recommended"] == dict(
        q,brightness=q["brightness"]-300)


@pytest.mark.parametrize("gain,detail,c,s", [
    (.9,0,11,0),(1.1,0,-9,0),(.7,0,43,0),(1,-.25,0,38),
    (1,-.35,0,63),(1,-.5,0,100),(1,.15,0,-12),(1,.35,0,-23)])
def test_texture_range(gain,detail,c,s):
    from scripts.texture_cases import fixture
    sample,_ = fixture(gain,detail)
    q = bt.suggest(sample,bt.ZERO)["recommended"]
    assert abs(q["contrast"]-c)<=4 and abs(q["sharpness"]-s)<=4
    assert bt.suggest(sample,q)["recommended"]==q

def test_texture_global_shift_vertical_and_mask():
    from scripts.texture_cases import fixture
    (p,f,m),_ = fixture(.8,.35,120)
    q = bt.suggest((p,f,m),bt.ZERO)["recommended"]
    for shift in (-300,300):
        shifted = (p.astype(int)+shift).astype(p.dtype)
        sample = shifted.T,f.T,dict(m,box=(0,0,288,768),region=(96,96,96,576),
                                   pivot=m["pivot"]+shift)
        assert bt.suggest(sample,bt.ZERO)["recommended"] == q
        out = ft.adjust(*sample,q)
        np.testing.assert_array_equal(out[f.T==1], shifted.T[f.T==1])
