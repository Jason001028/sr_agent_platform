"""PR C: deterministic batch Producer/Monitor, recovery and isolation.

All tests use tiny real TIFF fixtures, real Mask IO and the in-memory fake
scheduler.  No GPU, no production SR process and no disk-array scan is reached.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from backend.api import paths
from backend.services import (
    batch_detector, batch_manifest, batch_mask, batch_worker,
    repair_application as repair_svc, run_sr as sr_service, scene_search, slurm)
from backend.services.goal_runtime import _batch_item_checkpoint
from backend.services.store import Store
from backend.tests import allowed_roots_env

BASE = "JXGF07D03_PMS_20260101010101_200516571_101_{scene:04d}_001_L1"
DESC = "模糊 问题类型:模糊 影像类型:pan 行列号:12,34"


class BatchWorkerTest(unittest.TestCase):
    def test_preview_preparation_and_detection_have_separate_limits(self):
        timing = dict(started_at=10, finished_at=180, preview=(100, None))
        record = {"timing": timing}
        cfg = {"detection_timeout_sec": 120}
        self.assertIsNone(batch_worker._io_timeout(record, cfg))
        timing["finished_at"] = 231
        self.assertEqual(batch_worker._io_timeout(record, cfg), "running")
        timing.update(finished_at=None, preview=(60, 90))
        with mock.patch.object(batch_worker.time, "monotonic", return_value=151):
            self.assertEqual(batch_worker._io_timeout(record, cfg), "preview")
        timing.update(finished_at=160, preview=(130, None))
        self.assertEqual(batch_worker._io_timeout(record, cfg), "preview")

    def test_production_detection_default_and_explicit_timeout_keep_distinct_budgets(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            cfg = batch_worker.batch_config({"mode": "production"})
            self.assertEqual(cfg["detection_timeout_sec"], 120.0)
            self.assertEqual(cfg["submit_prepare_timeout_sec"], 30.0)
        with mock.patch.dict(os.environ, {"SR_BATCH_IO_TIMEOUT_SEC": "10"}, clear=True):
            cfg = batch_worker.batch_config({"mode": "production"})
            self.assertEqual(cfg["detection_timeout_sec"], 120.0)
            self.assertEqual(cfg["submit_prepare_timeout_sec"], 10.0)
        with mock.patch.dict(os.environ, {"SR_BATCH_IO_TIMEOUT_SEC": "45",
                                          "SR_BATCH_DETECTION_TIMEOUT_SEC": "90"}, clear=True):
            cfg = batch_worker.batch_config({"mode": "production"})
            self.assertEqual(cfg["detection_timeout_sec"], 90.0)
            self.assertEqual(cfg["submit_prepare_timeout_sec"], 45.0)
            frozen = batch_worker.batch_config({"mode": "production", "config": {"detection_timeout_sec": 60}})
            self.assertEqual(frozen["detection_timeout_sec"], 60.0)
            self.assertEqual(frozen["submit_prepare_timeout_sec"], 60.0)

    def test_unconstrained_auto_mask_blocks_production_submission(self):
        for checkpoint in ({}, {"mask_policy": "auto", "mss": {"usage": "viewer_preview_only"}}):
            with self.assertRaisesRegex(batch_worker.ItemBlocked, "MSS"):
                batch_worker._verify_submission_inputs({"checkpoint": checkpoint}, "production")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "work").mkdir()
        env = {
            **allowed_roots_env(self.root),
            "SR_SCENE_PATH_TEMPLATE": str(self.root) + "/{name}",
            "SR_AGENT_DB": str(self.root / "test.db"),
            "SR_BATCH_ARTIFACT_DIR": str(self.root / "artifacts"),
            "SR_SLURM_FAKE": "1",
            "SR_SLURM_FAKE_T_MS": "0",
            "SR_EXECUTOR": "slurm",
            "SR_SLURM_WORK_DIR": str(self.root / "work"),
            "SR_BATCH_MONITOR_POLL_SEC": "0.01",
            "SR_BATCH_IO_TIMEOUT_SEC": "10",
        }
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        slurm._fake_reset()
        self.store = Store(self.root / "test.db")
        self.state = SimpleNamespace(store=self.store)
        self.submits: list[str] = []
        self.queries: list[int] = []
        self.sbatch_error = False
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.sbatch_patch = mock.patch(
            "backend.services.slurm.sbatch_submit", side_effect=self._sbatch)
        self.sbatch_patch.start()
        self.query_patch = mock.patch(
            "backend.services.run_sr.query_job_status",
            side_effect=self._query)
        self.query_patch.start()

    def tearDown(self):
        io_executor = getattr(self.state, "batch_io_executor", None)
        if io_executor is not None:
            io_executor.shutdown(wait=True, cancel_futures=True)
        copy_executor = getattr(self.state, "nosr_copy_executor", None)
        if copy_executor is not None:
            copy_executor.shutdown(wait=True, cancel_futures=True)
        self.query_patch.stop()
        self.sbatch_patch.stop()
        self.store.close()
        self.env.stop()
        self.tmp.cleanup()

    def _sbatch(self, script, *args, **kwargs):
        self.submits.append(str(script))
        if self.sbatch_error:
            raise RuntimeError("simulated accepted-without-job-id")
        return len(self.submits)

    def _query(self, job_id, task=None, run_cmd=None):
        self.queries.append(int(job_id))
        return {"job_id": int(job_id), **self.status}

    # ---- fixtures ------------------------------------------------------
    def scene(self, index: int) -> str:
        stem = BASE.format(scene=index)
        directory = self.root / (stem + "_PAN")
        directory.mkdir()
        # 空 <SolarAzimuth> = RC 场景，本体是 PAN.tif（与下面两份夹具一致）。
        (directory / (directory.name + "_meta.xml")).write_text(
            "<meta><SolarAzimuth/></meta>", encoding="utf-8")
        Image.new("I;16", (16, 16), 7).save(directory / "PAN.tif")
        Image.new("I;16", (8, 8), 7).save(
            directory / (directory.name + "_NOSR.tif"))
        return stem

    def qc(self, *names: str) -> str:
        return "".join(f"{name}\t{DESC}\t张三\n" for name in names)

    def make_goal(self, count=5, *, mode="demo", exclusions=None,
                  frozen_config=None, execution_owner="worker"):
        names = [self.scene(i) for i in range(1, count + 1)]
        imported = batch_manifest.import_manifest(
            text=self.qc(*names), mode=mode)
        manifest = batch_manifest.load_manifest(imported["manifest_ref"])
        planned = batch_manifest.plan_goal_items(manifest, exclusions or [])
        checkpoint = {
            "workflow": batch_manifest.WORKFLOW,
            "manifest_ref": imported["manifest_ref"],
            "manifest_sha256": manifest["manifest_sha256"],
            "mode": mode,
            "exclusions": exclusions or [],
            "batch_control": {"pause_requested": False,
                              "cancel_requested": False},
            "producer_status": "DISPATCHING",
            "report_ref": None,
        }
        items = [{
            "item_id": item["item_id"],
            "ordinal": item["ordinal"],
            "name": item["name"],
            "status": item["status"],
            "checkpoint": _batch_item_checkpoint(item),
            "resource_key": (item.get("target_image") or {}).get("image_key"),
            "next_wake_at": time.time() if item["status"] == "PENDING" else None,
        } for item in planned]
        goal = self.store.create_batch_goal(
            title="batch", request_key="req-" + str(time.time_ns()),
            content_sha256=imported["manifest_ref"], checkpoint=checkpoint,
            items=items, max_model_calls=0, execution_owner=execution_owner)
        if frozen_config:
            original = batch_manifest.load_manifest

            def load(ref):
                frozen = dict(original(ref))
                frozen["config"] = {**frozen["config"], **frozen_config}
                return frozen

            self.load_patch = mock.patch(
                "backend.services.batch_worker.batch_manifest.load_manifest",
                side_effect=load)
            self.load_patch.start()
            self.addCleanup(self.load_patch.stop)
        return goal, manifest

    # ---- execution helpers --------------------------------------------
    def tick(self):
        asyncio.run(batch_worker.batch_tick(self.state))

    def run_until(self, predicate, *, ticks=300, delay=0.02):
        for index in range(ticks):
            self.tick()
            if predicate():
                return index + 1
            time.sleep(delay)
        self.fail(f"condition not reached in {ticks} ticks: {predicate}")

    def items(self, goal_id):
        return self.store.list_goal_items(goal_id)

    def test_production_stages_nosr_after_detection_in_parallel_with_mask(self):
        goal, _ = self.make_goal(1, mode="production")
        gid = goal["goal_id"]
        release, copying, building = threading.Event(), threading.Event(), threading.Event()
        copy_nosr = batch_worker.nosr_stage.stage
        detection = {"provenance": "real", "candidates": [{"candidate_id": "a"}]}

        def staged_copy(folder, reference, stopped):
            copying.set()
            if not release.wait(10):
                raise RuntimeError("test did not release the copy")
            copy_nosr(folder, reference, stopped)

        def make_mask(snapshot):
            building.set()
            return {"detection": detection, "mask": {"path": "/fixture/mask.tif",
                "sha256": "mask", "width": 16, "height": 16, "spp": 1, "foreground_pixels": 1}}

        with mock.patch.object(batch_worker, "_detection_job", return_value={"detection": detection, "mask_pending": True}), \
                mock.patch.object(batch_worker, "_mask_job", side_effect=make_mask), \
                mock.patch.object(batch_worker.nosr_stage, "stage", side_effect=staged_copy) as copy, \
                mock.patch.object(batch_worker, "_start_submit_preparation", return_value=True) as submit:
            self.assertFalse(copying.is_set())
            try:
                self.run_until(lambda: self.statuses(gid) == {"MASK_READY"})
                self.assertTrue(copying.is_set())
                self.assertTrue(building.is_set())
                submit.assert_not_called()
            finally:
                release.set()
            self.run_until(lambda: submit.called)
            item = self.items(gid)[0]
            first = batch_worker._verified_nosr_stage(gid, item)
            self.assertEqual(Path(first["path"]).read_bytes(),
                             Path(item["checkpoint"]["reference_image"]["path"]).read_bytes())
            self.tick()
            self.assertEqual(batch_worker._verified_nosr_stage(gid, item), first)
            copy.assert_called_once()
            with Path(item["checkpoint"]["reference_image"]["path"]).open("ab") as stream:
                stream.write(b"changed after staging")
            with self.assertRaisesRegex(batch_worker.ItemBlocked, "原 NOSR"):
                batch_worker._verified_nosr_stage(gid, item)

    def test_production_with_no_candidates_does_not_copy_nosr(self):
        goal, _ = self.make_goal(1, mode="production")
        gid = goal["goal_id"]
        with mock.patch.object(batch_worker, "_detection_job",
                               return_value={"detection": {"provenance": "real", "candidates": []}}), \
                mock.patch.object(batch_worker.nosr_stage, "stage") as copy:
            self.run_until(lambda: self.statuses(gid) == {"NO_ISSUE"})
            copy.assert_not_called()

    def test_cancel_releases_an_unsubmitted_nosr_copy(self):
        goal, _ = self.make_goal(1, mode="production")
        gid = goal["goal_id"]
        detection = {"provenance": "real", "candidates": [{"candidate_id": "a"}]}
        copied = threading.Event()
        copy_nosr = batch_worker.nosr_stage.stage

        def hold_copy(folder, reference, stopped):
            copy_nosr(folder, reference, stopped)
            copied.set()
            stopped.wait(10)

        with mock.patch.object(batch_worker, "_detection_job",
                               return_value={"detection": detection, "mask_pending": True}), \
                mock.patch.object(batch_worker, "_mask_job", return_value={"detection": detection, "mask": {
                    "path": "/fixture/mask.tif", "sha256": "mask", "width": 16, "height": 16, "spp": 1, "foreground_pixels": 1,
                }}), mock.patch.object(batch_worker.nosr_stage, "stage", side_effect=hold_copy):
            self.run_until(copied.is_set)
            folder = batch_worker.nosr_stage.directory(gid, self.items(gid)[0])
            self.assertTrue(folder.is_dir())
            self.store.transition_goal(gid, "CANCELLED")
            self.run_until(lambda: self.store.get_goal(gid)["checkpoint"].get("monitoring_done"))
        self.assertFalse(folder.exists())
        self.assertEqual(self.statuses(gid), {"SKIPPED"})
        self.assertEqual(self.submits, [])

    def statuses(self, goal_id):
        return {item["status"] for item in self.items(goal_id)}

    def make_retries_due(self, goal_id):
        self.store._db().execute(
            "UPDATE agent_goal_steps SET next_wake_at=0 "
            "WHERE goal_id=? AND kind='batch_item' AND status='RETRY_WAIT'",
            (goal_id,))
        self.store._db().commit()

    def make_monitor_due(self, goal_id):
        """Skip the 1/2/4s query backoff so a bounded-retry test stays fast."""
        self.store._db().execute(
            "UPDATE agent_goal_steps SET next_wake_at=0 "
            "WHERE goal_id=? AND kind='batch_item' "
            "AND status IN ('SUBMITTING','WAITING_SR','VERIFYING')",
            (goal_id,))
        self.store._db().commit()

    def _submitted_count(self):
        return self.store._db().execute(
            "SELECT COUNT(*) FROM sr_tasks WHERE job_id IS NOT NULL").fetchone()[0]

    def manual_plan_goal(self, index, *, session="s1"):
        """Create one confirmed manual-mask plan and start its one-Item Goal."""
        name = self.scene(index)
        scene_dir = self.root / (name + "_PAN")
        inp = scene_dir / "PAN.tif"
        mask = Image.new("L", (16, 16), 0)
        for x in range(2, 8):
            for y in range(3, 9):
                mask.putpixel((x, y), 255)
        mask.save(scene_search.derived_mask_path(scene_dir.as_posix()))
        plan = repair_svc.prepare_repair(
            self.store, session_id=session, scope="current",
            current={"scene_id": paths.scene_id_abs(inp),
                     "name": scene_dir.name},
            mode="demo", mask_policy="existing")
        self.assertEqual(plan["status"], "READY", plan.get("blocking"))
        repair_svc.confirm_repair(self.store, plan["plan_id"],
                                  session_id=session)
        return repair_svc.start_repair(
            self.store, plan["plan_id"], session_id=session)["goal"]

    # ---- acceptance ----------------------------------------------------
    def test_auto_approve_mask_survives_geometry_review_flag(self):
        goal, _ = self.make_goal(count=1)
        gid = goal["goal_id"]
        item = self.items(gid)[0]
        cp = {**item["checkpoint"], "auto_approve_mask": True, "review_required": False}
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?", (json.dumps(cp), item["step_id"]))
        db.commit()
        detect = batch_detector.detect

        def flagged(*args, **kwargs):
            return {**detect(*args, **kwargs), "requires_geometry_review": True}

        with mock.patch.object(batch_detector, "detect", side_effect=flagged):
            self.run_until(lambda: self._submitted_count() == 1)
        checkpoint = self.items(gid)[0]["checkpoint"]
        self.assertTrue(checkpoint["detection"]["requires_geometry_review"])
        self.assertFalse(checkpoint["review_required"])

    def test_old_parked_resource_conflict_rechecks_after_restart(self):
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.run_until(lambda: self.statuses(gid) == {"MASK_READY"})
        item = self.items(gid)[0]
        cp = dict(item["checkpoint"], phase="BLOCKED", blocker_code="pan_resource_claim")
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET status='BLOCKED',checkpoint=? WHERE step_id=?",
                   (json.dumps(cp), item["step_id"]))
        db.execute("UPDATE agent_goals SET status='WAITING_EXTERNAL',phase='waiting_review',next_wake_at=NULL WHERE goal_id=?", (gid,))
        db.commit()
        self.state.batch_io_executor.shutdown(wait=True)
        self.store.close()
        self.store = Store(self.root / "test.db")
        self.state = SimpleNamespace(store=self.store)
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 1)

    def test_resource_wait_releases_window_and_resumes_after_owner_releases(self):
        goal, _ = self.make_goal(2, frozen_config={"max_prepared_items": 1})
        gid = goal["goal_id"]
        first = self.items(gid)[0]
        owner = self.manual_plan_goal(931)
        owner_id = owner["goal_id"]
        other = self.items(owner_id)[0]
        self.store.transition_goal(owner_id, "PAUSED")
        self.assertTrue(self.store.claim_batch_resource(owner_id, other["item_id"], first["resource_key"]))
        self.run_until(lambda: self.items(gid)[1]["status"] == "SUCCEEDED")
        waiting = self.items(gid)[0]
        self.assertEqual(waiting["checkpoint"]["phase"], "WAITING_RESOURCE")
        self.assertFalse(waiting["capacity_reserved"])
        self.assertEqual(self.store.get_goal(gid)["phase"], "waiting_resource")
        self.assertEqual(len(self.submits), 1)
        self.store.release_batch_resource(owner_id, other["item_id"], first["resource_key"])
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 2)

    def test_waiting_mask_does_not_hold_preparation_slot(self):
        goal, _ = self.make_goal(count=2)
        gid = goal["goal_id"]
        first = self.items(gid)[0]
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?",
                   (json.dumps({**first["checkpoint"], "review_required": True}), first["step_id"]))
        db.commit()
        self.run_until(lambda: [i["status"] for i in self.items(gid)] == ["MASK_READY", "SUCCEEDED"])
        self.assertEqual(self._submitted_count(), 1)
        self.assertEqual(self.store.get_goal(gid)["phase"], "waiting_review")
        self.assertTrue(self.store.repair_goal_allows_retry(gid))
        self.assertEqual(self.store.batch_snapshot(gid)["lifecycle"]["pending_mask"], 1)
        self.assertFalse(self.store.list_goals(kinds=("batch",), runnable_at=time.time()))
        ready = self.items(gid)[0]
        self.store.review_batch_item(gid, ready["item_id"], ready["version"], "exclude")
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")

    def test_manual_mask_review_gates_submission_and_survives_reload(self):
        goal, _ = self.make_goal(count=1)
        gid = goal["goal_id"]
        item = self.items(gid)[0]
        cp = {**item["checkpoint"], "review_required": True}
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?", (json.dumps(cp), item["step_id"]))
        db.commit()
        self.run_until(lambda: self.statuses(gid) == {"MASK_READY"})
        for _ in range(5):
            self.tick()
        self.assertEqual(self._submitted_count(), 0)
        ready = self.items(gid)[0]
        with self.assertRaises(ValueError):
            self.store.review_batch_item(gid, ready["item_id"], ready["version"] - 1, "approve")
        approved = self.store.review_batch_item(gid, ready["item_id"], ready["version"], "approve")
        self.assertTrue(batch_worker._review_allows_submit(approved))
        tampered = {**approved, "checkpoint": {**approved["checkpoint"], "mask": {"sha256": "changed"}}}
        self.assertFalse(batch_worker._review_allows_submit(tampered))
        self.store.close()
        self.store = Store(self.root / "test.db")
        self.state.store = self.store
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(self._submitted_count(), 1)
        with self.assertRaises(ValueError):
            self.store.review_batch_item(gid, ready["item_id"], approved["version"], "exclude")

    def test_region_mask_review_waits_for_all_and_rasterizes_only_accepted_geometry(self):
        goal, _ = self.make_goal(count=1)
        gid = goal['goal_id']
        item = self.items(gid)[0]
        cp = {**item['checkpoint'], 'review_required': True}
        db = self.store._db()
        db.execute('UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?', (json.dumps(cp), item['step_id']))
        db.commit()
        self.run_until(lambda: self.statuses(gid) == {'MASK_READY'})
        ready = self.items(gid)[0]
        cp = ready['checkpoint']
        cp['detection']['candidates'] = [
            {'candidate_id': 'one', 'kind': 'bbox', 'bbox': [1, 1, 4, 4]},
            {'candidate_id': 'two', 'kind': 'bbox', 'bbox': [8, 8, 12, 12]},
        ]
        db.execute('UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?', (json.dumps(cp), ready['step_id']))
        db.commit()
        with self.assertRaises(ValueError):
            self.store.review_batch_item(gid, ready['item_id'], ready['version'], 'approve', region_id='unknown')
        first = self.store.review_batch_item(gid, ready['item_id'], ready['version'], 'approve', region_id='one')
        self.assertFalse(batch_worker._review_allows_submit(first))
        with self.assertRaises(ValueError):
            self.store.review_batch_item(gid, ready['item_id'], ready['version'], 'exclude', region_id='two')
        final = self.store.review_batch_item(gid, ready['item_id'], first['version'], 'exclude', region_id='two')
        self.assertTrue(batch_worker._review_allows_submit(final))
        self.assertNotEqual(final['checkpoint']['mask']['path'], cp['mask']['path'])
        with Image.open(final['checkpoint']['mask']['path']) as image:
            self.assertNotEqual(image.getpixel((2, 2)), 0)
            self.assertEqual(image.getpixel((9, 9)), 0)
        self.assertEqual(final['checkpoint']['region_reviews'], {'one': 'approve', 'two': 'exclude'})
        self.assertEqual([c['candidate_id'] for c in final['checkpoint']['detection']['candidates']], ['one'])
        self.assertEqual([c['candidate_id'] for c in final['checkpoint']['review_candidates']], ['one', 'two'])

    def test_all_regions_rejected_skips_without_allowing_submission(self):
        goal, _ = self.make_goal(count=1)
        gid = goal['goal_id']
        item = self.items(gid)[0]
        db = self.store._db()
        cp = {**item['checkpoint'], 'review_required': True}
        db.execute('UPDATE agent_goal_steps SET checkpoint=? WHERE step_id=?', (json.dumps(cp), item['step_id']))
        db.commit()
        self.run_until(lambda: self.statuses(gid) == {'MASK_READY'})
        ready = self.items(gid)[0]
        candidate = ready['checkpoint']['detection']['candidates'][0]['candidate_id']
        final = self.store.review_batch_item(gid, ready['item_id'], ready['version'], 'exclude', region_id=candidate)
        self.assertEqual(final['status'], 'SKIPPED')
        self.assertFalse(batch_worker._review_allows_submit(final))

    def test_manual_mask_fake_sr_closes_and_recovers_after_restart(self):
        goal = self.manual_plan_goal(70)
        gid = goal["goal_id"]
        # The Item is already MASK_READY with the copied artifact; restart the
        # store before any submission and let the normal Producer recover.
        self.store.close()
        self.store = Store(self.root / "test.db")
        self.state.store = self.store
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        items = self.items(gid)
        self.assertEqual([i["status"] for i in items], ["SUCCEEDED"])
        self.assertEqual(len(self.submits), 1)
        mask = items[0]["checkpoint"]["mask"]
        self.assertTrue(Path(mask["path"]).is_file())
        with Image.open(mask["path"]) as image:
            self.assertEqual(image.size, (16, 16))
            self.assertGreater(image.getpixel((3, 4)), 0)

    def test_completed_scene_can_be_repaired_by_a_newer_plan(self):
        name = self.scene(72)
        scene_dir = self.root / (name + "_PAN")
        inp = scene_dir / "PAN.tif"

        def start_plan(session):
            plan = repair_svc.prepare_repair(
                self.store, session_id=session, scope="current",
                current={"scene_id": paths.scene_id_abs(inp),
                         "name": scene_dir.name}, mode="demo")
            repair_svc.confirm_repair(
                self.store, plan["plan_id"], session_id=session)
            return repair_svc.start_repair(
                self.store, plan["plan_id"], session_id=session)["goal"]

        first = start_plan("repair-one")
        self.run_until(
            lambda: self.store.get_goal(first["goal_id"])["status"] == "COMPLETED")
        self.assertEqual(self._submitted_count(), 1)
        time.sleep(0.01)  # new Goal created after the first settlement
        second = start_plan("repair-two")
        self.run_until(
            lambda: self.store.get_goal(second["goal_id"])["status"] == "COMPLETED")
        self.assertEqual(self._submitted_count(), 2)

    def test_two_plans_for_the_same_pan_submit_only_once(self):
        name = self.scene(71)
        scene_dir = self.root / (name + "_PAN")
        inp = scene_dir / "PAN.tif"
        goals = []
        for session in ("plan-a", "plan-b"):
            plan = repair_svc.prepare_repair(
                self.store, session_id=session, scope="current",
                current={"scene_id": paths.scene_id_abs(inp),
                         "name": scene_dir.name},
                mode="demo")
            repair_svc.confirm_repair(
                self.store, plan["plan_id"], session_id=session)
            goals.append(repair_svc.start_repair(
                self.store, plan["plan_id"], session_id=session)["goal"])
        self.assertNotEqual(goals[0]["goal_id"], goals[1]["goal_id"])

        def settled():
            return all(self.store.get_goal(g["goal_id"])["status"]
                       in {"COMPLETED", "FAILED", "BLOCKED"} for g in goals)

        self.run_until(settled)
        self.assertEqual(self._submitted_count(), 1)
        statuses = [{i["status"] for i in self.items(g["goal_id"])}
                    for g in goals]
        self.assertEqual(sum("SUCCEEDED" in row for row in statuses), 1)
        self.assertEqual(
            sum(bool(row & {"BLOCKED", "FAILED"}) for row in statuses), 1)

    def test_five_scene_pipeline_completes_without_model_calls(self):
        goal, manifest = self.make_goal(5)
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"] == "COMPLETED")
        final = self.store.get_goal(goal["goal_id"])
        self.assertEqual(final["phase"], "done")
        self.assertEqual(final["max_model_calls"], 0)
        self.assertEqual(final["model_calls_used"], 0)
        self.assertEqual(final["rounds_used"], 0)
        self.assertEqual(len(self.submits), 5)
        self.assertEqual(self.statuses(goal["goal_id"]), {"SUCCEEDED"})
        tasks = self.store._db().execute(
            "SELECT COUNT(DISTINCT fingerprint),COUNT(*) FROM sr_tasks").fetchone()
        self.assertEqual(tasks, (5, 5))
        report = final["checkpoint"]["report"]
        self.assertEqual(report["provenance"], "mock")
        self.assertEqual(report["counts"], {"SUCCEEDED": 5})
        self.assertTrue(final["checkpoint"]["report_ref"].endswith(".json"))
        self.assertTrue(Path(final["checkpoint"]["report_ref"]).is_file())

    def test_n_plus_one_starts_before_first_job_is_terminal(self):
        goal, _ = self.make_goal(3)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) >= 2)
        statuses = [item["status"] for item in self.items(goal["goal_id"])]
        self.assertEqual(statuses[:2], ["WAITING_SR", "WAITING_SR"])
        self.assertNotEqual(
            self.store.get_goal(goal["goal_id"])["status"], "COMPLETED")
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 3)

    def test_local_agent_overlaps_and_recovers_one_effect_review(self):
        from backend.services.repair_agent import choose_repair_action

        goal, _ = self.make_goal(2, execution_owner="local_agent")
        gid = goal["goal_id"]
        self.tick()
        self.assertEqual(self.statuses(gid), {"PENDING"})

        def chat(messages, tools):
            import json
            context = json.loads(messages[-1]["content"])
            recent = context["recent"]
            selected = next((row for row in context["eligible"]
                             if row["action"] == "submit_repair_item"),
                            context["eligible"][0])
            return {"finish_reason": "tool_calls", "tool_calls": [{
                "id": "call_test", "name": selected["action"],
                "arguments": json.dumps({"item_id": selected["item_id"]}),
            }]}

        def tick():
            self.state.repair_action_chat = chat
            asyncio.run(batch_worker.batch_tick(
                self.state, execution_owner="local_agent", choose=choose_repair_action))

        self.tick = tick
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1 and self.items(gid)[1]["status"] in {"DETECTING", "MASK_READY"})
        original_job = self.items(gid)[0]["external_job_id"]
        self.assertIsNotNone(original_job)
        self.assertEqual(len(self.submits), 1)
        self.status = {"active": False, "state": "COMPLETED", "exit_code": "0:0"}
        self.make_monitor_due(gid)
        self.run_until(lambda: self.items(gid)[0]["status"] == "VERIFYING")
        self.assertEqual(self.items(gid)[0]["checkpoint"]["effect_review"]["status"], "pending")
        self.state = SimpleNamespace(store=self.store)
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        first, second = self.items(gid)
        self.assertEqual(first["external_job_id"], original_job)
        self.assertEqual(first["checkpoint"]["effect_review"]["status"], "blocked")
        self.assertEqual(len(self.submits), 2)
        events = self.store.list_goal_events(gid)
        receipts = [e for e in events if e["event_type"] == "sr_receipt_recorded"
                    and e["payload"]["item_id"] == first["item_id"]]
        terminal = [e for e in events if e["event_type"] == "external_job_terminal"
                    and e["payload"]["item_id"] == first["item_id"]]
        b_detection = next(e for e in events if e["event_type"] == "item_state_changed"
                           and e["payload"]["item_id"] == second["item_id"]
                           and e["payload"]["to"] == "DETECTING")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(len(terminal), 1)
        self.assertLess(receipts[0]["created_at"], b_detection["created_at"])
        self.assertLess(b_detection["created_at"], terminal[0]["created_at"])
        print("Fake SR timeline (epoch seconds):", receipts[0]["created_at"],
              b_detection["created_at"], terminal[0]["created_at"])

    def test_read_only_inspection_reuses_agent_todos_and_changes_order_after_receipt(self):
        import json

        from backend.services.goal_runtime import _start_inspection
        from backend.services.repair_agent import choose_repair_action

        legacy, _ = self.make_goal(3)
        sid = self.store.create_session()
        request = {"session_id": sid, "request_key": "inspection",
                   "manifest_ref": legacy["checkpoint"]["manifest_ref"]}
        goal = _start_inspection(self.store, request)
        gid = goal["goal_id"]
        self.assertEqual(_start_inspection(self.store, request)["goal_id"], gid)

        def chat(messages, tools):
            self.assertEqual([t["function"]["name"] for t in tools], ["inspect_item"])
            context = json.loads(messages[-1]["content"])
            has_candidates = any(e["event"] == "inspection_result"
                                 and e["data"].get("candidate_count", 0) > 0 for e in context["recent"])
            selected = context["eligible"][-1 if has_candidates else 0]
            return {"finish_reason": "tool_calls", "tool_calls": [{
                "id": "inspect", "name": "inspect_item",
                "arguments": json.dumps({"item_id": selected["item_id"]}),
            }]}

        self.state.repair_action_chat = chat
        self.tick = lambda: asyncio.run(batch_worker.batch_tick(
            self.state, execution_owner="local_agent", choose=choose_repair_action))
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        snapshot = self.store.batch_snapshot(gid)
        self.assertEqual(snapshot["goal"]["pipeline"], "inspection")
        self.assertEqual([row["status"] for row in snapshot["todos"]], ["SUCCEEDED"] * 3)
        ordinal = {row["item_id"]: row["ordinal"] for row in snapshot["todos"]}
        choices = [ordinal[e["payload"]["item_id"]] for e in self.store.list_goal_events(gid)
                   if e["event_type"] == "agent_action_selected"]
        self.assertEqual(choices, [1, 3, 2])
        self.assertFalse(self.submits)
        self.assertEqual(self.statuses(legacy["goal_id"]), {"PENDING"})

    def test_restart_does_not_resubmit_an_accepted_job(self):
        goal, _ = self.make_goal(3)
        self.run_until(lambda: len(self.submits) == 1)
        first = self.items(goal["goal_id"])[0]
        self.assertEqual(first["status"], "WAITING_SR")
        # New worker state over the same durable Store == process restart.
        self.state = SimpleNamespace(store=self.store)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 3)
        jobs = self.store._db().execute(
            "SELECT COUNT(*),COUNT(DISTINCT job_id) FROM sr_tasks").fetchone()
        self.assertEqual(jobs, (3, 3))

    def test_missing_receipt_survives_restart_and_releases_capacity_on_recovery(self):
        goal, _ = self.make_goal(2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.sbatch_error = True
        self.run_until(lambda: self.items(gid)[0]["checkpoint"].get("receipt_checks")
                       and self.items(gid)[1]["status"] == "MASK_READY")
        self.state.batch_io_executor.shutdown(wait=True)
        self.state = SimpleNamespace(store=self.store)
        script = Path(self.submits[0])
        receipt = script.with_suffix(".xml.jobid")
        self.assertIn(str(receipt), script.read_text(encoding="utf8"))
        for invalid in ("", "1", "0\n", "1\n2\n"):
            receipt.write_bytes(invalid.encode())
            self.make_monitor_due(gid)
            self.tick()
            self.assertEqual(len(self.submits), 1)
            self.assertEqual(self.store.count_reserved_slots(gid), 1)
            self.assertEqual(self.statuses(gid), {"SUBMITTING", "MASK_READY"})
        self.sbatch_error = False
        receipt.write_bytes(b"1\n")
        self.make_monitor_due(gid)
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 2)
        self.assertEqual(self.store.count_reserved_slots(gid), 0)
        self.assertEqual([int(i["external_job_id"]) for i in self.items(gid)], [1, 2])

    def test_paused_batch_adopts_late_receipt_without_dispatching_peer(self):
        goal, _ = self.make_goal(2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.sbatch_error = True
        self.run_until(lambda: self.items(gid)[0]["checkpoint"].get("receipt_checks"))
        self.store.transition_goal(gid, "PAUSED")
        Path(self.submits[0]).with_suffix(".xml.jobid").write_bytes(b"1\n")
        self.make_monitor_due(gid)
        self.run_until(lambda: self.items(gid)[0]["status"] == "SUCCEEDED")
        self.assertEqual(self.store.get_goal(gid)["status"], "PAUSED")
        self.assertEqual(self.store.count_reserved_slots(gid), 0)
        self.assertEqual(len(self.submits), 1)

    def test_local_agent_slow_scene_does_not_stop_other_stages(self):
        goal, _ = self.make_goal(3, execution_owner="local_agent")
        gid = goal["goal_id"]
        first = self.items(gid)[0]["item_id"]
        release = threading.Event()
        original = batch_detector.detect

        def slow(target):
            if target["item_id"] == first:
                release.wait(15)
            return original(target)

        self.tick = lambda: asyncio.run(batch_worker.batch_tick(
            self.state, execution_owner="local_agent", choose=lambda s, g, l, choices: choices[0]))
        try:
            with mock.patch.object(batch_detector, "detect", side_effect=slow):
                self.run_until(lambda: len(self.submits) == 1)
                self.assertEqual(self.items(gid)[0]["status"], "DETECTING")
                self.assertEqual(self.items(gid)[1]["status"], "WAITING_SR")
        finally:
            release.set()

    def test_temporary_input_failure_is_retried_without_stalling_peer(self):
        goal, _ = self.make_goal(2)
        gid = goal["goal_id"]
        original = batch_worker._open_item
        first = self.items(gid)[0]["checkpoint"]["scene_ref"]
        def transient(cp):
            if cp["scene_ref"] == first:
                raise OSError("storage offline")
            return original(cp)
        with mock.patch.object(batch_worker, "_open_item", side_effect=transient):
            self.run_until(lambda: len(self.submits) == 1)
            self.assertEqual(self.items(gid)[0]["checkpoint"]["recovery_code"], "input_io")
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 2)

    def test_reservation_without_side_effect_is_released_and_retried(self):
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        with mock.patch("backend.services.run_sr.submit_run_sr",
                        side_effect=RuntimeError("crash before external effect")):
            self.run_until(lambda: self.items(gid)[0]["checkpoint"].get("recovery_code") == "pre_submit")
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "MASK_READY")
        self.assertEqual(self.store.count_reserved_slots(gid), 0)
        self.assertEqual(self.submits, [])
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(self.items(gid)[0]["checkpoint"]["intent_key"], item["checkpoint"]["intent_key"])
        self.assertEqual(len(self.submits), 1)

    def test_prepare_io_exhaustion_isolates_one_scene(self):
        goal, _ = self.make_goal(2)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission
        def prepare(snapshot):
            if snapshot["item"]["ordinal"] == 1:
                raise OSError("unreadable mask")
            return original(snapshot)
        with mock.patch.object(batch_worker, "_prepare_submission", side_effect=prepare):
            self.run_until(lambda: self.store.get_goal(gid)["status"] == "BLOCKED")
        failed, success = self.items(gid)
        self.assertEqual(failed["checkpoint"]["submit_prepare_failures"], 3)
        self.assertEqual(failed["checkpoint"]["recovery_code"], "prepare_io")
        self.assertEqual(success["status"], "SUCCEEDED")
        self.assertEqual(len(self.submits), 1)

    def test_local_receipt_lookup_requires_unique_exact_script(self):
        from backend.services import local_exec
        jobs = {7: {"script": "attempt.sh"}, 8: {"script": "another.sh"}}
        with mock.patch.object(local_exec, "_ensure_loaded"), mock.patch.object(local_exec, "_JOBS", jobs):
            self.assertEqual(local_exec.job_for_script("attempt.sh"), 7)
            self.assertIsNone(local_exec.job_for_script("missing.sh"))
            jobs[9] = {"script": "attempt.sh"}
            self.assertIsNone(local_exec.job_for_script("attempt.sh"))

    def test_pause_stops_producer_but_monitor_keeps_the_accepted_job(self):
        goal, _ = self.make_goal(2)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.store.transition_goal(goal["goal_id"], "PAUSED")
        before = len(self.queries)
        for _ in range(10):
            self.tick()
            time.sleep(0.02)
        self.assertEqual(self.store.get_goal(goal["goal_id"])["status"], "PAUSED")
        self.assertEqual(len(self.submits), 1)
        self.assertGreater(len(self.queries), before)
        statuses = [i["status"] for i in self.items(goal["goal_id"])]
        self.assertEqual(statuses, ["WAITING_SR", "PENDING"])
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(
            lambda: self.items(goal["goal_id"])[0]["status"] == "SUCCEEDED")
        final = self.store.get_goal(goal["goal_id"])
        self.assertEqual(final["status"], "PAUSED")
        self.assertTrue(final["checkpoint"]["monitoring_done"])
        self.assertEqual([i["status"] for i in self.items(goal["goal_id"])],
                         ["SUCCEEDED", "PENDING"])

    def test_resume_after_pause_restarts_the_producer(self):
        goal, _ = self.make_goal(2)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.store.transition_goal(goal["goal_id"], "PAUSED")
        for _ in range(3):
            self.tick()
            time.sleep(0.02)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.store.transition_goal(goal["goal_id"], "QUEUED",
                                   next_wake_at=time.time())
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"]
            == "COMPLETED")
        self.assertEqual(len(self.submits), 2)
        self.assertEqual(self.statuses(goal["goal_id"]), {"SUCCEEDED"})

    def test_monitor_query_reaches_old_paused_goal_behind_converged_backlog(self):
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.store.transition_goal(gid, "PAUSED")
        job_id = int(self.items(gid)[0]["external_job_id"])
        db = self.store._db()
        db.execute("UPDATE agent_goals SET updated_at=? WHERE goal_id=?",
                   (time.time() - 1000, gid))
        db.commit()
        # 205 newer paused Goals whose monitoring already converged. The old
        # query took the 200 most recent rows before skipping them in Python,
        # so the older Goal with the live job was never selected.
        checkpoint = {"workflow": batch_manifest.WORKFLOW,
                      "manifest_ref": "backlog", "mode": "demo"}
        converged = []
        for index in range(205):
            backlog = self.store.create_batch_goal(
                title=f"backlog {index}", request_key=f"backlog-{index}",
                content_sha256=f"backlog-{index}", checkpoint=checkpoint,
                items=[{"item_id": f"b{index}", "ordinal": 1,
                        "name": f"b{index}", "status": "PENDING",
                        "checkpoint": {}, "next_wake_at": 0}],
                max_model_calls=0)
            converged.append((time.time() + index, backlog["goal_id"]))
        db.executemany(
            "UPDATE agent_goals SET status='PAUSED',monitor_done=1,"
            "monitor_state='PAUSED',updated_at=? WHERE goal_id=?",
            converged)
        db.commit()
        before = len(self.queries)
        self.tick()
        self.assertGreater(len(self.queries), before)
        self.assertIn(job_id, self.queries)
        paused = self.store.get_goal(gid)
        self.assertEqual(paused["status"], "PAUSED")
        self.assertFalse(paused["monitor_done"])

    def test_cancel_skips_unsubmitted_items_and_finishes_monitoring(self):
        goal, _ = self.make_goal(2)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.store.transition_goal(goal["goal_id"], "CANCELLED")
        for _ in range(5):
            self.tick()
            time.sleep(0.02)
        statuses = [i["status"] for i in self.items(goal["goal_id"])]
        self.assertEqual(statuses, ["WAITING_SR", "SKIPPED"])
        self.assertEqual(
            self.items(goal["goal_id"])[1]["checkpoint"]["exclusion_reason"],
            "user_cancelled")
        self.assertEqual(len(self.submits), 1)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(
            lambda: self.items(goal["goal_id"])[0]["status"] == "SUCCEEDED")
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])
            ["checkpoint"].get("monitoring_done"))
        final = self.store.get_goal(goal["goal_id"])
        self.assertEqual(final["status"], "CANCELLED")
        self.assertEqual(len(self.submits), 1)
        self.assertEqual([i["status"] for i in self.items(goal["goal_id"])],
                         ["SUCCEEDED", "SKIPPED"])

    def test_unknown_sr_state_recovers_without_duplicate_submission(self):
        goal, _ = self.make_goal(2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.status = {"active": None, "state": "UNKNOWN", "exit_code": None}
        self.run_until(lambda: self.items(gid)[0]["checkpoint"].get("unknown_checks") == 3)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "WAITING_SR")
        self.assertTrue(item["capacity_reserved"])
        self.assertEqual(item["checkpoint"]["phase"], "RECONCILING")
        self.status = {"active": False, "state": "COMPLETED", "exit_code": "0:0"}
        self.make_monitor_due(gid)
        self.run_until(lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 2)

    def test_no_candidate_never_submits(self):
        goal, _ = self.make_goal(1)
        os.environ["SR_BATCH_DETECTION"] = "none"
        try:
            self.run_until(
                lambda: self.store.get_goal(goal["goal_id"])["status"]
                == "COMPLETED")
        finally:
            os.environ.pop("SR_BATCH_DETECTION", None)
        self.assertEqual(self.submits, [])
        self.assertEqual(self.items(goal["goal_id"])[0]["status"], "NO_ISSUE")
        report = self.store.get_goal(goal["goal_id"])["checkpoint"]["report"]
        self.assertEqual(report["counts"], {"NO_ISSUE": 1})

    def test_replaced_pan_is_blocked_before_submission(self):
        goal, _ = self.make_goal(1)
        pan = Path(self.items(goal["goal_id"])[0]["checkpoint"]
                   ["target_image"]["path"])
        time.sleep(0.01)
        Image.new("I;16", (16, 16), 9).save(pan)
        self.run_until(
            lambda: self.items(goal["goal_id"])[0]["status"] == "BLOCKED")
        item = self.items(goal["goal_id"])[0]
        self.assertIn("修订", item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(
            self.store.get_goal(goal["goal_id"])["status"], "BLOCKED")

    def test_pan_drift_while_waiting_for_capacity_blocks_before_submit(self):
        goal, _ = self.make_goal(
            2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        # The second scene finishes Mask IO but cannot submit while the first
        # job holds the only capacity slot.
        self.run_until(
            lambda: self.items(gid)[1]["status"] == "MASK_READY")
        pan = Path(self.items(gid)[1]["checkpoint"]["target_image"]["path"])
        time.sleep(0.01)
        Image.new("I;16", (16, 16), 9).save(pan)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(lambda: self.items(gid)[1]["status"] == "BLOCKED")
        blocked = self.items(gid)[1]
        self.assertIn("修订", blocked["error"])
        self.assertFalse(blocked["capacity_reserved"])
        self.assertEqual(len(self.submits), 1)

    def test_pan_drift_across_pause_and_resume_blocks_before_submit(self):
        goal, _ = self.make_goal(
            2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.run_until(
            lambda: self.items(gid)[1]["status"] == "MASK_READY")
        self.store.transition_goal(gid, "PAUSED")
        self.tick()
        pan = Path(self.items(gid)[1]["checkpoint"]["target_image"]["path"])
        time.sleep(0.01)
        Image.new("I;16", (16, 16), 9).save(pan)
        # Finish the accepted job, then resume: the Producer reaches the
        # prepared item and must reject it at the submit boundary.
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.store.transition_goal(gid, "QUEUED", next_wake_at=time.time())
        self.run_until(lambda: self.items(gid)[1]["status"] == "BLOCKED")
        self.assertIn("修订", self.items(gid)[1]["error"])
        self.assertEqual(len(self.submits), 1)

    def test_pan_drift_after_restart_blocks_before_submit(self):
        goal, _ = self.make_goal(
            2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.run_until(
            lambda: self.items(gid)[1]["status"] == "MASK_READY")
        # New worker state over the same durable Store == process restart.
        self.state = SimpleNamespace(store=self.store)
        pan = Path(self.items(gid)[1]["checkpoint"]["target_image"]["path"])
        time.sleep(0.01)
        Image.new("I;16", (16, 16), 9).save(pan)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(lambda: self.items(gid)[1]["status"] == "BLOCKED")
        self.assertIn("修订", self.items(gid)[1]["error"])
        self.assertEqual(len(self.submits), 1)

    def test_mask_drift_after_mask_ready_blocks_before_submit(self):
        goal, _ = self.make_goal(
            2, frozen_config={"max_inflight_sr_jobs": 1})
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        self.run_until(
            lambda: self.items(gid)[1]["status"] == "MASK_READY")
        mask = Path(self.items(gid)[1]["checkpoint"]["mask"]["path"])
        Image.new("L", (16, 16), 255).save(mask)
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "0:0"}
        self.run_until(lambda: self.items(gid)[1]["status"] == "BLOCKED")
        blocked = self.items(gid)[1]
        self.assertIn("掩码", blocked["error"])
        self.assertFalse(blocked["capacity_reserved"])
        self.assertEqual(len(self.submits), 1)

    def test_creation_time_skipped_items_complete_without_submit(self):
        names = [self.scene(1), self.scene(2)]
        imported = batch_manifest.import_manifest(text=self.qc(*names))
        manifest = batch_manifest.load_manifest(imported["manifest_ref"])
        every_line = [line for item in manifest["items"]
                      for line in item["source_lines"]]
        planned = batch_manifest.plan_goal_items(manifest, every_line)
        self.assertEqual({item["status"] for item in planned}, {"SKIPPED"})
        checkpoint = {
            "workflow": batch_manifest.WORKFLOW,
            "manifest_ref": imported["manifest_ref"],
            "manifest_sha256": manifest["manifest_sha256"],
            "mode": "demo", "exclusions": every_line,
            "batch_control": {}, "producer_status": "DISPATCHING",
            "report_ref": None,
        }
        goal = self.store.create_batch_goal(
            title="empty", request_key="empty-" + str(time.time_ns()),
            content_sha256=imported["manifest_ref"], checkpoint=checkpoint,
            items=[{
                "item_id": item["item_id"], "ordinal": item["ordinal"],
                "name": item["name"], "status": item["status"],
                "checkpoint": _batch_item_checkpoint(item),
                "resource_key": None, "next_wake_at": None,
            } for item in planned], max_model_calls=0)
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"]
            == "COMPLETED")
        self.assertEqual(self.submits, [])
        self.assertEqual(
            self.store.get_goal(goal["goal_id"])["checkpoint"]["report"]
            ["counts"], {"SKIPPED": 2})

    def test_mask_writer_contract_and_atomic_publish(self):
        path = self.root / "artifacts" / "m" / "mask.tif"
        meta = batch_mask.build_mask(
            path, width=16, height=12,
            candidates=[{"bbox": [2, 2, 5, 5]}], provenance="mock")
        with Image.open(path) as image:
            self.assertEqual(image.size, (16, 12))
            self.assertEqual(image.mode, "L")
            self.assertEqual(image.getextrema(), (0, 255))
        self.assertGreater(meta["foreground_pixels"], 0)
        self.assertEqual(len(meta["sha256"]), 64)
        self.assertFalse(path.with_name("mask.tmp.tif").exists())

    def test_production_gate_requires_opt_in_and_accepts_slurm_or_local(self):
        # Default: closed even though this fixture has a Slurm executor, because
        # the operator has not recorded the intranet single-scene acceptance.
        with self.assertRaises(batch_worker.BatchGateError) as closed:
            batch_worker.ensure_execution_allowed("production")
        self.assertIn("SR_BATCH_PRODUCTION=1", str(closed.exception))
        with mock.patch.dict(os.environ, {"SR_BATCH_PRODUCTION": "1"}):
            # SR_SLURM_FAKE=1 is inherited from setUp and must stay refused.
            with self.assertRaises(batch_worker.BatchGateError):
                batch_worker.ensure_execution_allowed("production")
            with mock.patch.dict(os.environ, {"SR_SLURM_FAKE": "0"}):
                self.assertEqual(
                    batch_worker.ensure_execution_allowed("production"),
                    self.root / "work")
            # The local executor is a first-class production path; the gate
            # consumes its cached preflight result (Fake is inert here).
            with mock.patch.dict(os.environ, {"SR_EXECUTOR": "local"}), \
                 mock.patch("backend.services.local_exec.preflight",
                            return_value={"ok": True, "reason": None}):
                self.assertEqual(
                    batch_worker.ensure_execution_allowed("production"),
                    self.root / "work")
            with mock.patch.dict(os.environ, {"SR_EXECUTOR": "local"}), \
                 mock.patch("backend.services.local_exec.preflight",
                            return_value={"ok": False,
                                          "reason": "python unavailable"}):
                with self.assertRaises(batch_worker.BatchGateError) as bad:
                    batch_worker.ensure_execution_allowed("production")
                self.assertIn("python unavailable", str(bad.exception))
            with mock.patch.dict(os.environ, {"SR_EXECUTOR": "podman"}):
                with self.assertRaises(batch_worker.BatchGateError):
                    batch_worker.ensure_execution_allowed("production")
            with mock.patch.dict(os.environ, {"SR_SLURM_FAKE": "0",
                                              "SR_SLURM_WORK_DIR": ""}):
                with self.assertRaises(batch_worker.BatchGateError):
                    batch_worker.ensure_execution_allowed("production")
            with mock.patch.dict(os.environ, {"SR_SLURM_FAKE": "0",
                                              "SR_SLURM_WORK_DIR": str(self.root / "missing")}):
                with self.assertRaises(batch_worker.BatchGateError):
                    batch_worker.ensure_execution_allowed("production")

    def test_gate_prefers_the_executor_neutral_work_dir(self):
        neutral = self.root / "neutral"
        neutral.mkdir()
        with mock.patch.dict(os.environ, {
                "SR_BATCH_PRODUCTION": "1", "SR_SLURM_FAKE": "0",
                "SR_WORK_DIR": str(neutral)}):
            self.assertEqual(
                batch_worker.ensure_execution_allowed("production"), neutral)

    def test_demo_gate_supports_local_and_rejects_unsafe_legacy_config(self):
        with mock.patch.dict(os.environ, {"SR_EXECUTOR": "local", "SR_DEMO_WORK_DIR": str(self.root / "demo")}):
            self.assertEqual(batch_worker.ensure_execution_allowed("demo"), self.root / "demo")
        with mock.patch.dict(os.environ, {"SR_SLURM_FAKE": "0"}):
            with self.assertRaises(batch_worker.BatchGateError):
                batch_worker.ensure_execution_allowed("demo")
        with mock.patch.dict(os.environ, {"SR_SLURM_WORK_DIR": ""}):
            with self.assertRaises(batch_worker.BatchGateError):
                batch_worker.ensure_execution_allowed("demo")
        work = batch_worker.ensure_execution_allowed("demo")
        with self.assertRaises(batch_worker.BatchGateError):
            batch_worker._check_submit_receipt(
                {"batch_script": str(self.root / "outside.sh"), "job_id": 1},
                work)
        batch_worker._check_submit_receipt(
            {"batch_script": str(work / "ok.sh"), "job_id": 1}, work)

    def test_local_demo_completes_without_real_or_slurm_submission(self):
        self.query_patch.stop()
        with mock.patch.dict(os.environ, {"SR_EXECUTOR": "local", "SR_SLURM_FAKE": "0",
                                          "SR_DEMO_WORK_DIR": str(self.root / "demo")}), \
             mock.patch.object(sr_service, 'submit_run_sr', side_effect=AssertionError('real submit reached')), \
             mock.patch('backend.services.local_exec.submit', side_effect=AssertionError('process reached')):
            goal, _ = self.make_goal(2)
            self.run_until(lambda: self.statuses(goal['goal_id']) == {'SUCCEEDED'})
            self.assertEqual(self.submits, [])
            tasks = self.store._db().execute('SELECT fingerprint FROM sr_tasks').fetchall()
            self.assertEqual(len(tasks), 2)
            from backend.services import demo_exec
            for row in tasks:
                task = self.store.get_sr_task(row[0])
                self.assertEqual(task['params'][demo_exec.MARKER], 1)
                self.assertEqual(task['preview_state'], 'skipped')
                from backend.services import goal_worker, image_refresh
                self.assertFalse(goal_worker.sr_contract(task, {'state':'COMPLETED'})['ok'])
                completed = {**task, 'status':'COMPLETED'}
                self.assertEqual(image_refresh.discover(completed, self.root)['state'], 'unavailable')
                # Status derives from the durable row even after a Store reopen.
                reopened = Store(self.root / 'test.db')
                try:
                    restored = reopened.get_sr_task(row[0])
                    self.assertEqual(sr_service.query_job_status(restored['job_id'], task=restored)['state'], 'COMPLETED')
                finally:
                    reopened.close()
                receipt = demo_exec.submit(task['params'], store=self.store)
                self.assertEqual(receipt['job_id'], task['job_id'])

    def test_two_schedulers_do_not_submit_one_item_twice(self):
        goal, _ = self.make_goal(1)
        self.run_until(lambda: len(self.submits) == 1)
        asyncio.run(self._two_ticks())
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(
            self.store._db().execute(
                "SELECT COUNT(*) FROM sr_tasks").fetchone()[0], 1)

    async def _two_ticks(self):
        await asyncio.gather(
            batch_worker.batch_tick(self.state),
            batch_worker.batch_tick(self.state))

    def test_detection_io_does_not_block_sr_status_queries(self):
        goal, _ = self.make_goal(2)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = batch_detector.detect
        calls = []

        def blocking(target):
            calls.append(target)
            if len(calls) >= 1:
                started.set()
                release.wait(10)
            return original(target)

        with mock.patch.object(batch_detector, "detect", side_effect=blocking):
            self.tick()
            self.assertTrue(started.wait(5), "detection never started")
            before = len(self.queries)
            time.sleep(0.03)
            self.tick()
            self.assertGreater(
                len(self.queries), before,
                "SR status query was blocked behind detection IO")
            release.set()
            self.status = {"active": False, "state": "COMPLETED",
                           "exit_code": "0:0"}
            self.run_until(
                lambda: self.store.get_goal(goal["goal_id"])["status"]
                == "COMPLETED")

    def test_events_expose_the_pr_f_contract_in_transition_order(self):
        goal, _ = self.make_goal(1)
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"]
            == "COMPLETED")
        events = self.store.list_goal_events(goal["goal_id"], limit=1000)
        types = [event["event_type"] for event in events]
        for name in ("item_state_changed", "mask_ready",
                     "sr_submission_reserved", "sr_receipt_recorded",
                     "external_job_terminal", "item_verified",
                     "batch_phase_changed", "batch_report_updated",
                     "goal_verified"):
            self.assertIn(name, types)
        states = [event for event in events
                  if event["event_type"] == "item_state_changed"]
        self.assertEqual([event["payload"]["item_version"] for event in states],
                         list(range(1, len(states) + 1)))
        transitions = [event["payload"]["to"] for event in states]
        self.assertEqual(transitions, [
            "OPENING", "DETECTING", "MASK_READY", "SUBMITTING",
            "WAITING_SR", "VERIFYING", "SUCCEEDED"])
        mask_index = types.index("mask_ready")
        self.assertEqual(types[mask_index - 1], "item_state_changed")
        verified = [event for event in events
                    if event["event_type"] == "batch_report_updated"][-1]
        self.assertEqual(verified["payload"]["counts"], {"SUCCEEDED": 1})
        self.assertEqual(verified["payload"]["provenance"], "mock")

    def test_single_item_detection_error_is_retried_without_failing_the_batch(self):
        goal, _ = self.make_goal(2)
        failed_once = threading.Event()
        lock = threading.Lock()
        original = batch_detector.detect

        def flaky(target):
            with lock:
                first = not failed_once.is_set()
                if first:
                    failed_once.set()
            if first:
                raise RuntimeError("transient detector error")
            return original(target)

        with mock.patch.object(batch_detector, "detect", side_effect=flaky):
            for _ in range(120):
                self.make_retries_due(goal["goal_id"])
                self.tick()
                state = self.store.get_goal(goal["goal_id"])["status"]
                if state in {"COMPLETED", "FAILED", "BLOCKED"}:
                    break
                time.sleep(0.02)
        self.assertEqual(
            self.store.get_goal(goal["goal_id"])["status"], "COMPLETED")
        self.assertEqual(len(self.submits), 2)

    # ---- PR E: layered verifier / monitor budget / isolation -------------
    def test_demo_success_is_scoped_to_the_demo_contract(self):
        """E3: demo success names all five layers and never claims real repair."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        item = self.items(gid)[0]
        verification = item["verification"]
        self.assertTrue(verification["ok"])
        self.assertEqual(verification["provenance"], "mock")
        self.assertEqual(verification["success_scope"], "demo_contract")
        self.assertEqual(verification["failed_layers"], [])
        layers = verification["layers"]
        self.assertEqual(layers["submit"]["status"], "passed")
        self.assertEqual(layers["terminal"]["status"], "passed")
        for name in ("contract", "artifacts", "quality"):
            self.assertEqual(
                layers[name]["status"], "not_applicable", name)
        self.assertIn("MockVerifier", layers["quality"]["reason"])
        events = self.store.list_goal_events(gid, limit=1000)
        verified = [e for e in events if e["event_type"] == "item_verified"][0]
        self.assertEqual(verified["payload"]["success_scope"], "demo_contract")
        goal_verified = [
            e for e in events if e["event_type"] == "goal_verified"][-1]
        self.assertTrue(goal_verified["payload"]["ok"])
        self.assertEqual(
            goal_verified["payload"]["success_scope"], "demo_contract")
        report = self.store.get_goal(gid)["checkpoint"]["report"]
        self.assertEqual(report["success_scope"], "demo_contract")

    def test_completed_job_with_nonzero_exit_is_not_a_verified_success(self):
        """E3: termination state alone is not a verdict; exit code must be 0."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.status = {"active": False, "state": "COMPLETED",
                       "exit_code": "1:0"}
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "FAILED")
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "FAILED")
        verification = item["verification"]
        self.assertFalse(verification["ok"])
        self.assertEqual(verification["failed_layers"], ["terminal"])
        self.assertEqual(
            verification["layers"]["terminal"]["status"], "failed")
        self.assertEqual(
            verification["layers"]["contract"]["status"], "skipped")
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(
            self.store.get_goal(gid)["checkpoint"]["report"]["counts"],
            {"FAILED": 1})

    def test_status_query_failures_are_bounded_and_never_a_success(self):
        """Fast retries give way to low-frequency probes without a verdict."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        calls = []

        def failing(job_id, task=None, run_cmd=None):
            calls.append(int(job_id))
            raise RuntimeError("squeue unavailable")

        with mock.patch(
                "backend.services.run_sr.query_job_status",
                side_effect=failing):
            for _ in range(10):
                self.make_monitor_due(gid)
                self.tick()
                item = self.items(gid)[0]
                if item["checkpoint"].get("phase") == "RECONCILING":
                    break
                time.sleep(0.01)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "WAITING_SR")
        self.assertEqual(item["checkpoint"]["monitor_failures"], 4)
        self.assertTrue(item["capacity_reserved"])
        self.assertIn("连续失败 4 次", item["error"])
        self.assertEqual(calls, [1, 1, 1, 1])
        self.assertEqual(len(self.submits), 1)
        self.make_monitor_due(gid)
        self.run_until(lambda: self.items(gid)[0]["checkpoint"].get("sr_status") == "RUNNING")
        self.assertIsNone(self.items(gid)[0]["error"])
        self.assertEqual(len(self.submits), 1)

    def test_successful_query_resets_the_monitor_failure_cycle(self):
        """K4: one success ends the fault cycle and zeroes the counter."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        outcomes = [
            RuntimeError("squeue unavailable"),
            RuntimeError("squeue unavailable"),
            {"job_id": 1, "active": True, "state": "RUNNING",
             "exit_code": None},
            RuntimeError("squeue unavailable"),
        ]

        def flaky(job_id, task=None, run_cmd=None):
            # The loop allows one extra tick for the submit receipt's wake
            # time.  Once the four scripted outcomes are consumed, answer as a
            # healthy RUNNING job instead of letting an empty list raise
            # IndexError, which the production code (correctly) counts as one
            # more query failure.
            outcome = outcomes.pop(0) if outcomes else {
                "job_id": int(job_id), "active": True, "state": "RUNNING",
                "exit_code": None}
            if isinstance(outcome, Exception):
                raise outcome
            return dict(outcome)

        with mock.patch(
                "backend.services.run_sr.query_job_status",
                side_effect=flaky):
            # The first tick can land before the submit receipt updates the
            # next-wake time, so allow one extra tick for the four outcomes.
            # Only force the Item due while outcomes remain: after the fourth
            # one, a further forced query would add a fifth observation and
            # change the counter the assertion is about.
            for _ in range(5):
                if outcomes:
                    self.make_monitor_due(gid)
                self.tick()
                time.sleep(0.01)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "WAITING_SR")
        self.assertEqual(item["checkpoint"]["monitor_failures"], 1)

    def test_production_contract_alone_cannot_declare_real_success(self):
        """E3: the quality layer is explicitly unverified until admitted."""
        from backend.services import goal_worker
        output = self.root / "repair.tif"
        output.write_bytes(b"not-a-real-repair")
        status = {"active": False, "state": "COMPLETED", "exit_code": "0:0"}
        task = {"job_id": 7, "config_xml": str(self.root / "cfg.xml"),
                "batch_script": str(self.root / "job.sh"), "log_dir": None}
        with mock.patch.object(
                goal_worker, "sr_contract",
                return_value={"ok": True, "skip": False,
                              "output": str(output), "reasons": []}):
            verification = batch_worker._verify_layers(
                status, "production", task, 7)
        self.assertFalse(verification["ok"])
        self.assertEqual(verification["failed_layers"], ["quality"])
        self.assertEqual(verification["success_scope"],
                         "production_contract")
        self.assertEqual(verification["layers"]["quality"]["status"],
                         "unverified")
        self.assertEqual(verification["layers"]["artifacts"]["status"],
                         "passed")

    def test_late_detection_result_does_not_overwrite_a_cancelled_item(self):
        """E4: a stale worker result is discarded, never rewrites the Item."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = batch_detector.detect

        def slow(target):
            started.set()
            release.wait(10)
            return original(target)

        with mock.patch.object(batch_detector, "detect", side_effect=slow):
            self.run_until(started.is_set, ticks=100)
            self.assertEqual(self.items(gid)[0]["status"], "DETECTING")
            self.store.transition_goal(gid, "CANCELLED")
            for _ in range(3):
                self.tick()
                time.sleep(0.01)
            self.assertEqual(self.items(gid)[0]["status"], "SKIPPED")
            release.set()
            # Let the late future finish, then keep monitoring.
            for _ in range(10):
                self.tick()
                time.sleep(0.02)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "SKIPPED")
        self.assertNotIn("mask", item["checkpoint"])
        self.assertNotIn("detection", item["checkpoint"])
        self.assertEqual(self.submits, [])

    def test_one_failed_job_does_not_block_unrelated_items(self):
        """E4: a failed scene converges alone; the rest still succeed."""
        goal, _ = self.make_goal(3)
        gid = goal["goal_id"]

        def query(job_id, task=None, run_cmd=None):
            if int(job_id) == 1:
                return {"job_id": 1, "active": False, "state": "FAILED",
                        "exit_code": "1:0"}
            return {"job_id": int(job_id), "active": False,
                    "state": "COMPLETED", "exit_code": "0:0"}

        with mock.patch(
                "backend.services.run_sr.query_job_status", side_effect=query):
            self.run_until(
                lambda: self.store.get_goal(gid)["status"] in
                {"COMPLETED", "FAILED"})
        items = self.items(gid)
        self.assertEqual(
            sorted(i["status"] for i in items),
            ["FAILED", "SUCCEEDED", "SUCCEEDED"])
        self.assertEqual(len(self.submits), 3)
        failed = [i for i in items if i["status"] == "FAILED"][0]
        self.assertEqual(
            failed["verification"]["failed_layers"], ["terminal"])
        for item in items:
            if item["status"] == "SUCCEEDED":
                self.assertTrue(item["verification"]["ok"])
        final = self.store.get_goal(gid)
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(
            final["checkpoint"]["report"]["counts"],
            {"FAILED": 1, "SUCCEEDED": 2})

    def test_fifty_scene_fake_sr_jobs_complete_without_duplicate_submits(self):
        """E acceptance: real Fake SR scheduler, 50 scenes, zero duplicates.

        No mocked ``sbatch_submit`` / ``query_job_status``: this exercises the
        real ``submit_run_sr`` ledger, the in-memory fake scheduler, durable
        restart and layered verification end to end.
        """
        self.query_patch.stop()
        self.sbatch_patch.stop()
        try:
            slurm._fake_reset()
            # Each fake job has two stages of ``T_MS``; total lifetime is
            # ``2 * T_MS``.  One scheduler tick on the slower CI/dev box takes
            # 60-125ms, and the next Item is submitted about three ticks after
            # the previous one, so 100ms stages finish before the second
            # acceptance is visible.  300ms stages keep several jobs live
            # long enough to sample the real concurrency deterministically.
            os.environ["SR_SLURM_FAKE_T_MS"] = "300"
            goal, _ = self.make_goal(50)
            gid = goal["goal_id"]
            peak = 0
            independently_completed = False
            restarted = False
            for _ in range(2500):
                self.tick()
                items = self.items(gid)
                active = sum(
                    1 for item in items
                    if item["status"] in {"WAITING_SR", "VERIFYING"})
                peak = max(peak, active)
                if active and any(
                        item["status"] == "SUCCEEDED" for item in items):
                    independently_completed = True
                if not restarted and self._submitted_count() >= 50:
                    # Durable restart: only the ledger and Goal state survive.
                    self.state = SimpleNamespace(store=self.store)
                    restarted = True
                if (len(items) == 50
                        and all(item["status"] in {
                            "SUCCEEDED", "NO_ISSUE", "FAILED",
                            "BLOCKED", "SKIPPED"} for item in items)):
                    break
                time.sleep(0.01)
            final = self.store.get_goal(gid)
            self.assertEqual(final["status"], "COMPLETED")
            self.assertTrue(restarted, "the run never reached the restart point")
            items = self.items(gid)
            self.assertEqual({item["status"] for item in items},
                             {"SUCCEEDED"})
            # Every physical sbatch call is exactly one distinct ledger task.
            self.assertEqual(slurm._FAKE_SEQ[0], 50)
            self.assertEqual(len(slurm._FAKE_JOBS), 50)
            rows = self.store._db().execute(
                "SELECT COUNT(*), COUNT(DISTINCT fingerprint), "
                "COUNT(DISTINCT job_id) FROM sr_tasks").fetchone()
            self.assertEqual(rows, (50, 50, 50))
            self.assertGreaterEqual(peak, 2)
            self.assertTrue(independently_completed)
            for item in items:
                verification = item["verification"]
                self.assertTrue(verification["ok"], item["item_id"])
                self.assertEqual(verification["provenance"], "mock")
                self.assertEqual(verification["success_scope"],
                                 "demo_contract")
                self.assertEqual(verification["failed_layers"], [])
            report = final["checkpoint"]["report"]
            self.assertEqual(report["counts"], {"SUCCEEDED": 50})
            self.assertEqual(report["provenance"], "mock")
            self.assertEqual(report["success_scope"], "demo_contract")
            goal_verified = [
                event for event in
                self.store.list_goal_events(gid, limit=5000)
                if event["event_type"] == "goal_verified"][-1]
            self.assertTrue(goal_verified["payload"]["ok"])
            self.assertEqual(
                goal_verified["payload"]["success_scope"],
                "demo_contract")
            self.assertEqual(final["model_calls_used"], 0)
            self.assertEqual(final["rounds_used"], 0)
            for _ in range(5):
                self.tick()
                time.sleep(0.01)
            self.assertEqual(slurm._FAKE_SEQ[0], 50)
        finally:
            self.query_patch.start()
            self.sbatch_patch.start()

    # ---- PR D remediation: async submit verification / recovery ----------
    def test_submit_verification_runs_off_the_scheduler_thread(self):
        """P1 4: a large Mask verification must not stall the Monitor.

        The verification future is held open while the scheduler keeps ticking;
        SR status queries must keep happening, and no submit may leak out
        before the verification completes.
        """
        goal, _ = self.make_goal(2)
        self.status = {"active": True, "state": "RUNNING", "exit_code": None}
        self.run_until(lambda: len(self.submits) == 1)
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = batch_worker._prepare_submission

        def blocking(snapshot):
            if not started.is_set():
                started.set()
                release.wait(10)
            return original(snapshot)

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=blocking):
            self.run_until(started.is_set, ticks=200)
            queries_before = len(self.queries)
            for _ in range(3):
                tick_start = time.monotonic()
                self.tick()
                self.assertLess(
                    time.monotonic() - tick_start, 2.0,
                    "scheduler thread blocked on submit verification")
                time.sleep(0.03)
            self.assertGreater(
                len(self.queries), queries_before,
                "Monitor status queries stalled behind submit verification")
            self.assertEqual(len(self.submits), 1)
            release.set()
            self.status = {"active": False, "state": "COMPLETED",
                           "exit_code": "0:0"}
            self.run_until(
                lambda: self.store.get_goal(goal["goal_id"])["status"]
                == "COMPLETED")
        self.assertEqual(len(self.submits), 2)

    def test_mask_change_after_verification_blocks_before_reservation(self):
        """P1 4: the commit window re-proves the Mask file identity."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission

        def tamper(snapshot):
            prepared = original(snapshot)
            # Append past the verified size: detection/verification are done,
            # so only the commit-window identity check can catch this.
            with open(prepared["mask_path"], "ab") as stream:
                stream.write(b"\x00")
            return prepared

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=tamper):
            self.run_until(
                lambda: any(i["status"] == "BLOCKED" for i in self.items(gid)),
                ticks=200)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "BLOCKED")
        self.assertIn("复核后发生变化", item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.store.count_reserved_slots(gid), 0)

    def test_pan_change_after_verification_blocks_before_reservation(self):
        """P1 2: the commit window also re-proves the PAN identity."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission

        def tamper(snapshot):
            prepared = original(snapshot)
            # Detection + verification already ran; only the commit-window
            # PAN identity check can catch this replacement.
            target = snapshot["item"]["checkpoint"]["target_image"]
            with open(target["path"], "ab") as stream:
                stream.write(b"\x00")
            return prepared

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=tamper):
            self.run_until(
                lambda: any(i["status"] == "BLOCKED" for i in self.items(gid)),
                ticks=200)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "BLOCKED")
        self.assertIn("PAN 在复核后发生变化", item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.store.count_reserved_slots(gid), 0)

    def test_nosr_change_after_verification_blocks_before_reservation(self):
        """P1 2: the commit window also re-proves the NOSR identity."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission

        def tamper(snapshot):
            prepared = original(snapshot)
            reference = snapshot["item"]["checkpoint"]["reference_image"]
            with open(reference["path"], "ab") as stream:
                stream.write(b"\x00")
            return prepared

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=tamper):
            self.run_until(
                lambda: any(i["status"] == "BLOCKED" for i in self.items(gid)),
                ticks=200)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "BLOCKED")
        self.assertIn("NOSR 在复核后发生变化", item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.store.count_reserved_slots(gid), 0)

    def test_new_pan_backup_after_verification_blocks_before_reservation(self):
        """P1 2: a PAN backup appearing in the commit window blocks the submit."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission

        def tamper(snapshot):
            prepared = original(snapshot)
            scene = Path(snapshot["item"]["checkpoint"]["scene_ref"])
            (scene / "PAN_old_latest.tif").write_bytes(b"backup")
            return prepared

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=tamper):
            self.run_until(
                lambda: any(i["status"] == "BLOCKED" for i in self.items(gid)),
                ticks=200)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "BLOCKED")
        self.assertIn("PAN 备份 在复核后发生变化", item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.store.count_reserved_slots(gid), 0)

    def _drift_during_verification(self, mutate, expected):
        """Replace an input while verify_mask() is running, then assert BLOCKED."""
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        original = batch_worker._prepare_submission
        verify = batch_mask.verify_mask

        def prepare(snapshot):
            checkpoint = snapshot["item"]["checkpoint"]

            def tamper(*args, **kwargs):
                checked = verify(*args, **kwargs)
                mutate(checkpoint)
                return checked

            with mock.patch.object(
                    batch_mask, "verify_mask", side_effect=tamper):
                return original(snapshot)

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=prepare):
            self.run_until(
                lambda: any(i["status"] == "BLOCKED" for i in self.items(gid)),
                ticks=200)
        item = self.items(gid)[0]
        self.assertEqual(item["status"], "BLOCKED")
        self.assertIn(expected, item["error"])
        self.assertEqual(self.submits, [])
        self.assertEqual(self.store.count_reserved_slots(gid), 0)

    def test_pan_change_during_verification_blocks_before_reservation(self):
        """P1: PAN replaced after the initial check but before identity capture."""
        def mutate(checkpoint):
            with open(checkpoint["target_image"]["path"], "ab") as stream:
                stream.write(b"\x00")

        self._drift_during_verification(mutate, "PAN")

    def test_nosr_change_during_verification_blocks_before_reservation(self):
        """P1: NOSR replaced while the Mask is being verified."""
        def mutate(checkpoint):
            with open(checkpoint["reference_image"]["path"], "ab") as stream:
                stream.write(b"\x00")

        self._drift_during_verification(mutate, "NOSR")

    def test_mask_change_during_verification_blocks_before_reservation(self):
        """P1: the Mask itself changes after verify_mask() returned."""
        def mutate(checkpoint):
            with open(checkpoint["mask"]["path"], "ab") as stream:
                stream.write(b"\x00")

        self._drift_during_verification(mutate, "掩码")

    def test_pan_backup_during_verification_blocks_before_reservation(self):
        """P1: a PAN backup appears while the Mask is being verified."""
        def mutate(checkpoint):
            scene = Path(checkpoint["scene_ref"])
            (scene / "PAN_old_latest.tif").write_bytes(b"backup")

        self._drift_during_verification(mutate, "PAN 备份")

    def test_submit_verification_timeout_backs_off_without_submitting(self):
        goal, _ = self.make_goal(
            1, frozen_config={"detection_timeout_sec": 0.5})
        gid = goal["goal_id"]
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = batch_worker._prepare_submission

        def slow(snapshot):
            entered.set()
            release.wait(10)
            return original(snapshot)

        with mock.patch.object(
                batch_worker, "_prepare_submission", side_effect=slow):
            self.run_until(entered.is_set, ticks=200)
            time.sleep(0.65)
            self.tick()
            item = self.items(gid)[0]
            self.assertEqual(item["status"], "MASK_READY")
            record = next(iter(self.state.batch_submit_jobs.values()))
            self.assertTrue(record["timed_out"])
            self.assertEqual(item["checkpoint"].get("submit_prepare_failures", 0), 0)
            self.assertFalse(record["future"].cancel())
            self.assertEqual(self.submits, [])
            release.set()
            record["future"].result(timeout=5)
            self.tick()
            item = self.items(gid)[0]
            self.assertEqual(
                item["checkpoint"]["submit_prepare_failures"], 1)
            self.assertGreater(item["next_wake_at"], time.time())
            self.assertEqual(self.submits, [])
            self.assertEqual(self.store.count_reserved_slots(gid), 0)
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "COMPLETED",
            ticks=600)
        self.assertEqual(len(self.submits), 1)

    def test_detection_concurrency_cap_bounds_parallel_pixel_io(self):
        goal, _ = self.make_goal(
            4, frozen_config={"detection_concurrency": 2,
                              "max_prepared_items": 8})
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}
        release = threading.Event()
        self.addCleanup(release.set)
        original = batch_detector.detect

        def slow(target):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            release.wait(10)
            try:
                return original(target)
            finally:
                with lock:
                    state["active"] -= 1

        with mock.patch.object(batch_detector, "detect", side_effect=slow):
            for _ in range(10):
                self.tick()
                time.sleep(0.02)
            self.assertEqual(state["peak"], 2)
            self.assertEqual(self.submits, [])
            release.set()
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"]
            == "COMPLETED")
        self.assertEqual(len(self.submits), 4)

    def _restart_item_as(self, gid, *, status, round_no, phase):
        item = self.items(gid)[0]
        cp = dict(item["checkpoint"])
        cp["detection_round"] = round_no
        cp["phase"] = phase
        cp.pop("mask", None)
        cp.pop("detection", None)
        self.store._db().execute(
            "UPDATE agent_goal_steps SET status=?, checkpoint=?, next_wake_at=? "
            "WHERE step_id=?",
            (status, json.dumps(cp, ensure_ascii=False), time.time(),
             item["step_id"]))
        self.store._db().commit()
        return item

    def test_published_but_uncommitted_mask_is_reused_after_restart(self):
        """P2 5: a crash after publish but before the checkpoint commit reuses.

        Pre-publishing the round-1 bundle exactly simulates that window: the
        restarted worker replays the same detection round, validates the
        bundle by candidate/file digest and adopts it instead of orphaning it.
        """
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        item = self.items(gid)[0]
        cp = item["checkpoint"]
        target = {**cp["target_image"], "item_id": item["item_id"],
                  "reference_image": cp.get("reference_image")}
        detection = batch_detector.detect(target)
        path = batch_worker._mask_path(gid, item["item_id"], 1)
        published = batch_mask.build_mask_result(
            detection, target, {"path": path})
        stale_tmp = path.parent.with_name(path.parent.name + ".tmp-999-1")
        stale_tmp.mkdir(parents=True)
        (stale_tmp / "half.tif").write_bytes(b"x")

        self.state = SimpleNamespace(store=self.store)
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 1)
        final = self.items(gid)[0]
        self.assertEqual(
            final["checkpoint"]["mask"]["sha256"], published["sha256"])
        self.assertIn(
            "mask_bundle_reused",
            [d["code"] for d in final["checkpoint"]["mask"]["diagnostics"]])
        self.assertFalse(stale_tmp.exists())
        self.assertTrue(path.is_file())
        self.assertTrue((path.parent / "overlay.png").is_file())

    def test_crash_before_publish_rebuilds_the_same_round_without_leftovers(self):
        goal, _ = self.make_goal(1)
        gid = goal["goal_id"]
        self._restart_item_as(
            gid, status="DETECTING", round_no=1, phase="DETECTING")
        path = batch_worker._mask_path(gid, self.items(gid)[0]["item_id"], 1)
        stale_tmp = path.parent.with_name(path.parent.name + ".tmp-999-1")
        stale_tmp.mkdir(parents=True)

        self.state = SimpleNamespace(store=self.store)
        self.run_until(
            lambda: self.store.get_goal(gid)["status"] == "COMPLETED")
        self.assertEqual(len(self.submits), 1)
        final = self.items(gid)[0]
        self.assertTrue(
            final["checkpoint"]["mask"]["path"].endswith(
                "/detect-1/mask.tif"))
        self.assertNotIn(
            "mask_bundle_reused",
            [d["code"] for d in final["checkpoint"]["mask"]["diagnostics"]])
        self.assertFalse(stale_tmp.exists())

    def test_ordinary_goal_is_not_touched_by_the_batch_scheduler(self):
        ordinary = self.store.create_goal(title="ordinary", status="QUEUED")
        goal, _ = self.make_goal(1)
        self.run_until(
            lambda: self.store.get_goal(goal["goal_id"])["status"]
            == "COMPLETED")
        current = self.store.get_goal(ordinary["goal_id"])
        self.assertEqual(current["status"], "QUEUED")
        self.assertEqual(current["rounds_used"], 0)
        self.assertEqual(current["model_calls_used"], 0)


if __name__ == "__main__":
    unittest.main()
