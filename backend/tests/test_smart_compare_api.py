import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.tests.test_smart_compare import pair


@pytest.fixture
def client(tmp_path, monkeypatch):
    from backend.tests import allowed_roots_env
    for key,value in {**allowed_roots_env(tmp_path),'SR_AGENT_DB':str(tmp_path/'api.db'),
                      'SR_LLM_MOCK':'1','SR_SLURM_FAKE':'1','SR_GOAL_WORKER':'0'}.items():monkeypatch.setenv(key,value)
    from backend.api.app import create_app
    with TestClient(create_app()) as result:yield result


def test_http_smart_grid_roi_and_compare(client,pair):
    _,body,resolve=pair
    with patch('backend.api.app._diff_source_path',side_effect=lambda sid,root:resolve(sid)):
        for extra in ({},{'compare':True},{'precision':'source-roi','roi':{'x':40,'y':40,'w':112,'h':112}}, {'precision':'source-tiled'}):
            response=client.post('/api/diff/analyze',json={**body,**extra,'debugMorphology':True})
            assert response.status_code==200,response.text
            result=response.json()
            assert result['method']=='smart' and result['regions']
            assert result['sourceIdentity']['referenceSide']=='B'
            assert result['morphologyStages']['final']['components'] == result['regionAccounting']['eligible']
            if extra.get('compare'):
                assert all('morphologyStages' in entry for entry in result['comparison']['results'].values())


def test_http_parameter_and_size_guards(client,pair):
    _,body,resolve=pair
    with patch('backend.api.app._diff_source_path',side_effect=lambda sid,root:resolve(sid)):
        assert client.post('/api/diff/analyze',json={**body,'smartOptions':{'window':14}}).status_code==400
        assert client.post('/api/diff/analyze',json={**body,'image_a':{**body['image_a'],'sourceRevision':'changed'}}).status_code==400
        for options in ({'calibrationScale':True}, {'calibrationScale':{}}, {'window':4}):
            assert client.post('/api/diff/analyze',json={**body,'smartOptions':options}).status_code==400
        for extra in ({'precision':'unknown'}, {'compare':True,'precision':'source-roi'},
                      {'compare':True,'precision':'source-tiled'}):
            assert client.post('/api/diff/analyze',json={**body,**extra}).status_code==400
    assert client.post('/api/diff/analyze',json=[]).status_code==400
    assert client.post('/api/diff/analyze',content=b'x'*(48*1024*1024+1)).status_code==413


def test_http_legacy_contract_is_unchanged(client):
    import numpy as np
    from backend.services.image_diff import _b64_png
    image={'grayPng':_b64_png(np.arange(256,dtype=np.uint8).reshape(16,16)), 'sourceWidth':16,'sourceHeight':16}
    for method in ('absdiff','ssim'):
        response=client.post('/api/diff/analyze',json={'method':method,'image_a':image,'image_b':image})
        assert response.status_code==200,response.text
        assert response.json()['regions']==[]
        assert 'algorithmVersion' not in response.json()


def test_http_workbench_ssim_geometry_and_revision(client, tmp_path, monkeypatch):
    from backend.api.paths import scene_id_abs
    from backend.services import auto_mask_geometry
    from backend.tests.test_batch_difference import refs

    target, reference, _ = refs(tmp_path)
    specs = [
        {"id": i, "sceneId": scene_id_abs(ref["path"]),
         "sourceWidth": ref["width"], "sourceHeight": ref["height"],
         "sourceRevision": ref["revision"], "pixelKey": f"viewer-{i}"}
        for i, ref in enumerate((target, reference), 1)
    ]
    body = {"method": "ssim", "precision": "workbench-ssim",
            "image_a": specs[0], "image_b": specs[1]}
    response = client.post("/api/diff/analyze", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["regions"]
    assert result["autoMask"]["sources"][0]["pixel_key"] == "viewer-1"
    assert "morphologyStages" not in result
    assert "supplemental" not in result["autoMask"]
    debug = client.post("/api/diff/analyze", json={**body, "debugMorphology": True, "supplementStrongSsim": True})
    assert debug.status_code == 200, debug.text
    debug_data = debug.json()
    stages = debug_data["morphologyStages"]
    assert set(stages) == {"parameters", "raw", "opened", "closed", "final"}
    assert stages["final"]["components"] == result["regionAccounting"]["eligible"]
    assert debug_data["binaryMask"] == result["binaryMask"]
    assert debug_data["autoMask"]["supplemental"]["attempted"] <= 16
    assert debug_data["autoMask"]["supplemental"]["added"] <= 8
    assert [p["source_polygons"] for p in debug_data["autoMask"]["polygons"]] == [
        p["source_polygons"] for p in result["autoMask"]["polygons"]
    ]
    monkeypatch.setattr(auto_mask_geometry, "VIEWER_FIT_SECONDS", 0)
    for extra in ({}, {"precision": "source-roi", "roi": {"x": 2, "y": 2, "w": 120, "h": 120}}):
        limited = client.post("/api/diff/analyze", json={
            **body, **extra, "toneWeight": True, "autoMask": True,
            "autoMaskGeometryPolicy": "adaptive-4to6-v1",
        })
        assert limited.status_code == 200, limited.text
        data = limited.json()
        assert data["weightedDifferenceMap"] and data["regions"]
        assert data["autoMask"]["polygons"] == []
        assert data["autoMask"]["unprocessed_regions"] == data["regionAccounting"]["eligible"]
    specs[0]["sourceRevision"] = "changed"
    assert client.post("/api/diff/analyze", json=body).status_code == 400


@pytest.mark.parametrize("tone", [False, True])
def test_http_ssim_keeps_detection_when_geometry_budget_expires(client, monkeypatch, tone):
    import numpy as np
    from backend.services import auto_mask_geometry, image_diff

    a = np.random.default_rng(4).integers(0, 256, (384, 384), dtype=np.uint8)
    b = a.copy()
    for y in range(6, 360, 36):
        for x in range(6, 360, 36):
            b[y:y+15, x:x+15] = 128
    body = {
        "method": "ssim", "threshold": .3, "minAreaPx": 32, "toneWeight": tone,
        "autoMask": True, "autoMaskGeometryPolicy": "adaptive-4to6-v1",
        "image_a": {"grayPng": image_diff._b64_png(a), "sourceWidth": 384, "sourceHeight": 384},
        "image_b": {"grayPng": image_diff._b64_png(b), "sourceWidth": 384, "sourceHeight": 384},
    }
    reference = client.post("/api/diff/analyze", json={**body, "autoMask": False}).json()
    monkeypatch.setattr(auto_mask_geometry, "VIEWER_FIT_SECONDS", 0)
    response = client.post("/api/diff/analyze", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    for field in ("differenceMap", "weightedDifferenceMap", "binaryMask", "regions"):
        assert result[field] == reference[field]
    auto = result["autoMask"]
    assert auto["truncated"] and auto["unprocessed_regions"] == result["regionAccounting"]["eligible"] > 16
    assert auto["processed_regions"] == 0 and auto["polygons"] == []


def test_complex_ssim_candidate_keeps_maps_and_rank_with_bbox(client, monkeypatch):
    import numpy as np
    from backend.services import image_diff

    n = 832
    a = np.zeros((n, n), np.uint8)
    b = a.copy()
    b[3:n-3, 3:6] = 255
    b[3:n-3:5, 3:n-3] = 255
    body = {
        "method": "ssim", "toneWeight": True, "threshold": .6, "minAreaPx": 32,
        "blur": False, "openKernel": 1, "closeKernel": 1, "ssimWindow": 3,
        "image_a": {"grayPng": image_diff._b64_png(a)},
        "image_b": {"grayPng": image_diff._b64_png(b)},
    }
    response = client.post("/api/diff/analyze", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    region = result["regions"][0]
    assert region["contourLimited"] and region["contourKind"] == "bbox"
    assert region["rank"] == region["weightedRank"] == 1
    mask, _ = image_diff.decode_gray_png(result["binaryMask"])
    assert np.count_nonzero(mask) == region["areaPx"] > 300_000
    assert result["differenceMap"] and result["weightedDifferenceMap"]
    assert "X-Diff-Request-Id" in response.headers
    monkeypatch.setattr(image_diff, "_VIEWER_CONTOUR_SECONDS", 0)
    limited = client.post("/api/diff/analyze", json=body).json()
    for field in ("binaryMask", "differenceMap", "weightedDifferenceMap", "regions"):
        assert limited[field] == result[field]


def test_queue_timeout_is_explicit_and_removes_queued_request(client, pair, caplog):
    import asyncio
    from threading import Event
    from unittest.mock import Mock

    _, body, _ = pair
    queue = client.app.state.heavy_work
    started, release = Event(), Event()

    def hold_raster_slot():
        started.set()
        release.wait(5)

    async def short_wait(operation, timeout):
        assert timeout == 120
        return await asyncio.wait_for(operation, .1)

    blocker = client.portal.start_task_soon(queue.run, hold_raster_slot)
    try:
        assert started.wait(3)
        fake_asyncio = Mock(wraps=asyncio, wait_for=short_wait, TimeoutError=asyncio.TimeoutError)
        with caplog.at_level("INFO", logger="uvicorn.error.sr.diff"), patch("backend.api.app.asyncio", fake_asyncio):
            response = client.post("/api/diff/analyze", json=body)
        assert response.status_code == 504
        assert "等待分析资源" in response.json()["detail"]
        assert "X-Diff-Request-Id" in response.headers
        assert f"id={response.headers['X-Diff-Request-Id']} outcome=timed_out phases_ms=[('queued'," in caplog.text
        assert not any(queue.queues)
    finally:
        release.set()
        blocker.result(timeout=5)


def test_ltd_runtime_failures_never_fall_through_to_opaque_500(client,pair):
    from backend.services.batch_detector import DetectionError
    _,body,resolve=pair
    with patch('backend.api.app._diff_source_path',side_effect=lambda sid,root:resolve(sid)):
        with patch('backend.services.smart_compare.prepare_pair',side_effect=FileNotFoundError('/disk/PAN.tif')):
            response=client.post('/api/diff/analyze',json=body)
            assert response.status_code==409,response.text
            assert 'PAN.tif' in response.json()['detail']
        with patch('backend.services.smart_compare.prepare_pair',
                   side_effect=DetectionError('无法读取条带布局：compression=7')):
            response=client.post('/api/diff/analyze',json=body)
            assert response.status_code==400,response.text
            assert 'DetectionError' in response.json()['detail']
        with patch('backend.services.smart_compare.prepare_pair',side_effect=MemoryError()):
            response=client.post('/api/diff/analyze',json=body)
            assert response.status_code==503,response.text


def test_named_sibling_aliases_bind_the_same_source(client,pair):
    from backend.api.paths import scene_id_abs
    paths,_,_=pair
    # A metadata file makes this a production RC scene for /siblings.
    (paths[0].parent/(paths[0].parent.name+'_meta.xml')).write_text('<meta><SolarAzimuth/></meta>',encoding='utf8')
    sid=scene_id_abs(paths[0])
    response=client.get('/api/scenes/'+sid+'/siblings',params=[('tour','true'),('known',scene_id_abs(paths[1]))])
    assert response.status_code==200,response.text
    items=response.json()['tourItems']
    assert any(sid in i.get('aliases',[]) and i['kind']=='input' for i in items)
