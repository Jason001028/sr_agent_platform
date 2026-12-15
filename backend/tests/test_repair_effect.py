from PIL import Image
import numpy as np
import pytest
import tifffile

from backend.services.repair_effect import assess_repair_effect


def test_effect_measures_only_the_submitted_mask(tmp_path):
    before = np.zeros((16, 16), dtype=np.uint16)
    after = before.copy()
    after[:, 8:] = 80
    mask = np.ones((16, 16), dtype=np.uint8) * 255

    def write(name, data):
        path = tmp_path / (name + ".tif")
        Image.fromarray(data).save(path)
        return str(path)

    binding = {
        "job_id": "17",
        "backup": {"path": write("before", before)},
        "output": {"path": write("after", after)},
        "mask": {"path": write("mask", mask), "sha256": "fixture"},
        "regions": [{"candidate_id": "r1", "bbox": [0, 0, 15, 15]}],
    }
    report = assess_repair_effect("scene", "17", binding)
    assert report["regions"][0]["gradient_p98"]["delta"] == 80
    mask[:, 8:] = 0
    binding["mask"]["path"] = write("partial-mask", mask)
    report = assess_repair_effect("scene", "17", binding)
    assert report["regions"][0]["gradient_p98"]["delta"] == 0
    assert report["regions"][0]["metrics"]["mask_boundary_jump_dn"]["delta"] == 80
    binding["output"]["path"] = binding["backup"]["path"]
    unchanged = assess_repair_effect("scene", "17", binding)
    assert unchanged["regions"][0]["findings"] == ["coverage_gap"]


def test_paired_edge_width_halo_and_banding_direction():
    from backend.services.repair_effect import _measure

    old = np.tile(np.interp(np.arange(40), [0, 17, 22, 39], [50, 50, 150, 150]), (32, 1))
    new = np.tile(np.r_[np.full(19, 50), 43, 157, np.full(19, 150)], (32, 1))
    valid = np.ones(old.shape, dtype=bool)
    result = _measure(old, new, valid, valid, valid)
    assert result["metrics"]["edge_width_px"]["delta"] < 0
    assert result["metrics"]["edge_halo_fraction"]["delta"] > 0
    reverse = _measure(new, old, valid, valid, valid)
    assert reverse["metrics"]["edge_width_px"]["delta"] > 0
    striped = old + np.arange(32)[:, None] % 2 * 4
    result = _measure(striped, old, valid, valid, valid)
    assert result["metrics"]["row_banding_dn"]["delta"] < 0


def test_shift_in_stable_context_blocks_comparison():
    from backend.services.repair_effect import _measure

    old = np.random.default_rng(20).uniform(20, 200, (32, 32))
    new = np.roll(old, 1, axis=1)
    valid = np.ones(old.shape, dtype=bool)
    mask = np.zeros(old.shape, dtype=bool)
    mask[10:22, 10:22] = True
    result = _measure(old, new, valid, mask, mask)
    assert result["evidence_gap"] == "registration_shift"
    assert result["shift_yx"] == [0, 1]


def _report(tmp_path, before, after, nosr=None, mask=None, bbox=None):
    scene = tmp_path / 'GF07B04_PMS_20261001000000_L1_PAN'
    scene.mkdir()
    h, w = before.shape
    binding = {'job_id': '17', 'regions': [{'candidate_id': 'r1', 'bbox': bbox or [0, 0, w-1, h-1]}]}
    rasters = [('backup', 'PAN_old_latest.tif', before), ('output', 'PAN.tif', after),
               ('mask', 'PAN_mask.tif', mask if mask is not None else np.ones(before.shape, np.uint8))]
    if nosr is not None:
        rasters.append(('nosr', 'PAN_ori.tif', nosr))
    for role, name, pixels in rasters:
        path = scene / name
        tifffile.imwrite(path, np.asarray(pixels).astype(np.uint8 if role == 'mask' else np.uint16),
                         rowsperstrip=16)
        binding[role] = {'path': str(path)}
    binding['mask']['sha256'] = 'fixture'
    signatures = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in scene.iterdir()}
    result = assess_repair_effect('scene', '17', binding)
    assert {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in scene.iterdir()} == signatures
    return result


@pytest.mark.parametrize('offset,label', [(-7, 'dark_bias'), (9, 'bright_bias')])
def test_signed_water_dn_bias(tmp_path, offset, label):
    before = np.full((64, 80), 1200, dtype=np.uint16)
    result = _report(tmp_path, before, before.astype(int) + offset, before[::2, ::2])
    region = result['regions'][0]
    assert result['version'] == 'paired-dn.v3'
    assert region['radiometry']['interpretation'] == label
    assert region['radiometry']['median_bias_dn'] == offset
    assert region['radiometry']['residual_p10_p50_p90_dn'] == [offset] * 3
    assert region['conclusion'] == 'regressed'
    assert result['sampling']['windows'] == 1
    assert result['sampling']['native_payload_bytes'] > 0


def test_low_frequency_contrast_is_distinct_from_signed_bias(tmp_path):
    nosr = np.tile(np.arange(40) * 4 + 1100, (32, 1))
    before = nosr.repeat(2, axis=0).repeat(2, axis=1)
    after = 1178 + (before - 1178) * .4
    region = _report(tmp_path, before, after, nosr)['regions'][0]
    assert region['radiometry']['interpretation'] == 'contrast_shift'
    assert 'contrast_mismatch' in region['findings']
    assert 'radiometric_bias' not in region['findings']


def test_blur_and_ringing_are_separate_risks(tmp_path):
    old = np.tile(np.interp(np.arange(40), [0, 17, 22, 39], [50, 50, 150, 150]), (32, 1))
    sharp = np.tile(np.r_[np.full(19, 50), 43, 157, np.full(19, 150)], (32, 1))
    for name, before, after, finding in (
            ('blur', sharp, old, 'blur_regression'), ('halo', old, sharp, 'oversharpening')):
        folder = tmp_path / name
        folder.mkdir()
        region = _report(folder, before, after)['regions'][0]
        assert finding in region['findings']
        assert region['conclusion'] == 'regressed'


@pytest.mark.parametrize('delta,flagged', [(.35, False), (.5, True)])
def test_blur_threshold_requires_visible_widening(delta, flagged):
    from SR_code.variants.repair_effect_metrics import _interpret

    result = _interpret({
        'valid_pixels': 1024, 'matched_edges': 12,
        'metrics': {
            'edge_width_px': {'before': 1., 'after': 1. + delta, 'delta': delta},
            'edge_halo_fraction': {'before': 0., 'after': 0., 'delta': 0.},
        },
    })
    assert ('blur_regression' in result['findings']) is flagged


def test_irregular_mask_seam_remains_diagnostic_only(tmp_path):
    scene = np.tile(np.r_[np.full(32, 1000), np.full(32, 1400)], (64, 1))
    mask = np.zeros(scene.shape, dtype=np.uint8)
    mask[8:56, 12:40] = 1
    mask[15:30, 40:48] = 1
    for name, offset in (('unchanged', 0), ('dark', -14)):
        folder = tmp_path / name
        folder.mkdir()
        region = _report(folder, scene, scene + offset * mask.astype(int), mask=mask)['regions'][0]
        assert 'seam_artifact' not in region['findings']
        assert 'seam_artifact' not in region['regressions']
        if offset:
            assert region['seam']['interpretation'] == 'dark_seam'
            assert region['seam']['new_jump_p95_dn'] == 14
            assert region['coverage']['uncovered_pixels'] > 0


def test_interior_shift_and_stripe_trends(tmp_path):
    texture = np.random.default_rng(20).integers(1000, 1400, size=(64, 64))
    folder = tmp_path / 'shift'
    folder.mkdir()
    region = _report(folder, texture, np.roll(texture, 2, axis=1))['regions'][0]
    assert region['structure']['shift_yx'] == [0, 2]
    assert 'structure_misalignment' in region['findings']
    for i, (amplitude, trend) in enumerate(((0, 'reduced'), (16, 'unchanged'), (30, 'increased'))):
        folder = tmp_path / str(i)
        folder.mkdir()
        stripes = np.arange(64)[:, None] % 2 * np.ones((64, 64))
        region = _report(folder, 1200 + 16 * stripes, 1200 + amplitude * stripes)['regions'][0]
        assert region['banding']['row']['trend'] == trend
        assert ('residual_banding' in region['findings']) == (amplitude > 0)
        assert region['conclusion'] == {'reduced': 'improved', 'unchanged': 'inconclusive',
                                        'increased': 'regressed'}[trend]


def test_large_box_is_sampled_with_bounded_native_windows(tmp_path):
    before = np.full((1400, 1600), 1200, dtype=np.uint16)
    result = _report(tmp_path, before, before)
    assert result['sampling']['windows'] == 5
    assert all(max(win['bbox'][2] - win['bbox'][0], win['bbox'][3] - win['bbox'][1]) <= 512
               for win in result['regions'][0]['windows'])
    assert result['regions'][0]['coverage']['scope'] == 'sampled_candidate'
    assert result['regions'][0]['conclusion'] == 'inconclusive'


def test_double_edge_with_radiometric_improvement_is_mixed(tmp_path):
    old_profile = np.r_[np.full(20, 1000), np.full(20, 1200)]
    reference = np.tile(old_profile, (40, 1))
    degraded = np.tile(np.r_[np.full(18, 1000), np.full(4, 1100), np.full(18, 1200)], (40, 1))
    region = _report(tmp_path, reference - 30, degraded, reference[::2, ::2])['regions'][0]
    assert region['radiometry']['median_absolute_error_dn']['delta'] < 0
    assert 'edge_duplication' in region['findings']
    assert region['conclusion'] == 'mixed'

