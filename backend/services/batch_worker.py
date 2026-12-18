"""PR C: deterministic Batch Producer / Monitor.

One Batch Scheduler drives every Batch Goal.  Each pass is monitor-first and
admits at most one new producer step, which is what keeps N+1 progress possible
without a model, a budget or a second scheduler thread.

Execution isolation
-------------------
The scheduler thread never waits for detection or Mask IO.  Detection+Mask run
on a dedicated ``batch_io_executor``; the scheduler only polls finished futures
in later passes, re-validates the Item version and the Goal lease, and commits
the result itself.  A slow detector therefore cannot delay SR status queries.
The futures are in-process only; a ``DETECTING`` Item left by a restart is safe
to re-run because detection and Mask IO have no external side effect.

Pause / cancel
--------------
When a user pauses or cancels a Batch Goal, the Producer stops (no new
detection, no new SR submission).  The Monitor keeps running under a restricted
``claim_goal_monitor`` lease: already-accepted external jobs still converge, and
the Goal status is never rewritten.  This is deliberately in PR C rather than
PR E/F: without it, a paused batch would lose track of accepted jobs.

Submission identity
-------------------
``reserve_item_submission`` writes the same Tool Intent + ``sr_tasks`` ledger
that the generic tool boundary uses.  The intent key embeds the SR task
fingerprint, and the intent is committed *before* the external submit.  Recovery
always reconciles those records first; it never blindly resubmits.  An item
whose external outcome cannot be confirmed stays in reconciliation and keeps its
capacity slot reserved across restarts.

Event contract (stable for PR F)
--------------------------------
All state changes and their events share one Store transaction:

``item_state_changed``       item_id, item_version, attempt, from, to
``mask_ready``               item_id, path, sha256, width, height, spp,
                             foreground_pixels, provenance, contract_version,
                             coordinate_space, dtype, candidate_count,
                             builder_name, builder_version, detector_name,
                             detector_version, detection_contract_version,
                             overlay {path, sha256, width, height, scale}
``sr_submission_reserved``   item_id, intent_key, fingerprint, attempt
``sr_receipt_recorded``      item_id, job_id, fingerprint, status, recovered
``external_job_terminal``    item_id, job_id, state, exit_code, provenance
``item_verified``            item_id, ok, provenance, state, reasons
``batch_phase_changed``      status, phase, counts
``batch_control_changed``    status, monitoring_done, counts
``batch_report_updated``     full report object
``goal_verified``            batch verification + report (existing event)

``provenance`` is ``mock`` in demo mode and must never be read as a production
detector/verifier result.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from backend.services.async_work import run_sync
from backend.services.heavy_work import WorkCapacityError
import functools
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import time
import uuid

from backend.config import sr_runtime
from backend.pathguard import PathDeniedError, ensure_allowed, normalize_submit_path
from backend.services import (
    batch_contracts, batch_detector, batch_manifest, batch_mask, nosr_stage, preview_jpg)
from backend.services import run_sr as sr_service
from backend.services.goal_lease import (
    GoalLease, LeaseLost, current_lease, current_tool)

EVT_ITEM_STATE = "item_state_changed"
EVT_MASK_READY = "mask_ready"
EVT_SR_RESERVED = "sr_submission_reserved"
EVT_SR_RECEIPT = "sr_receipt_recorded"
EVT_JOB_TERMINAL = "external_job_terminal"
EVT_ITEM_VERIFIED = "item_verified"
EVT_BATCH_PHASE = "batch_phase_changed"
EVT_BATCH_REPORT = "batch_report_updated"
EVT_BATCH_CONTROL = "batch_control_changed"

CLAIMABLE = {"QUEUED", "RUNNING", "RETRY_WAIT", "WAITING_EXTERNAL", "VERIFYING"}
MONITORED = {"SUBMITTING", "WAITING_SR", "VERIFYING"}
PREPARING = {"OPENING", "DETECTING", "MASK_READY"}
CONVERGED = {"SUCCEEDED", "NO_ISSUE", "FAILED", "SKIPPED"}
PARKED = {"BLOCKED", "REVIEW_REJECTED"}
PRE_SUBMIT = {"PENDING", "RETRY_WAIT", "OPENING", "DETECTING", "MASK_READY"}

MAX_UNKNOWN_CHECKS = 3
MAX_DETECTION_ATTEMPTS = 3
# K4: a read-only status query gets the first attempt plus three retries
# (1s / 2s / 4s backoff); subsequent failures use slower probes.
MAX_MONITOR_QUERY_FAILURES = 4

# Verification layers (E3).  ``passed`` is the only state that can contribute
# to a success verdict; ``not_applicable`` records what this execution mode
# cannot prove, and ``unverified`` explicitly refuses a success verdict.
LAYER_PASSED = "passed"
LAYER_FAILED = "failed"
LAYER_SKIPPED = "skipped"
LAYER_NOT_APPLICABLE = "not_applicable"
LAYER_UNVERIFIED = "unverified"


class BatchConfigError(RuntimeError):
    """A frozen batch config is malformed; do not guess an execution limit."""


class BatchGateError(RuntimeError):
    """Demo/production isolation refused this execution path."""


class ItemBlocked(RuntimeError):
    """A deterministic item-level refusal that must not be retried blindly."""


# ---------------------------------------------------------------------------
# configuration and gates
# ---------------------------------------------------------------------------

def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def batch_config(manifest):
    """Read the frozen limits, with PR C defaults for keys PR B did not write.

    Values are validated as real ints (``bool`` is rejected) so a manifest
    cannot turn ``max_inflight_sr_jobs`` into a free-form value.
    """
    raw = manifest.get("config") or {}
    if not isinstance(raw, dict):
        raise BatchConfigError("manifest config 必须是对象")

    def integer(name, default, low, high):
        value = raw.get(name, default)
        if type(value) is not int or not low <= value <= high:
            raise BatchConfigError(
                f"{name} 必须是 {low}..{high} 的整数：{value!r}")
        return value

    def seconds(name, default):
        value = raw.get(name, default)
        if type(value) is bool or not isinstance(value, (int, float)):
            raise BatchConfigError(f"{name} 必须是正数：{value!r}")
        value = float(value)
        if value <= 0:
            raise BatchConfigError(f"{name} 必须是正数：{value!r}")
        return value

    # ``max_attempts_per_item`` is frozen for PR D/F; PR C physically submits
    # an item at most once and a failed verification is final for this item.
    io_timeout = _env_float("SR_BATCH_IO_TIMEOUT_SEC", 30.0)
    # A short generic I/O deadline must not truncate whole-scene detection.
    detection_timeout = (_env_float("SR_BATCH_DETECTION_TIMEOUT_SEC", max(120.0, io_timeout))
                         if manifest.get("mode") == "production" else io_timeout)
    return {
        "max_inflight_sr_jobs": integer("max_inflight_sr_jobs", 1, 1, 64),
        "max_prepared_items": integer("max_prepared_items", 1, 1, 64),
        "detection_concurrency": integer("detection_concurrency", 1, 1, 16),
        "max_attempts_per_item": integer("max_attempts_per_item", 1, 1, 10),
        "monitor_poll_interval": seconds(
            "monitor_poll_interval",
            _env_float("SR_BATCH_MONITOR_POLL_SEC", 5.0)),
        "io_queue_timeout_sec": seconds("io_queue_timeout_sec", 300.0),
        "detection_timeout_sec": seconds(
            "detection_timeout_sec", detection_timeout),
        "submit_prepare_timeout_sec": seconds("detection_timeout_sec", io_timeout),
    }


def _work_dir_env() -> str:
    """Explicit batch work directory, new name first, legacy second.

    ``SR_WORK_DIR`` is executor-neutral; ``SR_SLURM_WORK_DIR`` remains valid
    so existing units/drop-ins do not need to change.  An empty new value does
    not shadow a legacy one.
    """
    return ((os.environ.get("SR_WORK_DIR") or "").strip()
            or (os.environ.get("SR_SLURM_WORK_DIR") or "").strip())


def ensure_execution_allowed(mode):
    """Refuse to mix demo and production execution paths.

    Local deployments use the independent durable demo executor; no real
    child process is started. The explicit legacy Slurm Fake configuration
    remains supported for existing demo fixtures.

    Production batch execution is unlocked only by an explicit operator
    opt-in (``SR_BATCH_PRODUCTION=1``) recorded after the intranet
    single-scene SR acceptance. It follows the configured executor: Slurm
    must be real (never the Fake scheduler), and the local executor must have
    a usable bash. The switch is checked on every submit, so a deployment
    that has not opted in keeps refusing production plans instead of silently
    running real jobs.
    """
    runtime = sr_runtime()
    if mode == "production":
        if os.environ.get("SR_BATCH_PRODUCTION") != "1":
            raise BatchGateError(
                "production batch execution is not enabled yet "
                "(set SR_BATCH_PRODUCTION=1 after intranet single-scene "
                "SR acceptance)")
        if runtime.executor == "slurm":
            if runtime.fake:
                raise BatchGateError(
                    "production batch cannot run with SR_SLURM_FAKE=1")
        elif runtime.executor == "local":
            from backend.services import local_exec
            preflight = local_exec.preflight()
            if not preflight["ok"]:
                raise BatchGateError(preflight["reason"])
        else:
            raise BatchGateError(
                "production batch requires SR_EXECUTOR=slurm or local, "
                f"got {runtime.executor!r}")
        raw = _work_dir_env()
        if not raw:
            raise BatchGateError(
                "production batch requires an explicit SR_WORK_DIR "
                "(or legacy SR_SLURM_WORK_DIR)")
        root = Path(raw).resolve()
        if not root.is_dir() or not os.access(root, os.W_OK):
            raise BatchGateError(
                f"SR_WORK_DIR is not a writable directory: {root}")
        return root
    if mode != "demo":
        raise BatchGateError(f"unsupported batch mode: {mode!r}")
    if runtime.executor == "local":
        from backend.services import demo_exec
        try:
            return demo_exec.work_root()
        except (OSError, ValueError) as exc:
            raise BatchGateError(str(exc)) from exc
    if runtime.executor != "slurm":
        raise BatchGateError(
            f"demo batch requires SR_EXECUTOR=slurm, got {runtime.executor!r}")
    if not runtime.fake:
        raise BatchGateError("demo batch requires SR_SLURM_FAKE=1")
    raw = _work_dir_env()
    if not raw:
        raise BatchGateError(
            "demo batch requires an explicit SR_WORK_DIR "
            "(or legacy SR_SLURM_WORK_DIR)")
    root = Path(raw).resolve()
    if not root.is_dir() or not os.access(root, os.W_OK):
        raise BatchGateError(f"SR_WORK_DIR is not a writable directory: {root}")
    if "DiskArray" in root.parts:
        raise BatchGateError(
            "demo batch work directory must not be the production array")
    return root


def _check_submit_receipt(result, work_root):
    script = Path(str(result.get("batch_script") or "")).resolve()
    if not (script == work_root or work_root in script.parents):
        raise BatchGateError(
            f"submit escaped the demo work directory: {script}")
    if result.get("job_id") in (None, ""):
        raise BatchGateError("submit returned no job id")


# ---------------------------------------------------------------------------
# deterministic item pipeline
# ---------------------------------------------------------------------------

def _item_attempt(item):
    return int((item.get("checkpoint") or {}).get("attempt") or 0)


def _io_key(goal_id, item):
    return f"{goal_id}:{item['item_id']}:{item['version']}"


def _detection_provenance_gate(detection, mode):
    """Keep MockDetector results out of production.

    The detector contract already carries ``provenance``; this gate is the
    worker-side check so a patched/future detector cannot claim a real result by
    flipping one field.  Demo may exercise the real, deterministic TIFF
    detector (there is no GPU or external side effect); it still records the
    truthful provenance, so a demo result is never reported as production.
    A mismatch is a deterministic configuration error, not a transient IO
    failure.
    """
    provenance = detection.get("provenance")
    if provenance not in ("mock", "real"):
        raise batch_detector.DetectionError(
            f"未知检测 provenance：{provenance!r}")
    if mode == "production" and provenance == "mock":
        raise batch_detector.DetectionError(
            "production 批次拒绝 MockDetector 结果")
    if mode == "production":
        accounting=detection.get("candidate_accounting") or {}
        strategy_skipped=accounting.get("strategy_skipped",0)
        if (detection.get("detector_name")!="shared-difference" or detection.get("analysis",{}).get("source") not in {"real-dn-grid", "workbench-ssim.v1"}
            or any(isinstance(accounting.get(k),bool) or not isinstance(accounting.get(k),int) or accounting[k]<0 for k in ("total","processed","unprocessed"))
            or isinstance(strategy_skipped,bool) or not isinstance(strategy_skipped,int) or strategy_skipped<0
            or accounting["processed"]+accounting["unprocessed"]+strategy_skipped!=accounting["total"]
            or accounting["processed"]!=len(detection.get("candidates",[]))):
            raise batch_detector.DetectionError("生产批次要求共享差异核心及完整的候选处理统计")


def _detection_job(snapshot):
    if "opening" in snapshot:
        _open_item(snapshot["opening"])
    target = dict(snapshot["target_image"])
    mode = snapshot.get("mode") or "demo"
    if mode == "production":
        target["detection_config"] = {**snapshot.get("detection_config",{}), "mode":"diff",
                                      "execution_mode":"production", "_io_timing": snapshot.get("_io_timing"),
                                      "_execution_seconds": snapshot.get("detection_timeout_sec", 120)}
    elif snapshot.get("detection_config"):
        target["detection_config"] = {**snapshot["detection_config"], "execution_mode":mode}
    # Keep the single positional argument: existing tests patch ``detect`` with
    # a one-argument wrapper, and the real detector reads the frozen reference
    # from ``target_image["reference_image"]``.
    detection = batch_detector.detect(target)
    _detection_provenance_gate(detection, mode)
    candidates = detection.get("candidates") or []
    if (detection.get("candidate_accounting") or {}).get("unprocessed"):
        return {"detection":detection,"mask":None,"incomplete":True}
    if not candidates:
        return {"detection": detection, "mask": None}
    if snapshot.get("detect_only"):
        return {"detection": detection, "mask_pending": True}
    return _mask_job({**snapshot, "detection": detection})


def _mask_job(snapshot):
    detection = snapshot["detection"]
    target = snapshot["target_image"]
    mode = snapshot.get("mode") or "demo"
    mask_path = snapshot.get("mask_path")
    if snapshot.get("candidate_root"):
        mask_path = str(Path(snapshot["candidate_root"]) / batch_mask.candidate_digest(detection) / "mask.tif")
    mask = batch_mask.build_mask_result(
        detection,
        target,
        {
            "path": mask_path,
            "execution_mode": mode,
            "rows_per_strip": snapshot.get("rows_per_strip"),
            "overlay_max_edge": snapshot.get("overlay_max_edge"),
        },
    )
    return {"detection": detection, "mask": mask}


def _ensure_io_executor(state):
    executor = getattr(state, "batch_io_executor", None)
    if executor is None:
        executor = ThreadPoolExecutor(
            max_workers=max(2, int(os.environ.get("SR_BATCH_IO_WORKERS", "2"))),
            thread_name_prefix="batch-io")
        state.batch_io_executor = executor
    if not hasattr(state, "batch_io_jobs"):
        state.batch_io_jobs = {}
    if not hasattr(state, "batch_submit_jobs"):
        state.batch_submit_jobs = {}
    return executor


def _mask_path(goal_id, item_id, detection_round):
    root = batch_manifest.artifact_root() / "work" / goal_id / item_id
    return root / f"detect-{int(detection_round)}" / "mask.tif"


def _open_item(snapshot):
    """Validate the frozen inputs immediately before detection.

    Reading the TIFF header is small IO; the expensive decode happens on the
    IO executor.  Any drift between the frozen revision and the file now on
    disk blocks the item instead of silently repairing a different image.
    """
    target = snapshot["target_image"]
    reference = snapshot["reference_image"]
    path = Path(target["path"])
    try:
        ensure_allowed(path, kind="file")
    except PathDeniedError as exc:
        raise ItemBlocked(f"PAN 不在允许的盘阵前缀内：{exc}") from exc
    if not path.is_file():
        raise FileNotFoundError(f"PAN 文件不存在：{path}")
    revision = preview_jpg.source_revision(path)
    if target.get("revision") and revision != target["revision"]:
        raise ItemBlocked("PAN 输入修订已变化，拒绝按冻结清单继续")
    info = preview_jpg.probe_tiff(path)
    for key, frozen in (("W", "width"), ("H", "height"), ("bits", "bits"),
                        ("spp", "spp"), ("compression", "compression"),
                        ("sample_format", "sample_format")):
        if key in info and target.get(frozen) is not None:
            if info[key] != target[frozen]:
                raise ItemBlocked(
                    f"PAN {key}={info[key]!r} 与冻结值 {target[frozen]!r} 不一致")
    ref_path = Path(reference["path"])
    try:
        ensure_allowed(ref_path, kind="file")
    except PathDeniedError as exc:
        raise ItemBlocked(f"NOSR 不在允许的盘阵前缀内：{exc}") from exc
    if not ref_path.is_file():
        raise FileNotFoundError(f"NOSR 文件不存在：{ref_path}")
    if (reference.get("revision")
            and preview_jpg.source_revision(ref_path) != reference["revision"]):
        raise ItemBlocked("NOSR 输入修订已变化，拒绝按冻结清单继续")
    scene = Path(snapshot["scene_ref"])
    for backup in _backup_paths(scene, target.get("path")):
        if backup.exists():
            raise ItemBlocked(f"已存在 PAN 备份，拒绝重复修复：{backup.name}")
    return info


def _submit_io(executor, fn, snapshot, queue_timeout=300):
    timing = {"queued_at": time.monotonic(), "started_at": None, "finished_at": None}
    def execute():
        # Revalidate at dispatch as well as in the collector. A slot can free
        # between polling ticks after the queue deadline has already expired.
        if time.monotonic() - timing["queued_at"] > queue_timeout:
            raise WorkCapacityError("后台任务排队已过期，请稍后重试")
        timing["started_at"] = time.monotonic()
        try:
            if fn is _detection_job:
                return fn({**snapshot, "_io_timing": timing})
            return fn(snapshot)
        finally:
            timing["finished_at"] = time.monotonic()
    return executor.submit(execute), timing


def _io_elapsed(timing):
    # The worker publishes both values together, including while a TIFF is being read.
    prepared, since = timing.get("preview", (0.0, None))
    end = timing["finished_at"] or time.monotonic()
    if since is not None:
        prepared += end - since
    return prepared, end - timing["started_at"] - prepared


def _io_timeout(record, cfg, *, submission=False):
    limit = cfg.get("submit_prepare_timeout_sec", cfg["detection_timeout_sec"]) if submission else cfg["detection_timeout_sec"]
    timing = record.get("timing")
    if timing is None:  # Compatibility with an existing process/test record.
        return "running" if time.monotonic() - record["started"] > limit else None
    started = timing["started_at"]
    if started is None:
        return "queued" if time.monotonic() - timing["queued_at"] > cfg.get("io_queue_timeout_sec", 300) else None
    prepared, execution = _io_elapsed(timing)
    if prepared > limit:
        return "preview"
    return "running" if execution > limit else None


def _defer_io_capacity(state, goal, item, lease, reason):
    cp = dict(item["checkpoint"])
    waits = int(cp.get("io_capacity_waits") or 0) + 1
    cp["recovery_code"] = "io_capacity"
    cp["io_capacity_waits"] = waits
    cp["last_io_capacity_error"] = reason
    # Keep DETECTING/MASK_READY and frozen quality facts. Admission is not an
    # algorithm failure and consumes neither detection nor preparation attempts.
    state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status=item["status"], lease_token=lease.token, checkpoint=cp,
        next_wake_at=time.time() + min(30, 2 ** min(waits, 5)))
    return False


def _start_detection(state, goal, item, lease, cfg, *, build_mask=False):
    """Record the active action and hand bounded work to the IO executor."""
    cp = dict(item["checkpoint"])
    cp.pop("recovery_code", None)
    cp["phase"] = "DETECTING"
    # A restart replays a DETECTING item with the same round: detection is
    # read-only, and ``build_mask_result`` validates/reuses an already
    # published bundle for that round instead of orphaning it.  A semantic
    # retry (OPENING after RETRY_WAIT) gets a fresh round.
    round_no = int(cp.get("detection_round") or 0)
    if item["status"] != "DETECTING" or round_no <= 0:
        round_no += 1
    cp["detection_round"] = round_no
    if build_mask:
        cp["phase"] = "BUILDING_MASK"
    updated = state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"],
        expected_version=item["version"], status="DETECTING", error=None,
        lease_token=lease.token, checkpoint=cp, next_wake_at=time.time())
    if not updated:
        return False
    target = dict(cp.get("target_image") or {})
    target["item_id"] = item["item_id"]
    target["reference_image"] = cp.get("reference_image")
    item_config = cp.get("config") or {}
    snapshot = {
        "goal_id": goal["goal_id"],
        "item_id": item["item_id"],
        "version": updated["version"],
        "attempt": int(cp.get("attempt") or 0),
        "scene_ref": cp.get("scene_ref"),
        "target_image": target,
        "reference_image": cp.get("reference_image"),
        "mask_path": _mask_path(goal["goal_id"], item["item_id"], round_no).as_posix(),
        # The mode is frozen on the Goal checkpoint at import time; a resumed
        # item must not silently switch between demo and production.
        "mode": (goal.get("checkpoint") or {}).get("mode") or "demo",
        "rows_per_strip": item_config.get("mask_rows_per_strip"),
        "overlay_max_edge": item_config.get("mask_overlay_max_edge"),
        "detection_config": item_config.get("detection") or {},
        "detection_timeout_sec": cfg["detection_timeout_sec"],
        "detect_only": (goal.get("execution_owner") == "local_agent"
                        or (goal.get("checkpoint") or {}).get("mode") == "production"),
    }
    if build_mask:
        snapshot["detection"] = cp["detection"]
    executor = _ensure_io_executor(state)
    try:
        if not build_mask:
            snapshot["opening"] = cp
        work = _mask_job if build_mask else _detection_job
        future, timing = _submit_io(executor, work, snapshot, cfg.get("io_queue_timeout_sec", 300))
    except WorkCapacityError as exc:
        return _defer_io_capacity(state, goal, updated, lease, str(exc))
    except Exception as exc:  # executor shutdown is a worker bug, not an item fact
        _retry_detection(state, goal, updated, lease, cfg,
                         f"检测任务启动失败：{type(exc).__name__}: {exc}")
        return False
    state.batch_io_jobs[_io_key(goal["goal_id"], updated)] = {
        "future": future,
        "timing": timing,
        "started": time.monotonic(),
        "goal_id": goal["goal_id"],
        "item_id": item["item_id"],
        "version": updated["version"],
        "attempt": snapshot["attempt"],
    }
    return True


def _retry_detection(state, goal, item, lease, cfg, reason, category="detection"):
    cp = dict(item["checkpoint"])
    failures = int(cp.get("detection_failures") or 0) + 1
    cp["recovery_code"] = category
    cp["detection_failures"] = failures
    cp["last_detection_error"] = reason
    if failures >= MAX_DETECTION_ATTEMPTS:
        return state.store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"],
            expected_version=item["version"], status="FAILED",
            lease_token=lease.token, checkpoint=cp,
            error=reason, capacity_reserved=0)
    delay = 2 ** (failures - 1)
    return state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"],
        expected_version=item["version"], status="RETRY_WAIT",
        lease_token=lease.token, checkpoint=cp, error=reason,
        next_wake_at=time.time() + delay)


def _collect_detections(state, goal, lease, cfg, *, allow_write=True):
    """Commit finished IO futures. Never waits; stale results are discarded."""
    jobs = getattr(state, "batch_io_jobs", None) or {}
    gid = goal["goal_id"]
    for key, record in list(jobs.items()):
        if record["goal_id"] != gid:
            continue
        future = record["future"]
        item = state.store.get_goal_item(gid, record["item_id"])
        if (not item or item["version"] != record["version"]
                or item["status"] != "DETECTING"):
            jobs.pop(key, None)
            future.cancel()  # Removes queued work; running work retains its slot.
            continue
        timeout = _io_timeout(record, cfg)
        if not future.done():
            if timeout == "queued" and future.cancel():
                jobs.pop(key, None)
                if allow_write:
                    _defer_io_capacity(state, goal, item, lease, "检测排队超时")
            elif timeout in ("running", "preview"):
                # Native work cannot be killed. Retain this record until it
                # exits, so an execution timeout never launches another copy.
                record["timed_out"] = timeout
            continue
        jobs.pop(key, None)
        if not allow_write:
            continue
        if future.cancelled():
            _defer_io_capacity(state, goal, item, lease, "检测排队已取消")
            continue
        error = future.exception()
        if isinstance(error, WorkCapacityError):
            _defer_io_capacity(state, goal, item, lease, str(error))
            continue
        if record.get("timed_out") or timeout in ("running", "preview"):
            operation = "生成掩码" if item["checkpoint"].get("phase") == "BUILDING_MASK" else "检测"
            timing = record.get("timing")
            prepared, elapsed = _io_elapsed(timing) if timing else (0, time.monotonic() - record["started"])
            if (record.get("timed_out") or timeout) == "preview":
                operation, elapsed = "检测预览准备", prepared
            detail = ""
            if timing and timing.get("phases_ms"):
                preview_timeout = (record.get("timed_out") or timeout) == "preview"
                stages = [(ms, name) for name, ms in timing["phases_ms"]
                          if name.startswith("preview_prepare_") == preview_timeout]
                if stages:
                    ms, name = max(stages)
                    detail = f"，记录中最慢阶段 {name} {ms / 1000:.1f} 秒"
            _retry_detection(state, goal, item, lease, cfg,
                             f"{operation}超时（执行超过 {cfg['detection_timeout_sec']:g} 秒，实际 {elapsed:.1f} 秒{detail}）",
                             "execution_timeout")
            continue
        if isinstance(error, ItemBlocked):
            _block_item(state, goal, item, lease, str(error), blocker_code="input_contract")
            continue
        if error is not None:
            category = "input_io" if isinstance(error, OSError) else (
                "mask" if item["checkpoint"].get("phase") == "BUILDING_MASK" else "detection")
            _retry_detection(state, goal, item, lease, cfg,
                             f"检测/掩码失败：{type(error).__name__}: {error}", category)
            continue
        payload = future.result()
        detection = payload["detection"]
        cp = dict(item["checkpoint"])
        cp["detection"] = detection
        if payload.get("incomplete"):
            accounting = detection["candidate_accounting"]
            remaining = accounting["unprocessed"]
            rejected = len(accounting.get("rejected") or [])
            detail = []
            if accounting.get("budget_exhausted") and remaining > rejected:
                projection = accounting.get("projection_unfinished", 0)
                overflow = accounting.get("over_region_limit", 0)
                fit = remaining - rejected - projection - overflow
                if overflow:
                    detail.append(f"{overflow} 个超出候选处理上限 {accounting['region_budget']}")
                if fit:
                    detail.append(f"{fit} 个多边形拟合未完成")
                if projection:
                    detail.append(f"{projection} 个源图投影校验未完成")
            if rejected:
                reasons = {
                    "adaptive_enclosure_failed": "分析网格无法拟合",
                    "source_projection_empty": "源像素无有效投影",
                    "source_projection_degenerate": "投影后多边形退化",
                    "source_projection_coverage": "投影未覆盖全部候选像素",
                    "source_export_raster_conflict": "源像素栅格化结果不一致",
                    "source_export_budget": "源像素范围超出校验预算",
                }
                failures = Counter(reasons.get(row.get("reason"), "覆盖或源像素几何校验失败")
                                   for row in accounting["rejected"])
                detail.extend(f"{count} 个{message}" for message, count in failures.items())
            reason = f"差异候选有 {remaining} 个未处理"
            if not detection.get("candidates") and any(
                    row.get("reason") == "source_export_budget" for row in accounting.get("rejected", [])):
                reason = "检测到差异，本景未生成可验证掩码"
            if detail:
                reason += "（" + "，".join(detail) + "）"
            cp["phase"]="BLOCKED"
            state.store.transition_goal_item(gid,step_id=item["step_id"],expected_version=item["version"],
                status="BLOCKED",lease_token=lease.token,checkpoint=cp,capacity_reserved=0,
                error=reason + "，未提交本景掩码。")
            continue
        if detection.get("requires_geometry_review") and cp.get("auto_approve_mask") is not True:
            cp["review_required"]=True
        if not detection.get("candidates"):
            _finish_no_candidates(state, goal, item, lease, cp)
            continue
        routes = (detection.get("candidate_accounting") or {}).get("draw_routes")
        route_event = {"draw_routes": routes} if routes else {}
        if payload.get("mask_pending"):
            cp["phase"] = "MASK_PENDING"
            state.store.transition_goal_item(
                gid, step_id=item["step_id"], expected_version=item["version"],
                status="DETECTING", lease_token=lease.token, checkpoint=cp,
                next_wake_at=time.time(), extra_events=[("repair_detection_ready", {
                    "item_id": item["item_id"], "candidate_count": len(detection["candidates"]), **route_event,
                })])
            continue
        mask = payload["mask"]
        cp["mask"] = mask
        cp["phase"] = "MASK_READY"
        payload_event = {
            **route_event,
            "item_id": item["item_id"], "path": mask["path"],
            "sha256": mask["sha256"], "width": mask["width"],
            "height": mask["height"], "spp": mask["spp"],
            "foreground_pixels": mask["foreground_pixels"],
            "provenance": mask.get("provenance"),
            "contract_version": mask.get("contract_version"),
            "coordinate_space": mask.get("coordinate_space"),
            "dtype": mask.get("dtype"),
            "candidate_count": mask.get("candidate_count"),
            "builder_name": mask.get("builder_name"),
            "builder_version": mask.get("builder_version"),
            "detector_name": mask.get("detector_name"),
            "detector_version": mask.get("detector_version"),
            "detection_contract_version": mask.get(
                "detection_contract_version"),
            "overlay": mask.get("overlay"),
        }
        state.store.transition_goal_item(
            gid, step_id=item["step_id"], expected_version=item["version"],
            status="MASK_READY", lease_token=lease.token, checkpoint=cp,
            next_wake_at=time.time(),
            extra_events=[(EVT_MASK_READY, payload_event)])
    return None


def _finish_no_candidates(state, goal, item, lease, cp):
    detection = cp["detection"]
    if detection.get("analysis", {}).get("calibrationStatus") == "experimental-unvalidated":
        from backend.services import batch_quality

        try:
            batch_quality.enqueue_no_candidates(state.store, goal, {**item, "checkpoint": cp}, lease)
        except (ValueError, OSError, KeyError) as exc:
            _block_item(state, goal, item, lease, "无候选人工审核建立失败：" + str(exc))
        return
    cp["phase"] = "NO_ISSUE"
    provenance = detection.get("provenance")
    state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status="NO_ISSUE", lease_token=lease.token, checkpoint=cp,
        verification={"ok": True, "provenance": provenance, "reason": "no_candidate"},
        capacity_reserved=0,
        extra_events=[(EVT_ITEM_VERIFIED, {"item_id": item["item_id"], "ok": True,
                                          "provenance": provenance, "state": "NO_ISSUE"})])


def _advance_open(state, goal, item, lease, cfg):
    cp = dict(item["checkpoint"])
    if not (cp.get("land_constraint") and not (cp.get("detection") or {}).get("candidates")):
        return _start_detection(state, goal, item, lease, cfg)
    try:
        _open_item(cp)
    except OSError as exc:
        return _retry_detection(state, goal, item, lease, cfg, str(exc), "input_io")
    except (ItemBlocked, ValueError) as exc:
        cp["phase"] = "BLOCKED"
        state.store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"],
            expected_version=item["version"], status="BLOCKED",
            lease_token=lease.token, checkpoint=cp, error=str(exc),
            capacity_reserved=0)
        return False
    _finish_no_candidates(state, goal, item, lease, cp)
    return True


def _review_allows_submit(item):
    cp = item.get("checkpoint") or {}
    if not cp.get("review_required"):
        return True
    review = cp.get("review") or {}
    sha = (cp.get("mask") or {}).get("sha256")
    return bool(sha and review.get("decision") == "approve"
                and review.get("mask_sha256") == sha)


def _preparing_count(items):
    # Human review can wait independently of the next scene's preparation.
    return sum(1 for item in items if item["status"] in PREPARING
               and item["checkpoint"].get("phase") != "WAITING_RESOURCE"
               and (item["status"] != "MASK_READY" or _review_allows_submit(item)))


def _sync_nosr_stage(state, goal, lease, *, produce):
    """One copy in flight per scheduler; mask work uses its own executor."""
    gid = goal["goal_id"]
    store = state.store
    active = getattr(state, "nosr_copy", None)
    if active and active[0] == gid and goal["status"] == "CANCELLED":
        active[4].set()
    if active and active[0] == gid and active[3].done():
        _, item_id, _, future, _ = active
        state.nosr_copy = active = None
        item = store.get_goal_item(gid, item_id)
        if item and item["status"] in {"DETECTING", "MASK_READY"} and goal["status"] != "CANCELLED":
            try:
                future.result()
            except Exception as exc:
                _block_item(state, goal, item, lease, f"NOSR 预复制失败：{exc}")
    waiting = set()
    for item in store.list_goal_items(gid):
        cp = item["checkpoint"]
        ref = cp.get("reference_image") or {}
        if not all(ref.get(key) for key in ("path", "image_key", "revision")):
            continue
        folder = nosr_stage.directory(gid, item)
        if item["status"] in CONVERGED | PARKED | {"AWAITING_REVIEW"} and not item.get("capacity_reserved"):
            if not active or active[2] != folder:
                try:
                    nosr_stage.discard(folder)
                except OSError:
                    logging.getLogger(__name__).warning("暂存 NOSR 清理失败", exc_info=True)
            continue
        if cp.get("phase") == "WAITING_RESOURCE":
            continue
        if cp.get("review_required") and not _review_allows_submit(item):
            continue
        if not produce or not (item["status"] == "MASK_READY" or (
                item["status"] == "DETECTING" and cp.get("phase") in {"MASK_PENDING", "BUILDING_MASK"})):
            continue
        try:
            if nosr_stage.ready(folder, ref):
                continue
        except (OSError, ValueError, KeyError) as exc:
            _block_item(state, goal, item, lease, f"NOSR 暂存验证失败：{exc}")
            waiting.add(item["item_id"])
            continue
        waiting.add(item["item_id"])
        if active is None:
            executor = getattr(state, "nosr_copy_executor", None)
            if executor is None:
                executor = state.nosr_copy_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nosr-copy")
            stopped = Event()
            active = (gid, item["item_id"], folder, executor.submit(nosr_stage.stage, folder, ref, stopped), stopped)
            state.nosr_copy = active
    return waiting


def _produce_one(state, goal, lease, cfg, choose=None, waiting_nosr=()):
    """Advance at most one Item. Returns True when a producer step happened."""
    store = state.store
    gid = goal["goal_id"]
    items = store.list_goal_items(gid)
    now = time.time()

    prepared = _collect_submit_preparation(state, goal, lease, cfg)
    if prepared is not None:
        return prepared

    opening = next((i for i in items if i["status"] == "OPENING"), None)
    if opening:
        return _advance_open(state, goal, opening, lease, cfg)

    jobs = getattr(state, "batch_io_jobs", None) or {}
    pending_jobs = sum(r["goal_id"] == gid for r in jobs.values())
    orphan = next(
        (i for i in items if i["status"] == "DETECTING"
         and i["checkpoint"].get("phase") != "MASK_PENDING"
         and _io_key(gid, i) not in jobs
         and (i["next_wake_at"] is None or i["next_wake_at"] <= now)), None)
    if orphan and pending_jobs < cfg["detection_concurrency"]:
        # Read-only detection is safe to replay after a restart.
        return _start_detection(state, goal, orphan, lease, cfg,
                                build_mask=orphan["checkpoint"].get("phase") == "BUILDING_MASK")

    capacity_full = (store.count_reserved_slots(gid)
                     >= cfg["max_inflight_sr_jobs"])
    preparing = getattr(state, "batch_submit_jobs", {})
    ready = [
        i for i in items if i["status"] == "MASK_READY" and _review_allows_submit(i)
        and i["checkpoint"].get("phase") != "WAITING_RESOURCE"
        and i["item_id"] not in waiting_nosr
        and _submit_prepare_key(gid, i) not in preparing
        and (i["next_wake_at"] is None or i["next_wake_at"] <= now)
    ] if not capacity_full else []
    if choose is None and ready:
        return _start_submit_preparation(state, goal, ready[0], lease, cfg)
    if choose is None and pending_jobs < cfg["detection_concurrency"]:
        mask_pending = next((i for i in items if i["status"] == "DETECTING"
                             and i["checkpoint"].get("phase") == "MASK_PENDING"
                             and (i["next_wake_at"] is None or i["next_wake_at"] <= now)), None)
        if mask_pending:
            return _start_detection(state, goal, mask_pending, lease, cfg, build_mask=True)

    prepared = _preparing_count(items)
    pending = [
        i for i in items if i["status"] in {"PENDING", "RETRY_WAIT"}
        and (i["next_wake_at"] is None or i["next_wake_at"] <= now)
    ] if (prepared < cfg["max_prepared_items"]
          and pending_jobs < cfg["detection_concurrency"]) else []
    if choose is not None:
        recheck = [i for i in items if i["status"] == "VERIFYING"
                   and (i["next_wake_at"] is None or i["next_wake_at"] <= now)]
        if recheck:
            oldest = min(recheck, key=lambda i: i["updated_at"])
            effect = oldest["checkpoint"].get("effect_review") or {}
            action = ("assess_repair_effect" if effect.get("status") in {"output_verified", "assessing"}
                      else "verify_repair_output")
            choices = [(oldest, action)]
        else:
            choices = [(i, "submit_repair_item") for i in ready]
            choices += [(i, "build_repair_mask") for i in items
                        if pending_jobs < cfg["detection_concurrency"]
                        and i["status"] == "DETECTING" and i["checkpoint"].get("phase") == "MASK_PENDING"
                        and (i["next_wake_at"] is None or i["next_wake_at"] <= now)]
            choices += [(i, "detect_repair_item") for i in pending]
        selected = choose(state, goal, lease, choices) if choices else None
        if selected is None:
            return False
        candidate, action = selected
        if action == "submit_repair_item":
            return _start_submit_preparation(state, goal, candidate, lease, cfg)
        if action == "build_repair_mask":
            return _start_detection(state, goal, candidate, lease, cfg, build_mask=True)
        if action == "verify_repair_output":
            return bool(_verify_item(
                state, goal, candidate, lease, cfg, goal["checkpoint"].get("mode", "demo"),
                defer_effect=True))
        if action == "assess_repair_effect":
            return bool(_assess_item(state, goal, candidate, lease))
    elif pending:
        candidate = pending[0]
    else:
        return False
    cp = dict(candidate["checkpoint"])
    cp["phase"] = "OPENING"
    updated = store.transition_goal_item(
        gid, step_id=candidate["step_id"],
        expected_version=candidate["version"], status="OPENING",
        lease_token=lease.token, checkpoint=cp, next_wake_at=now)
    if not updated:
        return False
    return _advance_open(state, goal, updated, lease, cfg)


def _submit_prepare_key(goal_id, item):
    return f"prepare:{goal_id}:{item['item_id']}:{item['version']}"


def _file_identity(path):
    """Path + size + mtime_ns + revision of one frozen submission input."""
    if not path:
        raise ItemBlocked("提交前复核缺少输入文件路径")
    stat = os.stat(path)
    return {
        "path": Path(path).as_posix(),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "revision": preview_jpg.source_revision(path),
    }


def _backup_paths(scene, target_path=None):
    """Repair backups for this scene — fixed PAN names plus the current body's.

    RC scenes back up ``PAN.tif`` as ``PAN_old_latest.tif``; SC scenes back up
    ``<目录名>.tif`` as ``<目录名>_old_latest.tif``.  Either presence must block
    a repeated repair before detection/submission.
    """
    stems = {"PAN", Path(target_path).stem if target_path else "PAN"}
    return [scene / f"{stem}{tail}"
            for stem in sorted(stems) for tail in ("_old_latest.tif", "_old_2.tif")]


def _backup_names(scene_ref, target_path=None):
    """Names of PAN backups that must still be absent at the commit boundary."""
    if not scene_ref:
        raise ItemBlocked("提交前复核缺少场景目录")
    return sorted(
        backup.name
        for backup in _backup_paths(Path(scene_ref), target_path)
        if backup.exists())


_INPUT_LABELS = {
    "pan": "PAN", "nosr": "NOSR", "mask": "掩码", "backups": "PAN 备份",
    "land": "MSS 陆地约束",
}


def _input_identities(cp):
    """Capture every input that the submit boundary verified.

    The Mask identity alone is not enough: PAN/NOSR can be replaced, or a PAN
    backup can appear, while the async preparation result waits for the commit
    step.  The commit re-stats all of them before reserving capacity.
    """
    target = cp.get("target_image") or {}
    reference = cp.get("reference_image") or {}
    mask = cp.get("mask") or {}
    inputs = {
        "pan": _file_identity(target.get("path")),
        "nosr": _file_identity(reference.get("path")),
        "mask": _file_identity(mask.get("path")),
        "backups": _backup_names(cp.get("scene_ref"), target.get("path")),
    }
    if cp.get("land_constraint"):
        from backend.services import mss_land, mss_water, repair_land

        try:
            inputs["land"] = {
                "revision": mss_land.preflight(Path(target["path"]))["revision"],
                "pan_metadata": repair_land.file_revision(cp["land_pan_metadata"]["path"]),
            }
        except (ValueError, PathDeniedError, mss_water.WaterUnavailable) as exc:
            raise ItemBlocked(f"MSS 陆地约束不可用：{exc}") from exc
    return inputs


def _capture_identities(cp):
    """``_input_identities`` with IO errors turned into a blocking item fact."""
    try:
        return _input_identities(cp)
    except OSError as exc:
        raise ItemBlocked(
            f"提交前读取输入身份失败：{type(exc).__name__}: {exc}") from exc


def _changed_inputs(before, after):
    """Labels of inputs whose captured identity differs between two reads."""
    return [
        label for key, label in _INPUT_LABELS.items()
        if (before or {}).get(key) != (after or {}).get(key)
    ]


def _prepare_submission(snapshot):
    """Read-only submit-boundary verification, run on the IO executor.

    This is the expensive re-check (PAN/NOSR revision + full streaming Mask
    verification).  It must not run on the scheduler thread: a large mask would
    delay every SR status query behind it.

    Input identities are captured *before* the verification as well as after
    it.  The verification itself can take long enough for PAN/NOSR/Mask to be
    replaced while ``verify_mask`` is decoding, so an after-only snapshot would
    bless the replacement as the baseline.  A drift between the two captures
    blocks here; the commit step then compares the post-verification snapshot
    against the current files once more, covering the wait for the lease.
    """
    item = snapshot["item"]
    cp = item.get("checkpoint") or {}
    before = _capture_identities(cp)
    _verify_submission_inputs(item, snapshot["mode"])
    # Re-prove the frozen revisions after the long Mask scan: a PAN/NOSR swap
    # or a new PAN backup during verification must not be adopted silently.
    try:
        _open_item(cp)
    except ItemBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 — any IO fact becomes an item fact
        raise ItemBlocked(
            f"提交前复核输入失败：{type(exc).__name__}: {exc}") from exc
    params = _submit_params(item)
    if snapshot["mode"] == "production":
        params["nosr_stage"] = _verified_nosr_stage(snapshot["goal_id"], item)
        from backend.services import batch_snapshot
        target = batch_snapshot.gf_pan_path(item)
        if target:
            from SR_code.variants import repair_quality as sr_quality
            land_details = ((cp.get("land_constraint") or {}).get("stats") or {}).get("details") or []
            land_states = {row["candidate_id"]: row["state"] for row in land_details}
            regions = []
            for row in (cp.get("detection") or {}).get("candidates", []):
                land_state = land_states.get(row.get("candidate_id"))
                if land_state != "excluded":
                    regions.append({**{key: row[key] for key in ("candidate_id", "bbox", "points") if key in row},
                                    "mask_domain": land_state == "clipped"})
            params["repair_quality"] = {
                "version": sr_quality.VERSION, "item_id": item["item_id"],
                "baseline": sr_quality.repair_sr.pan_identity(Path(target))[1:],
                "regions": regions,
            }
    inputs = _capture_identities(cp)
    changed = _changed_inputs(before, inputs)
    if changed:
        raise ItemBlocked(
            "、".join(changed) + " 在复核期间发生变化，拒绝提交")
    return {
        "params": params,
        "mask_path": inputs["mask"]["path"],
        "inputs": inputs,
    }


def _verified_nosr_stage(gid, item):
    try:
        ref = item["checkpoint"]["reference_image"]
        staged = nosr_stage.ready(nosr_stage.directory(gid, item), ref)
        if not staged:
            raise ValueError("副本尚未发布")
        nosr_stage.assert_source(ref)
        if staged["source_signature"] != nosr_stage.signature(Path(ref["path"])):
            raise ValueError("原 NOSR 与暂存版本不一致")
        return staged
    except (OSError, ValueError, KeyError, PathDeniedError) as exc:
        raise ItemBlocked(f"NOSR 暂存验证失败：{exc}") from exc


def _block_item(state, goal, item, lease, reason, *, blocker_code=None):
    cp = dict(item["checkpoint"])
    cp["phase"] = "BLOCKED"
    if blocker_code:
        cp["blocker_code"] = blocker_code
    state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"],
        expected_version=item["version"], status="BLOCKED",
        lease_token=lease.token, checkpoint=cp, error=reason,
        capacity_reserved=0)
    return False


def _resource_key(item):
    return item.get("resource_key") or (item["checkpoint"].get("target_image") or {}).get("image_key")


def _resource_conflict(store, goal, item):
    owner = store.batch_resource_state(_resource_key(item))
    if not owner or (owner["goal_id"], owner["item_id"]) == (goal["goal_id"], item["item_id"]):
        return None
    if owner["closure"] == "restore_blocked":
        return owner
    if owner["lock"] == "SETTLED":
        return owner if goal["created_at"] <= (owner["settled_at"] or 0) else None
    if (owner["lock"] in {"ACTIVE", "RESERVED"} and owner["item_status"]
            and (owner["reserved"] or owner["goal_status"] not in
                 {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"})):
        return owner
    return None


def _wait_for_owner(state, goal, item, lease, owner):
    if owner and owner["closure"] == "restore_blocked":
        return _block_item(state, goal, item, lease, "历史修复尚未安全恢复原图，需人工核对",
                           blocker_code="restore_blocked")
    cp = dict(item["checkpoint"])
    waits = int(cp.get("resource_waits", 0)) + 1
    cp.update(phase="WAITING_RESOURCE", resource_waits=waits, blocker_code="pan_resource_claim")
    delay = min(60, 2 ** min(waits, 6))
    state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status="MASK_READY", checkpoint=cp, lease_token=lease.token, capacity_reserved=0,
        error="同一 PAN 正在处理，后台等待资源释放", next_wake_at=time.time() + delay)
    return False


def _recover_resource_waits(state, goal, lease):
    """Only revive pre-submit conflicts in live Goals. Re-run all preparation fences."""
    store = state.store
    gid = goal["goal_id"]
    for item in store.list_goal_items(gid, statuses=("MASK_READY", "BLOCKED")):
        cp = dict(item["checkpoint"])
        if (cp.get("blocker_code") != "pan_resource_claim" or item["capacity_reserved"]
                or item.get("external_job_id") or cp.get("job_id") or cp.get("intent_key")
                or not cp.get("mask") or not _review_allows_submit(item)):
            continue
        if item["status"] == "MASK_READY" and (item.get("next_wake_at") or 0) > time.time():
            continue
        owner = _resource_conflict(store, goal, item)
        if owner and owner["lock"] != "SETTLED":
            _wait_for_owner(state, goal, item, lease, owner)
            continue
        cp.pop("blocker_code", None)
        cp["phase"] = "MASK_READY"
        store.transition_goal_item(
            gid, step_id=item["step_id"], expected_version=item["version"],
            status="MASK_READY", checkpoint=cp, lease_token=lease.token,
            error=None, next_wake_at=time.time())


def _check_concurrent_result(snapshot):
    from backend.services.repair_application import concurrent_result

    store = snapshot["store"]
    try:
        return concurrent_result(store, snapshot["goal"], snapshot["item"], snapshot["owner"])
    finally:
        store.close_thread()


def _start_submit_preparation(state, goal, item, lease, cfg):
    owner = _resource_conflict(state.store, goal, item)
    if owner and (owner["lock"] != "SETTLED" or owner["closure"] == "restore_blocked"):
        return _wait_for_owner(state, goal, item, lease, owner)
    executor = _ensure_io_executor(state)
    key = _submit_prepare_key(goal["goal_id"], item)
    snapshot = {
        "item": item,
        "goal_id": goal["goal_id"],
        "mode": (goal.get("checkpoint") or {}).get("mode") or "demo",
    }
    try:
        if owner:
            snapshot.update(store=state.store, goal=goal, owner=owner)
        work = _check_concurrent_result if owner else _prepare_submission
        future, timing = _submit_io(executor, work, snapshot, cfg.get("io_queue_timeout_sec", 300))
    except WorkCapacityError as exc:
        return _defer_io_capacity(state, goal, item, lease, str(exc))
    except Exception as exc:  # executor shutdown is a worker bug, not an item fact
        return _block_item(
            state, goal, item, lease,
            f"提交前复核任务启动失败：{type(exc).__name__}: {exc}")
    state.batch_submit_jobs[key] = {
        "owner": owner,
        "future": future,
        "timing": timing,
        "started": time.monotonic(),
        "goal_id": goal["goal_id"],
        "item_id": item["item_id"],
        "version": item["version"],
    }
    return True


def _retry_preparation(state, goal, item, lease, reason, code):
    cp = dict(item["checkpoint"])
    failures = int(cp.get("submit_prepare_failures") or 0) + 1
    cp.update(submit_prepare_failures=failures, last_submit_prepare_error=reason,
              recovery_code=code)
    exhausted = failures >= 3
    cp["phase"] = "BLOCKED" if exhausted else "MASK_READY"
    state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status=cp["phase"], lease_token=lease.token, checkpoint=cp, error=reason,
        capacity_reserved=0, next_wake_at=None if exhausted else time.time() + 2 ** (failures - 1))
    return False


def _finish_submit_preparation(state, goal, item, lease, cfg, record):
    future = record["future"]
    error = future.exception()
    if isinstance(error, WorkCapacityError):
        return _defer_io_capacity(state, goal, item, lease, str(error))
    if error is not None:
        reason = f"提交前复核失败：{type(error).__name__}: {error}"
        if isinstance(error, OSError) or isinstance(error.__cause__, OSError):
            return _retry_preparation(state, goal, item, lease, reason, "prepare_io")
        if isinstance(error, ItemBlocked):
            reason = str(error)
        return _block_item(state, goal, item, lease, reason)
    if record.get("owner"):
        result = future.result()
        if not result or _resource_conflict(state.store, goal, item) != record["owner"]:
            return _block_item(state, goal, item, lease, "旧计划已完成该景，成果无法安全复用，请重新准备",
                               blocker_code="prior_result")
        cp = dict(item["checkpoint"], phase="REUSED", reused_result=result, exclusion_reason="已复用同一修复成果")
        state.store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
            status="SKIPPED", checkpoint=cp, lease_token=lease.token, capacity_reserved=0,
            error=None, next_wake_at=None)
        return True
    return _submit_ready(state, goal, item, lease, cfg, future.result())


def _collect_submit_preparation(state, goal, lease, cfg):
    """Advance one goal's pending submit preparation without blocking."""
    jobs = getattr(state, "batch_submit_jobs", None) or {}
    gid = goal["goal_id"]
    for key, record in list(jobs.items()):
        if record["goal_id"] != gid:
            continue
        current = state.store.get_goal_item(gid, record["item_id"])
        if (not current or current["version"] != record["version"]
                or current["status"] != "MASK_READY"):
            jobs.pop(key, None)
            record["future"].cancel()
            return False
        future = record["future"]
        timeout = _io_timeout(record, cfg, submission=True)
        if not future.done():
            if timeout == "queued" and future.cancel():
                jobs.pop(key, None)
                return _defer_io_capacity(state, goal, current, lease, "提交前复核排队超时")
            if timeout == "running":
                record["timed_out"] = True
            continue
        if future.cancelled():
            jobs.pop(key, None)
            return _defer_io_capacity(state, goal, current, lease, "提交前复核排队已取消")
        if record.get("timed_out") or timeout == "running":
            jobs.pop(key, None)
            return _retry_preparation(state, goal, current, lease, "提交前复核超时", "prepare_timeout")
        jobs.pop(key, None)
        return _finish_submit_preparation(state, goal, current, lease, cfg,
                                         record)
    return None


def _submit_params(item):
    cp = item["checkpoint"]
    mask = cp.get("mask") or {}
    if not mask.get("path"):
        raise ItemBlocked("MASK_READY 项缺少掩码工件")
    config = cp.get("config") or {}
    params = sr_service.repair_request({
        "lq_path": normalize_submit_path(cp["scene_ref"]),
        "mask_path": mask["path"],
        "sr_scale": int(config.get("sr_scale") or 2),
        "suffix": sr_service.normalize_suffix(None),
        "gpu": 0,
        "cloud_limit": 80,
        "delete_ori": False,
        "grid_align": True,
        "options_yml": None,
        "repair": True,
    })
    land = cp.get("land_constraint")
    if land:
        from backend.services import mss_water

        params["land_constraint"] = {
            "version": "land-constraint.v1",
            "mask_sha256": mask["sha256"],
            "sources": {**land["sources"], "nosr": cp["land_nosr"],
                        "pan_metadata": cp["land_pan_metadata"]},
            "evidence_revision": land["revision"],
            "expires_at": cp["land_expires_at"],
            "sidecars_absent": sorted({str(path) for role in ("pan", "mss")
                for path in mss_water._sidecar_candidates(Path(land["sources"][role]["path"]))}),
        }
    return params


def _verify_submission_inputs(item, mode="demo"):
    """Re-check the frozen PAN/NOSR and Mask at the submit boundary.

    ``_open_item`` runs before detection; a ``MASK_READY`` item can still wait
    for capacity, be paused and resumed, or survive a restart.  All of those
    windows allow the source files or the Mask on disk to change between
    detection and submission, so the frozen revision and the Mask contract are
    verified again here — immediately before the capacity reservation.
    """
    cp = item["checkpoint"]
    land = cp.get("land_constraint")
    if mode == "production" and cp.get("mask_policy") not in {"existing", "auto_diff"} and not land:
        raise ItemBlocked("自动修复已阻断：尚无经验证并冻结的 MSS 陆地约束")
    target = cp.get("target_image") or {}
    detection = cp.get("detection") or {}
    mask = cp.get("mask") or {}
    try:
        _open_item(cp)
    except ItemBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 — any IO fact becomes an item fact
        raise ItemBlocked(
            f"提交前复核输入失败：{type(exc).__name__}: {exc}") from exc
    if not mask.get("path"):
        raise ItemBlocked("MASK_READY 项缺少掩码工件")
    if land:
        from backend.services import mss_water, repair_land

        if time.time() >= cp.get("land_expires_at", 0):
            raise ItemBlocked("可信陆地修复计划或确认已过期")
        final = land.get("final_mask") or {}
        if (cp.get("mask_policy") != "confident_land" or mask.get("sha256") != final.get("sha256")
                or Path(mask["path"]).resolve() != Path(final.get("path") or "").resolve()):
            raise ItemBlocked("执行掩码与冻结的可信陆地约束不一致")
        try:
            repair_land.verify_item({"evidence": land, "pan_path": target["path"],
                                     "nosr": cp["land_nosr"], "pan_metadata": cp["land_pan_metadata"]})
        except (ValueError, OSError, PathDeniedError, mss_water.WaterUnavailable) as exc:
            raise ItemBlocked(f"提交前复核 MSS 陆地约束失败：{exc}") from exc
    if target.get("width") is None or target.get("height") is None:
        raise ItemBlocked("MASK_READY 项缺少冻结的 PAN 尺寸")
    # The mask on disk can satisfy the byte-level check while the checkpoint
    # describes a mask produced under an older/incompatible contract.  Reject
    # the mismatch before spending a capacity slot.
    if detection.get("contract_version") != (
            batch_contracts.DETECTION_CONTRACT_VERSION):
        raise ItemBlocked("检测结果契约版本缺失或过期")
    if detection.get("item_id") != item["item_id"]:
        raise ItemBlocked("检测结果 item_id 与当前项不一致")
    if mask.get("contract_version") != batch_contracts.MASK_CONTRACT_VERSION:
        raise ItemBlocked("掩码契约版本缺失或过期")
    if mask.get("coordinate_space") != batch_contracts.COORDINATE_SPACE:
        raise ItemBlocked("掩码坐标空间不是 source_pixel")
    if mask.get("dtype") != batch_contracts.MASK_DTYPE:
        raise ItemBlocked("掩码数据类型不是 uint8")
    if mask.get("item_id") != item["item_id"]:
        raise ItemBlocked("掩码 item_id 与当前项不一致")
    # The mask inherits the detector provenance.  Re-check it at the boundary
    # so a resumed/tampered checkpoint cannot carry a mock mask into a
    # production submission, or a mask whose provenance disagrees with the
    # detection it claims to rasterize.
    if mask.get("provenance") != detection.get("provenance"):
        raise ItemBlocked("掩码 provenance 与检测结果不一致")
    if mode == "production" and mask.get("provenance") == "mock":
        raise ItemBlocked("production 批次拒绝 Mock 掩码")
    if mode == "production":
        try:_detection_provenance_gate(detection,mode)
        except batch_detector.DetectionError as exc:raise ItemBlocked(str(exc)) from exc
        if detection["candidate_accounting"]["unprocessed"]:
            raise ItemBlocked("候选区域尚未全部处理，禁止提交部分掩码")
    try:
        artifact_root = batch_manifest.artifact_root().resolve()
        mask_path = Path(mask["path"]).resolve()
        if artifact_root not in mask_path.parents:
            raise ItemBlocked("掩码路径不在批次工件目录内")
        checked = batch_mask.verify_mask(
            mask_path, width=target["width"], height=target["height"],
            sha256=mask.get("sha256"))
    except ItemBlocked:
        raise
    except Exception as exc:  # noqa: BLE001 — MaskError and IO errors alike
        raise ItemBlocked(
            f"提交前复核掩码失败：{type(exc).__name__}: {exc}") from exc
    if (mask.get("foreground_pixels") is not None
            and checked["foreground_pixels"] != int(mask["foreground_pixels"])):
        raise ItemBlocked("掩码前景像素数与冻结值不一致")


def _submit_ready(state, goal, item, lease, cfg, prepared):
    """Commit a prepared submission: re-check fences, then reserve+submit.

    The expensive mask verification already ran on the IO executor.  This
    function is the short commit window: it re-checks the Goal lease, the Item
    version, and the PAN/NOSR/Mask/backup identities captured by that
    verification, then performs the capacity reservation and external submit.
    No other pass can modify this Item meanwhile (same serialized goal pass),
    and the CAS reservation is the final fence.
    """
    store = state.store
    gid = goal["goal_id"]
    mode = (goal["checkpoint"] or {}).get("mode") or "demo"
    lease.check(store)
    current = store.get_goal_item(gid, item["item_id"])
    if (not current or current["version"] != item["version"]
            or current["status"] != "MASK_READY"):
        return False
    if not _review_allows_submit(current):
        return False
    cp = current.get("checkpoint") or {}
    if cp.get("land_constraint") and time.time() >= cp.get("land_expires_at", 0):
        return _block_item(state, goal, current, lease, "可信陆地修复计划或确认已过期")
    try:
        identities = _input_identities(current["checkpoint"] or {})
    except OSError as exc:
        return _retry_preparation(state, goal, current, lease, str(exc), "commit_io")
    except ItemBlocked as exc:
        return _block_item(
            state, goal, current, lease,
            f"提交前输入文件不可读：{type(exc).__name__}: {exc}")
    prepared_inputs = prepared.get("inputs") or {}
    changed = _changed_inputs(identities, prepared_inputs)
    if changed:
        return _block_item(
            state, goal, current, lease,
            "、".join(changed)
            + " 在复核后发生变化，拒绝按旧复核结果提交")
    try:
        work_root = ensure_execution_allowed(mode)
    except BatchGateError as exc:
        # A closed submission gate must not stop monitoring already accepted
        # Jobs or drain all other read-only detection work.
        return _block_item(state,goal,current,lease,str(exc))
    try:
        params = prepared["params"]
        if mode == "production" and params.get("nosr_stage") != _verified_nosr_stage(gid, current):
            raise ItemBlocked("NOSR 暂存副本在复核后发生变化")
    except KeyError as exc:  # pragma: no cover — programming error
        return _block_item(
            state, goal, current, lease, f"复核结果缺少参数：{exc}")
    except ItemBlocked as exc:
        return _block_item(state, goal, current, lease, str(exc))
    # One physical PAN may only be executed by one repair Item at a time,
    # across plans and across the tool-panel / Agent entries.  The claim is a
    # single SQLite transaction; a check-then-write in Python would still let
    # two concurrent ticks both pass.
    resource_key = _resource_key(current)
    if not resource_key:
        return _block_item(
            state, goal, current, lease,
            "缺少 PAN 资源身份，无法证明跨计划独占；拒绝提交")
    if not store.claim_batch_resource(gid, item["item_id"], resource_key):
        return _wait_for_owner(state, goal, current, lease, store.batch_resource_state(resource_key))
    if mode == "demo" and sr_runtime().executor == "local":
        from backend.services import demo_exec
        params = {**params, demo_exec.MARKER: 1}
    else:
        # The reservation, its reconciliation key and the XML must share one snapshot.
        params = sr_service.freeze_repair_compensation(params, store)
    fingerprint = sr_service.task_fingerprint(params)
    attempt = _item_attempt(item) + 1
    intent_key = f"batch:{gid}:{item['item_id']}:a{attempt}:{fingerprint}"
    cp = dict(item["checkpoint"])
    cp.pop("recovery_code", None)
    cp["sr_fingerprint"] = fingerprint
    reserved = store.reserve_item_submission(
        gid, step_id=item["step_id"], expected_version=item["version"],
        lease_token=lease.token, intent_key=intent_key, intent_args=params,
        max_inflight=cfg["max_inflight_sr_jobs"], checkpoint=cp)
    if reserved is None:
        # No reservation and therefore no external side effect was started.
        store.release_batch_resource(gid, item["item_id"], resource_key)
        return False
    scope = current_tool.set({"store": store, "intent": reserved["intent"]})
    try:
        if params.get('_batch_demo_executor') == 1:
            from backend.services import demo_exec
            result = demo_exec.submit(params, store=store)
        else:
            result = sr_service.submit_run_sr(params, store=store)
    except sr_service.SubmissionUnknown:
        _reconcile_submitting(state, goal, lease)
        return False
    except Exception as exc:  # noqa: BLE001 — ledger decides what is safe next
        logging.getLogger(__name__).exception("SR submit failed for %s/%s", gid, item["item_id"])
        # The ledger is authoritative: if run_sr committed a task row the item
        # is reconciled; only a proven non-submit returns to MASK_READY.
        _reconcile_submitting(state, goal, lease)
        return False
    finally:
        current_tool.reset(scope)
    _check_submit_receipt(result, work_root)
    job_id = result.get("job_id")
    current = store.get_goal_item(gid, item["item_id"])
    if not current or current["status"] != "SUBMITTING":
        return False
    cp = dict(current["checkpoint"])
    cp.update({
        "phase": "WAITING_SR",
        "job_id": job_id,
        "sr_status": result.get("status"),
        "config_xml": result.get("config_xml"),
        "batch_script": result.get("batch_script"),
        "log_dir": result.get("log_dir"),
    })
    store.transition_goal_item(
        gid, step_id=current["step_id"],
        expected_version=current["version"], status="WAITING_SR",
        lease_token=lease.token, checkpoint=cp, external_job_id=job_id, error=None,
        capacity_reserved=1,
        next_wake_at=time.time() + cfg["monitor_poll_interval"],
        extra_events=[(EVT_SR_RECEIPT, {
            "item_id": item["item_id"], "job_id": job_id,
            "fingerprint": current["checkpoint"].get("sr_fingerprint"),
            "status": result.get("status"),
            "provenance": "mock" if mode == "demo" else sr_runtime().executor,
        })])
    return True


def _reconcile_submitting(state, goal, lease):
    """Reconcile due intents without replaying an uncertain external write."""
    store = state.store
    gid = goal["goal_id"]
    changed = False
    for item in store.list_due_goal_items(gid, statuses=("SUBMITTING",)):
        cp = dict(item["checkpoint"])
        fingerprint = cp.get("sr_fingerprint")
        intent_key = cp.get("intent_key")
        task = store.get_sr_task(fingerprint) if fingerprint else None
        intent = (store.get_tool_intent(gid, intent_key)
                  if intent_key else None)
        job_id = task.get("job_id") if task else None
        if task and not job_id and intent and intent["status"] == "EXECUTING":
            recovered = sr_service.recover_repair_job(task)
            if recovered:
                with store.worker_transaction():
                    lease.check(store)
                    latest = store.get_sr_task(fingerprint)
                    if not latest or latest["config_xml"] != task["config_xml"]:
                        continue
                    job_id = latest.get("job_id") or recovered
                    if not latest.get("job_id"):
                        store.update_sr_task_job(
                            fingerprint, job_id=job_id, status="submitted",
                            config_xml=task["config_xml"], batch_script=task["batch_script"],
                            log_dir=task["log_dir"])
        expected = (intent or {}).get("external_job_id") or item.get("external_job_id")
        if job_id and (not expected or str(expected) == str(job_id)):
            cp.pop("recovery_code", None)
            cp.update({"phase": "WAITING_SR", "job_id": job_id,
                       "sr_status": "RECOVERED"})
            if intent and not intent.get("external_job_id"):
                store.update_tool_intent(
                    intent["intent_id"], status="SUBMITTED",
                    external_job_id=int(job_id),
                    result={"job_id": int(job_id)})
            store.transition_goal_item(
                gid, step_id=item["step_id"], expected_version=item["version"],
                status="WAITING_SR", lease_token=lease.token, checkpoint=cp,
                external_job_id=int(job_id), capacity_reserved=1, error=None,
                next_wake_at=time.time(),
                extra_events=[(EVT_SR_RECEIPT, {
                    "item_id": item["item_id"], "job_id": int(job_id),
                    "fingerprint": fingerprint, "status": "RECOVERED",
                    "recovered": True})])
            changed = True
            continue
        if (task is None and intent and intent["status"] == "INTENDED"
                and not expected and not cp.get("receipt_checks")):
            # Reuse the same intent key only when the external boundary was never crossed.
            cp["attempt"] = max(0, _item_attempt(item) - 1)
            cp.pop("submitted_at", None)
            _retry_preparation(state, goal, {**item, "checkpoint": cp}, lease,
                               "SR 提交前未产生外部作业，重新复核", "pre_submit")
            changed = True
            continue
        checks = int(cp.get("receipt_checks") or 0) + 1
        cp.update(phase="RECONCILING", sr_status="UNKNOWN", receipt_checks=checks,
                  recovery_code="submission_unknown")
        store.transition_goal_item(
            gid, step_id=item["step_id"], expected_version=item["version"],
            status="SUBMITTING", lease_token=lease.token, checkpoint=cp,
            error="提交回执待确认，后台对账中，保留容量且不重投",
            capacity_reserved=1, next_wake_at=time.time() + min(300, 2 ** min(checks, 9)),
            extra_events=[(EVT_BATCH_CONTROL, {
                "item_id": item["item_id"], "reason": "submission_unknown"})] if checks == 1 else [])
        changed = True
    return changed


# ---------------------------------------------------------------------------
# monitor
# ---------------------------------------------------------------------------

def _success_scope(mode):
    return "demo_contract" if mode == "demo" else "production_contract"


def _record_monitor_failure(state, goal, item, lease, exc):
    """Switch repeated read errors to low-frequency reconciliation."""
    store = state.store
    cp = dict(item["checkpoint"])
    failures = int(cp.get("monitor_failures") or 0) + 1
    cp["monitor_failures"] = failures
    cp["last_monitor_error"] = f"{type(exc).__name__}: {exc}"
    cp.pop("unknown_checks", None)
    if failures >= MAX_MONITOR_QUERY_FAILURES:
        cp.update(phase="RECONCILING", sr_status="UNKNOWN", recovery_code="monitor_io")
    delay = min(300, 2 ** min(9, failures - 1))
    return store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"],
        expected_version=item["version"], status="WAITING_SR",
        lease_token=lease.token, checkpoint=cp, capacity_reserved=1,
        error=f"SR 状态查询连续失败 {failures} 次，后台重试中",
        next_wake_at=time.time() + delay)


def _query_status_or_park(state, goal, item, lease, task, job_id):
    """Run the existing status query; a failure is a durable Item fact."""
    try:
        result = sr_service.query_job_status(job_id, task=task)
        if not isinstance(result, dict) or str(result.get("job_id", job_id)) != str(job_id):
            raise ValueError("SR 状态回执与作业不匹配")
        return result
    except Exception as exc:  # status queries are read-only
        _record_monitor_failure(state, goal, item, lease, exc)
        return None


def _submit_layer(task, job_id):
    if job_id in (None, ""):
        return {"status": LAYER_FAILED, "reason": "缺少外部 Job ID"}
    if not task:
        return {"status": LAYER_FAILED, "reason": "缺少 SR 任务记录"}
    recorded = task.get("job_id")
    if recorded in (None, ""):
        return {"status": LAYER_FAILED, "reason": "SR 任务记录缺少 Job ID"}
    try:
        same = int(recorded) == int(job_id)
    except (TypeError, ValueError):
        same = str(recorded) == str(job_id)
    if not same:
        return {
            "status": LAYER_FAILED,
            "reason": (f"SR 任务记录 Job ID={recorded} 与 Item Job ID={job_id} "
                       "不一致"),
        }
    return {
        "status": LAYER_PASSED,
        "job_id": int(job_id),
        "intent_status": task.get("status") or "unknown",
    }


def _terminal_layer(status):
    state = status.get("state")
    exit_code = status.get("exit_code")
    if state != "COMPLETED":
        return {
            "status": LAYER_FAILED, "state": state, "exit_code": exit_code,
            "reason": f"SR 作业终止状态为 {state}",
        }
    rc = None
    if exit_code is not None:
        try:
            rc = int(str(exit_code).split(":")[0])
        except (TypeError, ValueError):
            rc = None
    if rc is not None and rc != 0:
        return {
            "status": LAYER_FAILED, "state": state, "exit_code": exit_code,
            "reason": f"SR 进程退出码 {rc} != 0",
        }
    return {"status": LAYER_PASSED, "state": state, "exit_code": exit_code}


def _contract_layers(task, status, mode, terminal_ok):
    """Layer 3/4: SR execution contract and artifact completeness.

    Demo (Fake SR) has no SRLOG, output tif or verdict file, so both layers
    are ``not_applicable``; the demo success scope stays ``demo_contract``.
    Production reuses the deployed verifier via ``goal_worker.sr_contract``.
    """
    if not terminal_ok:
        reason = "SR 作业未正常终止，未执行执行契约校验"
        return (
            {"status": LAYER_SKIPPED, "reason": reason},
            {"status": LAYER_SKIPPED, "reason": reason},
        )
    if mode == "demo":
        reason = "Fake SR 只提供调度状态，不产生 SRLOG/输出产物"
        return (
            {"status": LAYER_NOT_APPLICABLE, "provenance": "mock",
             "reason": reason},
            {"status": LAYER_NOT_APPLICABLE, "provenance": "mock",
             "reason": reason},
        )
    from backend.services import goal_worker
    contract = goal_worker.sr_contract(task, status)
    reasons = list(contract.get("reasons") or [])
    output = contract.get("output")
    if contract.get("skip"):
        contract_layer = {
            "status": LAYER_SKIPPED, "skip": True, "reasons": reasons,
            "output": output,
        }
        artifacts = {
            "status": LAYER_SKIPPED,
            "reason": "SR 策略跳过，按契约无输出 tif",
        }
        return contract_layer, artifacts
    contract_layer = {
        "status": LAYER_PASSED if contract.get("ok") else LAYER_FAILED,
        "output": output, "reasons": reasons,
    }
    if not output:
        artifacts = {"status": LAYER_FAILED, "reason": "执行契约未给出输出路径"}
        return contract_layer, artifacts
    path = Path(str(output))
    try:
        size = path.stat().st_size
    except OSError:
        artifacts = {
            "status": LAYER_FAILED, "path": str(path),
            "reason": "输出产物不存在",
        }
    else:
        if size <= 0:
            artifacts = {
                "status": LAYER_FAILED, "path": str(path), "size": size,
                "reason": "输出产物为 0 字节",
            }
        else:
            artifacts = {
                "status": LAYER_PASSED, "path": str(path), "size": size,
            }
    return contract_layer, artifacts


def _quality_layer(mode):
    if mode == "demo":
        return {
            "status": LAYER_NOT_APPLICABLE, "provenance": "mock",
            "reason": "MockVerifier 只证明演示契约，不评估修复质量",
        }
    return {
        "status": LAYER_UNVERIFIED,
        "reason": "生产修复质量 Verifier 尚未准入，拒绝宣告真实修复成功",
    }


def _verify_layers(status, mode, task, job_id):
    """Five explicit layers; any failed/unverified layer refuses success."""
    submit = _submit_layer(task, job_id)
    terminal = _terminal_layer(status)
    contract, artifacts = _contract_layers(
        task, status, mode, terminal["status"] == LAYER_PASSED)
    layers = {
        "submit": submit,
        "terminal": terminal,
        "contract": contract,
        "artifacts": artifacts,
        "quality": _quality_layer(mode),
    }
    blocking = [
        name for name, layer in layers.items()
        if layer["status"] in (LAYER_FAILED, LAYER_UNVERIFIED)
    ]
    reasons = []
    for name in blocking:
        layer = layers[name]
        for reason in (layer.get("reasons") or [layer.get("reason")]):
            if reason:
                reasons.append(f"{name}: {reason}")
    ok = not blocking
    verification = {
        "ok": ok,
        "provenance": "mock" if mode == "demo" else "contract",
        "success_scope": _success_scope(mode),
        "layers": layers,
        "failed_layers": blocking,
        "state": status.get("state"),
        "job_id": job_id,
        "exit_code": status.get("exit_code"),
        "reasons": reasons,
    }
    if layers["contract"].get("skip"):
        verification["skip"] = True
    return verification


def _verify_item(state, goal, item, lease, cfg, mode, *, defer_effect=False):
    store = state.store
    gid = goal["goal_id"]
    cp = dict(item["checkpoint"])
    job_id = item.get("external_job_id") or cp.get("job_id")
    task = store.get_sr_task(cp.get("sr_fingerprint") or "")
    status = cp.get("job_status")
    if not status:
        if not task or job_id is None or str(task.get("job_id")) != str(job_id):
            return _record_monitor_failure(
                state, goal, item, lease, ValueError("SR 账本缺失或 Job ID 不一致"))
        status = _query_status_or_park(state, goal, item, lease, task, job_id)
        if status is None:
            return store.get_goal_item(gid, item["item_id"])
        if status.get("active"):
            cp.pop("monitor_failures", None)
            return store.transition_goal_item(
                gid, step_id=item["step_id"], expected_version=item["version"],
                status="WAITING_SR", lease_token=lease.token, checkpoint=cp,
                next_wake_at=time.time() + cfg["monitor_poll_interval"],
                capacity_reserved=1)
        if status.get("state") == "UNKNOWN" or status.get("active") is None:
            cp.pop("monitor_failures", None)
            return store.transition_goal_item(
                gid, step_id=item["step_id"], expected_version=item["version"],
                status="WAITING_SR", lease_token=lease.token, checkpoint=cp,
                next_wake_at=time.time() + cfg["monitor_poll_interval"],
                capacity_reserved=1)
        cp["job_status"] = status
    cp.pop("monitor_failures", None)

    verification = _verify_layers(status, mode, task, job_id)
    # Once automatic QC created a review, verify its current binding and human
    # decision below. Running QC again would put the approved item back in review.
    qc_review_bound = cp.get("quality_review_id") and (cp.get("quality_closure") or {}).get("state") == "passed"
    if mode == "production" and ((task or {}).get("params") or {}).get("repair_quality") and not qc_review_bound:
        return _verify_quality_job(state, goal, item, lease, task, job_id, cp, verification)
    effect = cp.get("effect_review")
    if (defer_effect and mode == "production" and effect
            and verification["layers"]["artifacts"]["status"] == LAYER_FAILED):
        checks = int(effect.get("output_checks") or 0) + 1
        if checks <= 3:
            cp["effect_review"] = {
                **effect, "status": "awaiting_artifacts", "output_checks": checks,
                "evidence_gap": verification["layers"]["artifacts"].get("reason"),
            }
            return store.transition_goal_item(
                gid, step_id=item["step_id"], expected_version=item["version"],
                status="VERIFYING", lease_token=lease.token, checkpoint=cp,
                verification=verification, capacity_reserved=0,
                next_wake_at=time.time() + cfg["monitor_poll_interval"])
    if mode == "production":
        from backend.services import batch_quality
        infrastructure_ok=all(verification["layers"][name]["status"]==LAYER_PASSED for name in ("submit","terminal","contract","artifacts"))
        if infrastructure_ok:
            if not cp.get("quality_review_id"):
                if defer_effect:
                    try:
                        binding = batch_quality.make_binding(item, task, verification)
                    except (ValueError, OSError, KeyError) as exc:
                        return _park_effect(state, goal, item, lease, str(exc))
                    cp["effect_review"] = {
                        **{key: value for key, value in (effect or {}).items()
                           if key != "evidence_gap"},
                        "job_id": str(job_id), "status": "output_verified",
                    }
                    cp["effect_binding"] = binding
                    cp["verification"] = verification
                    return store.transition_goal_item(
                        gid, step_id=item["step_id"], expected_version=item["version"],
                        status="VERIFYING", lease_token=lease.token, checkpoint=cp,
                        verification=verification, capacity_reserved=0,
                        next_wake_at=time.time(),
                        extra_events=[("repair_output_verified", {
                            "item_id": item["item_id"], "job_id": job_id})])
                try:
                    from backend.services import repair_effect

                    binding = batch_quality.make_binding(item, task, verification)
                    measured = repair_effect.assess_repair_effect(item["item_id"], job_id, binding)
                    return batch_quality.enqueue(store, goal, item, lease, task, verification,
                                                 binding=binding, effect=measured)
                except (ValueError,OSError,KeyError) as exc:
                    return _block_item(state,goal,item,lease,"人工审核对象建立失败："+str(exc))
            layer=batch_quality.quality_layer(store,item)
            verification["layers"]["quality"]=layer
            verification["failed_layers"]=[n for n,l in verification["layers"].items() if l["status"] in {LAYER_FAILED,LAYER_UNVERIFIED}]
            verification["ok"]=not verification["failed_layers"]
            verification["reasons"]=[] if verification["ok"] else [layer.get("reason","人工审核未完成")]
    if (cp.get("effect_review") or {}).get("status") in {"pending", "awaiting_artifacts"}:
        cp["effect_review"] = {
            **cp["effect_review"], "job_id": str(job_id), "status": "blocked",
            "evidence_gap": ("demo_no_verified_output" if mode == "demo"
                             else "; ".join(verification["reasons"]) or "output_verification_failed"),
        }
    ok = verification["ok"]
    cp["phase"] = "SUCCEEDED" if ok else "FAILED"
    cp["verification"] = verification
    return store.transition_goal_item(
        gid, step_id=item["step_id"], expected_version=item["version"],
        status="SUCCEEDED" if ok else "FAILED",
        lease_token=lease.token, checkpoint=cp, verification=verification,
        error=None if ok else "; ".join(
            verification.get("reasons") or ["verification failed"]),
        capacity_reserved=0,
        extra_events=[(EVT_ITEM_VERIFIED, {
            "item_id": item["item_id"], "ok": ok,
            "provenance": verification.get("provenance"),
            "success_scope": verification.get("success_scope"),
            "failed_layers": verification.get("failed_layers"),
            "state": status.get("state"), "job_id": job_id})])


def _verify_quality_job(state, goal, item, lease, task, job_id, cp, verification):
    from backend.services import batch_quality
    from SR_code.variants import repair_quality as sr_quality

    spec = task["params"]["repair_quality"]
    record, restored = {}, False
    reason = "正式影像版本尚未确认，需人工处理。"
    blocked = True
    try:
        config = Path(task["config_xml"])
        body = Path(cp["target_image"]["path"])
        journal = sr_quality.journal_path(config)
        loaded = json.loads(journal.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("质检记录格式无效")
        if (verification["layers"]["submit"]["status"] != LAYER_PASSED
                or loaded.get("item_id") != item["item_id"] or loaded.get("version") != spec["version"]
                or loaded.get("baseline") != spec["baseline"] or Path(loaded["body"]) != body):
            raise ValueError("质检记录与当前任务身份不一致")
        record = loaded
        checks = record.get("qc2") or record.get("qc1") or {}
        finding = (checks.get("findings") or [{}])[0].get("type")
        cause = {
            "radiometric_bias": "DN 亮度偏差", "radiometric_error": "DN 残差偏大",
            "contrast_mismatch": "对比度偏差", "clipping": "DN 裁剪",
            "seam_artifact": "掩码接缝异常", "structure_loss": "结构细节丢失",
            "coverage_gap": "掩码覆盖不足", "blur_regression": "锐度下降",
            "oversharpening": "边缘振铃", "flat_noise": "噪声增长",
        }.get(finding)
        prefix = f"{cause}，" if cause else ""
        published = all(verification["layers"][name]["status"] == LAYER_PASSED
                        for name in ("terminal", "contract", "artifacts"))
        if record["state"] == "quality_passed" and published:
            binding = batch_quality.make_binding(item, task, verification)
            receipt = json.loads(Path(binding["receipt"]["path"]).read_text(encoding="utf-8"))
            if (receipt.get("quality_verdict") != "PASSED"
                    or receipt.get("publication_version") != record.get("publication_version")
                    or (record.get("qc2") or record.get("qc1") or {}).get("verdict") != "PASSED"):
                raise ValueError("合格候选的正式发布尚未确认")
            if cp.get("land_pan_metadata"):
                from backend.services import repair_land
                cp["published_pan_metadata"] = repair_land.file_revision(cp["land_pan_metadata"]["path"])
            cp["quality_closure"] = {**record, "state": "passed", "job_id": str(job_id), "handling_finalized": True,
                                     "automatic_finished_at": time.time()}
            cp.pop("effect_review", None)
            if goal["checkpoint"].get("automatic_quality_acceptance") and not cp.get("review_required"):
                cp.update(phase="SUCCEEDED", automatic_quality_binding=binding)
                verification["layers"]["quality"] = {"status": LAYER_PASSED, "reason": "自动质检通过"}
                verification.update(ok=True, failed_layers=[], reasons=[])
                return state.store.transition_goal_item(
                    goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
                    status="SUCCEEDED", lease_token=lease.token, checkpoint=cp,
                    verification=verification, capacity_reserved=0,
                    extra_events=batch_quality.recheck_events(cp, item["item_id"], job_id)
                    + [(EVT_ITEM_VERIFIED, {"item_id": item["item_id"], "ok": True})])
            return batch_quality.enqueue(state.store, goal, {**item, "checkpoint": cp},
                                         lease, task, verification, binding=binding)
        if record.get("publication_version"):
            if not published or record["state"] != "quality_rejected":
                raise ValueError("本轮 SR 产物发布尚未通过校验")
            receipt = json.loads(sr_quality.repair_sr.receipt_path(config).read_text(encoding="utf-8"))
            if (record["publication_version"], receipt.get("publication_version"),
                    receipt.get("quality_verdict")) != ("base_sr", "base_sr", "NOT_PASSED"):
                raise ValueError("质检记录与 SR 发布回执不一致")
            recheck = (record.get("qc2") or {}).get("verdict")
            reason = prefix + ("自动微调后复检未通过，已保留微调前的 SR 结果。"
                      if recheck else "自动质检未通过，已保留本轮 SR 结果，请人工检查。")
            cp["quality_closure"] = {**record, "state": "unresolved",
                                     "reason": reason, "job_id": str(job_id), "handling_finalized": True,
                                     "automatic_finished_at": time.time()}
            cp["phase"] = "FAILED"
            verification["ok"] = False
            verification["layers"]["quality"] = {"status": LAYER_FAILED, "reason": reason}
            verification["failed_layers"] = ["quality"]
            verification["reasons"] = [reason]
            cp.pop("effect_review", None)
            return state.store.transition_goal_item(
                goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
                status="FAILED", lease_token=lease.token, checkpoint=cp,
                verification=verification, error=reason, capacity_reserved=0,
                event_payload={"sr_output_verified": True},
                extra_events=[
                    ("repair_output_verified", {"item_id": item["item_id"], "job_id": job_id}),
                    ("repair_quality_unresolved", {"item_id": item["item_id"], "job_id": job_id,
                                                  "recheck": recheck, "reason": reason}),
                ])
        unchanged = (sr_quality.repair_sr.pan_identity(body)[1:] == spec["baseline"]
                     and not any(p.exists() for p in _backup_paths(body.parent, body)))
        recovery_intent = cp.get("quality_restore_intent")
        if ((not unchanged or recovery_intent)
                and record["state"] in {"quality_rejected", "restore_blocked", "finalized"}):
            started = time.monotonic()
            record["recovery"] = _restore_quality_publication(
                state.store, goal, item, lease, config, body, spec, cp)
            record["restore_ms"] = round((time.monotonic() - started) * 1000, 2)
            item = record["recovery"].pop("item")
            cp = dict(item["checkpoint"])
            restored = not record["recovery"].get("blocked")
        if restored or (unchanged and not recovery_intent and record["state"] != "restore_blocked"):
            blocked = False
            if record["state"] == "quality_passed":
                reason = "候选通过质检，正式发布未完成，原版本保持不变。"
            elif record.get("qc2"):
                reason = prefix + "自动微调后仍未通过复检，正式影像保持原版本。"
            elif record.get("qc1"):
                reason = prefix + "候选未通过质检，正式影像保持原版本，请人工检查。"
            else:
                reason = "作业未形成可核验的候选，正式影像保持原版本。"
            if restored:
                reason = "候选未通过质检，已恢复本轮修复前的正式影像。"
    except (OSError, ValueError, TypeError, KeyError) as exc:
        record["verification_error"] = str(exc)
    cp.pop("effect_review", None)
    cp["quality_closure"] = {**record, "state": "restore_blocked" if blocked else "unresolved",
                             "restore": "blocked" if blocked else "restored" if restored else "unchanged",
                             "reason": reason, "job_id": str(job_id), "handling_finalized": True,
                             "automatic_finished_at": time.time()}
    cp["phase"] = "BLOCKED" if blocked else "FAILED"
    verification["ok"] = False
    verification["layers"]["quality"] = {"status": LAYER_FAILED, "reason": reason}
    verification["failed_layers"] = list(dict.fromkeys([*verification["failed_layers"], "quality"]))
    verification["reasons"] = [reason]
    return state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status=cp["phase"], lease_token=lease.token, checkpoint=cp,
        verification=verification, error=reason, capacity_reserved=0,
        extra_events=[(EVT_ITEM_VERIFIED, {"item_id": item["item_id"], "ok": False,
                                         "job_id": job_id, "failed_layers": ["quality"]})])


def _restore_quality_publication(store, goal, item, lease, config, body, spec, cp):
    from backend.services import repair_restore
    from SR_code.variants import repair_sr

    receipt = repair_sr.receipt_path(config)
    archive = body.with_name(f"{body.stem}{repair_restore.REJECTED_MARK}{receipt.stem[-16:]}{body.suffix}")
    inode, size, mtime, _ = spec["baseline"]
    baseline = [size, mtime, inode]
    frozen = cp.get("quality_restore_intent")
    lease.check(store)
    if frozen and not any(path.exists() for path in _backup_paths(body.parent, body)):
        if (repair_sr.signature(body) == baseline and archive.is_file() and not archive.is_symlink()
                and repair_sr.signature(archive) == frozen["output_signature"]):
            return {"item": item, "archive": archive.name, "recovered": True}
        raise ValueError("现场与待恢复记录不一致")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    if data.get("backup_signature") != baseline or data.get("output_signature") != repair_sr.signature(body):
        raise ValueError("无法确认发布成果及本轮备份的文件身份")
    if frozen and frozen["output_signature"] != data["output_signature"]:
        raise ValueError("正式版本已偏离冻结的恢复记录")
    if not frozen:
        cp["quality_restore_intent"] = {"output_signature": data["output_signature"]}
        item = store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
            status="VERIFYING", lease_token=lease.token, checkpoint=cp, capacity_reserved=0)
        if item is None:
            raise LeaseLost("quality restore intent fenced")
    lease.check(store)
    try:
        result = repair_restore.restore_scene(body.parent, expected_receipt=receipt,
                                              frozen_signature=baseline, expected_archive=archive)
    except (ValueError, OSError) as exc:
        # The next worker must use the newly persisted Item version.
        return {"item": item, "blocked": str(exc)}
    return {"item": item, **result}


def _park_effect(state, goal, item, lease, reason):
    cp = dict(item["checkpoint"])
    cp["phase"] = "BLOCKED"
    cp["effect_review"] = {**cp["effect_review"], "status": "blocked", "evidence_gap": reason}
    cp.pop("effect_binding", None)
    return state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status="BLOCKED", lease_token=lease.token, checkpoint=cp,
        error=reason, capacity_reserved=0, next_wake_at=None)


def _assess_item(state, goal, item, lease):
    from backend.services import batch_quality, repair_effect

    cp = dict(item["checkpoint"])
    cp.pop("recovery_code", None)
    cp["effect_review"] = {**cp["effect_review"], "status": "assessing"}
    active = state.store.transition_goal_item(
        goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
        status="VERIFYING", lease_token=lease.token, checkpoint=cp, capacity_reserved=0, error=None)
    if active is None:
        return None
    item = active
    try:
        binding = cp["effect_binding"]
        verification = cp["verification"]
        task = state.store.get_sr_task(cp["sr_fingerprint"])
        if batch_quality.make_binding(item, task, verification) != binding:
            raise ValueError("产物验证后的备份、成果或有效 Mask 版本已改变")
        effect = repair_effect.assess_repair_effect(
            item["item_id"], cp["effect_review"]["job_id"], binding)
        effect = {**cp["effect_review"], **effect}
        cleaned = {**cp}
        cleaned.pop("effect_binding")
        return batch_quality.enqueue(
            state.store, goal, {**item, "checkpoint": cleaned}, lease, task,
            verification, binding=binding, effect=effect)
    except OSError as exc:
        failures = int(cp.get("effect_io_failures") or 0) + 1
        if failures >= 3:
            return _park_effect(state, goal, item, lease, str(exc))
        cp.update(effect_io_failures=failures, recovery_code="effect_io")
        return state.store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"], expected_version=item["version"],
            status="VERIFYING", lease_token=lease.token, checkpoint=cp, error=str(exc),
            capacity_reserved=0, next_wake_at=time.time() + 2 ** failures)
    except (ValueError, KeyError, TypeError) as exc:
        return _park_effect(state, goal, item, lease, str(exc))


def _quality_progress(task, item, job_id, cp):
    spec = (task.get("params") or {}).get("repair_quality")
    if not spec or not task.get("config_xml"):
        return []
    from SR_code.variants import repair_quality
    from xml.etree.ElementTree import ParseError

    stages = ("qc1_started", "auto_repair_started", "qc2_started")
    previous = cp.get("quality_progress") or {}
    seen = previous.get("count", 0) if previous.get("job_id") == str(job_id) else 0
    if seen == len(stages):
        return []
    try:
        path = repair_quality.journal_path(Path(task["config_xml"]))
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, ParseError):
        return []
    if (not isinstance(record, dict) or record.get("item_id") != item["item_id"]
            or record.get("version") != spec.get("version") or record.get("baseline") != spec.get("baseline")
            or not isinstance(record.get("body"), str) or not (cp.get("target_image") or {}).get("path")
            or Path(record["body"]) != Path(cp["target_image"]["path"])):
        return []
    started = record.get("started_stages", [])
    if not isinstance(started, list) or tuple(started) != stages[:len(started)] or len(started) <= seen:
        return []
    cp["quality_progress"] = {"job_id": str(job_id), "count": len(started)}
    return [("repair_quality_stage", {"item_id": item["item_id"], "job_id": job_id, "stage": stage})
            for stage in started[seen:]]


def _monitor_item(state, goal, item, lease, cfg, mode):
    store = state.store
    gid = goal["goal_id"]
    cp = dict(item["checkpoint"])
    if item["status"] == "VERIFYING":
        return _verify_item(state, goal, item, lease, cfg, mode)
    job_id = item.get("external_job_id") or cp.get("job_id")
    fingerprint = cp.get("sr_fingerprint")
    task = store.get_sr_task(fingerprint) if fingerprint else None
    if not task or job_id is None or str(task.get("job_id")) != str(job_id):
        return _record_monitor_failure(
            state, goal, item, lease, ValueError("SR 账本缺失或 Job ID 不一致"))
    status = _query_status_or_park(state, goal, item, lease, task, job_id)
    if status is None:
        return store.get_goal_item(gid, item["item_id"])
    cp.pop("recovery_code", None)
    cp["phase"] = "WAITING_SR"
    if status.get("active"):
        cp["sr_status"] = status.get("state")
        cp.pop("unknown_checks", None)
        cp.pop("monitor_failures", None)
        return store.transition_goal_item(
            gid, step_id=item["step_id"], expected_version=item["version"],
            status="WAITING_SR", lease_token=lease.token, checkpoint=cp,
            capacity_reserved=1, error=None,
            next_wake_at=time.time() + cfg["monitor_poll_interval"],
            extra_events=_quality_progress(task, item, job_id, cp))
    if status.get("state") == "UNKNOWN" or status.get("active") is None:
        checks = int(cp.get("unknown_checks") or 0) + 1
        cp["unknown_checks"] = checks
        cp["sr_status"] = "UNKNOWN"
        cp.pop("monitor_failures", None)
        delay = cfg["monitor_poll_interval"]
        if checks >= MAX_UNKNOWN_CHECKS:
            cp.update(phase="RECONCILING", recovery_code="sr_unknown")
            delay = max(delay, min(300, 2 ** min(checks, 9)))
        return store.transition_goal_item(
            gid, step_id=item["step_id"], expected_version=item["version"],
            status="WAITING_SR", lease_token=lease.token, checkpoint=cp,
            capacity_reserved=1, error="SR 状态未知，后台对账中",
            next_wake_at=time.time() + delay)
    cp.pop("monitor_failures", None)
    cp.update({"phase": "VERIFYING", "job_status": status,
               "sr_status": status.get("state"), "unknown_checks": 0})
    local = goal.get("execution_owner") == "local_agent"
    has_quality = bool((task.get("params") or {}).get("repair_quality"))
    if local and not has_quality and _terminal_layer(status)["status"] == LAYER_PASSED:
        cp["effect_review"] = {
            "todo_id": f'{item["step_id"]}:{_item_attempt(item)}:{job_id}',
            "job_id": str(job_id), "status": "pending",
        }
    verifying = store.transition_goal_item(
        gid, step_id=item["step_id"], expected_version=item["version"],
        status="VERIFYING", lease_token=lease.token, checkpoint=cp,
        capacity_reserved=not local, error=None, next_wake_at=time.time(),
        extra_events=_quality_progress(task, item, job_id, cp) + [(EVT_JOB_TERMINAL, {
            "item_id": item["item_id"], "job_id": job_id,
            "state": status.get("state"),
            "exit_code": status.get("exit_code"),
            "provenance": "mock" if mode == "demo" else "contract"})])
    # Automatic QC ran inside the SR job. Its journal is ready to verify now.
    if verifying and (not local or has_quality):
        return _verify_item(state, goal, verifying, lease, cfg, mode)
    return verifying


def _monitor_due(state, goal, lease, cfg, mode):
    recheck_created = False
    items = state.store.list_due_goal_items(
        goal["goal_id"], statuses=("WAITING_SR", "VERIFYING"))
    for item in items:
        if goal.get("execution_owner") == "local_agent" and item["status"] == "VERIFYING":
            effect = item["checkpoint"].get("effect_review")
            if not effect:
                _verify_item(state, goal, item, lease, cfg, mode)
            elif goal["status"] == "CANCELLED":
                _park_effect(state, goal, item, lease, "批次已取消，效果回检未执行")
            continue
        updated = _monitor_item(state, goal, item, lease, cfg, mode)
        if updated and updated["status"] == "VERIFYING" and updated["checkpoint"].get("effect_review"):
            recheck_created = True
    return recheck_created


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------

def _build_report(goal, items, counts, mode):
    return {
        "workflow": goal["checkpoint"].get("workflow"),
        "manifest_ref": goal["checkpoint"].get("manifest_ref"),
        "mode": mode,
        "provenance": "mock" if mode == "demo" else "contract",
        "success_scope": _success_scope(mode),
        "generated_at": time.time(),
        "counts": counts,
        "items": [{
            "item_id": item["item_id"],
            "name": item["name"],
            "status": item["status"],
            "attempt": _item_attempt(item),
            "reused_result": item["checkpoint"].get("reused_result"),
            "external_job_id": item.get("external_job_id"),
            "verification": item.get("verification"),
            "error": item.get("error"),
            "capacity_reserved": item.get("capacity_reserved"),
            "land_constraint": ((item.get("checkpoint") or {}).get("land_constraint") or {}).get("stats"),
        } for item in items],
    }


def _write_report(goal_id, report):
    root = batch_manifest.artifact_root() / "reports"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{goal_id}.json"
    tmp = root / f"{goal_id}.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)
    return path.as_posix()


def _verify_batch(items, mode):
    """Aggregate only verified successes; no status alone is a verdict.

    An Item can be ``SUCCEEDED`` only after its layered verification ran.  This
    gate re-checks the persisted verdict so an old/patched row cannot turn the
    batch into a trustworthy success without the matching provenance.
    """
    provenance = "mock" if mode == "demo" else "contract"
    effective = [i for i in items if i["status"] != "SKIPPED"]
    bad = [i for i in effective if i["status"] not in {"SUCCEEDED", "NO_ISSUE"}]
    unverified = [
        i for i in effective
        if i["status"] == "SUCCEEDED"
        and ((i.get("verification") or {}).get("ok") is not True
             or (i.get("verification") or {}).get("provenance") != provenance)
    ]
    if bad or unverified:
        reasons = [f"{i['item_id']} is {i['status']}" for i in bad]
        reasons += [f"{i['item_id']} has no verified success"
                    for i in unverified]
        return {
            "ok": False,
            "provenance": provenance,
            "success_scope": _success_scope(mode),
            "reasons": reasons,
        }
    return {
        "ok": True,
        "provenance": provenance,
        "success_scope": _success_scope(mode),
        "items": len(effective),
        "skipped": len(items) - len(effective),
    }


def _settle(state, goal, lease, cfg, mode):
    store = state.store
    gid = goal["goal_id"]
    items = store.list_goal_items(gid)
    # Older experimental batches may already have a NO_ISSUE item without a
    # review ledger. Upgrade only this unfinished verification path on resume.
    if mode=="production":
        from backend.services import batch_quality
        for item in items:
            cp=item["checkpoint"]
            if (item["status"]=="NO_ISSUE" and not cp.get("quality_review_id")
                    and cp.get("detection",{}).get("analysis",{}).get("calibrationStatus")=="experimental-unvalidated"):
                try: batch_quality.enqueue_no_candidates(store,goal,item,lease)
                except (ValueError,OSError,KeyError) as exc: _block_item(state,goal,item,lease,"无候选审核恢复失败："+str(exc))
        items=store.list_goal_items(gid)
    counts = store.goal_item_status_counts(gid)
    remaining = {status for status in counts
                 if status not in CONVERGED and status not in PARKED}
    if remaining:
        reserved = store.count_reserved_slots(gid)
        capacity_full = reserved >= cfg["max_inflight_sr_jobs"]
        prepared = _preparing_count(items)
        can_prepare = (
            prepared < cfg["max_prepared_items"]
            and (counts.get("PENDING", 0) + counts.get("RETRY_WAIT", 0)) > 0)
        resource_waits = [i for i in items if i["status"] == "MASK_READY"
                          and i["checkpoint"].get("phase") == "WAITING_RESOURCE"]
        can_submit = (not capacity_full) and any(
            i["status"] == "MASK_READY" and i["checkpoint"].get("phase") != "WAITING_RESOURCE"
            and _review_allows_submit(i) for i in items)
        # "Draining" means the Producer genuinely cannot advance. An inflight
        # job alone must not stop N+1: keep dispensing until capacity and the
        # prepared window are both saturated.
        can_build_mask = any(i["status"] == "DETECTING"
                             and i["checkpoint"].get("phase") == "MASK_PENDING" for i in items)
        can_recheck = (goal.get("execution_owner") == "local_agent"
                       and counts.get("VERIFYING", 0) > 0)
        draining = not (can_prepare or can_submit or can_build_mask or can_recheck)
        target = "WAITING_EXTERNAL" if draining else "RUNNING"
        phase = "draining" if draining else "dispatching"
        copy = getattr(state, "nosr_copy", None)
        if draining and resource_waits:
            phase = "waiting_resource"
        review_only = (not resource_waits and remaining <= {"MASK_READY", "AWAITING_REVIEW"} and not can_submit
                       and (not copy or copy[0] != gid))
        if review_only and counts.get("AWAITING_REVIEW"):
            phase = "waiting_quality_review"
        elif review_only:
            phase = "waiting_review"
        wake = (time.time() + cfg["monitor_poll_interval"]
                if draining else time.time())
        # Local futures need collecting on the next scheduler pass, independently
        # of external SR polling and delayed resource probes.
        if any(r["goal_id"] == gid for r in (getattr(state, "batch_io_jobs", None) or {}).values()):
            wake = time.time()
        changed = goal["status"] != target or goal["phase"] != phase
        if draining and resource_waits:
            wake = min(wake, min(i.get("next_wake_at") or wake for i in resource_waits))
        with store.worker_transaction():
            if review_only:
                # A concurrent decision may already have woken this batch.
                versions = {i["item_id"]: i["version"] for i in items}
                if versions == {i["item_id"]: i["version"] for i in store.list_goal_items(gid)}:
                    wake = None
            store.arm_goal(
                gid, lease_token=lease.token, expected_version=lease.version,
                status=target, phase=phase, next_wake_at=wake,
                event_type=EVT_BATCH_PHASE if changed else None,
                event_payload={"status": target, "phase": phase,
                               "counts": counts} if changed else None)
        return False

    # Every item reached a terminal/parked state. Verify, then aggregate with
    # the documented priority: BLOCKED > FAILED > COMPLETED.
    active_copy = getattr(state, "nosr_copy", None)
    if active_copy and active_copy[0] == gid:
        return False
    if goal["status"] != "VERIFYING":
        goal = store.transition_goal(
            gid, "VERIFYING", phase="verifying", next_wake_at=time.time(),
            expected_version=lease.version, lease_token=lease.token,
            event_type=EVT_BATCH_PHASE,
            event_payload={"status": "VERIFYING", "phase": "verifying",
                           "counts": counts})
        if goal is None:
            return False
    cp = dict(goal["checkpoint"])
    report = _build_report(goal, items, counts, mode)
    cp.update({"producer_status": "DONE", "counts": counts,
               "monitoring_done": True})
    blocked = [i for i in items if i["status"] == "BLOCKED"]
    failed = [i for i in items if i["status"] in {"FAILED", "REVIEW_REJECTED"}]
    if blocked:
        cp["report"] = report
        cp["phase"] = "blocked"
        store.transition_goal(
            gid, "BLOCKED", checkpoint=cp, phase="blocked",
            expected_version=lease.version, lease_token=lease.token,
            release=True, error="; ".join(
                f"{i['item_id']}: {i.get('error') or 'blocked'}" for i in blocked),
            event_type=EVT_BATCH_PHASE,
            event_payload={"status": "BLOCKED", "phase": "blocked",
                           "counts": counts},
            extra_events=[(EVT_BATCH_REPORT, report)])
        return True
    if failed:
        cp["report"] = report
        cp["phase"] = "failed"
        store.transition_goal(
            gid, "FAILED", checkpoint=cp, phase="failed",
            expected_version=lease.version, lease_token=lease.token,
            release=True, error="; ".join(
                f"{i['item_id']}: {i.get('error') or 'failed'}" for i in failed),
            event_type=EVT_BATCH_PHASE,
            event_payload={"status": "FAILED", "phase": "failed",
                           "counts": counts},
            extra_events=[(EVT_BATCH_REPORT, report)])
        return True
    verification = _verify_batch(items, mode)
    if mode == "production":
        from backend.services import batch_quality
        human = batch_quality.verify_goal(store,goal)
        if not human["ok"]:
            cp["report"]=report
            store.transition_goal(gid,"BLOCKED",checkpoint=cp,phase="blocked",expected_version=lease.version,
                lease_token=lease.token,release=True,error="; ".join(human["reasons"]))
            return True
    try:
        report_ref = _write_report(gid, report)
    except OSError:
        report_ref = None
    cp.update({"report": report, "report_ref": report_ref,
               "phase": "done"})
    store.complete_verified_goal(
        gid, {**verification, "report_ref": report_ref},
        checkpoint=cp, phase="done",
        expected_version=lease.version, lease_token=lease.token, release=True,
        extra_events=[(EVT_BATCH_REPORT, report)])
    return True


# ---------------------------------------------------------------------------
# per-Goal passes
# ---------------------------------------------------------------------------

def _load(goal):
    manifest = batch_manifest.load_manifest(
        (goal["checkpoint"] or {}).get("manifest_ref") or "")
    return manifest, str(manifest.get("mode") or "demo")


def _process_batch(state, claimed, lease, allow_produce, choose=None):
    scope = current_lease.set(lease)
    store = state.store
    try:
        goal = lease.check(store)
        if goal["checkpoint"].get("pipeline") == "inspection":
            from backend.services.inspection_pipeline import process_inspection

            return {"produced": allow_produce and process_inspection(state, goal, lease, choose)}
        manifest, mode = _load(goal)
        cfg = batch_config(manifest)
        if choose is not None:
            cfg["max_inflight_sr_jobs"] = 1
        if allow_produce and mode != "production":
            ensure_execution_allowed(mode)
        # A resumed Goal must not inherit a stale monitoring_done marker from
        # an earlier pause; otherwise a later pause would skip its accepted
        # jobs. Producer activity re-opens the monitoring window.
        if (goal.get("checkpoint") or {}).get("monitoring_done"):
            cp = dict(goal["checkpoint"])
            cp["monitoring_done"] = False
            store.patch_goal_checkpoint(
                goal["goal_id"], cp, lease_token=lease.token,
                expected_version=lease.version, monitor_done=False,
                monitor_state=goal["status"])
        _reconcile_submitting(state, goal, lease)
        _collect_detections(state, goal, lease, cfg)
        recheck_created = _monitor_due(state, goal, lease, cfg, mode)
        _recover_resource_waits(state, goal, lease)
        waiting_nosr = _sync_nosr_stage(state, goal, lease, produce=allow_produce) if mode == "production" else ()
        produced = False
        if allow_produce and not recheck_created:
            produced = _produce_one(state, goal, lease, cfg, choose=choose, waiting_nosr=waiting_nosr)
        _settle(state, goal, lease, cfg, mode)
        return {"produced": bool(produced)}
    except LeaseLost:
        return {"produced": False}
    finally:
        current_lease.reset(scope)
        store.close_thread()


def _skip_pre_submit(state, goal, lease):
    """Cancelled items that never entered the external window are SKIPPED."""
    jobs = getattr(state, "batch_submit_jobs", None) or {}
    for key, record in list(jobs.items()):
        if record["goal_id"] == goal["goal_id"]:
            jobs.pop(key, None)
            record["future"].cancel()
    for item in state.store.list_goal_items(goal["goal_id"]):
        if item["status"] not in PRE_SUBMIT:
            continue
        cp = dict(item["checkpoint"])
        cp["phase"] = "SKIPPED"
        cp["exclusion_reason"] = "user_cancelled"
        state.store.transition_goal_item(
            goal["goal_id"], step_id=item["step_id"],
            expected_version=item["version"], status="SKIPPED",
            lease_token=lease.token, checkpoint=cp,
            capacity_reserved=0,
            event_payload={"reason": "user_cancelled"})


def _process_batch_monitor(state, claimed, lease):
    """PAUSED/CANCELLED: reconcile accepted jobs, never submit or rewrite status."""
    scope = current_lease.set(lease)
    store = state.store
    try:
        goal = lease.check(store)
        manifest, mode = _load(goal)
        try:
            cfg = batch_config(manifest)
        except BatchConfigError:
            cfg = {"max_inflight_sr_jobs": 1, "max_prepared_items": 1,
                   "detection_concurrency": 1, "max_attempts_per_item": 1,
                   "monitor_poll_interval": _env_float(
                       "SR_BATCH_MONITOR_POLL_SEC", 5.0),
                   "detection_timeout_sec": _env_float(
                       "SR_BATCH_IO_TIMEOUT_SEC", 30.0)}
        # Reconcile first: a cancelled batch may still own an accepted job.
        _reconcile_submitting(state, goal, lease)
        if goal["status"] == "CANCELLED":
            _skip_pre_submit(state, goal, lease)
            _collect_detections(state, goal, lease, cfg, allow_write=False)
        else:
            _collect_detections(state, goal, lease, cfg)
        _monitor_due(state, goal, lease, cfg, mode)
        if mode == "production":
            _sync_nosr_stage(state, goal, lease, produce=False)

        counts = store.goal_item_status_counts(goal["goal_id"])
        active = any(counts.get(name) for name in MONITORED)
        copy = getattr(state, "nosr_copy", None)
        active = active or bool(goal["status"] == "CANCELLED" and copy and copy[0] == goal["goal_id"])
        cp = dict(goal["checkpoint"])
        was_done = bool(cp.get("monitoring_done"))
        status_changed = cp.get("monitor_status") != goal["status"]
        cp["monitoring_done"] = not active
        cp["monitor_counts"] = counts
        cp["monitor_status"] = goal["status"]
        if not active and (not was_done or status_changed):
            store.patch_goal_checkpoint(
                goal["goal_id"], cp, lease_token=lease.token,
                expected_version=lease.version, monitor_done=True,
                monitor_state=goal["status"],
                event_type=EVT_BATCH_CONTROL,
                event_payload={
                    "status": goal["status"], "monitoring_done": True,
                    "counts": counts})
        else:
            store.patch_goal_checkpoint(
                goal["goal_id"], cp, lease_token=lease.token,
                expected_version=lease.version, monitor_done=bool(not active),
                monitor_state=goal["status"])
        return {"produced": False}
    except LeaseLost:
        return {"produced": False}
    finally:
        current_lease.reset(scope)
        store.close_thread()


# ---------------------------------------------------------------------------
# scheduling loop
# ---------------------------------------------------------------------------

def _renew_tick_lease(state, lease, seconds):
    with lease.lock:
        if not state.store.renew_goal(lease.goal_id, lease.token, lease.version,
                                      lease_sec=seconds):
            lease.stopped.set()


async def _run_leased(state, executor, fn, claimed, lease, seconds):
    loop = asyncio.get_running_loop()
    work = loop.run_in_executor(executor, fn, state, claimed, lease)
    try:
        while not work.done():
            done, _ = await asyncio.wait({work}, timeout=seconds / 3)
            if done:
                break
            await run_sync(_renew_tick_lease, state, lease, seconds)
        return await work
    finally:
        lease.stopped.set()
        await run_sync(state.store.release_goal, lease.goal_id, lease.token, lease.version)


def _rotate(goals, state):
    """Round-robin the producer starting point across Goals."""
    ordered = sorted(goals, key=lambda goal: goal["goal_id"])
    if not ordered:
        return ordered
    index = int(getattr(state, "batch_rr", 0)) % len(ordered)
    state.batch_rr = index + 1
    return ordered[index:] + ordered[:index]


async def batch_tick(state, *, execution_owner="worker", choose=None):
    """One serial Batch pass: monitor first, then at most one producer step."""
    if not hasattr(state, "batch_tick_lock"):
        state.batch_tick_lock = asyncio.Lock()
    async with state.batch_tick_lock:
        executor = getattr(state, "batch_executor", None)
        owned = executor is None
        if owned:
            executor = ThreadPoolExecutor(max_workers=1,
                                          thread_name_prefix="batch")
        try:
            seconds = max(0.5, float(os.getenv("SR_BATCH_LEASE_SEC", "60")))
            produced = False
            candidates = await run_sync(state.store.list_goals,
                    limit=200, statuses=CLAIMABLE, kinds=("batch",),
                    execution_owner=execution_owner, runnable_at=time.time())
            active = _rotate(candidates, state)
            for goal in active:
                claimed = await run_sync(state.store.claim_goal,
                    goal["goal_id"], "batch:" + uuid.uuid4().hex,
                    lease_sec=seconds, execution_owner=execution_owner)
                if not claimed:
                    continue
                lease = GoalLease(
                    claimed["goal_id"], claimed["lease_token"],
                    claimed["version"])
                try:
                    result = await _run_leased(
                        state, executor,
                        functools.partial(_process_batch,
                                          allow_produce=not produced, choose=choose),
                        claimed, lease, seconds)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Batch Goal %s failed during a producer pass",
                        claimed["goal_id"])
                    continue
                produced = produced or bool(
                    (result or {}).get("produced"))
            # Monitor-only pass: paused/cancelled Goals keep converging without
            # being re-claimed as runnable. Already-converged control rows are
            # filtered out in SQL before LIMIT, so a large finished backlog
            # cannot hide an older Goal that still owns a live job.
            monitoring = await run_sync(state.store.list_batch_monitor_goals,
                                        limit=200, execution_owner=execution_owner)
            for goal in _rotate(monitoring, state):
                claimed = await run_sync(state.store.claim_goal_monitor,
                    goal["goal_id"], "batch-monitor:" + uuid.uuid4().hex,
                    lease_sec=seconds, execution_owner=execution_owner)
                if not claimed:
                    continue
                lease = GoalLease(
                    claimed["goal_id"], claimed["lease_token"],
                    claimed["version"])
                try:
                    await _run_leased(
                        state, executor, _process_batch_monitor, claimed,
                        lease, seconds)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Batch Goal %s failed during a monitor-only pass",
                        claimed["goal_id"])
        finally:
            if owned:
                executor.shutdown(wait=True, cancel_futures=True)


async def batch_loop(state):
    state.batch_executor = ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="batch")
    if hasattr(state, "heavy_work"):
        state.heavy_work.loop = asyncio.get_running_loop()
        state.batch_io_executor = state.heavy_work.background_executor()
    _ensure_io_executor(state)
    try:
        while True:
            started = time.monotonic()
            try:
                await batch_tick(state)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Batch scheduler pass failed; retrying next pass (pid=%s, elapsed_ms=%.0f)",
                    os.getpid(), (time.monotonic() - started) * 1000)
            await asyncio.sleep(max(
                0.05, float(os.getenv("SR_BATCH_POLL_SEC", "1"))))
    finally:
        state.batch_executor.shutdown(wait=False, cancel_futures=True)
        io_executor = getattr(state, "batch_io_executor", None)
        if io_executor is not None:
            io_executor.shutdown(wait=False, cancel_futures=True)
        copy_executor = getattr(state, "nosr_copy_executor", None)
        if copy_executor is not None:
            copy = getattr(state, "nosr_copy", None)
            if copy:
                copy[4].set()
            copy_executor.shutdown(wait=False, cancel_futures=True)
