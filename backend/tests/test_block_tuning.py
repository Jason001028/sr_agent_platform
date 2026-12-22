import numpy as np
import pytest

from scripts.bench_block_tuning import scene
from backend.services import block_tuning as bt, fine_tune as ft
from backend.services import block_alignment as alignment


@pytest.mark.parametrize('d', [-10, -6, -3, -2, -1, 1, 2, 3, 6, 10])
@pytest.mark.parametrize('delta', [-120, 120])
def test_align_all_sides(d, delta):
    sample, _ = scene(delta, offset=(d, -d))
    assert alignment.locate(sample, [])['polygon'] == [(96,96),(671,96),(671,191),(96,191)]


def oversized_block(extra, delta, kind):
    (p, f, m), _ = scene(delta, kind=kind)
    x, y = 96-extra, 96-extra
    f[y:192+extra,x:672+extra] |= 6
    f[p == 0] = 0
    return p, f, dict(m, region=(x,y,576+2*extra,96+2*extra))


@pytest.mark.parametrize('extra', [1, 3, 6, 10])
@pytest.mark.parametrize('delta,kind', [(60,'noise'), (-60,'noise'), (120,'nodata'), (30,'')])
def test_oversized_block(extra, delta, kind):
    sample = oversized_block(extra, delta, kind)
    found = alignment.locate(sample, [])
    assert found and found['shifts'] == dict.fromkeys('上下左右', -extra)


@pytest.mark.parametrize('extra', [1, 6, 10])
def test_oversized_half_contrast_edge(extra):
    p, f, m = oversized_block(extra, 120, 'flat')
    p[96,96:672] = p[191,96:672] = p[96:192,96] = p[96:192,671] = 1060
    assert alignment.locate((p,f,m), [])['shifts'] == dict.fromkeys('上下左右', -extra)


def test_oversized_no_false_edge_on_texture_or_separate_steps():
    assert alignment.locate(oversized_block(8, 0, 'noise'), []) is None
    p, f, m = oversized_block(8, 120, 'flat')
    p[92:196,92:676] += 120
    assert alignment.locate((p,f,m), []) is None


def test_align_no_drift_or_neighbor_overlap():
    assert alignment.locate(scene(120, offset=(11, 0))[0], []) is None
    assert alignment.locate(scene(0, kind='flat')[0], []) is None
    other = [(96,96),(103,96),(103,191),(96,191)]
    aligned = alignment.locate(scene(120, offset=(10, 0))[0], [other])
    assert aligned['shifts'] == {'右': -10}
    assert min(x for x, _ in aligned['polygon']) == 106


@pytest.mark.parametrize('side', ['上','下','左','右'])
def test_three_sides_and_two_sides(side):
    sample, _ = scene(120, kind='flat')
    p, f, m = sample
    regions = {'上':np.s_[:96,:], '下':np.s_[192:,:], '左':np.s_[:,:96], '右':np.s_[:,672:]}
    f[regions[side]] = 0
    result = alignment.suggest(sample, bt.ZERO, True, [], lambda: None)
    assert result['improved'] and result['recommended']['brightness'] == -120
    assert side not in result['directions']
    f[regions['上' if side != '上' else '左']] = 0
    assert not alignment.suggest(sample, bt.ZERO, False, [], lambda: None)['improved']


def test_three_sides_reject_conflicting_reference():
    sample, _ = scene(120, kind='flat')
    p, f, m = sample
    f[:96] = 0
    p[:, :96] += 180
    assert not alignment.suggest(sample, bt.ZERO, False, [], lambda: None)['improved']


def test_brightness_only_when_a_local_gap_prevents_full_texture_fit():
    sample, _ = scene(-120, kind='flat')
    sample[1][:96, 100:210] = 0
    result = alignment.suggest(sample, bt.ZERO, False, [], lambda: None)
    assert len(result['directions']) == 4
    assert result['recommended'] == dict(bt.ZERO, brightness=120)


@pytest.mark.parametrize('width', [8, 24, 64])
@pytest.mark.parametrize('inside', [False, True])
def test_three_sides_fading_edge(width, inside):
    sample, _ = scene(120, kind='flat')
    p, f, m = sample
    end = 672 if inside else 672+width//2
    p[96:192, end-width:end] = np.linspace(1120, 1000, width)
    result = alignment.suggest(sample, bt.ZERO, True, [], lambda: None)
    assert result['recommended']['brightness'] == -120
    assert '右' not in result['directions']


@pytest.mark.parametrize('kind', ['partial', 'mixed', 'ramp', 'land', 'saturated'])
def test_three_sides_protect_normal(kind):
    sample, _ = scene(kind=kind)
    sample[1][:,672:] = 0
    assert not alignment.suggest(sample, bt.ZERO, False, [], lambda: None)['improved']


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


def test_local_reference_gap_keeps_double_sided_validation():
    (p, f, m), _ = scene(120, kind='flat')
    f[:96, 100:140] = 0
    result = bt.suggest((p, f, m), bt.ZERO)
    assert result['recommended'] == dict(bt.ZERO, brightness=-120)
    assert result['quality']['coverage'] == 1
    assert result['quality']['initial_coverage'] == 7/8
    mixed = p.copy()
    mixed[96:192, 250:300] -= 120
    assert bt.suggest((mixed, f, m), bt.ZERO)['message'] == bt.MIXED
    f[:96] = 0
    assert not bt.suggest((p, f, m), bt.ZERO)['improved']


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


def test_multiscale_candidates_are_simulated_and_validated():
    from scripts.texture_cases import fixture
    sample, _ = fixture(.8, -.35, 120)
    sample[2]['searchScales'] = True
    result = bt.suggest(sample, bt.ZERO, True)
    trials = result['quality']['candidates']
    assert {t['params'].get('sharpScale', 3) for t in trials} == {3, 7, 15}
    for p in result['alternatives']:
        row = next(t for t in trials if t['params'] == p)
        assert not (row['clipped'] or row['outside'] or row['nodata'])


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
