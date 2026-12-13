import hashlib

import numpy as np

from backend.services import fine_tune as ft


def test_legacy_golden():
    a = np.arange(35, dtype='uint16').reshape(5, 7) ** 2
    flags = np.full(a.shape, ft.VALID | ft.MASK | ft.SELECTED, np.uint8)
    flags[1, 2] = 0
    flags[:, 0] = ft.VALID
    for b, s, c, digest in [
        (13, -58, 29, 'cdbef9589ba4f86629326ef7c5a048604c56c3d2853f70f3a213a8e4047b0a1c'),
        (-40, 100, -50, 'ba2f184c01a2181615083787ab57da2aea5f31de47c8416268d0248bbfbeeca4'),
    ]:
        params = dict(brightness=b, sharpness=s, contrast=c)
        for extra in [{}, dict(gamma=1.0, midTexture=0, denoise=0)]:
            out = ft.adjust(a, flags, dict(pivot=330.5, upper=1023, nodata=None), {**params, **extra})
            assert hashlib.sha256(out).hexdigest() == digest


def test_masks_limits_and_shift():
    rng = np.random.default_rng(31)
    p = dict(brightness=5, sharpness=14, contrast=11, gamma=0.72, midTexture=90, denoise=65)
    for shape in [(1, 1), (1, 576), (96, 2), (64, 128)]:
        a = rng.integers(810, 900, shape, dtype=np.uint16)
        valid = rng.random(shape) > 0.15
        valid[0, 0] = True
        flags = valid.astype('uint8') * 7
        a[~valid] = 0

        def adjust(x, params=p, upper=4095, cache=None):
            meta = dict(pivot=x[valid].mean(), upper=upper, nodata=0)
            return ft.adjust(x, flags, meta, params, cache=cache)

        np.testing.assert_array_equal(adjust(a, dict(brightness=0, sharpness=0, contrast=0)), a)
        out = adjust(a)
        assert (out[valid] > 0).all() and (out[~valid] == 0).all()
        for shift in (-300, 300):
            other = np.where(valid, a.astype(int) + shift, 65535).astype('uint16')
            np.testing.assert_array_equal(adjust(other)[valid], out[valid] + float(shift))
        flat = np.where(valid, 850, 0).astype('uint16')
        assert (adjust(flat)[valid] == 855).all()
        assert (adjust(a, dict(p, brightness=1000), 1023)[valid] == 1023).all()
        cache = {}
        for key, value in [
            ('denoise', 25),
            ('gamma', 1.46),
            ('midTexture', -70),
            ('sharpness', -22),
            ('contrast', 18),
            ('brightness', 1),
        ]:
            q = dict(p, **{key: value})
            np.testing.assert_array_equal(adjust(a, q, cache=cache), adjust(a, q))
        np.testing.assert_array_equal(adjust(a, dict(p, brightness=6))[valid], out[valid] + 1)


def test_gamma_and_contract():
    import pytest
    from backend.api.fine_tune import ApplyRequest
    from backend.services.block_advanced import curve

    p = dict(token='test', brightness=0, sharpness=0, contrast=0)
    assert ApplyRequest(**p).gamma == 1
    assert ApplyRequest(**p, gamma=1.080000001).gamma == 1.08
    for bad in [
        dict(gamma='1'),
        dict(gamma=0.49),
        dict(midTexture=-101),
        dict(denoise=True),
        dict(denoise=101),
    ]:
        with pytest.raises(ValueError):
            ApplyRequest(**p, **bad)
    a = np.arange(4096)
    for g in [0.5, 1, 2]:
        out = curve(a, (1800, 2100), g)
        assert np.all(np.diff(out) > 0) and np.median(out) == np.median(a)
        assert out[-1] - out[-2] == 1
