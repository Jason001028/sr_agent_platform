import sys
from types import SimpleNamespace

import numpy as np
import pytest

from backend.services import fine_tune, repair_auto_tune as auto


@pytest.mark.parametrize('scale,strength,expected', [
    (7, 100, [2004,2092,65535,2204,2221,2205,2156]),
    (15, 100, [2003,2106,65535,2248,2267,2248,2188]),
    (7, -100, [1996,2062,65535,2166,2179,2165,2126]),
    (15, -100, [1997,2048,65535,2122,2133,2122,2094]),
])
def test_scale_native_dn_with_mask_hole(scale, strength, expected):
    pixels = np.tile((2000 + np.round(200*np.cos(np.arange(33)*np.pi/8))).astype('uint16'), (17, 1))
    flags = np.full(pixels.shape, 7, np.uint8)
    flags[8, 14] = 1
    pixels[8, 14] = 65535
    result = fine_tune.adjust(pixels, flags, dict(pivot=2000, upper=65535, nodata=None),
                              dict(brightness=0, contrast=0, sharpness=strength, sharpScale=scale))
    assert result[8, 12:19].tolist() == expected


def test_multiscale_holdout_uses_actual_manual_band():
    y, x = np.indices((98, 98))
    raw = (1700 + 70*np.sin(x*.4) + 50*np.cos(y*.2)).astype(np.uint16)
    reference = raw[1:-1, 1:-1].reshape(48, 2, 48, 2).mean(axis=(1, 3)) + 30
    original, flags = window(raw, reference)
    mask = flags == 7
    groups = {}
    for scale in (7, 15):
        detail = fine_tune.block_advanced.scaled_detail(raw, mask, mask, scale)
        groups[scale] = [original._replace(detail=detail)] * 2
    meta = dict(pivot=1700, upper=4095, nodata=None, current_scale=15, scale_windows=groups)
    current = (0, 30, 0)
    result = auto.score_samples(([original]*8, meta, None, None, 0), current, lambda: None)
    assert result['improved']
    norm = max(8., np.subtract(*np.percentile(np.tile(original.reference, 6), [75, 25])) / 4)
    assert result['quality']['holdout']['current_manual'] == auto.evaluate(groups[15], current, 1700, 4095, (), norm)
    assert 6 <= len(result['alternatives']) <= 31
    for option in result['alternatives']:
        group = groups.get(option.get('sharpScale'), [original]*2)
        trial = auto.evaluate(group, tuple(option[k] for k in auto.KEYS), 1700, 4095, (), norm)
        assert trial['score'] < .98*min(result['quality']['holdout'][k]['score'] for k in ('neutral','current_manual'))


def window(pixels, reference, scale=2):
    flags = np.full(pixels.shape, fine_tune.MASK | fine_tune.VALID, dtype=np.uint8)
    flags[1:-1, 1:-1] |= fine_tune.SELECTED
    flags[5:7, 7:9] = 0  # NoData and a hole in the actual write mask
    target = (flags & fine_tune.SELECTED) != 0
    detail = np.zeros(pixels.shape)
    detail[target] = fine_tune.sharpen_detail(pixels, flags, target)
    return auto.make_window(pixels, flags, detail, reference, (scale, scale)), flags


@pytest.mark.parametrize('scale', [2, 4])
@pytest.mark.parametrize('sharpness', [-24, 24])
def test_candidate_matches_local_publish_at_native_dn(scale, sharpness):
    rng = np.random.default_rng(42)
    raw = rng.integers(500, 2400, size=(34, 34), dtype=np.uint16)
    block = 32 // scale
    _, flags = window(raw, np.ones((block, block)), scale)
    meta = dict(pivot=1400, upper=4095, nodata=None)
    params = dict(brightness=132, sharpness=sharpness, contrast=-15)
    changed = fine_tune.adjust(raw, flags, meta, params)
    reference = changed[1:-1, 1:-1].reshape(block, scale, block, scale).mean(axis=(1, 3))
    candidate, flags = window(raw, reference, scale)
    quality = auto.evaluate([candidate], tuple(params.values()), meta['pivot'], meta['upper'], (), 50)
    assert quality['residual_dn'] == 0
    assert np.array_equal(raw[(flags & fine_tune.SELECTED) == 0], changed[(flags & fine_tune.SELECTED) == 0])


@pytest.mark.parametrize('terrain,expected', [
    ('water', (80, 0, 0)), ('building', (40, 0, 16)), ('field', (-65, 0, -12)),
    ('oversharpened', (0, -24, 0)),
])
def test_recommendation_improves_held_out_synthetic_windows(terrain, expected):
    rng = np.random.default_rng(63)
    y, x = np.indices((98, 98))
    windows = []
    for i in range(8):
        if terrain == 'water':
            raw = np.full(x.shape, 1100 + i % 2)
        elif terrain in ('building', 'oversharpened'):
            raw = 1800 + (x // 9 % 2) * 375 + (y // 14 % 2) * 460 + rng.integers(-4, 5, x.shape)
        else:
            raw = 1800 + x * 4 + y * 7 + (x // 21 % 2) * 150 + i * 8
        raw = raw.astype(np.uint16)
        _, flags = window(raw, np.ones((48, 48)))
        changed = fine_tune.adjust(raw, flags, dict(pivot=1800, upper=4095, nodata=None),
                                   dict(zip(auto.KEYS, expected)))
        reference = changed[1:-1, 1:-1].reshape(48, 2, 48, 2).mean(axis=(1, 3))
        reference[16:18, :4] += 1800  # isolated contradictory samples
        sample, _ = window(raw, reference)
        windows.append(sample)
    alternatives = []
    result, improved, quality = auto.optimize(windows[2:], windows[:2], (5, 0, 0), 1800, 4095,
                                             alternatives=alternatives)
    if terrain == 'water':
        assert alternatives
    for option in alternatives:
        params = tuple(option[key] for key in auto.KEYS)
        assert params not in (result, (5, 0, 0), auto.NEUTRAL)
        reference = np.concatenate([w.reference for w in windows[2:]])
        scale = max(8., np.subtract(*np.percentile(reference, [75, 25])) / 4)
        trial = auto.evaluate(windows[:2], params, 1800, 4095, (), scale)
        assert trial['score'] <= quality['holdout']['recommended']['score'] * 1.05
        assert trial['score'] < quality['holdout']['current_manual']['score'] * .98
    assert improved
    assert abs(result[0] - expected[0]) <= 2
    assert abs(result[2] - expected[2]) <= 1
    if terrain == 'oversharpened':
        assert auto.MIN_AUTO_SHARPNESS <= result[1] < 0
        assert quality['holdout']['recommended']['overshoot_proxy_dn'] < quality['holdout']['neutral']['overshoot_proxy_dn']
    else:
        assert result[1] == 0
    assert quality['holdout']['recommended']['residual_dn'] < quality['holdout']['current_manual']['residual_dn']


def test_dn_only_preserves_existing_detail_settings():
    raw = np.full((34, 34), 1200, dtype=np.uint16)
    sample, _ = window(raw, np.full((16, 16), 1217))
    result, improved, _ = auto.optimize([sample], [sample], (3, 8, 4), 1200, 4095)
    assert improved and result == (17, 8, 4)


def test_no_gain_and_clipping_are_reported():
    raw = np.full((34, 34), 4000, dtype=np.uint16)
    sample, _ = window(raw, np.full((16, 16), 4000))
    assert auto.evaluate([sample], (1000, 0, 0), 4000, 4095, (), 8)['clipped_fraction'] == 1
    assert auto.evaluate([sample], (1000, 0, 0), 4000, 4095, (4095,), 8) is None
    result, improved, _ = auto.optimize([sample], [sample], auto.NEUTRAL, 4000, 4095)
    assert result == auto.NEUTRAL
    assert not improved


def test_quality_auto_tuning_can_exclude_seams_from_the_score():
    raw = np.full((34, 34), 1200, dtype=np.uint16)
    sample, _ = window(raw, np.full((16, 16), 1200))
    seam = sample._replace(exterior=sample.exterior + 80)
    args = (auto.NEUTRAL, 1200, 4095, (), 8)
    baseline = auto.evaluate([sample], *args, seam_weight=0.)
    ignored = auto.evaluate([seam], *args, seam_weight=0.)
    assert ignored['seam_dn'] == baseline['seam_dn'] + 80
    assert ignored['score'] == baseline['score']
    assert auto.evaluate([seam], *args)['score'] > auto.evaluate([sample], *args)['score']


def test_sample_limit_is_applied_before_nosr_reads():
    class Band:
        def __init__(self, value):
            self.value = value
            self.reads = []

        def GetNoDataValue(self):
            return None

        def GetMaskFlags(self):
            return 0

        def ReadAsArray(self, x, y, width, height):
            self.reads.append((x, y, width, height))
            return np.full((height, width), self.value, dtype=np.uint16)

    nosr = Band(1000)
    mask = Band(255)
    nosr.GetMaskBand = lambda: mask
    pixels = np.full((1472, 1472), 1000, dtype=np.uint16)
    flags = np.full_like(pixels, fine_tune.VALID, dtype=np.uint8)
    flags[96:-96, 96:-96] |= fine_tune.MASK | fine_tune.SELECTED
    groups = {7: [], 15: []}
    windows = auto.read_windows(pixels, flags, {'box': (0, 0, 1472, 1472), 'scale_windows': groups},
                                SimpleNamespace(GetRasterBand=lambda _: nosr),
                                auto.ReferenceGrid((2., 2.), (0., 0.), (736, 736)),
                                SimpleNamespace(GMF_ALL_VALID=1))
    assert 2 <= len(windows) == len(nosr.reads) <= 24
    assert mask.reads == nosr.reads
    for group in groups.values():
        assert len(group) == len(windows[::4])
        assert all(np.all(w.detail == 0) for w in group)
    assert max(max(width, height) for _, _, width, height in nosr.reads) <= 48


def test_fractional_cells_use_area_weights_and_exclude_mask_holes():
    y, x = np.indices((20, 20))
    pixels = (10 * x + 100 * y).astype(np.uint16)
    flags = np.full(pixels.shape, fine_tune.VALID, dtype=np.uint8)
    flags[1:-1, 1:-1] |= fine_tune.SELECTED
    flags[2, 2] = 0  # This PAN pixel contributes to NOSR cell (0, 0).
    reference = np.arange(64, dtype=float).reshape(8, 8)
    sample = auto.make_window(pixels, flags, np.zeros_like(pixels), reference, (1.96, 1.96), (.25, .25))
    assert 0 not in sample.reference
    # NOSR column 1 spans [2.21, 4.17) of the window. Rows use [0.25, 2.21).
    # PAN pixel centres here carry piecewise constant DN, including the halo index offset.
    expected = (10 * (3 * .79 + 4 + 5 * .17) + 100 * (.75 + 2 + 3 * .21)) / 1.96
    assert auto.cell_means(sample.raw, sample)[np.where(sample.reference == 1)[0][0]] == pytest.approx(expected)


@pytest.fixture
def reference_dataset(monkeypatch):
    monkeypatch.setitem(sys.modules, 'osgeo', SimpleNamespace(
        gdal=SimpleNamespace(GDT_UInt16=2),
        osr=SimpleNamespace(SpatialReference=lambda wkt: SimpleNamespace(IsSame=lambda other: other.wkt == wkt, wkt=wkt)),
    ))
    band = SimpleNamespace(DataType=2, GetMetadataItem=lambda *_: None, GetScale=lambda: None,
                           GetOffset=lambda: None, GetUnitType=lambda: '')

    def dataset(width, height, geo=None, rpc=None):
        return SimpleNamespace(RasterCount=1, RasterXSize=width, RasterYSize=height, GetRasterBand=lambda _: band,
                               GetProjection=lambda: 'fixture CRS' if geo else '', GetGCPCount=lambda: 0,
                               GetGeoTransform=lambda **_: geo, GetMetadata=lambda key: rpc if key == 'RPC' else {})

    return dataset


def test_sc_fractional_grid_is_verified_by_affine_not_image_dimensions(reference_dataset):
    pan = reference_dataset(30831, 30948, (100000, .5, 0., 350000, 0., -.5))
    nosr = reference_dataset(15730, 15790, (100000.2, .98, 0., 350000, 0., -.98))
    grid = auto.reference_grid(pan, nosr)
    assert grid.scale == pytest.approx((1.96, 1.96))
    assert grid.origin == pytest.approx((.4, 0.))
    nosr.GetGeoTransform = lambda **_: (100020, .98, 0., 350000, 0., -.98)
    with pytest.raises(fine_tune.FineTuneConflict, match='覆盖范围'):
        auto.reference_grid(pan, nosr)


def test_absent_metadata_needs_verified_gf07_pair(reference_dataset):
    pan = reference_dataset(61440, 59360)
    nosr = reference_dataset(30720, 29680)
    with pytest.raises(fine_tune.FineTuneConflict, match='同源 RPC'):
        auto.reference_grid(pan, nosr)
    assert auto.reference_grid(pan, nosr, known_gf07_pair=True).scale == (2., 2.)
    with pytest.raises(fine_tune.FineTuneConflict):
        auto.reference_grid(reference_dataset(49481, 49450), nosr, known_gf07_pair=True)


def test_matching_rpc_only_grids_are_accepted(reference_dataset):
    rpc = {axis + suffix: '1' for axis in ('LONG', 'LAT', 'HEIGHT') for suffix in ('_OFF', '_SCALE')}
    rpc.update({f'{axis}_{term}_COEFF': '1 ' + '0 ' * 19
                for axis in ('SAMP', 'LINE') for term in ('NUM', 'DEN')})
    low = {**rpc, 'SAMP_OFF': '49.5', 'LINE_OFF': '49.5', 'SAMP_SCALE': '50', 'LINE_SCALE': '50'}
    high = {**rpc, 'SAMP_OFF': '97.5', 'LINE_OFF': '97.5', 'SAMP_SCALE': '98', 'LINE_SCALE': '98'}
    pan = reference_dataset(196, 196, rpc=high)
    nosr = reference_dataset(100, 100, rpc=low)
    grid = auto.reference_grid(pan, nosr)
    assert grid.scale == pytest.approx((1.96, 1.96))
    assert grid.origin == pytest.approx((0., 0.))
    low['LINE_NUM_COEFF'] = '2 ' + '0 ' * 19
    with pytest.raises(fine_tune.FineTuneConflict, match='同源 RPC'):
        auto.reference_grid(pan, nosr)


def test_normal_sr_keeps_its_nosr_lookup(monkeypatch):
    binding = SimpleNamespace(polygon_only=False)
    def require_reference(actual):
        assert actual is binding
        raise fine_tune.FineTuneConflict('NOSR unavailable')
    monkeypatch.setattr(auto, 'reference_source', require_reference)
    with pytest.raises(fine_tune.FineTuneConflict, match='NOSR unavailable'):
        auto.check_reference(binding)
    with pytest.raises(fine_tune.FineTuneConflict, match='NOSR unavailable'):
        auto.load_samples(binding, None, None, lambda: None)
