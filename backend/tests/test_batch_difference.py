import numpy as np
from pathlib import Path
import pytest
import tifffile
from PIL import Image
from unittest.mock import patch

from backend.services import batch_detector, batch_manifest, batch_mask, batch_worker, image_diff, batch_difference
from backend.services.adaptive_polygon import POLICY
from backend.services.auto_mask_geometry import MAX_BATCH_REGIONS
from backend.services.mask import rasterize_polygons


def refs(tmp_path, size=(160,160)):
    w,h=size; pan=tmp_path/'PAN.tif'; nosr=tmp_path/'scene_NOSR.tif'
    a=np.full((h,w),100,np.uint16)
    for y in range(10,110,20):
        for x in range(10,110,20): a[y:y+10,x:x+10]=200
    tifffile.imwrite(pan,a);tifffile.imwrite(nosr,np.full((h//2,w//2),100,np.uint16))
    return {**batch_manifest._image(pan),'item_id':'i'},batch_manifest._image(nosr),a


def test_nonlinear_prior_changes_display_not_candidate_geometry(tmp_path):
    target,reference,_=refs(tmp_path)
    cfg={'mode':'diff','min_area_px':1,'blur':False,'open_kernel':1,'close_kernel':1}
    raw=batch_detector.detect(target,reference,cfg)
    weighted=batch_detector.detect(target,reference,{**cfg,'tone_weight':True})
    geometry=lambda result:{c['candidate_id']:(c['bbox'],c['points']) for c in result['candidates']}
    assert geometry(raw)==geometry(weighted)
    assert raw['analysis']['differenceMap']==weighted['analysis']['differenceMap']
    assert weighted['analysis']['weightedDifferenceMap'].startswith('data:image/png;base64,')
    assert weighted['analysis']['tone_weight'] is True
    assert raw['candidate_accounting']==weighted['candidate_accounting']


def test_agent_ssim_uses_frozen_efficiency_settings(tmp_path):
    target, reference, _ = refs(tmp_path, (2048, 512))
    preview = batch_difference.preview_jpg
    with patch.object(preview, "ensure_preview_jpg", wraps=preview.ensure_preview_jpg) as prepare:
        detected = batch_detector.detect(target, reference, {
            "mode": "diff", "method": "ssim", "version": batch_difference.WORKBENCH_SSIM,
            "mask_draw_strategy": "efficient", "preview_div": 8, "max_edge": 1024, "min_area_px": 32})
    assert [call.kwargs["div"] for call in prepare.call_args_list] == [8, 8]
    assert detected["analysis"]["size"] == [1024, 256]
    assert detected["analysis"]["parameters"]["minAreaPx"] == 32


def test_agent_geometry_timeout_keeps_detection_but_blocks_partial_mask(tmp_path, monkeypatch):
    from backend.services import auto_mask_geometry
    target, reference, _ = refs(tmp_path)
    config = {"mode": "diff", "method": "ssim", "version": batch_difference.WORKBENCH_SSIM}
    full = batch_detector.detect(target, reference, config)
    monkeypatch.setattr(auto_mask_geometry, "VIEWER_FIT_SECONDS", 0)
    monkeypatch.setattr(auto_mask_geometry, "VIEWER_PROJECTION_SECONDS", 0)
    unchanged = batch_detector.detect(target, reference, config)
    assert unchanged["candidates"] == full["candidates"]
    payload = batch_worker._detection_job({
        "detection_timeout_sec": 0,
        "mode": "production", "target_image": {**target, "reference_image": reference},
        "detection_config": config, "detect_only": True})
    assert payload["incomplete"] and payload["mask"] is None
    partial = payload["detection"]
    assert partial["analysis"]["differenceMap"] == full["analysis"]["differenceMap"]
    assert partial["candidate_accounting"]["unprocessed"] > 0


@pytest.mark.parametrize("strategy", ["balanced", "efficient"])
@pytest.mark.parametrize("reject", [0, 2, 25])
def test_top_five_limits_geometry_before_projection(tmp_path, monkeypatch, strategy, reject):
    target, reference, _ = refs(tmp_path)
    def separated(a, *_):
        similarity = np.ones_like(a)
        for y in range(12, 145, 32):
            for x in range(12, 145, 32):
                similarity[y:y+12, x:x+12] = .1
        return similarity

    from unittest.mock import Mock
    ssim = Mock(side_effect=separated)
    monkeypatch.setattr(image_diff, "_ssim_map", ssim)
    original = batch_difference.bind_auto_mask
    observed = []

    def capture(result, *args, **kwargs):
        observed.append(len(result["autoMask"]["polygons"]))
        original(result, *args, **kwargs)
        for polygon in result["autoMask"]["polygons"]:
            rank = polygon["region_ranks"][0]["raw"]
            if rank <= reject:
                polygon["source_polygons"][0].update(drawable=False, reason=(
                    "source_export_budget" if rank % 2 else "source_export_raster_conflict"))

    monkeypatch.setattr(batch_difference, "bind_auto_mask", capture)
    config = {"mode": "diff", "method": "ssim", "version": batch_difference.WORKBENCH_SSIM,
              "mask_draw_strategy": strategy, "min_area_px": 1}
    result = batch_detector.detect(target, reference, config)
    eligible = result["analysis"]["detected_regions"]
    assert eligible == 25 and ssim.call_count == 1
    counts = result["candidate_accounting"]
    if reject == 25:
        assert observed == [5] * 5
        assert not result["candidates"] and counts["unprocessed"] == 5
        assert len(counts["refill_failures"]) == 25
        return
    assert observed == ([5, 2] if reject else [5])
    assert len(counts.get("refill_failures", [])) == reject
    assert counts["selected_raw_ranks"] == list(range(reject+1, reject+6))
    assert counts["strategy_skipped"] == eligible - counts["processed"]
    assert counts["processed"] == (7 if strategy == "efficient" else 8)
    assert counts["unprocessed"] == 0


def test_refill_discards_failed_split_and_reuses_merged_region():
    def part(name, ranks, valid=True):
        return dict(region_id=name, region_ranks=[{"raw": r} for r in ranks],
                    coverage_ratio=1, supersample_coverage_ratio=1,
                    source_polygons=[dict(image_id="pan", drawable=valid, coverage_ratio=1)])

    batches = []
    def fit(requested):
        batches.append(requested)
        polygons = ([part("first", [4]), part("second", [4], False), part("pair", [1, 3])]
                    if len(batches) == 1 else [part("replacement", [2])])
        return dict(polygons=polygons, truncated=False, unprocessed_regions=0)

    auto = batch_difference._fill_ranked(
        {"regionAccounting": {"eligible": 4}}, [4, 1, 2, 3], fit, lambda _: None, "pan", 2, None, None)
    assert batches == [[4, 1], [2]]
    assert [p["region_id"] for p in auto["polygons"]] == ["pair", "replacement"]
    assert auto["selected_raw_ranks"] == [1, 2]
    assert auto["unprocessed_regions"] == 0


def test_workbench_ssim_matches_agent_mask(tmp_path):
    target, reference, original = refs(tmp_path)
    specs = [
        {"id": i, "sourceWidth": ref["width"], "sourceHeight": ref["height"],
         "sourceRevision": ref["revision"]}
        for i, ref in enumerate((target, reference), 1)
    ]
    viewer = batch_difference.analyze_workbench(
        Path(target["path"]), Path(reference["path"]), specs)
    timing = {}
    detected = batch_detector.detect(target, reference, {
        "_io_timing": timing,
        "mode": "diff", "method": "ssim", "version": batch_difference.WORKBENCH_SSIM,
        "mask_draw_strategy": "balanced",
    })
    # A warm cache hit can finish within one Windows monotonic clock tick.
    assert timing["preview"][0] >= 0 and timing["preview"][1] is None
    assert {"preview_prepare_a", "preview_prepare_b"} <= dict(timing["phases_ms"]).keys()
    assert {"difference", "contours", "geometry", "source_projection"} <= dict(timing["phases_ms"]).keys()
    assert detected["analysis"]["differenceMap"] == viewer["differenceMap"]
    assert detected["analysis"]["detected_regions"] == viewer["regionAccounting"]["eligible"]
    polygons = [
        p["source_polygons"][0]["points"]
        for p in sorted(viewer["autoMask"]["polygons"], key=lambda p: p["rank"])
        if p["coverage_ratio"] == p["supersample_coverage_ratio"] == 1
        and p["source_polygons"][0]["drawable"]
    ][:5]
    assert polygons
    assert [c["points"] for c in detected["candidates"]] == polygons
    result = batch_mask.build_mask_result(
        detected, target, {"path": str(tmp_path / "agent-mask.tif"), "rows_per_strip": 7})
    with Image.open(result["path"]) as actual:
        np.testing.assert_array_equal(
            np.asarray(actual) > 0, rasterize_polygons(*original.shape[::-1], polygons) > 0)


def test_weighted_ssim_keeps_the_promoted_region_in_viewer_and_agent_masks(tmp_path, monkeypatch):
    from backend.services import repair_tone

    target, reference, original = refs(tmp_path)
    specs = [{'id': i, 'sourceWidth': ref['width'], 'sourceHeight': ref['height'],
              'sourceRevision': ref['revision']} for i, ref in enumerate((target, reference), 1)]
    centers = [(x, y) for y in range(16, 145, 28) for x in range(16, 145, 28)]
    x, y = centers[-1]

    def ssim(a, *_):
        score = np.zeros_like(a)
        for index, (cx, cy) in enumerate(centers):
            score[cy-5:cy+6, cx-5:cx+6] = .60 - index * .01
        score[centers[-2][1], centers[-2][0]] = .99  # A single hot pixel should not dominate P90.
        return 1 - score

    def weights(a, *_):
        weight = np.ones_like(a)
        weight[y-5:y+6, x-5:x+6] = 2.5
        return weight

    monkeypatch.setattr(image_diff, '_ssim_map', ssim)
    monkeypatch.setattr(repair_tone, 'weight_map', weights)
    limited = image_diff.analyze_arrays(original, original, method='ssim', min_area_px=64, tone_priority=True,
        auto_mask=True, auto_mask_limit=16, auto_mask_geometry_policy=POLICY)
    assert limited['regions'][0]['rank'] == 25 and limited['regions'][0]['weightedRank'] == 1
    assert any({'raw': 25, 'weighted': 1} in p['region_ranks'] and p['drawable']
               for p in limited['autoMask']['polygons'])

    workbench = batch_difference.analyze_workbench(Path(target['path']), Path(reference['path']), specs,
                                                   {'toneWeight': True, 'supplementStrongSsim': True})
    raw = batch_difference.analyze_workbench(Path(target['path']), Path(reference['path']), specs,
                                            {'toneWeight': False})
    assert workbench['binaryMask'] == raw['binaryMask']
    assert workbench['autoMask']['unprocessed_regions'] == 0
    viewer_top_five = [p['source_polygons'][0]['points'] for p in workbench['autoMask']['polygons']
                       if min(r['weighted'] for r in p['region_ranks']) <= 5]
    strong = workbench['autoMask']['highlightProfiles']['efficient']['polygons'][:2]
    viewer_mask = rasterize_polygons(*original.shape[::-1], viewer_top_five + [
        p['source_polygons'][0]['points'] for p in strong]) > 0
    config = {'mode': 'diff', 'method': 'ssim', 'version': batch_difference.WORKBENCH_SSIM}
    raw_fast = batch_detector.detect(target, reference, {**config, 'mask_draw_strategy': 'efficient'})
    for strategy, expected in [('fine', 25), ('balanced', 8), ('efficient', 7)]:
        selected = batch_detector.detect(target, reference, {**config, 'tone_weight': True, 'mask_draw_strategy': strategy})
        assert selected['candidate_count'] == expected
        routes = selected['candidate_accounting']['draw_routes']
        assert routes['primary'] == (25 if strategy == 'fine' else 5)
        assert routes['strong'] == expected - routes['primary']
        assert selected['candidate_accounting']['total'] == 25
        assert selected['candidate_accounting']['unprocessed'] == 0
        assert selected['analysis']['weightedDifferenceMap'] == workbench['weightedDifferenceMap']
        actual = batch_mask.build_mask_result(selected, target, {'path': str(tmp_path / strategy / 'mask.tif')})
        with Image.open(actual['path']) as mask:
            assert mask.getpixel((x, y)) == 255
            if strategy == 'efficient':
                np.testing.assert_array_equal(np.asarray(mask) > 0, viewer_mask)
    assert not rasterize_polygons(*original.shape[::-1], [c['points'] for c in raw_fast['candidates']])[y, x]


@pytest.mark.parametrize("strategy,limit", [("efficient", 2), ("balanced", 3), ("fine", 5)])
def test_small_strong_blocks_survive_area_cutoff(tmp_path, monkeypatch, strategy, limit):
    target, reference, _ = refs(tmp_path)

    def separated(a, *_):
        similarity = np.ones_like(a)
        for y in (15, 65, 115):
            for x in (15, 65, 115):
                similarity[y:y+3, x:x+12] = .1  # removed by the primary 5x5 opening
        return similarity

    monkeypatch.setattr(image_diff, "_ssim_map", separated)
    result = batch_detector.detect(target, reference, {
        "mode": "diff", "method": "ssim", "version": batch_difference.WORKBENCH_SSIM,
        "mask_draw_strategy": strategy, "min_area_px": 64})
    counts = result["candidate_accounting"]
    assert counts["draw_routes"]["primary"] == 0
    assert counts["draw_routes"]["strong"] == limit
    assert counts["total"] == counts["processed"] == result["analysis"]["detected_regions"] == limit


def test_nonlinear_weights_preserve_neutral_and_raise_flat_midtones():
    from backend.services.repair_tone import weight_map
    a=np.tile(np.linspace(0,1,101,dtype=np.float32),(101,1));b=a.copy();b[:,45:55]+=.05
    valid=np.ones(a.shape,bool);valid[50,50]=False
    weights=weight_map(a,b,valid)
    assert weights.dtype==np.float32 and 1<=weights.min()<=weights.max()<=2.5
    assert weights[50,48]>1 and weights[50,1]==1 and weights[50,50]==1


def test_http_and_batch_share_core_and_batch_keeps_more_than_16(tmp_path):
    target,reference,original=refs(tmp_path)
    config={'mode':'diff','min_area_px':1,'blur':False,'open_kernel':1,'close_kernel':1}
    with patch.object(image_diff,'analyze_arrays',wraps=image_diff.analyze_arrays) as core:
        detection=batch_detector.detect(target,reference,config)
        http=image_diff.analyze_payload({'image_a':{'id':1,'sourceWidth':160,'sourceHeight':160,'grayPng':image_diff._b64_png(original.astype('uint8'))},
            'image_b':{'id':2,'sourceWidth':80,'sourceHeight':80,'grayPng':image_diff._b64_png(np.full((160,160),100,np.uint8))},
            'autoMask':True,'autoMaskGeometryPolicy':POLICY,'minAreaPx':1,'blur':False,'openKernel':1,'closeKernel':1})
        assert core.call_count==2
    assert len(http['autoMask']['polygons'])==16
    assert detection['candidate_count']==25
    assert detection['candidate_accounting']=={'total':25,'processed':25,'unprocessed':0,'rejected':[], 'region_budget':MAX_BATCH_REGIONS,'budget_exhausted':False}
    assert detection['detector_name']=='shared-difference' and detection['provenance']=='real'
    assert detection['analysis']['parameter_version'] == http['autoMask']['geometry_policy'] == POLICY
    batch_points = {c['candidate_id']: c['points'] for c in detection['candidates']}
    for polygon in http['autoMask']['polygons']:
        assert batch_points[polygon['region_id']] == polygon['source_polygons'][0]['points']
    result=batch_mask.build_mask_result(detection,target,{'path':str(tmp_path/'bundle'/'mask.tif'),'rows_per_strip':7})
    # Decode independently of tifffile's optional, host-specific imagecodecs.
    with Image.open(result['path']) as image:
        mask = np.asarray(image)
    assert mask.shape==original.shape and mask.dtype==np.uint8
    assert np.all(mask[original==200]==255)
    assert set(np.unique(mask))=={0,255}
    with pytest.raises(ValueError,match='另一份源影像'):
        batch_mask.build_mask_result(detection,{**target,'image_key':'different-image'},{'path':str(tmp_path/'bad'/'mask.tif')})


@pytest.mark.parametrize('strategy,expected', [('balanced', 5), ('efficient', 5)])
def test_mask_draw_strategy_limits_candidates_by_rank(tmp_path, strategy, expected):
    target, reference, _ = refs(tmp_path)
    config = {'mode':'diff','min_area_px':1,'blur':False,'open_kernel':1,'close_kernel':1,
              'mask_draw_strategy':strategy}
    detection = batch_detector.detect(target, reference, config)
    fine = batch_detector.detect(target, reference, {**config, 'mask_draw_strategy':'fine'})
    assert detection['candidate_count'] == expected
    assert [c['candidate_id'] for c in detection['candidates']] == \
        [c['candidate_id'] for c in fine['candidates'][:expected]]
    accounting = detection['candidate_accounting']
    assert accounting['processed'] == expected
    assert accounting['strategy_skipped'] == 25 - expected
    assert accounting['processed'] + accounting['unprocessed'] + accounting['strategy_skipped'] \
        == accounting['total'] == 25


@pytest.mark.parametrize("strategy,valid,blocked", [
    ("efficient", 5, False), ("efficient", 4, True), ("efficient", 0, True),
    ("balanced", 5, True), ("fine", 5, True),
])
def test_source_budget_with_valid_alternatives(tmp_path, monkeypatch, strategy, valid, blocked):
    target, reference, _ = refs(tmp_path)
    original = batch_difference.bind_auto_mask

    def reject_tail(result, *args, **kwargs):
        original(result, *args, **kwargs)
        for polygon in result["autoMask"]["polygons"][valid:]:
            pan = next(s for s in polygon["source_polygons"] if s["image_id"] == target["image_key"])
            pan.update(drawable=False, reason="source_export_budget")

    monkeypatch.setattr(batch_difference, "bind_auto_mask", reject_tail)
    result = batch_worker._detection_job({
        "target_image": {**target, "reference_image": reference}, "mode": "production", "detect_only": True,
        "detection_config": {"mask_draw_strategy": strategy, "min_area_px": 1, "blur": False,
                             "open_kernel": 1, "close_kernel": 1}})
    assert bool(result.get("incomplete")) == blocked
    counts = result["detection"]["candidate_accounting"]
    assert counts["processed"] == valid
    if not blocked:
        assert result["mask_pending"] and len(counts["source_budget_skipped"]) == 20


def test_final_mask_unions_overlapping_regions_without_filling_gaps(tmp_path):
    boxes = [(2, 2, 7, 7), (5, 2, 10, 7), (13, 2, 15, 7)]
    candidates = [{"candidate_id": str(i), "kind": "bbox", "bbox": box}
                  for i, box in enumerate(boxes)]
    path = tmp_path / "mask.tif"
    batch_mask.build_mask(path, width=18, height=10, candidates=candidates, rows_per_strip=3)
    expected = np.zeros((10, 18), dtype=np.uint8)
    expected[2:8, 2:11] = 255
    expected[2:8, 13:16] = 255
    with Image.open(path) as image:
        np.testing.assert_array_equal(np.asarray(image), expected)


def test_batch_processes_more_than_the_old_512_candidate_budget(tmp_path):
    pan = tmp_path / 'PAN.tif'
    nosr = tmp_path / 'scene_NOSR.tif'
    signal = np.full((384, 384), 100, np.uint16)
    for y in range(4, 372, 16):
        for x in range(4, 372, 16):
            signal[y:y+8, x:x+8] = 200
    tifffile.imwrite(pan, signal)
    tifffile.imwrite(nosr, np.full((192, 192), 100, np.uint16))
    target = {**batch_manifest._image(pan), 'item_id': 'dense'}
    detection = batch_detector.detect(target, batch_manifest._image(nosr), {
        'mode': 'diff', 'min_area_px': 1, 'blur': False, 'open_kernel': 1, 'close_kernel': 1,
    })
    assert detection['candidate_accounting']['unprocessed'] == 0
    assert len(detection['candidates']) == 529


def test_split_geometry_matches_viewer_and_rasterizes_across_strip_boundaries(tmp_path):
    signal = np.zeros((120, 120), bool)
    signal[10:100, 10:17] = True
    signal[10:100, 90:97] = True
    signal[92:100, 10:97] = True
    pan = np.where(signal, 200, 100).astype(np.uint16)
    tifffile.imwrite(tmp_path / 'PAN.tif', pan)
    tifffile.imwrite(tmp_path / 'scene_NOSR.tif', np.full((60, 60), 100, np.uint16))
    target = {**batch_manifest._image(tmp_path / 'PAN.tif'), 'item_id': 'split'}
    reference = batch_manifest._image(tmp_path / 'scene_NOSR.tif')
    detection = batch_detector.detect(target, reference, {
        'mode': 'diff', 'min_area_px': 1, 'blur': False, 'open_kernel': 1, 'close_kernel': 1})
    auto = image_diff.analyze_payload({
        'image_a': {'id': 1, 'sourceWidth': 120, 'sourceHeight': 120, 'grayPng': image_diff._b64_png(pan.astype(np.uint8))},
        'image_b': {'id': 2, 'sourceWidth': 60, 'sourceHeight': 60, 'grayPng': image_diff._b64_png(np.full((120, 120), 100, np.uint8))},
        'autoMask': True, 'autoMaskGeometryPolicy': POLICY,
        'minAreaPx': 1, 'blur': False, 'openKernel': 1, 'closeKernel': 1,
    })['autoMask']
    expected = [p['source_polygons'][0]['points'] for p in auto['polygons']]
    assert detection['analysis']['region_accounting']['eligible'] == 1
    assert detection['candidate_accounting']['processed'] == len(expected) > 1
    assert detection['candidate_accounting']['unprocessed'] == 0
    assert [item['points'] for item in detection['candidates']] == expected
    mask = batch_mask.build_mask_result(detection, target, {
        'path': str(tmp_path / 'bundle' / 'mask.tif'), 'rows_per_strip': 7})
    with Image.open(mask['path']) as image:
        actual = np.asarray(image) > 0
    np.testing.assert_array_equal(actual, rasterize_polygons(120, 120, expected) > 0)
    assert actual[signal].all()


def test_grid_sampler_is_bounded_and_matches_shared_bilinear_resize(tmp_path):
    from backend.services.batch_difference import sample_grid
    target,_,a=refs(tmp_path,(160,160))
    with patch.object(batch_detector,'_iter_windows',wraps=batch_detector._iter_windows) as reader:
        sampled,valid=sample_grid(target['path'],160,160,(33,47),{'window_rows':3})
        assert reader.call_args.args[-1]==3
    expected,ev=image_diff.resize_to((33,47),a.astype(np.float32),np.ones(a.shape,bool))
    np.testing.assert_allclose(sampled,expected,rtol=1e-6,atol=1e-5)
    np.testing.assert_array_equal(valid,ev)


@pytest.mark.parametrize('pan_size,nosr_size', [
    ((30831, 30948), (15768, 15823)),  # Existing production example in tourCompare.test.ts.
    ((203, 207), (104, 106)),
    ((10000, 10000), (5000, 4950)),  # Inclusive 1% boundary.
])
def test_rounded_production_grid_aspects(pan_size, nosr_size):
    # Check real production dimensions without allocating large fixture TIFFs.
    assert pan_size[0] * nosr_size[1] != pan_size[1] * nosr_size[0]
    batch_difference._check_grid_aspect(*pan_size, *nosr_size)


@pytest.mark.parametrize('pan_size,nosr_size', [
    ((10000, 10000), (5000, 4949)),  # Just over the 1% threshold.
    ((200, 200), (98, 100)),       # Deviation in the opposite direction.
])
def test_production_grid_aspects_over_tolerance_are_rejected(pan_size, nosr_size):
    with pytest.raises(ValueError, match='超过 1% 容差'):
        batch_difference._check_grid_aspect(*pan_size, *nosr_size)


def test_rounded_grids_detect_and_build_mask_on_original_pan_grid(tmp_path):
    pan = np.full((207, 203), 100, np.uint16)
    pan[50:90, 70:110] = 200
    tifffile.imwrite(tmp_path / 'PAN.tif', pan)
    tifffile.imwrite(tmp_path / 'scene_NOSR.tif', np.full((106, 104), 100, np.uint16))
    target = {**batch_manifest._image(tmp_path / 'PAN.tif'), 'item_id': 'rounded'}
    reference = batch_manifest._image(tmp_path / 'scene_NOSR.tif')
    detection = batch_detector.detect(target, reference, {
        'mode': 'diff', 'min_area_px': 1, 'blur': False, 'open_kernel': 1, 'close_kernel': 1})
    assert detection['candidate_count'] > 0
    assert detection['analysis']['registration'] == 'production-proportional-grid'
    assert detection['candidate_accounting']['unprocessed'] == 0
    mask_result = batch_mask.build_mask_result(detection, target, {'path': str(tmp_path / 'bundle' / 'mask.tif')})
    # Independent TIFF decoder; the host's tifffile/imagecodecs pair is old.
    with Image.open(mask_result['path']) as image:
        mask = np.asarray(image)
    assert mask.shape == pan.shape and mask.dtype == np.uint8
    assert np.all(mask[pan == 200] == 255)
    assert set(np.unique(mask)) == {0, 255}


def test_aspect_mismatch_still_fails_with_dimensions_and_deviation(tmp_path):
    target, _, _ = refs(tmp_path, (200, 200))
    tifffile.imwrite(tmp_path / 'scene_NOSR.tif', np.zeros((98, 100), np.uint16))
    reference = batch_manifest._image(tmp_path / 'scene_NOSR.tif')
    with pytest.raises(ValueError, match='PAN 200×200，NOSR 100×98，宽高比偏差 2.000%'):
        batch_difference.validate_pair(target, reference)


def test_matching_aspects_in_different_scenes_are_still_rejected(tmp_path):
    target, _, _ = refs(tmp_path)
    other = tmp_path / 'other'
    other.mkdir()
    tifffile.imwrite(other / 'scene_NOSR.tif', np.zeros((80, 80), np.uint16))
    reference = batch_manifest._image(other / 'scene_NOSR.tif')
    with pytest.raises(ValueError, match='不属于同一生产场景'):
        batch_difference.validate_pair(target, reference)


def test_rounded_grids_keep_frozen_revision_identity_and_registration_guards(tmp_path):
    target, reference, _ = refs(tmp_path, (203, 207))
    # refs intentionally rounds width/height independently.
    with pytest.raises(ValueError, match='修订已变化'):
        batch_difference.validate_pair({**target, 'revision': 'stale'}, reference)
    with pytest.raises(ValueError, match='资源身份与冻结输入不一致'):
        batch_difference.validate_pair({**target, 'image_key': 'other'}, reference)
    with pytest.raises(ValueError, match='配对身份不一致'):
        batch_difference.validate_pair({**target, 'tourIdentity': {**target['tourIdentity'], 'sequence': 'other'}}, reference)
    actual_identity = batch_difference.image_identity
    def registered(path, sequence, role):
        return {**actual_identity(path, sequence, role), 'registration': {
            'crs': 'EPSG:4326', 'orientation': [1, 0, 0, -1],
            'extent': [0 if role == 'pan' else 1, 0, 100 if role == 'pan' else 101, 100]}}
    with patch.object(batch_difference, 'image_identity', side_effect=registered):
        with pytest.raises(ValueError, match='空间范围或方向不一致'):
            batch_difference.validate_pair(target, reference)


def test_source_drift_grid_mismatch_and_nodata_are_not_no_issue(tmp_path):
    target,reference,a=refs(tmp_path)
    tifffile.imwrite(reference['path'],np.zeros((81,80),np.uint16))
    with pytest.raises(ValueError):batch_detector.detect(target,reference,{'mode':'diff'})
    a=np.full(a.shape,-9999,np.int16)
    tifffile.imwrite(target['path'],a,extratags=[(42113,'s',0,'-9999',False)])
    tifffile.imwrite(reference['path'],np.full((80,80),-9999,np.int16),extratags=[(42113,'s',0,'-9999',False)])
    target={**batch_manifest._image(Path(target['path'])),'item_id':'i'}; reference=batch_manifest._image(Path(reference['path']))
    with pytest.raises(ValueError,match='有效像素'):batch_detector.detect(target,reference,{'mode':'diff'})


def test_unprocessed_candidates_never_become_partial_sr_mask():
    with patch.object(batch_detector,'detect',return_value={'provenance':'real','candidates':[{'candidate_id':'x'}],
        'candidate_accounting':{'total':513,'processed':512,'unprocessed':1}}),patch.object(batch_mask,'build_mask_result') as build:
        result=batch_worker._detection_job({'target_image':{},'mode':'demo'})
    assert result['incomplete'] and result['mask'] is None
    build.assert_not_called()


def test_large_image_memory_is_bounded_by_analysis_grid_and_strip(tmp_path):
    import json,subprocess,sys
    from backend.tests.test_batch_artifacts import _PEAK_RSS_PROBE
    probe=_PEAK_RSS_PROBE.split('path, width, height, rows =')[0]+'''
from pathlib import Path
from backend.services import batch_manifest
pan=Path(sys.argv[1]);nosr=pan.parent/'scene_NOSR.tif'
target={**batch_manifest._image(pan),'item_id':'memory'}
ref=batch_manifest._image(nosr)
result=batch_detector.detect(target,ref,{'mode':'diff','max_edge':128,'window_rows':32})
assert result['candidate_count']==0
print(json.dumps({'peak':peak_rss_bytes(),'analysis':result['analysis']['size']}))
'''
    peaks=[]
    for h in (4096,8192):
        scene=tmp_path/str(h);scene.mkdir()
        for path,shape in ((scene/'PAN.tif',(h,8192)),(scene/'scene_NOSR.tif',(h//2,4096))):
            pixels=tifffile.memmap(path,shape=shape,dtype=np.uint16);pixels.flush();del pixels
        process=subprocess.run([sys.executable,'-c',probe,str(scene/'PAN.tif')],cwd=Path(__file__).resolve().parents[2],
            capture_output=True,text=True,timeout=120)
        assert process.returncode==0,process.stderr
        peaks.append(json.loads(process.stdout.strip().splitlines()[-1])['peak'])
    print(json.dumps({'source_width':8192,'heights':[4096,8192],'peak_mib':[round(p/1048576,2) for p in peaks]}))
    assert peaks[1]-peaks[0]<24*1048576
    assert max(peaks)<512*1048576
