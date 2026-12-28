import json
import os
from pathlib import Path
import sys
from threading import Event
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


def test_failed_recheck_preserves_original_and_replay_does_not_infer(repair_case, monkeypatch):

    config, body, before, selected = repair_case
    calls, attempts = [], []

    def incomplete_adjustment(*args):
        attempts.append(args)
        return {"params": (-1, 0, 0)}

    monkeypatch.setattr(sr_quality, "_recommend", incomplete_adjustment)
    with pytest.raises(ValueError, match="quality check failed"):
        execute_repair(config, before, 20, calls)
    record = json.loads(sr_quality.journal_path(config).read_text(encoding="utf-8"))
    assert record["state"] == "quality_rejected"
    assert record["qc2"]["verdict"] == "FAILED"
    assert "publication_version" not in record
    assert not repair_sr.receipt_path(config).exists()
    np.testing.assert_array_equal(tifffile.imread(body), before)
    with pytest.raises(ValueError, match="already started"):
        execute_repair(config, before, 20, calls)
    assert len(calls) == len(attempts) == 1


@pytest.mark.parametrize("offset", [0, 18])
def test_automatic_quality_completion_rechecks_binding(repair_case, monkeypatch, offset):
    from backend.services import batch_quality
    from unittest.mock import Mock

    config, body, before, _ = repair_case
    execute_repair(config, before, offset, [])
    spec = json.loads(ET.parse(config).getroot().findtext("RepairQuality"))
    binding = {"receipt": {"path": str(repair_sr.receipt_path(config))}}
    bind = Mock(return_value=binding)
    monkeypatch.setattr(batch_quality, "make_binding", bind)
    cp = {"target_image": {"path": str(body)}, "sr_fingerprint": "job1"}
    item = {"item_id": "i1", "step_id": "s", "version": 1, "checkpoint": cp}
    goal = {"goal_id": "g", "checkpoint": {"automatic_quality_acceptance": True}}
    task = {"config_xml": str(config), "params": {"repair_quality": spec}}
    verification = {"layers": {k: {"status": "passed"} for k in ("submit", "terminal", "contract", "artifacts")}}
    progress = batch_worker._quality_progress(task, item, 42, cp)
    assert [data["stage"] for _, data in progress] == (
        ["qc1_started", "auto_repair_started", "qc2_started"] if offset else ["qc1_started"])
    assert batch_worker._quality_progress(task, item, 42, cp) == []
    store = Mock()
    batch_worker._verify_quality_job(SimpleNamespace(store=store), goal, item, SimpleNamespace(token="t"),
                                     task, 42, cp, verification)
    result = store.transition_goal_item.call_args.kwargs
    assert result["status"] == "SUCCEEDED" and result["verification"]["ok"]
    assert [kind for kind, _ in result["extra_events"]] == (
        ["repair_quality_rechecked", "item_verified"] if offset else ["item_verified"])
    store.list_goal_items.return_value = [{**item, **result}]
    store.get_sr_task.return_value = task
    assert batch_quality.verify_goal(store, goal)["ok"]
    bind.return_value = {"receipt": {"path": "other"}}
    assert not batch_quality.verify_goal(store, goal)["ok"]


def test_agent_verifies_finished_quality_job_in_same_monitor_pass(monkeypatch):
    from unittest.mock import Mock

    store = Mock()
    store.get_sr_task.return_value = {"job_id": 42, "params": {"repair_quality": {"item_id": "i1"}}}
    store.transition_goal_item.return_value = {"status": "VERIFYING", "checkpoint": {}}
    goal = {"goal_id": "g", "execution_owner": "local_agent"}
    item = {"item_id": "i1", "step_id": "s", "version": 1, "status": "WAITING_SR",
            "checkpoint": {"sr_fingerprint": "job1", "job_id": 42}}
    state = SimpleNamespace(store=store)
    lease = SimpleNamespace(token="t")
    monkeypatch.setattr(batch_worker, "_query_status_or_park",
                        lambda *_: {"active": False, "state": "COMPLETED", "exit_code": 0})
    verify = Mock(return_value={"status": "SUCCEEDED"})
    monkeypatch.setattr(batch_worker, "_verify_item", verify)
    batch_worker._monitor_item(state, goal, item, lease, {}, "production")
    verify.assert_called_once_with(state, goal, store.transition_goal_item.return_value, lease, {}, "production")


def test_first_qc_overlaps_full_verification_but_failure_prevents_publication(repair_case, monkeypatch):
    config, body, before, _ = repair_case
    started = Event()
    assess = sr_quality._assess

    def observe(*args):
        started.set()
        return assess(*args)

    def reject(*args):
        assert started.wait(5), "full verification delayed first QC"
        raise ValueError("outside-mask change")

    monkeypatch.setattr(sr_quality, "_assess", observe)
    monkeypatch.setattr(repair_sr, "_verify_candidate", reject)
    with pytest.raises(ValueError, match="quality check failed"):
        execute_repair(config, before, 18, [])
    record = json.loads(sr_quality.journal_path(config).read_text(encoding="utf-8"))
    assert record["assessment_error"] == "outside-mask change"
    assert "auto_repair" not in record
    assert not repair_sr.receipt_path(config).exists()
    np.testing.assert_array_equal(tifffile.imread(body), before)


def test_secondary_findings_do_not_trigger_tuning_or_hide_dn_and_detail_failures():
    secondary = ["contrast_mismatch", "oversharpening", "flat_noise", "residual_banding"]
    row = {"region_id": "r", "window": [0, 0, 32, 32], "findings": secondary}
    result = sr_quality.classify([row], [])
    assert result["verdict"] == "PASSED" and result["repairability"] == "NONE"
    assert [entry["type"] for entry in result["advisories"]] == secondary
    for issue in ("radiometric_bias", "radiometric_error", "structure_loss", "blur_regression",
                  "invalid_dn", "clipping", "structure_misalignment", "edge_duplication"):
        result = sr_quality.classify([{**row, "findings": secondary + [issue]}], [])
        assert result["verdict"] == "FAILED"
        assert [entry["type"] for entry in result["findings"]] == [issue]
        if issue == "radiometric_bias":
            assert result["repairability"] == "POSTPROCESS_CANDIDATE"


def test_minor_dn_bias_is_advisory_only_with_valid_reference():
    row = {"region_id": "r", "window": [0, 0, 32, 32], "findings": ["radiometric_bias"],
           "radiometry": {"median_bias_dn": -5, "tolerance_dn": 4}}
    result = sr_quality.classify([row], [])
    assert result["verdict"] == "PASSED" and result["advisories"]
    assert sr_quality.classify([row], ["missing_native_dn_reference"])["verdict"] == "INCONCLUSIVE"
    row["radiometry"]["median_bias_dn"] = 5.01
    assert sr_quality.classify([row], [])["verdict"] == "FAILED"


def test_preview_frames_thin_remainders_and_border_masks():
    size = (497, 496)
    tail = sr_quality.effect._sample_boxes([0, 0, 496, 495], size)[-1]
    assert tail == (496, 0, 497, 496)
    assert sr_quality._preview_box(tail, size) == (1, 0, 497, 496)
    assert sr_quality._preview_box((0, 495, 80, 496), size) == (0, 400, 96, 496)
    assert sr_quality._preview_box((2, 3, 3, 4), (30, 40)) == (0, 0, 30, 40)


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
    assert report["totals"] == {"total": 5, "qualified": 1, "no_repair": 1, "processing": 1, "manual": 1, "failed": 1}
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
    ("conflict", "blocked"), ("rejected", "unchanged"),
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
    if scene_state == "rejected":
        monkeypatch.setattr(sr_quality, "_recommend", lambda *args: {"params": (-1, 0, 0)})
        journal.unlink()
        with pytest.raises(ValueError, match="quality check failed"):
            execute_repair(config, before, 20, [])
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
        else:
            assert not store.batch_resource_active("pan")
            np.testing.assert_array_equal(tifffile.imread(body), before)
        if expected == "restored":
            assert len(list(body.parent.glob("PAN_rejected_*.tif"))) == 1
        app = FastAPI()
        app.state.store = store
        app.include_router(goal_runtime.router)
        with TestClient(app) as client:
            report = client.get(f"/api/goals/{gid}/batch-report").json()
            expected_totals = {"total": 1, "qualified": 0, "no_repair": 0, "manual": 0, "processing": 0}
            expected_totals["manual" if expected == "blocked" else "failed"] = 1
            assert report["totals"] == expected_totals
            if scene_state == "rejected":
                assert report["items"][0]["status"] == "尝试修复且失败"

            image = client.get(report["items"][0]["images"]["nosr"])
            assert image.headers["content-type"] == "image/png"
            assert image.content.startswith(b"\x89PNG")
    finally:
        store.close()
