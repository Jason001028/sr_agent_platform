import json
from pathlib import Path

import numpy as np
import pytest
import tifffile

from backend.services import mss_land, mss_water
from backend.tests.test_mss_water import MSS, XML, geo, scene


@pytest.fixture
def execution_scene(scene, tmp_path, monkeypatch):
    pan, mss, xml = scene
    pixels = np.full((24, 40), 65, np.uint16)
    pixels[10, 31] = 65535
    tifffile.imwrite(pan, pixels, extratags=geo(1) + [(42113, 's', 0, '65535', False)], metadata=None)
    spectral = np.zeros((12, 20, 4), np.uint8)
    spectral[:, :8, 1], spectral[:, :8, 3] = 90, 20
    spectral[:, 8:10, 1], spectral[:, 8:10, 3] = 25, 50
    spectral[:, 10:, 1], spectral[:, 10:, 3] = 10, 100
    tifffile.imwrite(mss, spectral, photometric='rgb', extrasamples=['unspecified'],
                     extratags=geo(2), metadata=None)
    xml.write_text(XML.replace('<ProductInfo>',
                               f'<ProductInfo><SceneID>{MSS}</SceneID><ProductType>MSS</ProductType>'),
                   encoding='utf-8')
    path = tmp_path / 'profile.json'
    profile = dict(profile_id='synthetic', verification_ref='synthetic-control-points',
                   satellite='SAT', sensor='PMS', registration_method=mss_land.METHOD,
                   land_threshold=-0.2, water_threshold=0.3, shoreline_pan_pixels=1,
                   registration_error_pan_pixels=0.5)
    path.write_text(json.dumps(profile), encoding='utf-8')
    monkeypatch.setenv('SR_MSS_EXEC_PROFILE', str(path))
    return pan, mss, xml, path, profile


def test_constraint_rejects_water_uncertainty_and_pan_nodata(execution_scene, tmp_path):
    pan, _, _, profile_path, profile = execution_scene
    candidate = tmp_path / 'candidate.tif'
    mask = np.zeros((24, 40), np.uint8)
    mask[6:18, 5:35] = 255
    tifffile.imwrite(candidate, mask, compression='deflate', rowsperstrip=5, metadata=None)
    candidates = [{'candidate_id': 'water', 'bbox': [5, 6, 8, 12]},
                  {'candidate_id': 'shoreline', 'bbox': [17, 6, 28, 12]}]
    evidence = mss_land.build(pan, candidate, tmp_path / 'execution', candidates)
    classes = tifffile.imread(evidence['classification']['path'])
    final = tifffile.imread(evidence['final_mask']['path'])
    assert classes[9, 9] == mss_land.WATER
    assert classes[9, 18] == mss_land.UNCERTAIN
    assert classes[9, 31] == mss_land.LAND
    assert classes[10, 31] == mss_land.UNCERTAIN
    np.testing.assert_array_equal(final > 0, (mask > 0) & (classes == mss_land.LAND))
    assert evidence['stats']['excluded'] == evidence['stats']['clipped'] == 1
    assert evidence['stats']['executable'] == 1
    assert mss_land.build(pan, candidate, tmp_path / 'execution', candidates) == evidence
    final_path = Path(evidence['final_mask']['path'])
    final_path.write_bytes(b'changed')
    with pytest.raises(mss_land.WaterUnavailable, match='证据已变化'):
        mss_land.verify(pan, evidence)
    profile['shoreline_pan_pixels'] = 2
    profile_path.write_text(json.dumps(profile), encoding='utf-8')
    with pytest.raises(mss_land.WaterUnavailable, match='Profile 已变化'):
        mss_land.verify(pan, evidence)


@pytest.mark.parametrize("suffix", [".rpb", ".prj"])
def test_execution_blocks_unsupported_alignment_and_missing_profile(execution_scene, monkeypatch, suffix):
    pan, mss, _, _, _ = execution_scene
    sidecar = mss.with_suffix(suffix)
    sidecar.touch()
    with pytest.raises(mss_land.WaterUnavailable) as failed:
        mss_land.preflight(pan)
    assert failed.value.code == 'registration_required'
    sidecar.unlink()
    monkeypatch.delenv('SR_MSS_EXEC_PROFILE')
    with pytest.raises(mss_land.WaterUnavailable) as failed:
        mss_land.preflight(pan)
    assert failed.value.code == 'execution_profile'


def test_no_candidates_preserves_evidence_without_executable_pixels(execution_scene, tmp_path):
    pan, mss, _, _, _ = execution_scene
    evidence = mss_land.build(pan, None, tmp_path / 'execution', [])
    assert evidence['candidate_mask'] is None
    assert evidence['stats']['executable'] == evidence['stats']['executable_pixels'] == 0
    assert not tifffile.imread(evidence['final_mask']['path']).any()
    assert mss_land.verify(pan, evidence)['revision'] == evidence['revision']
    mss.unlink()
    with pytest.raises(mss_land.WaterUnavailable) as failed:
        mss_land.verify(pan, evidence)
    assert failed.value.code == 'missing_mss'


def test_land_mask_excludes_both_sides_of_previous_water_area_limit(execution_scene, tmp_path):
    pan, mss, *_ = execution_scene
    tifffile.imwrite(pan, np.full((320, 880), 65, np.uint16), extratags=geo(1), metadata=None)
    spectral = np.zeros((160, 440, 4), np.uint8)
    spectral[:, :, [1, 3]] = [10, 100]
    spectral[10:135, 5:205, [1, 3]] = [90, 20]
    spectral[10:135, 220:420, [1, 3]] = [90, 20]
    spectral[135, 220, [1, 3]] = [90, 20]
    tifffile.imwrite(mss, spectral, photometric='rgb', extrasamples=['unspecified'],
                     extratags=geo(2), metadata=None)
    product = mss_water.plan_water(pan)
    mss_water.generate_water(product)
    water = (tifffile.imread(product[1] / 'water.tif') == 1).repeat(2, 0).repeat(2, 1)
    assert (np.count_nonzero(water[:, :430]), np.count_nonzero(water[:, 430:])) == (100_000, 100_004)
    candidate = tmp_path / 'candidate.tif'
    tifffile.imwrite(candidate, np.full(water.shape, 255, np.uint8), metadata=None)
    evidence = mss_land.build(pan, candidate, tmp_path / 'execution',
                              [{'candidate_id': 'all', 'bbox': [0, 0, 879, 319]}])
    final = tifffile.imread(evidence['final_mask']['path']) == 255
    assert final.any()
    assert not np.any(final & water)
    with pytest.raises(mss_land.WaterUnavailable, match='已变化'):
        mss_land.verify(pan, {**evidence, 'version': 'mss-land.v2'})


def test_small_water_and_its_shoreline_are_excluded(execution_scene, tmp_path):
    pan, mss, *_ = execution_scene
    spectral = tifffile.imread(mss)
    spectral[5, 15, [1, 3]] = [90, 20]
    tifffile.imwrite(mss, spectral, photometric='rgb', extrasamples=['unspecified'],
                     extratags=geo(2), metadata=None)
    candidate = tmp_path / 'candidate.tif'
    mask = np.zeros((24, 40), np.uint8)
    mask[9:13, 29:33] = 255
    tifffile.imwrite(candidate, mask, metadata=None)
    evidence = mss_land.build(pan, candidate, tmp_path / 'execution',
                              [{'candidate_id': 'bright-land', 'bbox': [29, 9, 32, 12]}])
    final = tifffile.imread(evidence['final_mask']['path'])
    assert not final.any()


def test_preview_water_threshold_also_blocks_execution(execution_scene, monkeypatch, tmp_path):
    pan, _, _, profile_path, profile = execution_scene
    profile.update(land_threshold=0.1, water_threshold=0.3)
    profile_path.write_text(json.dumps(profile), encoding='utf-8')
    monkeypatch.setenv('SR_MSS_WATER_THRESHOLD', '0')
    evidence = mss_land.build(pan, None, tmp_path / 'execution', [])
    classes = tifffile.imread(evidence['classification']['path'])
    assert classes[9, 18] != mss_land.LAND  # NDWI 0 is blue in the MSS preview.
    # One pixel lies within the execution shoreline buffer for that water band.
    assert classes[9, 20] == mss_land.UNCERTAIN
    assert classes[9, 26] == mss_land.LAND


def test_viewer_land_clip_uses_execution_pixels_and_revision(execution_scene, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.api.app import create_app
    from backend.api.paths import scene_id_abs
    from backend.services.mask import rasterize_polygons
    from backend.services.preview_jpg import source_revision
    from backend.services.water_auto_draw import _viewer_pixels

    pan, mss, _, profile_path, profile = execution_scene
    tifffile.imwrite(pan, np.full((96, 128), 65, np.uint16), extratags=geo(1), metadata=None)
    spectral = np.zeros((48, 64, 4), np.uint8)
    spectral[:, :, [1, 3]] = [10, 100]
    spectral[4:44, 4:30, [1, 3]] = [90, 20]
    tifffile.imwrite(mss, spectral, photometric='rgb', extrasamples=['unspecified'],
                     extratags=geo(2), metadata=None)
    evidence = mss_land.build(pan, None, tmp_path / 'execution', [])
    safe = tifffile.imread(evidence['classification']['path']) == mss_land.LAND
    monkeypatch.setenv('SR_AGENT_DB', str(tmp_path / 'test.db'))
    monkeypatch.setenv('SR_SLURM_FAKE', '1')
    monkeypatch.setenv('SR_LLM_MOCK', '1')
    endpoint = '/api/scenes/' + scene_id_abs(pan) + '/mss-land'
    water = [[12, 12], [46, 12], [46, 72], [12, 72]]
    coast = [[12, 12], [112, 12], [112, 72], [12, 72]]
    request = {'source_revision': source_revision(pan), 'adaptive': False, 'candidates': [water, coast]}
    read_windows = []
    original_reader = mss_water._mss_row_reader

    def track_reads(page, stream):
        read = original_reader(page, stream)

        def tracked(row, left, right):
            read_windows.append((row, left, right))
            return read(row, left, right)

        return tracked

    monkeypatch.setattr(mss_water, '_mss_row_reader', track_reads)
    with TestClient(create_app()) as client:
        result = client.post(endpoint + '/clip', json=request).json()
        assert result['status'] == 'ready', result
        assert result['land_revision'] == evidence['revision']
        assert {p['candidate'] for p in result['polygons']} == {1}
        shapes = [p['points'] for p in result['polygons']]
        actual = rasterize_polygons(128, 96, shapes).astype(bool)
        assert actual[40, 90] and not np.any(actual & ~safe)
        for shape in shapes:
            assert not np.any(_viewer_pixels(shape, 0, 0, 128, 96) & ~safe)
        # Preflight can read one full row. Clipping only reads MSS spans
        # covering the submitted PAN candidates and their shoreline halos.
        assert any(left > 0 and right < 64 for _, left, right in read_windows)
        assert all(right - left < 64 for row, left, right in read_windows if row != 0)
        empty = client.post(endpoint + '/clip', json={**request, 'candidates': [water]}).json()
        assert empty['status'] == 'ready' and empty['polygons'] == []
        import asyncio
        with monkeypatch.context() as patch:
            def expired(*args, **kwargs):
                raise asyncio.TimeoutError()

            patch.setattr(mss_land, 'clip_candidates', expired)
            timeout = client.post(endpoint + '/clip', json=request)
            assert timeout.status_code == 504
            assert '水陆裁剪超时' in timeout.json()['detail']
        revision_url = endpoint + '/' + result['land_revision']
        assert client.head(revision_url).status_code == 200
        profile['shoreline_pan_pixels'] = 4
        profile_path.write_text(json.dumps(profile), encoding='utf-8')
        assert client.head(revision_url).status_code == 404
        assert client.post(endpoint + '/clip', json={**request, 'source_revision': 'stale'}).json()['reason'] == 'source_changed'
        monkeypatch.delenv('SR_MSS_EXEC_PROFILE')
        assert client.post(endpoint + '/clip', json=request).json()['reason'] == 'execution_profile'


def test_missing_tifffile_becomes_raster_dependency_error(execution_scene, monkeypatch):
    import sys

    pan, *_ = execution_scene
    monkeypatch.setitem(sys.modules, 'tifffile', None)
    with pytest.raises(mss_land.WaterUnavailable, match='requirements-api.txt') as failed:
        mss_land.preflight(pan)
    assert failed.value.code == 'raster_dependency'
