import json
import os
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile

from SR_code.variants import repair_sr, verify_sr_run, repair_quality as sr_quality
from backend.services import batch_snapshot, batch_worker, goal_runtime, run_sr
from backend.services.goal_lease import GoalLease
from backend.services.store import Store
from backend.tests.test_pan_repair import FakeGdal, Raster


@pytest.fixture
def repair_case(tmp_path, monkeypatch):
    scene = tmp_path / "GF07B04_PMS_20261001000000_L1_PAN"
    scene.mkdir()
    body, nosr, mask = (scene / name for name in ("PAN.tif", "PAN_ori.tif", "PAN_mask.tif"))
    (scene / (scene.name + "_meta.xml")).write_text("<meta><SolarAzimuth/></meta>")
    before = np.full((128, 128), 1200, np.uint16)
    selected = np.zeros(before.shape, np.uint8)
    regions = [
        {"candidate_id": "r1", "bbox": [8, 8, 47, 47]},
        {"candidate_id": "r2", "bbox": [68, 68, 107, 107]},
    ]
    for region in regions:
        x, y, right, bottom = region["bbox"]
        selected[y:bottom + 1, x:right + 1] = 255
    for path, pixels in ((body, before), (nosr, before[::2, ::2]), (mask, selected)):
        tifffile.imwrite(path, pixels, rowsperstrip=16)
    options = tmp_path / "model.yml"
    options.write_text("tiftype: .tif\nscale: 2\n")
    config = tmp_path / "config.xml"
    params = run_sr.repair_request({"lq_path": str(scene), "mask_path": str(mask),
                                   "suffix": "260318", "options_yml": str(options)})
    params["repair_quality"] = {
        "version": sr_quality.VERSION, "item_id": "i1",
        "baseline": repair_sr.pan_identity(body)[1:], "regions": regions,
    }
    config.write_text(run_sr.build_config_xml(params), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "verify_sr_run", verify_sr_run)
    monkeypatch.setattr(Raster, "GetMetadataItem", lambda *_: None, raising=False)
    monkeypatch.setattr(Raster, "GetGeoTransform", lambda *_, **__: None, raising=False)
    monkeypatch.setattr(Raster, "GetProjection", lambda *_: "", raising=False)
    monkeypatch.setattr(Raster, "GetGCPCount", lambda *_: 0, raising=False)
    monkeypatch.setattr(Raster, "GetScale", lambda *_: 1, raising=False)
    monkeypatch.setattr(Raster, "GetOffset", lambda *_: 0, raising=False)
    monkeypatch.setattr(Raster, "GetUnitType", lambda *_: "", raising=False)
    return config, body, before, selected


def execute_repair(config, before, offset, calls):
    def fake_inference(argv):
        calls.append(argv)
        staged = Path(ET.parse(argv[-1]).getroot().findtext("DatarootLQ"))
        tifffile.imwrite(staged / "PAN_260318.tif", (before.astype(int) + offset).astype(np.uint16))
        debug = staged / "Debug"
        debug.mkdir()
        (debug / "PAN_SRLOG.txt").write_text("Run finished.\n")

    return repair_sr.run(config, "fake-infer", gdal=FakeGdal(), execute=fake_inference)


@pytest.mark.parametrize("offset", [0, -18, 18])
def test_real_dn_quality_and_optimizer_publish_only_the_verified_candidate(repair_case, offset):
    config, body, before, _ = repair_case
    calls = []
    receipt = execute_repair(config, before, offset, calls)
    record = json.loads(sr_quality.journal_path(config).read_text(encoding="utf-8"))
    assert len(calls) == 1
    assert receipt["quality_verdict"] == "PASSED"
    assert verify_sr_run.check_contract(str(config), 0).ok
    assert record["state"] == "quality_passed"
    assert record["extra_llm_calls"] == 0
    assert record["evidence"]["images"]["pan"].startswith("data:image/png;base64,")
    if offset:
        assert record["qc1"]["verdict"] == "FAILED"
        assert record["qc1"]["samples"][0]["radiometry"]["median_bias_dn"] == offset
        assert record["qc2"]["verdict"] == "PASSED"
        assert receipt["publication_version"] == "tuned"
        assert receipt["repair_brightness_dn"] == -offset
    else:
        assert record["qc1"]["verdict"] == "PASSED"
        assert receipt["publication_version"] == "base_sr"
        assert "auto_repair" not in record and "qc2" not in record
    np.testing.assert_array_equal(tifffile.imread(body), before)
    np.testing.assert_array_equal(tifffile.imread(receipt["backup"]), before)


def test_failed_recheck_publishes_base_sr_and_replay_does_not_infer(repair_case, monkeypatch):
    from backend.api.platform import _quality_sr_elapsed
    from backend.services.slurm import terminal_from_exit_file

    config, body, before, selected = repair_case
    calls, attempts = [], []

    def incomplete_adjustment(*args):
        attempts.append(args)
        return {"params": (-1, 0, 0)}

    monkeypatch.setattr(sr_quality, "_recommend", incomplete_adjustment)
    receipt = execute_repair(config, before, 20, calls)
    record = json.loads(sr_quality.journal_path(config).read_text(encoding="utf-8"))
    assert record["state"] == "quality_rejected"
    assert record["qc2"]["verdict"] == "FAILED"
    assert receipt["publication_version"] == "base_sr"
    assert receipt["quality_verdict"] == "NOT_PASSED"
    assert receipt["repair_brightness_dn"] == 0
    np.testing.assert_array_equal(tifffile.imread(body), before + np.where(selected, 20, 0))
    np.testing.assert_array_equal(tifffile.imread(receipt["backup"]), before)
    assert verify_sr_run.check_contract(str(config), 0).ok
    spec = json.loads(ET.parse(config).getroot().findtext("RepairQuality"))
    assert _quality_sr_elapsed({"config_xml": str(config), "params": {"repair_quality": spec}}) == record["sr_elapsed_seconds"]
    assert record["sr_elapsed_seconds"] >= 0
    verdict = verify_sr_run.check_contract(str(config), 0, job_id=42)
    exit_file = verify_sr_run.write_exit_code_file(verdict, 42, 0)
    assert terminal_from_exit_file(42, exit_file)["state"] == "COMPLETED"
    with pytest.raises(ValueError, match="Backup exists"):
        execute_repair(config, before, 20, calls)
    assert len(calls) == len(attempts) == 1


def test_mask_gap_is_not_tunable():
    record = sr_quality.classify([{"region_id": "r", "window": [0, 0, 1, 1],
                                   "findings": ["coverage_gap"]}], [])
    assert record["verdict"] == "FAILED"
    assert record["repairability"] == "NONE"
    assert sr_quality.classify([], ["reference_grid_unverified"])["verdict"] == "INCONCLUSIVE"


def test_seam_alone_passes_without_triggering_auto_tune():
    sample = sr_quality.effect._interpret({
        "region_id": "r", "window": [0, 0, 16, 16],
        "seam": {"longest_run_px": 16, "new_jump_p95_dn": 24, "tolerance_dn": 3, "local_step_dn": -24},
    })
    assert sample["seam"]["interpretation"] == "dark_seam"
    assert sample["regressions"] == []
    result = sr_quality.classify([sample], [])
    assert result["verdict"] == "PASSED"
    assert result["findings"] == []
    assert result["repairability"] == "NONE"


def test_report_waits_for_processing_and_does_not_count_review_twice():
    goal = {"checkpoint": {"mode": "production", "pipeline": "repair"}}

    def item(status, state, **extra):
        return {"status": status, "item_id": status, "name": status,
                "verification": {"ok": status == "SUCCEEDED"},
                "checkpoint": {"target_image": {"path": "/data/JXGF07_fixture/PAN.tif"},
                               "quality_closure": {"state": state, **extra}}}

    no_repair = item("NO_ISSUE", "")
    no_repair["verification"] = {"ok": True, "reason": "no_candidate"}
    rows = [item("SUCCEEDED", "passed"), no_repair, item("AWAITING_REVIEW", "passed"),
            item("FAILED", "unresolved", qc2={"verdict": "FAILED"}, restore="unchanged"),
            item("BLOCKED", "restore_blocked", restore="blocked")]
    assert not batch_snapshot.repair_report_ready(goal, rows + [item("WAITING_SR", "")])
    assert batch_snapshot.repair_report_ready(goal, rows)
    report = batch_snapshot.repair_report(rows)
    assert report["totals"] == {"total": 5, "qualified": 1, "no_repair": 1, "processing": 1, "manual": 2}
    assert [row["status"] for row in report["items"]] == [
        "已验收通过", "无需修复", "质检通过·待验收", "尝试修复且失败", "需要人工处理",
    ]
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.state.store = SimpleNamespace(
        get_goal=lambda _: {**goal, "kind": "batch"},
        list_goal_items=lambda _: rows,
    )
    app.include_router(goal_runtime.router)
    with TestClient(app) as client:
        response = client.get("/api/goals/goal/batch-report")
    assert response.status_code == 200
    clean_row = response.json()["items"][1]
    assert clean_row["no_repair"]
    assert clean_row["scene_thumbnail"] == clean_row["scene_url"] + "?div=32"
    assert "images" not in clean_row


@pytest.mark.parametrize("scene_state,expected", [
    ("unchanged", "unchanged"), ("published", "restored"), ("resumed", "restored"),
    ("conflict", "blocked"), ("retained", None),
])
def test_worker_archives_quality_failure_without_manufacturing_acceptance(repair_case, monkeypatch, scene_state, expected):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.services import repair_restore

    config, body, before, _ = repair_case
    item_id = "i1"
    spec = json.loads(ET.parse(config).getroot().findtext("RepairQuality"))
    debug = body.parent / "Debug"
    debug.mkdir()
    journal = sr_quality.journal_path(config)
    png = sr_quality._thumbnails(before, before + 9, np.ones_like(before, dtype=bool))
    record = {**spec, "body": str(body), "state": "finalized",
              "qc1": {"verdict": "FAILED"}, "qc2": {"verdict": "FAILED"},
              "evidence": {"region_id": "r1", "bbox": [8, 8, 48, 48], "images": png}}
    sr_quality.save(journal, record)

    cp = {"phase": "VERIFYING", "target_image": {"path": str(body)},
          "sr_fingerprint": "job1", "job_status": {"state": "FAILED", "active": False, "exit_code": 90}}
    if scene_state == "retained":
        monkeypatch.setattr(sr_quality, "_recommend", lambda *args: {"params": (-1, 0, 0)})
        journal.unlink()
        execute_repair(config, before, 20, [])
        cp["job_status"] = {"state": "COMPLETED", "active": False, "exit_code": "0:0"}
    elif scene_state != "unchanged":
        backup = body.with_name("PAN_old_latest.tif")
        os.link(body, backup)
        after = body.with_name("candidate.tif")
        tifffile.imwrite(after, before + 9)
        os.replace(after, body)
        receipt = repair_sr.receipt_path(config)
        published_sig = repair_sr.signature(body)
        receipt.write_text(json.dumps({"mode": repair_sr.MODE, "backup": str(backup),
                                       "output": str(body), "backup_signature": repair_sr.signature(backup),
                                       "output_signature": published_sig}), encoding="utf-8")
        if scene_state == "conflict":
            body.write_bytes(b"foreign writer")
        if scene_state == "resumed":
            archive = body.with_name(f"PAN{repair_restore.REJECTED_MARK}{receipt.stem[-16:]}.tif")
            os.link(body, archive)
            cp["quality_restore_intent"] = {"output_signature": published_sig}
            os.replace(backup, body)

    store = Store(config.with_name("test.db"))
    try:
        goal = store.create_batch_goal(
            title="GF", request_key="quality", content_sha256="batch", checkpoint={"mode": "production"},
            items=[{"item_id": item_id, "ordinal": 1, "name": "GF 景", "status": "PENDING",
                    "checkpoint": cp, "resource_key": "pan"}])
        gid = goal["goal_id"]
        claimed = store.claim_goal(gid, "worker", lease_sec=120)
        lease = GoalLease(gid, claimed["lease_token"], claimed["version"])
        store.put_sr_task("job1", {"repair_quality": spec}, status="SUBMITTED", job_id=42,
                          config_xml=str(config))
        assert store.claim_batch_resource(gid, item_id, "pan")
        item = store.get_goal_item(gid, item_id)
        item = store.transition_goal_item(gid, step_id=item["step_id"], expected_version=item["version"],
                                          status="VERIFYING", lease_token=lease.token, external_job_id=42)
        archived = batch_worker._verify_item(SimpleNamespace(store=store), goal, item, lease, {}, "production")
        assert archived["status"] == ("BLOCKED" if expected == "blocked" else "FAILED")
        assert archived["checkpoint"]["quality_closure"].get("restore") == expected
        assert not archived["checkpoint"].get("quality_review_id")
        assert not archived["capacity_reserved"]
        assert not batch_worker._verify_batch([archived], "production")["ok"]
        if expected == "blocked":
            assert body.read_bytes() == b"foreign writer"
            assert backup.is_file()
            assert not store.claim_batch_resource(gid, "independent", "pan")
            assert store.claim_batch_resource(gid, "independent", "other-pan")
        elif scene_state == "retained":
            assert archived["verification"]["failed_layers"] == ["quality"]
            assert archived["verification"]["layers"]["artifacts"]["status"] == "passed"
            events = store.list_goal_events(gid)
            assert any(e["event_type"] == "repair_quality_unresolved" for e in events)
            assert not list(body.parent.glob("PAN_rejected_*.tif"))
        else:
            np.testing.assert_array_equal(tifffile.imread(body), before)
        if expected == "restored":
            assert len(list(body.parent.glob("PAN_rejected_*.tif"))) == 1
        app = FastAPI()
        app.state.store = store
        app.include_router(goal_runtime.router)
        with TestClient(app) as client:
            report = client.get(f"/api/goals/{gid}/batch-report").json()
            assert report["totals"] == {"total": 1, "qualified": 0, "no_repair": 0, "manual": 1, "processing": 0}
            if scene_state == "retained":
                assert report["items"][0]["status"] == "尝试修复且失败"
                assert report["items"][0]["candidate_label"] == "未采用的微调候选"
            image = client.get(report["items"][0]["images"]["nosr"])
            assert image.headers["content-type"] == "image/png"
            assert image.content.startswith(b"\x89PNG")
    finally:
        store.close()
