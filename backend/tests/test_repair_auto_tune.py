import numpy as np
import pytest
from types import SimpleNamespace

from backend.services import fine_tune, repair_auto_tune as auto


def window(pixels, reference, scale=2):
    flags = np.full(pixels.shape, fine_tune.MASK | fine_tune.VALID, dtype=np.uint8)
    flags[1:-1, 1:-1] |= fine_tune.SELECTED
    flags[5:7, 7:9] = 0  # NoData and a hole in the actual write mask
    target = (flags & fine_tune.SELECTED) != 0
    detail = np.zeros(pixels.shape)
    detail[target] = fine_tune.sharpen_detail(pixels, flags, target)
    return auto.make_window(pixels, flags, detail, reference, (scale, scale)), flags


@pytest.mark.parametrize('scale', [2, 4])
def test_candidate_matches_local_publish_at_native_dn(scale):
    rng = np.random.default_rng(42)
    raw = rng.integers(500, 2400, size=(34, 34), dtype=np.uint16)
    block = 32 // scale
    _, flags = window(raw, np.ones((block, block)), scale)
    meta = dict(pivot=1400, upper=4095, nodata=None)
    params = dict(brightness=132, sharpness=24, contrast=-15)
    changed = fine_tune.adjust(raw, flags, meta, params)
    reference = changed[1:-1, 1:-1].reshape(block, scale, block, scale).mean(axis=(1, 3))
    candidate, flags = window(raw, reference, scale)
    quality = auto.evaluate([candidate], tuple(params.values()), meta['pivot'], meta['upper'], (), 50)
    assert quality['residual_dn'] == 0
    assert np.array_equal(raw[(flags & fine_tune.SELECTED) == 0], changed[(flags & fine_tune.SELECTED) == 0])


@pytest.mark.parametrize('terrain,expected', [('water', (80, 0, 0)), ('building', (40, 0, 16)), ('field', (-65, 0, -12))])
def test_recommendation_improves_held_out_synthetic_windows(terrain, expected):
    rng = np.random.default_rng(63)
    y, x = np.indices((98, 98))
    windows = []
    for i in range(8):
        if terrain == 'water':
            raw = np.full(x.shape, 1100 + i % 2)
        elif terrain == 'building':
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
    result, improved, quality = auto.optimize(windows[2:], windows[:2], (5, 0, 0), 1800, 4095)
    assert improved
    assert abs(result[0] - expected[0]) <= 2
    assert abs(result[2] - expected[2]) <= 1
    assert result[1] == 0
    assert quality['holdout']['recommended']['residual_dn'] < quality['holdout']['current_manual']['residual_dn']


def test_no_gain_and_clipping_are_reported():
    raw = np.full((34, 34), 4000, dtype=np.uint16)
    sample, _ = window(raw, np.full((16, 16), 4000))
    assert auto.evaluate([sample], (1000, 0, 0), 4000, 4095, (), 8)['clipped_fraction'] == 1
    assert auto.evaluate([sample], (1000, 0, 0), 4000, 4095, (4095,), 8) is None
    result, improved, _ = auto.optimize([sample], [sample], auto.NEUTRAL, 4000, 4095)
    assert result == auto.NEUTRAL
    assert not improved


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
    windows = auto.read_windows(pixels, flags, {'box': (0, 0, 1472, 1472)},
                                SimpleNamespace(GetRasterBand=lambda _: nosr), (2, 2),
                                SimpleNamespace(GMF_ALL_VALID=1))
    assert 2 <= len(windows) == len(nosr.reads) <= 24
    assert mask.reads == nosr.reads
    assert max(max(width, height) for _, _, width, height in nosr.reads) <= 48
