"""Unified Repair Application Service: one plan/confirmation/Goal contract.

Uses tiny real TIFF/mask fixtures and the Fake SR gate.  No GPU, no production
SR process and no directory listing is reached.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from PIL import Image, ImageDraw

from backend.api import paths
from backend.services import batch_manifest, batch_worker, repair_application as svc
from backend.services import scene_search
from backend.services.store import Store, RepairPlanConflict
from backend.services.viewer_context import bind_registry, validate_snapshot
from backend.tools import build_builtin_registry
from backend.tests import allowed_roots_env

BASE = "JXGF07D03_PMS_20260101010101_200516571_101_{scene:04d}_001_L1"


class RepairApplicationTest(unittest.TestCase):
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
        }
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.store = Store(self.root / "test.db")
        self.session_id = self.store.create_session()

    def tearDown(self):
        self.store.close()
        self.env.stop()
        self.tmp.cleanup()

    # ---- fixtures ------------------------------------------------------
    def scene(self, index: int):
        stem = BASE.format(scene=index)
        directory = self.root / (stem + "_PAN")
        directory.mkdir()
        (directory / (directory.name + "_meta.xml")).write_text(
            "<meta><SolarAzimuth/></meta>", encoding="utf-8")
        Image.new("I;16", (16, 16), 7).save(directory / "PAN.tif")
        Image.new("I;16", (8, 8), 7).save(
            directory / (directory.name + "_NOSR.tif"))
        return directory, directory / "PAN.tif"

    def workspace(self, *scenes):
        return {
            "version": 7,
            "total": len(scenes),
            "items": [
                {"scene_id": paths.scene_id_abs(inp), "name": inp.parent.name}
                for _, inp in scenes
            ],
        }

    def save_mask(self, scene_dir: Path):
        mask = Image.new("L", (16, 16), 0)
        for x in range(2, 8):
            for y in range(3, 9):
                mask.putpixel((x, y), 255)
        mask.save(scene_search.derived_mask_path(scene_dir.as_posix()))

    def prepared(self, *scenes, session="s1", **kwargs):
        plan = svc.prepare_repair(
            self.store, session_id=session,
            workspace=self.workspace(*scenes), scope="workspace",
            mode="demo", **kwargs)
        return plan

    # ---- plan / confirmation / idempotent start ------------------------
    def test_agent_preferences_freeze_method_weight_and_skip_backups(self):
        a=self.scene(91);b=self.scene(92)
        (a[0]/'PAN_old_latest.tif').write_bytes(b'keep this backup')
        prefs={'inspection_only':False,'detection_method':'smart','tone_weight':True,'skip_completed':True}
        snapshot=validate_snapshot({'version':1,'workspace':self.workspace(a,b),'agent_repair_settings':prefs})
        registry=bind_registry(build_builtin_registry(),snapshot,store=self.store,session_id=self.session_id)
        with mock.patch('backend.services.run_sr.submit_run_sr',side_effect=AssertionError('must not submit')):
            result=registry.get('prepare_repair').run(detection_method='absdiff')
        self.assertTrue(result['ok'],result)
        plan=result['data'];self.assertEqual(plan['strategy']['detection_method'],'ssim')
        self.assertTrue(plan['tone_weight']);self.assertEqual(len(plan['skipped_completed']),1)
        manifest=batch_manifest.load_manifest(plan['manifest_ref'])
        self.assertEqual(len(manifest['items']),1)
        self.assertTrue(manifest['items'][0]['config']['detection']['tone_weight'])
        self.assertEqual((a[0]/'PAN_old_latest.tif').read_bytes(),b'keep this backup')

    def test_inspection_only_has_no_start_tools_or_sr_side_effects(self):
        a=self.scene(93)
        prefs={'inspection_only':True,'detection_method':'ssim','tone_weight':True,'skip_completed':True}
        snapshot=validate_snapshot({'version':1,'workspace':self.workspace(a),'agent_repair_settings':prefs})
        calls=[]
        def runner(fn):calls.append(1);return fn()
        registry=bind_registry(build_builtin_registry(),snapshot,store=self.store,session_id=self.session_id,raster_runner=runner)
        for name in ['prepare_repair','start_repair','run_sr','fix_bad_lines','prepare_batch_repair']:
            self.assertIsNone(registry.get(name))
        with (mock.patch('backend.services.batch_mask.build_mask_result',side_effect=AssertionError('no mask')),
              mock.patch('backend.services.run_sr.submit_run_sr',side_effect=AssertionError('no SR'))):
            tool=registry.get('inspect_repair_workspace')
            result=tool.run()
        self.assertTrue(result['ok'],result)
        # 每页 5 景是模型侧建议值；参数边界与工具契约保持一致。
        self.assertEqual(tool.params_schema['properties']['limit']['maximum'],5)
        self.assertFalse(tool.run(limit=6)['ok'])
        self.assertEqual(result['data']['kind'],'repair_inspection.v1')
        self.assertEqual(result['data']['items'][0]['status'],'no_candidate')
        # A page must stay readable as a tool result. The full-resolution
        # difference PNG must not be embedded; the UI gets only a bounded JPEG
        # crop around the ranked candidate (or the whole map when clean).
        encoded = json.dumps(result, ensure_ascii=False).encode('utf-8')
        self.assertNotIn(b'data:image/png', encoded)
        self.assertLess(len(encoded), 60000)
        thumbnail = result['data']['items'][0]['images']['difference']
        self.assertTrue(thumbnail.startswith('data:image/jpeg;base64,'))
        self.assertLess(len(thumbnail), 12000)
        self.assertEqual(len(calls),2)
        self.assertEqual(self.store._db().execute('SELECT COUNT(*) FROM repair_plans').fetchone()[0],0)
        self.assertEqual(self.store._db().execute('SELECT COUNT(*) FROM agent_goals').fetchone()[0],0)

    def test_classified_inspection_uses_frozen_workbench(self):
        prefs = dict(inspection_only=True, classify_ssim=True, detection_method='ssim')
        snapshot = validate_snapshot(dict(version=1, workspace=self.workspace(self.scene(291)),
                                          agent_repair_settings=prefs))
        registry = bind_registry(build_builtin_registry(), snapshot, store=self.store,
                                 session_id=self.session_id, raster_runner=lambda fn: fn())
        result = registry.get('inspect_repair_workspace').run()
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['data']['classify_ssim'])
        row = result['data']['items'][0]
        self.assertEqual(row['status'], 'no_candidate', row)
        self.assertIn('差异网格 0 格', row['reason'])
        self.assertIsNone(registry.get('prepare_repair'))

    def test_inspection_reports_scenes_excluded_before_detection(self):
        valid, skipped, missing = (self.scene(i) for i in (191, 192, 193))
        (skipped[0] / 'PAN_old_latest.tif').write_bytes(b'existing')
        workspace = self.workspace(valid, skipped, missing)
        missing[1].unlink()
        workspace.update(local_only=1, resources=[{'name': '本地影像'}])
        snapshot = validate_snapshot({'version': 1, 'workspace': workspace,
                                      'agent_repair_settings': {'inspection_only': True}})
        events = []
        registry = bind_registry(build_builtin_registry(), snapshot, store=self.store,
                                 session_id=self.session_id, on_inspection_progress=events.append)
        result = registry.get('inspect_repair_workspace').run()
        self.assertTrue(result['ok'], result)
        data = result['data']
        self.assertEqual((data['requested_total'], data['total']), (4, 1))
        self.assertEqual({row['name']: row['kind'] for row in data['not_inspected']}, {
            missing[0].name: 'unresolved', skipped[0].name: 'skipped', '本地影像': 'unresolved',
        })
        self.assertTrue(all(row['reason'] for row in data['not_inspected']))
        self.assertEqual([event['phase'] for event in events], ['resolving_inspection', 'detecting_scene'])
        self.assertEqual(events[-1]['position'], 1)

    def test_skip_all_returns_no_startable_plan_and_disabled_skip_keeps_conflict(self):
        a=self.scene(94);(a[0]/'PAN_old_latest.tif').write_bytes(b'keep')
        skipped=self.prepared(a,skip_completed=True)
        self.assertEqual(skipped['status'],'SKIPPED');self.assertFalse(skipped['execution']['allowed'])
        blocked=self.prepared(a,skip_completed=False)
        self.assertEqual(blocked['status'],'BLOCKED')
        self.assertTrue(blocked['blocking'])

    def test_prepare_uses_workspace_without_searching_the_library(self):
        scene_dir, inp = self.scene(1)
        with mock.patch.object(
                scene_search, "search_scenes",
                side_effect=AssertionError("must not search")):
            plan = self.prepared((scene_dir, inp))
        self.assertEqual(plan["status"], "READY")
        self.assertEqual(plan["targets"]["applicable"], 1)
        self.assertTrue(plan["execution"]["allowed"])
        stored = self.store.get_repair_plan(plan["plan_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["status"], "READY")

    def test_mixed_workspace_plans_resolvable_targets_and_starts(self):
        scene_dir, inp = self.scene(12)
        missing = paths.scene_id_abs(self.root / "missing_scene" / "PAN.tif")
        workspace = {
            "version": 4, "total": 2, "local_only": 0,
            "items": [
                {"scene_id": paths.scene_id_abs(inp), "name": "ok"},
                {"scene_id": missing, "name": "broken"},
            ],
        }
        plan = svc.prepare_repair(
            self.store, session_id="s1", workspace=workspace,
            scope="workspace", mode="demo")
        self.assertEqual(plan["targets"]["total"], 1)
        self.assertEqual(plan["targets"]["unresolved"][0]["name"], "broken")
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        # Extra/unresolvable workspace cards do not block a confirmed plan;
        # the plan's real target is still present.
        started = svc.start_repair(
            self.store, plan["plan_id"], session_id="s1",
            workspace=workspace, workspace_version=4)
        self.assertTrue(started["goal"]["goal_id"])

    def test_truncated_workspace_is_never_silently_subsetted(self):
        scene_dir, inp = self.scene(13)
        with self.assertRaisesRegex(svc.RepairError, "截断"):
            svc.prepare_repair(
                self.store, session_id="s1", mode="demo", scope="workspace",
                workspace={"version": 1, "total": 500, "truncated": True,
                           "items": [{"scene_id": paths.scene_id_abs(inp),
                                      "name": "only first"}]})

    def test_resource_truncation_does_not_block_scene_planning(self):
        scene_dir, inp = self.scene(14)
        workspace = {"version": 1, "total": 1, "truncated": False,
                     "resources_truncated": True, "local_only": 0,
                     "items": [{"scene_id": paths.scene_id_abs(inp), "name": "ok"}]}
        plan = svc.prepare_repair(
            self.store, session_id="s1", workspace=workspace,
            scope="workspace", mode="demo")
        self.assertEqual(plan["targets"]["applicable"], 1)
        self.assertEqual(plan["status"], "READY")

    def test_local_only_workspace_is_blocked_with_a_reason(self):
        with self.assertRaisesRegex(svc.RepairError, "资源身份"):
            svc.prepare_repair(
                self.store, session_id="s1", scope="workspace",
                workspace={"version": 1, "total": 0, "items": [],
                           "local_only": 2},
                mode="demo")

    def test_start_requires_a_server_recorded_user_confirmation(self):
        scene_dir, inp = self.scene(2)
        plan = self.prepared((scene_dir, inp))
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertEqual(raised.exception.reason, "confirmation_required")
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        started = svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertTrue(started["goal"]["goal_id"])
        again = svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertTrue(again["reused"])
        self.assertEqual(again["goal"]["goal_id"], started["goal"]["goal_id"])
        # Only one physical Goal row exists for the plan.
        self.assertEqual(
            len(self.store.list_goals(kinds=["batch"])), 1)

    def test_reprepare_after_safe_stop_preserves_history_and_reuses_retry(self):
        for number, status in enumerate(("FAILED", "BLOCKED", "CANCELLED", "WAITING_EXTERNAL"), 101):
            scene = self.scene(number)
            plan = self.prepared(scene)
            svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
            gid = svc.start_repair(self.store, plan["plan_id"], session_id="s1")["goal"]["goal_id"]
            self.assertEqual(self.prepared(scene)["plan_id"], plan["plan_id"])
            db = self.store._db()
            db.execute("UPDATE agent_goals SET status=?, monitor_done=1 WHERE goal_id=?", (status, gid))
            db.execute("UPDATE agent_goal_steps SET status='SKIPPED' WHERE goal_id=?", (gid,))
            if status == "WAITING_EXTERNAL":
                db.execute("UPDATE agent_goals SET phase='waiting_quality_review' WHERE goal_id=?", (gid,))
                db.execute("UPDATE agent_goal_steps SET status='AWAITING_REVIEW' WHERE goal_id=?", (gid,))
            db.execute("UPDATE agent_goal_steps SET capacity_reserved=1 WHERE goal_id=?", (gid,))
            self.assertFalse(self.store.repair_goal_allows_retry(gid))
            db.execute("UPDATE agent_goal_steps SET capacity_reserved=0 WHERE goal_id=?", (gid,))
            db.commit()
            retry = self.prepared(scene)
            self.assertEqual(retry["status"], "READY")
            self.assertNotEqual(retry["plan_id"], plan["plan_id"])
            self.assertEqual(self.prepared(scene)["plan_id"], retry["plan_id"])
            self.assertEqual(self.store.get_repair_plan(plan["plan_id"])["goal_id"], gid)
            svc.confirm_repair(self.store, retry["plan_id"], session_id="s1")
            self.assertNotEqual(svc.start_repair(self.store, retry["plan_id"], session_id="s1")["goal"]["goal_id"], gid)

    def test_local_agent_goal_survives_reopen_and_is_fenced_from_workers(self):
        scene_dir, inp = self.scene(2)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        started = svc.start_repair(
            self.store, plan["plan_id"], session_id="s1",
            execution_owner="local_agent")
        goal_id = started["goal"]["goal_id"]
        self.store.close()
        self.store = Store(self.root / "test.db")

        self.assertEqual(self.store.get_goal(goal_id)["execution_owner"], "local_agent")
        self.assertEqual(self.store.list_goals(
            kinds=["batch"], execution_owner="worker"), [])
        self.assertIsNone(self.store.claim_goal(goal_id, "batch:legacy"))
        claimed = self.store.claim_goal(
            goal_id, "agent:test", execution_owner="local_agent")
        self.assertIsNotNone(claimed)
        initial = self.store.batch_snapshot(goal_id)
        todo, = initial["todos"]
        self.assertEqual(todo["status"], "PENDING")
        self.store.transition_goal_item(
            goal_id, step_id=todo["todo_id"], expected_version=todo["version"],
            status="DETECTING", lease_token=claimed["lease_token"])
        snapshot = self.store.batch_snapshot(goal_id)
        updated, = snapshot["todos"]
        self.assertEqual(updated["todo_id"], todo["todo_id"])
        self.assertEqual(updated["status"], "DETECTING")
        event, = self.store.list_goal_events(goal_id, after=initial["goal"]["last_seq"])
        self.assertEqual(event["payload"]["todo"], updated)
        self.store.release_goal(goal_id, claimed["lease_token"], claimed["version"])
        self.store.transition_goal(goal_id, "PAUSED")
        self.assertEqual(self.store.list_batch_monitor_goals(), [])
        self.assertIsNone(self.store.claim_goal_monitor(goal_id, "batch:legacy"))
        self.assertEqual(
            [row["goal_id"] for row in self.store.list_batch_monitor_goals(
                execution_owner="local_agent")], [goal_id])
        self.assertIsNotNone(self.store.claim_goal_monitor(
            goal_id, "agent:test", execution_owner="local_agent"))

    def test_reprepare_bumps_version_and_old_version_cannot_start(self):
        scene_dir, inp = self.scene(14)
        plan = self.prepared((scene_dir, inp))
        self.assertEqual(plan["version"], 1)
        self.store.update_repair_plan_status(
            plan["plan_id"], "SUPERSEDED", "test")
        again = self.prepared((scene_dir, inp))
        self.assertEqual(again["plan_id"], plan["plan_id"])
        self.assertEqual(again["version"], 2)
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(self.store, plan["plan_id"], session_id="s1",
                             plan_version=1)
        self.assertEqual(raised.exception.reason, "stale_plan")
        started = svc.start_repair(self.store, plan["plan_id"],
                                   session_id="s1", plan_version=2)
        self.assertTrue(started["goal"]["goal_id"])

    def test_reprepare_upgrades_a_blocked_verdict_to_ready(self):
        # An admin fixing the execution gate must be able to re-prepare the
        # same binding: a same-content BLOCKED plan may not be returned as-is.
        scene_dir, inp = self.scene(16)
        plan = self.prepared((scene_dir, inp))
        self.store.update_repair_plan_status(
            plan["plan_id"], "BLOCKED", "test_block")
        again = self.prepared((scene_dir, inp))
        self.assertEqual(again["plan_id"], plan["plan_id"])
        self.assertEqual(again["version"], 2)
        self.assertEqual(again["status"], "READY")

    def test_lost_start_response_recovers_the_same_goal(self):
        scene_dir, inp = self.scene(15)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        started = svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        goal_id = started["goal"]["goal_id"]
        # Simulate "Goal committed, response lost before goal_id was recorded".
        db = self.store._db()
        db.execute("UPDATE repair_plans SET status='CONFIRMED', goal_id=NULL "
                   "WHERE plan_id=?", (plan["plan_id"],))
        db.commit()
        recovered = svc.start_repair(
            self.store, plan["plan_id"], session_id="s1")
        self.assertTrue(recovered["reused"])
        self.assertEqual(recovered["goal"]["goal_id"], goal_id)
        self.assertEqual(len(self.store.list_goals(kinds=["batch"])), 1)

    def test_changed_source_revision_invalidates_the_confirmation(self):
        scene_dir, inp = self.scene(3)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        Image.new("I;16", (16, 16), 9).save(inp)
        later = time.time() + 5
        os.utime(inp, (later, later))
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertEqual(raised.exception.reason, "stale_source")

    def test_changed_workspace_invalidates_the_confirmation(self):
        a_dir, a_inp = self.scene(4)
        b_dir, b_inp = self.scene(5)
        plan = self.prepared((a_dir, a_inp), (b_dir, b_inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(
                self.store, plan["plan_id"], session_id="s1",
                workspace=self.workspace((a_dir, a_inp)),
                workspace_version=8)
        self.assertEqual(raised.exception.reason, "stale_workspace")

    def _resource_goal(self, key, item_id, created_at=None):
        goal = self.store.create_batch_goal(
            title=key, request_key="rk-" + key, content_sha256="c-" + key,
            checkpoint={}, items=[{
                "item_id": item_id, "ordinal": 1, "name": key,
                "status": "PENDING", "checkpoint": {},
                "resource_key": "pan-key",
            }], max_model_calls=0)
        if created_at is not None:
            db = self.store._db()
            db.execute("UPDATE agent_goals SET created_at=? WHERE goal_id=?",
                       (created_at, goal["goal_id"]))
            db.commit()
        return goal["goal_id"]

    def test_resource_claim_is_atomic_across_plans(self):
        a = self._resource_goal("goal-a", "item-a")
        b = self._resource_goal("goal-b", "item-b")
        self.assertTrue(self.store.claim_batch_resource(a, "item-a", "pan-key"))
        self.assertEqual(self.store._db().execute(
            "SELECT status FROM batch_resource_locks WHERE resource_key=?",
            ("pan-key",)).fetchone()[0], "ACTIVE")
        self.assertFalse(self.store.claim_batch_resource(b, "item-b", "pan-key"))
        self.assertTrue(self.store.claim_batch_resource(a, "item-a", "pan-key"))
        self.store.release_batch_resource(a, "item-a", "pan-key")
        self.assertEqual(self.store._db().execute(
            "SELECT status FROM batch_resource_locks WHERE resource_key=?",
            ("pan-key",)).fetchone()[0], "RELEASED")
        self.assertTrue(self.store.claim_batch_resource(b, "item-b", "pan-key"))

    def test_settled_resource_allows_only_newer_confirmed_plan(self):
        a = self._resource_goal("goal-settled-a", "item-a", created_at=100.0)
        concurrent = self._resource_goal(
            "goal-concurrent", "item-c", created_at=110.0)
        later = self._resource_goal("goal-later", "item-l", created_at=300.0)
        self.assertTrue(self.store.claim_batch_resource(a, "item-a", "pan-key"))
        # Simulate the owner Item succeeding and the Goal completing.
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET status='SUCCEEDED',"
                   "updated_at=200 WHERE goal_id=? AND item_id='item-a'", (a,))
        db.execute("UPDATE agent_goals SET status='COMPLETED' WHERE goal_id=?",
                   (a,))
        db.execute("UPDATE batch_resource_locks SET status='SETTLED',"
                   "settled_at=200 WHERE resource_key='pan-key'")
        db.commit()
        # A plan that existed beside the repair must not take over.
        self.assertFalse(self.store.claim_batch_resource(
            concurrent, "item-c", "pan-key"))
        # A plan created after the repair settled may legitimately re-repair.
        self.assertTrue(self.store.claim_batch_resource(
            later, "item-l", "pan-key"))

    def test_unknown_external_outcome_keeps_the_pan_locked(self):
        a = self._resource_goal("goal-unknown-a", "item-a")
        b = self._resource_goal("goal-unknown-b", "item-b", created_at=10**9)
        self.assertTrue(self.store.claim_batch_resource(a, "item-a", "pan-key"))
        db = self.store._db()
        db.execute("UPDATE agent_goal_steps SET status='BLOCKED',"
                   "capacity_reserved=1,updated_at=5 WHERE goal_id=? "
                   "AND item_id='item-a'", (a,))
        db.execute("UPDATE agent_goals SET status='BLOCKED' WHERE goal_id=?",
                   (a,))
        db.commit()
        self.assertFalse(self.store.claim_batch_resource(
            b, "item-b", "pan-key"))

    def test_same_count_different_workspace_set_invalidates_the_plan(self):
        a_dir, a_inp = self.scene(21)
        b_dir, b_inp = self.scene(22)
        plan = self.prepared((a_dir, a_inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        other = {
            "version": 7, "total": 2, "local_only": 0,
            "items": [
                {"scene_id": paths.scene_id_abs(a_inp), "name": "a"},
                {"scene_id": paths.scene_id_abs(b_inp), "name": "b"},
            ],
        }
        # The executable target is still present, but the full workspace
        # identity set changed; the old confirmation must not be reused.
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(
                self.store, plan["plan_id"], session_id="s1",
                workspace=other, workspace_version=7)
        self.assertEqual(raised.exception.reason, "stale_workspace")

    def test_truncated_start_workspace_is_refused(self):
        scene_dir, inp = self.scene(23)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        with self.assertRaises(RepairPlanConflict) as raised:
            svc.start_repair(
                self.store, plan["plan_id"], session_id="s1",
                workspace={"version": 7, "total": 500, "truncated": True,
                           "items": [{"scene_id": paths.scene_id_abs(inp),
                                      "name": "a"}]})
        self.assertEqual(raised.exception.reason, "stale_workspace")

    def test_production_mode_is_refused_without_bypassing_the_gate(self):
        scene_dir, inp = self.scene(6)
        from backend.services.mss_water import WaterUnavailable

        with mock.patch("backend.services.repair_land.prepare_item",
                        side_effect=WaterUnavailable("registration_required", "MSS registration required")):
            plan = svc.prepare_repair(
                self.store, session_id="s1", workspace=self.workspace(
                    (scene_dir, inp)), scope="workspace", mode="production")
        self.assertEqual(plan["blocking"][0]["reason"], "registration_required")
        self.assertEqual(plan["blocking"][0]["name"], scene_dir.name)
        self.assertFalse(plan["execution"]["allowed"])
        self.assertEqual(plan["status"], "BLOCKED")
        with self.assertRaises(RepairPlanConflict) as denied:
            svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertEqual(denied.exception.reason, "plan_blocked")
        self.assertEqual(self.store.list_goals(kinds=["batch"]), [])

    def test_agent_can_freeze_diff_only_automatic_mask_and_start_after_confirmation(self):
        scene = self.scene(601)
        directory, pan = scene
        source = Image.new("I;16", (160, 160), 100)
        draw = ImageDraw.Draw(source)
        for x in range(10, 110, 20):
            for y in range(10, 110, 20):
                draw.rectangle((x, y, x + 9, y + 9), fill=200)
        source.save(pan)
        Image.new("I;16", (80, 80), 100).save(directory / f"{directory.name}_NOSR.tif")
        workspace = self.workspace(scene)
        snapshot = validate_snapshot({
            "version": 1, "workspace": workspace,
            "agent_repair_settings": {"detection_method": "ssim",
                                      "confirm_before_start": False, "auto_approve_mask": True},
        })
        registry = bind_registry(
            build_builtin_registry(), snapshot, store=self.store, session_id=self.session_id)
        with mock.patch.dict(os.environ, {"SR_BATCH_PRODUCTION": "1", "SR_SLURM_FAKE": "0"}), \
             mock.patch("backend.services.repair_land.prepare_item") as land:
            reply = registry.get("prepare_repair").run(strategy="review")
            self.assertTrue(reply["ok"], reply)
            plan = reply["data"]
            self.assertEqual(plan["mask_policy"], "auto_diff")
            self.assertEqual(plan["strategy"]["detection_method"], "ssim")
            self.assertEqual(plan["strategy"]["mask_draw"], "balanced")
            self.assertEqual(plan["launch_policy"], "auto")
            self.assertIs(plan["auto_approve_mask"], True)
            self.assertEqual(plan["status"], "READY")
            land.assert_not_called()
            kwargs = {"session_id": self.session_id, "workspace": workspace, "workspace_version": 7}
            with self.assertRaises(RepairPlanConflict):
                svc.start_repair(self.store, plan["plan_id"], **kwargs)
            svc.confirm_repair(self.store, plan["plan_id"], session_id=self.session_id)
            started = svc.start_repair(self.store, plan["plan_id"], **kwargs)
        item, = self.store.list_goal_items(started["goal"]["goal_id"])
        self.assertEqual(item["status"], "PENDING")
        self.assertEqual(item["checkpoint"]["mask_policy"], "auto_diff")
        self.assertEqual(item["checkpoint"]["config"]["detection"]["mask_draw_strategy"], "balanced")
        self.assertIs(item["checkpoint"]["review_required"], False)
        self.assertNotIn("land_constraint", item["checkpoint"])
        with self.assertRaisesRegex(batch_worker.ItemBlocked, "缺少掩码工件"):
            batch_worker._verify_submission_inputs(item, "production")
        cp = item["checkpoint"]
        result = batch_worker._detection_job({
            "mode": "production",
            "target_image": {**cp["target_image"], "item_id": item["item_id"],
                             "reference_image": cp["reference_image"]},
            "detection_config": {**cp["config"]["detection"], "min_area_px": 1,
                                 "blur": False, "open_kernel": 1, "close_kernel": 1},
            "candidate_root": str(batch_manifest.artifact_root() / "test-candidates"),
        })
        self.assertGreater(result["mask"]["foreground_pixels"], 0)
        cp.update(result)
        batch_worker._verify_submission_inputs(item, "production")
        self.assertNotIn("land_constraint", batch_worker._submit_params(item))

    def test_disabling_mask_waiver_freezes_manual_mask_review(self):
        directory, pan = self.scene(602)
        with mock.patch.dict(os.environ, {"SR_BATCH_PRODUCTION": "1", "SR_SLURM_FAKE": "0"}):
            plan = svc.prepare_repair(
                self.store, session_id=self.session_id, mode="production",
                sources=[{"path": str(pan), "name": directory.name}],
                mask_policy="auto_diff", auto_approve_mask=False)
            self.assertIs(plan["auto_approve_mask"], False)
            svc.confirm_repair(self.store, plan["plan_id"], session_id=self.session_id)
            started = svc.start_repair(self.store, plan["plan_id"], session_id=self.session_id)
        item, = self.store.list_goal_items(started["goal"]["goal_id"])
        self.assertIs(item["checkpoint"]["review_required"], True)
        self.assertFalse(batch_worker._review_allows_submit(item))

    def test_manual_mask_becomes_a_mask_ready_batch_item(self):
        scene_dir, inp = self.scene(7)
        self.save_mask(scene_dir)
        plan = svc.prepare_repair(
            self.store, session_id="s1", scope="current",
            current={"scene_id": paths.scene_id_abs(inp),
                     "name": scene_dir.name},
            mode="demo", mask_policy="existing")
        self.assertEqual(plan["status"], "READY")
        self.assertEqual(plan["scope"], "single")
        self.assertEqual(plan["strategy"]["mask"], "existing")
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        started = svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        items = self.store.list_goal_items(started["goal"]["goal_id"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "MASK_READY")
        mask = items[0]["checkpoint"]["mask"]
        artifact_root = batch_manifest.artifact_root().resolve()
        self.assertIn(str(artifact_root), str(Path(mask["path"]).resolve()))
        # The existing submit-boundary verification accepts this item.
        batch_worker._verify_submission_inputs(items[0], "demo")
        self.assertEqual(
            items[0]["checkpoint"]["detection"]["detector_name"],
            "existing-human-mask")

    def test_empty_manual_mask_is_rejected_without_creating_a_goal(self):
        scene_dir, inp = self.scene(16)
        Image.new("L", (16, 16), 0).save(
            scene_search.derived_mask_path(scene_dir.as_posix()))
        plan = svc.prepare_repair(
            self.store, session_id="s1", scope="current",
            current={"scene_id": paths.scene_id_abs(inp),
                     "name": scene_dir.name},
            mode="demo", mask_policy="existing")
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        with self.assertRaisesRegex(svc.RepairError, "为空"):
            svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        self.assertEqual(self.store.list_goals(kinds=["batch"]), [])
        leftovers = [p.name for p in
                     (batch_manifest.artifact_root() / "work").rglob(".mask-*")]
        self.assertEqual(leftovers, [])

    def test_manual_mask_must_belong_to_the_target_scene(self):
        scene_dir, inp = self.scene(17)
        other_dir, _ = self.scene(18)
        foreign = other_dir / "PAN_mask.tif"
        Image.new("L", (16, 16), 255).save(foreign)
        plan = svc.prepare_repair(
            self.store, session_id="s1", scope="current",
            current={"scene_id": paths.scene_id_abs(inp),
                     "name": scene_dir.name},
            mode="demo", mask_policy="existing",
            mask_path=foreign.as_posix())
        self.assertEqual(plan["status"], "BLOCKED")
        self.assertIn("目标场景目录", " ".join(
            row.get("message", "") for row in plan["blocking"]))

    def test_status_and_result_read_the_goal_not_chat_text(self):
        scene_dir, inp = self.scene(8)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        status = svc.get_repair_status(self.store, plan["plan_id"])
        self.assertIsNotNone(status["goal"])
        self.assertEqual(len(status["items"]), 1)
        self.assertIn("image_path", status["items"][0])
        # A missing convergence marker is not "done"; the projection says so
        # explicitly instead of leaving null for the UI to interpret.
        self.assertIs(status["goal"]["monitoring_done"], False)
        self.assertIs(status["goal"]["monitor_done"], False)
        self.assertIsNone(status["items"][0]["output_path"])
        self.assertFalse(status["acceptance"]["computed"])
        self.assertEqual(status["quality_reviews"],
                         {"approved": 0, "rejected": 0, "pending": 0})
        self.assertEqual(status["quality_regions"],
                         {"approved": 0, "rejected": 0, "pending": 0, "total": 0})
        result = svc.get_repair_result(self.store, plan["plan_id"])
        self.assertFalse(result["production_verified"])
        self.assertFalse(result["quality_passed"])
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["success_scope"], "demo_contract")

    def test_status_projects_only_the_current_review_and_verified_output(self):
        scene_dir, inp = self.scene(24)
        plan = self.prepared((scene_dir, inp))
        svc.confirm_repair(self.store, plan["plan_id"], session_id="s1")
        started = svc.start_repair(self.store, plan["plan_id"], session_id="s1")
        goal_id = started["goal"]["goal_id"]
        item = self.store.list_goal_items(goal_id)[0]
        cp = dict(item["checkpoint"])
        cp["quality_review_id"] = "rev-current"
        verification = {
            "ok": False,
            "layers": {
                "artifacts": {"status": "passed",
                              "path": (self.root / "out" / "PAN.tif").as_posix()},
                "quality": {"status": "unverified"},
            },
        }
        db = self.store._db()
        db.execute(
            "UPDATE agent_goal_steps SET status='AWAITING_REVIEW',"
            "checkpoint=?,verification=? WHERE goal_id=? AND item_id=?",
            (json.dumps(cp, ensure_ascii=False),
             json.dumps(verification, ensure_ascii=False),
             goal_id, item["item_id"]))
        now = time.time()
        db.execute(
            "INSERT INTO batch_quality_reviews(review_id,goal_id,item_id,job_id,"
            "binding,regions,scene_decision,version,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("rev-current", goal_id, item["item_id"], str(item.get("external_job_id") or ""),
             "{}", json.dumps([
                 {"region_id": "r1", "decision": "approved"},
                 {"region_id": "r2", "decision": "pending"}]),
             "pending", 1, now, now))
        # A superseded review row (previous Job) must not contribute.
        db.execute(
            "INSERT INTO batch_quality_reviews(review_id,goal_id,item_id,job_id,"
            "binding,regions,scene_decision,version,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("rev-stale", goal_id, item["item_id"], "old-job",
             "{}", json.dumps([{"region_id": "old", "decision": "approved"}]),
             "approved", 1, now, now))
        db.execute("UPDATE agent_goals SET status='COMPLETED',monitor_done=1 "
                   "WHERE goal_id=?", (goal_id,))
        db.commit()
        status = svc.get_repair_status(self.store, plan["plan_id"])
        self.assertEqual(status["items"][0]["output_path"],
                         (self.root / "out" / "PAN.tif").as_posix())
        self.assertEqual(status["items"][0]["quality_review_id"], "rev-current")
        self.assertEqual(status["quality_reviews"],
                         {"approved": 0, "rejected": 0, "pending": 1})
        self.assertEqual(status["quality_products"],
                         {"approved": 0, "rejected": 0, "pending": 1})
        self.assertEqual(status["quality_regions"],
                         {"approved": 1, "rejected": 0, "pending": 1, "total": 2})
        self.assertTrue(status["acceptance"]["computed"])
        # Demo results can never become a human-quality acceptance.
        self.assertFalse(status["acceptance"]["quality_passed"])
        result = svc.get_repair_result(self.store, plan["plan_id"])
        self.assertEqual(result["state"], "settled")
        self.assertFalse(result["quality_passed"])

    def test_product_counts_exclude_no_candidate_reviews(self):
        goal_id = self._resource_goal("goal-quality", "item-quality")
        now = time.time()
        db = self.store._db()
        for review_id, binding, decision in (
                ("rev-repair", "{}", "approved"),
                ("rev-nocand", '{"kind":"no-candidate"}', "pending")):
            db.execute(
                "INSERT INTO batch_quality_reviews(review_id,goal_id,item_id,"
                "job_id,binding,regions,scene_decision,version,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (review_id, goal_id, "item-quality", review_id, binding, "[]",
                 decision, 1, now, now))
        db.commit()
        ids = ["rev-repair", "rev-nocand"]
        self.assertEqual(
            self.store.batch_quality_review_counts(goal_id, review_ids=ids),
            {"approved": 1, "rejected": 0, "pending": 1})
        self.assertEqual(
            self.store.batch_quality_product_counts(goal_id, review_ids=ids),
            {"approved": 1, "rejected": 0, "pending": 0})

    def test_verified_output_requires_a_passed_artifacts_layer(self):
        self.assertIsNone(svc.verified_output_path({}))
        self.assertIsNone(svc.verified_output_path({
            "status": "SUCCEEDED",
            "verification": {"layers": {"artifacts": {
                "status": "not_applicable", "path": "/original/PAN.tif"}}}}))
        # A failed Item never becomes a viewable result, even with a stale
        # passed artifacts layer.
        self.assertIsNone(svc.verified_output_path({
            "status": "FAILED",
            "verification": {"layers": {"artifacts": {
                "status": "passed", "path": "/repaired/PAN.tif"}}}}))
        self.assertEqual(svc.verified_output_path({
            "status": "AWAITING_REVIEW",
            "verification": {"layers": {"artifacts": {
                "status": "passed", "path": "/repaired/PAN.tif"}}}}),
            "/repaired/PAN.tif")

    def test_rest_entry_uses_the_same_plan_and_goal(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api import repair as repair_api
        scene_dir, inp = self.scene(10)
        app = FastAPI()
        app.state.store = self.store
        app.include_router(repair_api.router)
        sid = self.session_id
        with TestClient(app) as client:
            prepared = client.post("/api/repairs/prepare", json={
                "session_id": sid, "mode": "demo",
                "sources": [{"path": inp.as_posix(), "name": scene_dir.name,
                             "evidence": "Viewer 序列 1"}]})
            self.assertEqual(prepared.status_code, 200, prepared.text)
            plan_id = prepared.json()["plan_id"]
            page = client.get(f'/api/repairs/{plan_id}/targets', params={'session_id':sid,'version':prepared.json()['version']})
            self.assertEqual(page.status_code, 200, page.text)
            self.assertEqual(len(page.json()['items']), 1)
            self.assertFalse(page.json()['has_more'])
            stale = client.get(f'/api/repairs/{plan_id}/targets', params={'session_id':sid,'version':999})
            self.assertEqual(stale.status_code, 409)
            early = client.post(f"/api/repairs/{plan_id}/start",
                                json={"session_id": sid})
            self.assertEqual(early.status_code, 409, early.text)
            self.assertEqual(early.json()["detail"]["reason"],
                             "confirmation_required")
            confirmed = client.post(f"/api/repairs/{plan_id}/confirm",
                                    json={"session_id": sid})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertEqual(
                self.store.get_repair_plan(plan_id)["confirmed_by"],
                f"user:{sid}")
            started = client.post(f"/api/repairs/{plan_id}/start",
                                  json={"session_id": sid})
            self.assertEqual(started.status_code, 200, started.text)
            goal_id = started.json()["goal"]["goal_id"]
            status = client.get(f"/api/repairs/{plan_id}",
                                params={"session_id": sid})
            self.assertEqual(status.status_code, 200, status.text)
            self.assertEqual(status.json()["goal"]["goal_id"], goal_id)
            self.assertIn("monitor_done", status.json()["goal"])
            # Another existing session cannot read or confirm this plan.
            other = self.store.create_session()
            hidden_targets = client.get(f'/api/repairs/{plan_id}/targets', params={'session_id':other,'version':1})
            self.assertEqual(hidden_targets.status_code,404)
            hidden = client.get(f"/api/repairs/{plan_id}",
                                params={"session_id": other})
            self.assertEqual(hidden.status_code, 404, hidden.text)
            forged = client.post(f"/api/repairs/{plan_id}/confirm",
                                 json={"session_id": other,
                                       "confirmed_by": "admin"})
            self.assertEqual(forged.status_code, 404, forged.text)

    def test_target_drawer_pages_beyond_model_view_limit(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api import repair as repair_api
        directory, inp = self.scene(814)
        prepared = svc.prepare_repair(self.store, session_id=self.session_id,
                                     sources=[{'path':str(inp),'name':directory.name}])
        plan = self.store.get_repair_plan(prepared['plan_id'])
        template = plan['targets']['items'][0]
        rows = [{**template,'item_id':f'item-{n}','ordinal':n+1,'name':f'Scene {n}'} for n in range(127)]
        plan['targets'] = {**plan['targets'],'items':rows,'total':127,'applicable':127}
        stored = self.store.upsert_repair_plan(plan)
        self.assertEqual(len(svc.public_plan(stored)['targets']['items']), 50)
        app = FastAPI(); app.state.store = self.store; app.include_router(repair_api.router)
        with TestClient(app) as client:
            params = {'session_id':self.session_id,'version':stored['version']}
            first = client.get(f"/api/repairs/{stored['plan_id']}/targets", params=params).json()
            second = client.get(f"/api/repairs/{stored['plan_id']}/targets", params={**params,'offset':first['next_offset']}).json()
            self.assertTrue(first['has_more'])
            self.assertFalse(second['has_more'])
            self.assertEqual([r['item_id'] for r in first['items'] + second['items']], [r['item_id'] for r in rows])

    def test_rest_rejects_unknown_session_and_forged_actor(self):
        scene_dir, inp = self.scene(11)
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api import repair as repair_api
        app = FastAPI()
        app.state.store = self.store
        app.include_router(repair_api.router)
        with TestClient(app) as client:
            unknown = client.post("/api/repairs/prepare", json={
                "session_id": "not-a-real-session", "mode": "demo",
                "sources": [{"path": inp.as_posix(), "name": scene_dir.name,
                             "evidence": "x"}]})
            self.assertEqual(unknown.status_code, 403, unknown.text)
            sid = self.session_id
            prepared = client.post("/api/repairs/prepare", json={
                "session_id": sid, "mode": "demo",
                "sources": [{"path": inp.as_posix(), "name": scene_dir.name,
                             "evidence": "x"}]}).json()
            confirmed = client.post(
                f"/api/repairs/{prepared['plan_id']}/confirm",
                json={"session_id": sid, "confirmed_by": "admin"})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            # The client-supplied actor is ignored.
            self.assertEqual(
                self.store.get_repair_plan(prepared["plan_id"])["confirmed_by"],
                f"user:{sid}")

    # ---- Agent tools ---------------------------------------------------
    def test_local_resources_prepare_an_assessment_without_manifest_or_sr(self):
        current={'id':7,'name':'local.tif','image_key':'local-session:7','source_revision':'r1',
                 'path':'/forged/path','permissions':{'write':True},'asset_id':'uploaded-ref'}
        with mock.patch.object(batch_manifest,'import_manifest',side_effect=AssertionError('no manifest')) as importer, \
             mock.patch('backend.services.run_sr.submit_run_sr',side_effect=AssertionError('no SR')) as submit:
            plan=svc.prepare_repair(self.store,session_id=self.session_id,current=current,scope='current')
        self.assertEqual(plan['status'],'BLOCKED')
        self.assertEqual(plan['targets']['total'],1)
        self.assertEqual(plan['targets']['items'][0]['resource']['image_key'],'local-session:7')
        self.assertNotIn('/forged/path',json.dumps(plan))
        self.assertFalse(plan['execution']['allowed'])
        self.assertTrue(plan['capabilities']['repair_assessment'])
        self.assertIsNotNone(self.store.get_repair_plan(plan['plan_id']))
        with self.assertRaises(RepairPlanConflict):
            svc.confirm_repair(self.store,plan['plan_id'],session_id=self.session_id)
        with self.assertRaises(RepairPlanConflict):
            svc.start_repair(self.store,plan['plan_id'],session_id=self.session_id)
        importer.assert_not_called();submit.assert_not_called()

    def test_builtin_binding_has_one_owner_per_tool_and_keeps_pagination(self):
        from backend.tools.contract import Tool, ToolRegistry, ok
        registry=bind_registry(build_builtin_registry(),{'version':1},store=self.store,session_id=self.session_id)
        names=[t.name for t in registry.list()]
        for name in ('get_repair_workspace','list_repair_items','get_repair_item'):
            self.assertEqual(names.count(name),1)
            self.assertEqual(registry.get(name).run.__module__,'backend.services.repair_workspace')
        self.assertIn('cursor',registry.get('list_repair_items').params_schema['properties'])
        self.assertIsNotNone(registry.get('prepare_repair'))
        self.assertIsNotNone(registry.get('start_repair'))
        with self.assertRaises(ValueError):
            registry.register(registry.get('get_repair_workspace'))
        custom=Tool('get_repair_workspace','custom',{'type':'object'},lambda:ok('plugin'))
        bound=bind_registry(ToolRegistry([custom]),{'version':1})
        self.assertEqual(bound.invoke('get_repair_workspace')['data'],'plugin')

    def test_mixed_workspace_keeps_local_resources_in_the_plan(self):
        workspace={'version':1,'items':[{'scene_id':'server-id','name':'server.tif'}],
            'resources':[{'image_key':'local:1','name':'local.tif'},{'asset_id':'upload1','name':'upload.tif'}],
            'total':1,'local_only':2}
        with mock.patch.object(batch_manifest,'import_manifest',side_effect=AssertionError('no silent partial batch')):
            plan=svc.prepare_repair(self.store,session_id=self.session_id,workspace=workspace)
        self.assertEqual(plan['targets']['total'],3)
        self.assertEqual(plan['status'],'BLOCKED')
        workspace['resources'].pop()
        with self.assertRaisesRegex(svc.RepairError,'资源身份不完整'):
            svc.prepare_repair(self.store,session_id=self.session_id,workspace=workspace)

    def test_truncated_selection_does_not_silently_prepare_a_prefix(self):
        registry=bind_registry(build_builtin_registry(),{'version':1,'selected_truncated':True,
            'selected_images':[{'id':1,'name':'local.tif','image_key':'local1'}]},
            store=self.store,session_id=self.session_id)
        result=registry.invoke('prepare_repair',{'scope':'selection'})
        self.assertFalse(result['ok'])
        self.assertIn('截断',result['error'])

    def test_non_library_allowed_directory_still_prepares_an_executable_input_plan(self):
        directory,inp=self.scene(812)
        # The configured library root deliberately contains no such directory.
        with mock.patch.dict(os.environ,{'SR_SCENES_ROOT':str(self.root/'different-library')}):
            plan=svc.prepare_repair(self.store,session_id=self.session_id,scope='current',
                current={'scene_id':paths.scene_id_abs(inp),'name':directory.name})
        self.assertEqual(plan['status'],'READY')
        self.assertEqual(plan['targets']['applicable'],1)

    def test_local_executor_prepares_confirms_and_starts_demo(self):
        directory,inp=self.scene(813)
        with mock.patch.dict(os.environ,{'SR_EXECUTOR':'local', 'SR_SLURM_FAKE':'0',
                                        'SR_DEMO_WORK_DIR':str(self.root/'demo')}):
            plan=svc.prepare_repair(self.store,session_id=self.session_id,
                sources=[{'path':str(inp),'name':directory.name}])
            self.assertEqual(plan['status'],'READY')
            self.assertTrue(plan['execution']['allowed'])
            svc.confirm_repair(self.store,plan['plan_id'],session_id=self.session_id)
            result=svc.start_repair(self.store,plan['plan_id'],session_id=self.session_id)
            self.assertTrue(result['goal']['goal_id'])

    def test_explicit_production_opt_in_marks_the_plan_executable(self):
        directory, inp = self.scene(816)
        self.save_mask(directory)
        # Prepare while the gate is closed: the persisted plan records the
        # refusal, which is what the plan card shows at creation time.
        plan = svc.prepare_repair(
            self.store, session_id=self.session_id, mode='production',
            sources=[{'path': str(inp), 'name': directory.name}], mask_policy="existing")
        self.assertEqual(plan['mode'], 'production')
        self.assertFalse(plan['execution']['allowed'])
        # Opening the switch re-probes the existing plan when the card reads
        # status; the operator does not have to prepare a second plan.
        with mock.patch.dict(os.environ, {'SR_BATCH_PRODUCTION': '1',
                                          'SR_SLURM_FAKE': '0'}):
            status = svc.get_repair_status(self.store, plan['plan_id'])
        self.assertTrue(status['plan']['execution']['allowed'],
                        status['plan']['execution'])
        self.assertIsNone(status['plan']['execution']['reason'])
        # The local executor is equally valid for production batch: no Slurm
        # installation is required, only a usable bash.
        with mock.patch.dict(os.environ, {'SR_BATCH_PRODUCTION': '1',
                                          'SR_EXECUTOR': 'local'}), \
             mock.patch('backend.services.local_exec.preflight',
                        return_value={'ok': True, 'reason': None}):
            local = svc.get_repair_status(self.store, plan['plan_id'])
        self.assertTrue(local['plan']['execution']['allowed'],
                        local['plan']['execution'])

    def test_agent_and_rest_default_to_real_repair_without_demo_fallback(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api import repair as repair_api
        directory, inp = self.scene(815)
        snapshot = {'version':1,'workspace':self.workspace((directory,inp))}
        registry = bind_registry(build_builtin_registry(), snapshot, store=self.store, session_id=self.session_id)
        with mock.patch('backend.services.demo_exec.submit', side_effect=AssertionError('No demo fallback')):
            prepared=registry.invoke('prepare_repair',{})
            self.assertTrue(prepared['ok'],prepared)
            self.assertEqual(prepared['data']['mode'],'production')
            self.assertFalse(prepared['data']['execution']['allowed'])
            self.assertFalse(registry.invoke('prepare_repair',{'mode':'demo'})['ok'])
            self.assertEqual(prepared['data']['status'], 'BLOCKED')
            with self.assertRaises(RepairPlanConflict):
                svc.confirm_repair(self.store,prepared['data']['plan_id'],session_id=self.session_id)
            denied=registry.invoke('start_repair',{'plan_id':prepared['data']['plan_id']})
            self.assertFalse(denied['ok'])
            self.assertEqual(denied.get('error_class'),'confirmation_required')
            old=svc.prepare_repair(self.store,session_id=self.session_id,mode='demo',sources=[{'path':str(inp),'name':directory.name}])
            refused=registry.invoke('start_repair',{'plan_id':old['plan_id']})
            self.assertFalse(refused['ok'])
            self.assertIn('历史演示',refused['error'])
        app=FastAPI();app.state.store=self.store;app.include_router(repair_api.router)
        with TestClient(app) as client:
            response=client.post('/api/repairs/prepare',json={'session_id':self.session_id,'sources':[{'path':str(inp),'name':directory.name}]})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['mode'],'production')
            self.assertEqual(response.json()['status'],'BLOCKED')

    @mock.patch('backend.services.batch_worker.ensure_execution_allowed')
    def test_agent_prepare_then_start_shares_the_plan_contract(self, execution_gate):
        # Test only plan/Goal creation; no worker, detector or SR is run.
        execution_gate.return_value = self.root / 'work'
        scene_dir, inp = self.scene(9)
        self.save_mask(scene_dir)
        snapshot = validate_snapshot({
            "version": 1,
            "captured_at": "send-time",
            "current": {"id": 1, "name": scene_dir.name,
                        "scene_id": paths.scene_id_abs(inp)},
            "selected_ids": [],
            "displayed": [],
            "workspace": {"version": 3, "items": [
                {"scene_id": paths.scene_id_abs(inp),
                 "name": scene_dir.name}], "total": 1},
        })
        registry = bind_registry(build_builtin_registry(), snapshot,
                                 store=self.store, session_id="s1")
        prepared = registry.invoke("prepare_repair", {"scope": "workspace", "mask_policy": "existing"})
        self.assertTrue(prepared["ok"], prepared)
        self.assertEqual(prepared['data']['mode'],'production')
        plan_id = prepared["data"]["plan_id"]
        before = registry.invoke("start_repair", {"plan_id": plan_id})
        self.assertFalse(before["ok"])
        self.assertEqual(before.get("error_class"), "confirmation_required")
        svc.confirm_repair(self.store, plan_id, session_id="s1")
        started = registry.invoke("start_repair", {"plan_id": plan_id})
        self.assertTrue(started["ok"], started)
        reused = registry.invoke("start_repair", {"plan_id": plan_id})
        self.assertTrue(reused["data"]["reused"])
        self.assertEqual(reused["data"]["goal_id"],
                         started["data"]["goal_id"])
        listed = registry.invoke("get_repair_workspace", {})
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["data"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
