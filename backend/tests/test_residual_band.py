import numpy as np
import pytest
from backend.services.residual_band import detect, blend, texture_fill

BOX = (16, 16, 224, 128)


def test_brush_respects_roi_holes_zero_strength_and_overlapping_stamps():
    src = np.full((80, 128), 1200, dtype=np.uint16)
    src[37:43] = 1450
    src[40, 50] = 0
    stamps = [(x, 40, 8) for x in range(10, 121, 3)]
    def preview(points):
        return texture_fill(src, src != 0, (16, 16, 96, 48), None, points, False, 4095)
    candidate = preview(stamps)
    out, stats = blend(src, candidate, 100, 0)
    assert stats['changed'] and out[40, 50] == 0
    assert np.array_equal(out[:, :16], src[:, :16])
    assert np.array_equal(out[:, 112:], src[:, 112:])
    assert np.array_equal(blend(src, candidate, 0, 0)[0], src)
    assert np.array_equal(blend(src, preview(stamps*2), 100, 0)[0], out)
    assert np.abs(out[37:43, 32:48].astype(float)-1200).mean() < 3
    assert not blend(src, preview([]), 100, 0)[1]['changed']


def test_fusion_reduces_coarse_line_contrast_without_touching_distant_pixels():
    clean, src, mask = scene(8, 3, -120)
    valid = src > 0
    detection = detect(src, valid, BOX, sensitivity=90)
    out, stats = blend(src, texture_fill(src, valid, BOX, detection, [], True, 4095), 100, 0)
    assert stats['count'] and np.array_equal(out[:60], src[:60])
    def coarse_error(a):
        return abs((a.astype(float)-clean).reshape(20,8,32,8).mean(axis=(1,3))).max()
    assert coarse_error(out) < .25 * coarse_error(src)


def test_brush_rejects_missing_reference_and_invalid_radius():
    src = np.ones((10, 10), dtype=np.uint16)
    for radius in (0, 49, 20):
        with pytest.raises(ValueError):
            texture_fill(src, src > 0, (0, 0, 10, 10), None, [(5,5,radius)], False, 4095)


def scene(case, width=2, delta=-120):
    y, x = np.indices((160, 256))
    z = 1000 + 11*np.sin(.23*x+.14*y) + np.random.default_rng(17).normal(0, 2, x.shape)
    if case == 10:
        z += 12*np.sin(.32*x-.36*y)
    if case == 13:
        z += .35*x + .01*y*y
    if case == 11:
        z[60:64, 80:87] += 320
        z[80, 105] += 800
    if case == 12:
        z[x > 160+.3*y] += 500
        z[58:61] += 130
        z[abs(x-y)<2] += 180
    if case == 15:
        z[:, :60] = 0
    clean = np.rint(z).astype('uint16')
    mask = (y>=78)&(y<78+width)&(x>=38)&(x<218)
    if case == 3:
        mask = (x>=90)&(x<93)&(y>=25)&(y<135)
    if case == 8:
        mask &= x%33 > 2
    if case == 9:
        mask = ((y>=45)&(y<110)&((x==45)|(x==195)|(x==120))) | (
            (x>=45)&(x<=195)&((y==45)|(y==109)|(y==75)))
    if case in (11,12,14):
        mask[:] = False
    mask &= clean != 0
    damaged = clean.copy()
    damaged[mask] = 0 if case <= 3 else clean[mask].astype(int)+delta
    return clean, damaged, mask


CASES = [(1,1,0),(2,2,0),(3,3,0),(4,5,180),(5,8,-120)] + [
    (6 if d>0 else 7,2,d) for d in (30,120,240,-30,-120,-240)] + [(i,2,-120) for i in range(8,17)]


@pytest.mark.parametrize('case,width,delta', CASES)
def test_pan(case,width,delta):
    truth, image, mask = scene(case,width,delta)
    d = detect(image, truth>0, BOX, original=truth if case==16 else None)
    out, stats = blend(image,d,100,None)
    assert np.array_equal(blend(image,d,0,None)[0],image)
    assert np.array_equal(out[~mask],image[~mask])
    if mask.any():
        assert stats['changed'] >= .91*mask.sum()
        assert abs(out.astype(float)-truth)[mask].mean() < 12
    if case==16:
        assert np.array_equal(out,truth)


def test_noise_and_sensitivity():
    truth,image,mask=scene(6,2,30)
    noisy=(image+np.random.default_rng(5).normal(0,8,image.shape)).astype('uint16')
    counts=[]
    for s in (50,90):
        result,stats=blend(noisy,detect(noisy,truth>0,BOX,sensitivity=s),100,0)
        assert np.array_equal(result[~mask], noisy[~mask])
        counts.append(stats['changed'])
    assert counts[1] > counts[0] > .8*mask.sum()


def test_clipping_invalid_and_direction():
    truth,image,mask=scene(4,5,180)
    image[mask]=65535
    image[78:83,50:54]=0
    out,_=blend(image,detect(image,image>0,BOX),100,0)
    assert np.array_equal(out[image==0], image[image==0])
    assert np.all(out[image==65535] < 1100)
    assert np.array_equal(out[~mask],image[~mask])
    truth,image,mask=scene(6,16,120)
    out,_=blend(image,detect(image,truth>0,BOX,width=16),100,0)
    assert (out[mask]!=image[mask]).all()


@pytest.mark.parametrize('vertical', [False, True])
def test_five_pixel_references_reject_two_contaminated_neighbours(vertical):
    image = np.full((64, 96), 1000, dtype=np.uint16)
    image[30:35, 20:76] = 980
    image[32, 20:76] = 0
    if vertical:
        image = image.T
    box = (24, 12, 16, 72) if vertical else (12, 24, 72, 16)
    valid = np.ones_like(image, dtype=bool)
    out, _ = blend(image, detect(image, valid, box, width=1), 100, None)
    assert np.all(out[image == 0] == 1000)
    assert np.array_equal(out[image != 0], image[image != 0])


def test_bounds():
    truth,image,_=scene(5,8)
    for kw in [dict(direction='vertical'),dict(width=7)]:
        assert not detect(image,truth>0,BOX,**kw)[2]
    d=detect(image,truth>0,(55,65,80,40),'horizontal')
    out,_=blend(image,d,50,0)
    assert np.array_equal(out[:,:55], image[:,:55])
    assert np.array_equal(out[:,135:], image[:,135:])
    assert np.all(out[78,55:135]>image[78,55:135])
