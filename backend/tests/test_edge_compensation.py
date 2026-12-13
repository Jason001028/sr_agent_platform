import time

import numpy as np
import pytest

from backend.services import fine_tune as tune


def scene(noise=0, level=40):
    rng = np.random.default_rng(42)
    raw = np.rint(rng.normal(level, noise, (160, 160))).astype(np.uint16)
    raw[10:150, 10:150] = level + 55
    flags = np.full(raw.shape, tune.VALID, np.uint8)
    flags[10:150, 10:150] |= tune.SELECTED | tune.MASK
    return raw, flags


def run(raw, flags, brightness=-55, **kw):
    meta = dict(region=(20, 30, 140, 140), box=(10, 20, 160, 160),
                upper=65535, pivot=95, nodata=None)
    params = dict(brightness=brightness, contrast=0, sharpness=0)
    first = tune.adjust(raw, flags, meta, params)
    final, report = tune.compensate(raw, first, flags, meta, **kw)
    mask = final != first
    assert final.dtype == np.uint16
    assert np.array_equal(final[mask], raw[mask])
    assert not np.any(mask & ((flags & tune.SELECTED == 0) | (flags & tune.VALID == 0)))
    assert mask.sum() == report['restored']
    return mask, report


@pytest.mark.parametrize('side', range(4))
@pytest.mark.parametrize('width', [1, 2, 3])
def test_exact_clipped_strip(side, width):
    raw, flags = scene()
    np.rot90(raw, side)[10:10+width, 10:150] = 40
    truth = (raw == 40) & (flags & tune.SELECTED != 0)
    mask, report = run(raw, flags)
    assert np.array_equal(mask, truth)
    assert report['bands'][0]['length'] == 140
    assert report['bands'][0]['width'] == width


@pytest.mark.parametrize('offset', range(1, 7))
def test_inset(offset):
    raw, flags = scene()
    raw[10+offset, 10:150] = 40
    mask, report = run(raw, flags)
    assert not mask.any()
    assert not report['high']


@pytest.mark.parametrize('side', range(4))
def test_disconnected_texture_and_local_bulge(side):
    raw, flags = scene(level=100)
    view = np.rot90(raw, side)
    view[10:13, 10:150] = 100
    view[15, 10:150] = 100
    view[13, 70:77] = 100
    view[5, 20:150:28] = 350
    mask, report = run(raw, flags, confirm=True)
    restored = np.rot90(mask, side)
    assert restored[10:13, 10:150].all()
    assert not restored[15].any()
    assert not restored[13, 70:77].any()
    assert report['version'] == 'rect-v2'


def test_corner_interruption_and_variable_width():
    raw, flags = scene()
    raw[10, 10:150] = raw[10:150, 10] = 40
    raw[11:13, 45:110] = 40
    raw[10:13, 65:67] = 95
    mask, report = run(raw, flags)
    assert mask.sum() == 279+130-6
    assert len(report['high']) == mask.sum()


def test_single_interior_spot_is_not_part_of_connected_edge():
    raw, flags = scene()
    raw[10, 10:150] = 40
    raw[11, 80] = 40
    mask, _ = run(raw, flags, confirm=True)
    assert mask.sum() == 140 and not mask[11, 80]


@pytest.mark.parametrize('seed', [0, 15, 45, 48, 88, 155])
@pytest.mark.parametrize('sharpness,contrast', [(0, 0), (-50, -20), (50, 20)])
def test_clipped_noisy_water_requires_no_nodata_override(seed, sharpness, contrast):
    raw, flags = scene()
    raw[:13] = np.clip(np.rint(np.random.default_rng(seed).normal(40, 8, (13, 160))), 1, 65535)
    meta = dict(region=(10, 10, 140, 140), box=(0, 0, 160, 160), upper=65535,
                pivot=raw[10:150, 10:150].mean(), nodata=0)
    params = dict(brightness=-55, sharpness=sharpness, contrast=contrast)
    preclip = raw.astype(np.float32)
    first = tune.adjust(raw, flags, meta, params, check_nodata=False, preclip=preclip)
    assert preclip.min() < 0 and first.min() == 0
    final, report = tune.compensate(raw, first, flags, meta, confirm=True, preclip=preclip)
    assert not report.get('failed') and final.min() > 0
    np.testing.assert_array_equal(final[13:], first[13:])
    np.testing.assert_array_equal(final[first == 0], raw[first == 0])


@pytest.mark.parametrize('case', ['clean', 'short', 'dark', 'shore', 'defect', 'missing', 'wide', 'empty'])
def test_reject(case):
    raw, flags = scene()
    if case != 'clean':
        raw[10, 10:150] = 40
    if case == 'short':
        raw[10, 25:150] = 95
    if case == 'dark':
        raw[10, 10:150] = 14
    if case == 'shore':
        raw[2:6] = 120
    if case == 'defect':
        raw[5] = 120
    if case == 'missing':
        flags[:6] = 0
    if case == 'wide':
        raw[10:18, 10:150] = 40
    if case == 'empty':
        flags[:10] = 0
    assert not run(raw, flags)[0].any()


def test_saturated_upper_edge_does_not_restore_an_isolated_interior_clip():
    raw, flags = scene()
    raw[:] = 65505
    raw[12:150, 10:150] = 65450
    raw[80, 80] = 65505
    meta = dict(region=(10, 10, 140, 140), box=(0, 0, 160, 160), upper=65535,
                pivot=65450, nodata=65535)
    params = dict(brightness=55, sharpness=0, contrast=0)
    preclip = raw.astype(np.float32)
    first = tune.adjust(raw, flags, meta, params, check_nodata=False, preclip=preclip)
    assert preclip[10, 10] == 65560 and first[10, 10] == 65535
    final, report = tune.compensate(raw, first, flags, meta, confirm=True, preclip=preclip)
    assert report['restored'] == 280
    assert (final[10:12, 10:150] == 65505).all()
    assert final[80, 80] == 65535


def test_manual_and_nodata():
    raw, flags = scene()
    raw[10, 10:150] = 40
    flags[6] = 0
    flags[10, 53] = tune.MASK
    mask, report = run(raw, flags)
    assert not mask.any() and len(report['medium']) == 139
    assert run(raw, flags, confirm=True)[0].sum() == 139


def test_positive_and_failure(monkeypatch):
    from backend.services import edge_compensation
    raw, flags = scene()
    raw[10, 10:150] = 40
    assert run(raw, flags, 50)[0].sum() == 140
    monkeypatch.setattr(edge_compensation, 'reference', lambda *args: 1/0)
    mask, report = run(raw, flags)
    assert not mask.any() and report['failed']


@pytest.mark.parametrize('noise', [2, 4, 8])
def test_metrics(noise):
    tp = fp = truth_count = area = 0
    start = time.perf_counter()
    for width in (1, 2, 3):
        for brightness in (-50, -55, -60):
            raw, flags = scene(noise, 100)
            truth = np.zeros_like(raw, bool)
            truth[10:10+width, 10:150] = True
            raw[truth] = np.rint(np.random.default_rng(width).normal(100, noise, truth.sum()))
            mask, _ = run(raw, flags, brightness)
            tp += int((truth & mask).sum())
            fp += int((~truth & mask).sum())
            area += int(((flags & tune.SELECTED != 0) & ~truth).sum())
            truth_count += int(truth.sum())
    print(noise, tp, fp, truth_count, area, tp/(tp+fp), tp/truth_count,
          2*tp/(tp+fp+truth_count), (time.perf_counter()-start)*1000/9)
    assert fp == 0 and tp > .85*truth_count


def test_alternating_edge_and_two_close_modes():
    raw, flags = scene()
    raw[10, 10:150:2] = raw[11, 11:150:2] = 40
    assert run(raw, flags)[0].sum() == 140
    raw[2:6] = 52
    assert not run(raw, flags)[0].any()


def test_no_context_and_no_change():
    raw, flags = scene()
    raw[10, 10:150] = 40
    assert not run(raw, flags, 0)[0].any()
    cropped = raw[10:]
    meta = dict(region=(10, 0, 140, 140), box=(0, 0, 160, 150), upper=65535)
    _, report = tune.compensate(cropped, np.zeros_like(cropped), flags[10:], meta)
    assert report['references']['top'] == 0 and not report['restored']
