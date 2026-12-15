"""Durable Goal REST/SSE routes; execution lives in goal_worker."""
from __future__ import annotations
from typing import Optional

from starlette.concurrency import run_in_threadpool

import asyncio
import base64
import binascii
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from backend.services import batch_manifest, batch_snapshot
from backend.services import batch_quality
from backend.services.goal_worker import validate_acceptance
from backend.services.store import (BatchConflict, BatchControlConflict,
                                    ClarificationConflict)

router = APIRouter(prefix="/api/goals", tags=["goals"])
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}
ALLOWED = {
    "QUEUED": {"RUNNING", "CANCELLED", "PAUSED"},
    "RUNNING": {"WAITING_EXTERNAL", "WAITING_USER", "VERIFYING", "RETRY_WAIT", "COMPLETED", "FAILED", "BLOCKED", "PAUSED", "CANCELLED"},
    "WAITING_USER": {"CANCELLED"},
    "WAITING_EXTERNAL": {"RUNNING", "VERIFYING", "FAILED", "BLOCKED", "PAUSED", "CANCELLED"},
    "VERIFYING": {"RUNNING", "PAUSED", "CANCELLED", "COMPLETED", "FAILED", "BLOCKED", "RETRY_WAIT"},
    "RETRY_WAIT": {"RUNNING", "BLOCKED", "CANCELLED", "PAUSED"},
    "PAUSED": {"QUEUED", "CANCELLED"},
}

def _batch_item_checkpoint(item: dict) -> dict:
    return {
        "phase": item["status"],
        "attempt": 0,
        "source_lines": item.get("source_lines") or [],
        "name": item.get("name"),
        "scene_ref": item.get("scene_ref"),
        "target_image": item.get("target_image"),
        "reference_image": item.get("reference_image"),
        "config": item.get("config") or {},
        "exclusion_reason": item.get("exclusion_reason") or "",
    }


def _create_batch_goal(request: Request, body: dict):
    """Legacy batch create, now strictly a confirmed-plan start.

    There is no path from a frozen manifest straight to a running Goal: the
    caller must name a server-confirmed ``plan_id``.  This closes the old
    ``/api/goals`` bypass of both user confirmation and the execution gate.
    """
    from backend.services import repair_application

    # The confirmed plan carries the durable request key; a separate
    # client-supplied Idempotency-Key is no longer the idempotency source.
    plan_id = body.get("plan_id") or body.get("repair_plan_id")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise HTTPException(
            400, "batch Goal requires plan_id from a confirmed repair plan")
    store = request.app.state.store
    session_id = body.get("session_id")
    if (not isinstance(session_id, str) or not session_id
            or store.get_session(session_id) is None):
        raise HTTPException(403, "unknown session")
    plan = store.get_repair_plan(plan_id.strip())
    if plan is None:
        raise HTTPException(404, "repair plan not found")
    ref = body.get("manifest_ref")
    if ref and str(ref) != plan["manifest_ref"]:
        raise HTTPException(409, "manifest_ref does not match the confirmed plan")
    mode = body.get("mode")
    if mode and str(mode).strip().lower() != plan.get("mode"):
        raise HTTPException(409, "mode does not match the confirmed plan")
    if body.get("exclusions") not in (None, [], plan.get("exclusions")):
        raise HTTPException(409, "exclusions do not match the confirmed plan")
    try:
        result = repair_application.start_repair(
            store, plan_id.strip(), session_id=session_id,
            workspace=body.get("workspace"),
            workspace_version=body.get("workspace_version"),
            plan_version=body.get("plan_version"))
        # Legacy callers expect the persisted Goal row (with checkpoint), not
        # the compact projection returned by the Agent tool.
        return store.get_goal(result["goal"]["goal_id"]) or result["goal"]
    except KeyError as exc:
        raise HTTPException(404, "repair plan not found") from exc
    except repair_application.RepairPlanConflict as exc:
        raise HTTPException(409, {"message": str(exc),
                                  "reason": exc.reason}) from exc
    except repair_application.RepairBlocked as exc:
        raise HTTPException(409, {"message": str(exc),
                                  "reason": exc.reason}) from exc
    except repair_application.RepairError as exc:
        raise HTTPException(400, str(exc)) from exc
    except BatchConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("")
async def create_goal(request: Request):
    body = await request.json()
    return await run_in_threadpool(_create_goal_sync, request, body)


def _create_goal_sync(request, body):
    if not isinstance(body, dict): raise HTTPException(400,"body must be an object")
    if (body.get("workflow") == batch_manifest.WORKFLOW
            or body.get("manifest_ref")
            or body.get("plan_id") or body.get("repair_plan_id")):
        return _create_batch_goal(request, body)
    checkpoint=body.get("checkpoint") or {}
    if not isinstance(checkpoint, dict): raise HTTPException(400,"checkpoint must be an object")
    if "acceptance" in checkpoint:
        try: validate_acceptance(checkpoint["acceptance"])
        except ValueError as exc: raise HTTPException(400,str(exc)) from exc
    title=str(body.get("title") or body.get("prompt") or "")
    if not title: raise HTTPException(400,"title/prompt is required")
    key=request.headers.get("Idempotency-Key") or body.get("request_key")
    return request.app.state.store.create_goal(title=title, session_id=body.get("session_id"), request_key=key, checkpoint=body.get("checkpoint"), max_rounds=body.get("max_rounds",20), max_model_calls=body.get("max_model_calls",100))


@router.post("/batch-imports")
async def batch_import(request: Request):
    """Freeze a QC TXT import. This endpoint never creates or runs a Goal."""
    body = await request.json()
    return await run_in_threadpool(_batch_import_sync, request, body)


def _batch_import_sync(request, body):
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    text = body.get("text")
    encoded = body.get("content_base64")
    if text is not None and encoded is not None:
        raise HTTPException(400, "provide text or content_base64, not both")
    try:
        if encoded is not None:
            if not isinstance(encoded, str) or len(encoded) > 3 * 1024 * 1024:
                raise HTTPException(400, "content_base64 is missing or too large")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(400, "content_base64 is not valid base64") from exc
            result = batch_manifest.import_manifest(
                data=data, encoding=str(body.get("encoding") or "auto"),
                date=body.get("date"), product=body.get("product"),
                mode=str(body.get("mode") or "demo"), sources=body.get("sources"), strategy=body.get("strategy", "automatic"),
                detection_method=body.get("detection_method", "absdiff"), smart_options=body.get("smart_options"))
        elif text is not None:
            if not isinstance(text, str):
                raise HTTPException(400, "text must be a string")
            result = batch_manifest.import_manifest(
                text=text, date=body.get("date"), product=body.get("product"),
                mode=str(body.get("mode") or "demo"), sources=body.get("sources"), strategy=body.get("strategy", "automatic"),
                detection_method=body.get("detection_method", "absdiff"), smart_options=body.get("smart_options"))
        else:
            raise HTTPException(400, "text or content_base64 is required")
    except batch_manifest.ManifestError as exc:
        raise HTTPException(400, str(exc)) from exc
    return result

@router.post("/batch-inspections")
async def start_inspection(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    return await run_in_threadpool(_start_inspection, request.app.state.store, body)


def _start_inspection(store, body):
    from backend.services.inspection_pipeline import create_inspection

    session_id = body.get("session_id")
    manifest_ref = body.get("manifest_ref")
    request_key = body.get("request_key")
    if not isinstance(session_id, str) or not store.get_session(session_id):
        raise HTTPException(403, "unknown session")
    if not isinstance(manifest_ref, str) or not isinstance(request_key, str) or not request_key.strip():
        raise HTTPException(400, "manifest_ref and request_key are required")
    try:
        return create_inspection(store, batch_manifest.load_manifest(manifest_ref),
                                 manifest_ref, session_id, request_key)
    except BatchConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, KeyError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("")
def list_goals(request: Request, limit: int=100, session_id: Optional[str]=None,
               kind: Optional[str]=None, include_clarifications: bool=False):
    """Goal list.  ``kind=batch`` lets the Panel find an active batch without
    guessing that ``limit=1`` contains the newest non-terminal one."""
    store = request.app.state.store
    goals = store.list_goals(limit=max(1,min(limit,500)), session_id=session_id,
                             kinds=[kind] if kind else None)
    if include_clarifications:
        return [{**g, "clarifications": store.list_goal_clarifications(g["goal_id"])} for g in goals]
    return goals


@router.get("/pending-reviews")
def pending_reviews(request: Request, session_id: str, limit: int = 100, offset: int = 0):
    return request.app.state.store.pending_repair_reviews(session_id, limit, offset)


@router.get("/{goal_id}/clarifications")
def clarifications(goal_id: str, request: Request):
    store = request.app.state.store
    if not store.get_goal(goal_id):
        raise HTTPException(404, "goal not found")
    return store.list_goal_clarifications(goal_id)


@router.post("/{goal_id}/clarifications/{clarification_id}/respond")
async def respond(goal_id: str, clarification_id: str, request: Request):
    body = await request.json()
    return await run_in_threadpool(_respond_sync, goal_id, clarification_id, request, body)


def _respond_sync(goal_id, clarification_id, request, body):
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be an object")
    try:
        return request.app.state.store.respond_goal_clarification(goal_id, clarification_id,
            idempotency_key=request.headers.get("Idempotency-Key") or body.get("idempotency_key"),
            selected_option_id=body.get("selected_option_id"), answer_text=body.get("answer_text"))
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ClarificationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

@router.get("/{goal_id}")
def get_goal(goal_id: str, request: Request):
    goal=request.app.state.store.get_goal(goal_id)
    if not goal: raise HTTPException(404,"goal not found")
    return goal


def _batch_report_path(goal_id: str) -> Path:
    """Server-computed report location.  The client never supplies a path."""
    return batch_manifest.artifact_root() / "reports" / f"{goal_id}.json"


def _batch_report_info(goal_id: str) -> dict:
    path = _batch_report_path(goal_id)
    try:
        stat = path.stat()
    except OSError:
        return {"available": False, "updated_at": None}
    return {"available": True, "updated_at": stat.st_mtime}


@router.get("/{goal_id}/batch-snapshot")
def batch_snapshot_view(goal_id: str, request: Request):
    """Authoritative Batch progress projection.

    Counts, progress, the representative Item, active Jobs and ``last_seq`` are
    read in one SQLite transaction.  Report availability is a stat of the
    server-computed report path; it carries no business count.
    """
    snapshot = request.app.state.store.batch_snapshot(goal_id)
    if snapshot is None:
        raise HTTPException(404, "batch goal not found")
    if not snapshot["report"].get("repair_quality"):
        snapshot["report"] = _batch_report_info(goal_id)
    return snapshot


@router.get("/{goal_id}/batch-report")
def batch_report(goal_id: str, request: Request):
    """Controlled read-only full report.  Rejects non-batch Goals and never
    accepts a client-provided path."""
    store = request.app.state.store
    goal = store.get_goal(goal_id)
    if not goal or goal.get("kind") != "batch":
        raise HTTPException(404, "batch goal not found")
    items = store.list_goal_items(goal_id)
    if batch_snapshot.repair_report_ready(goal, items):
        report = batch_snapshot.repair_report(items, goal)
        from backend.api.paths import scene_id_abs

        for row in report["items"]:
            path = row.pop("target_path")
            has_images = row.pop("has_images")
            if path:
                scene_id = quote(scene_id_abs(path), safe='')
                row["scene_url"] = f"/api/scenes/{scene_id}/preview"
                if row["no_repair"]:
                    row["scene_thumbnail"] = f"{row['scene_url']}?div=32"
            if has_images and not row["no_repair"]:
                prefix = f"/api/goals/{quote(goal_id, safe='')}/batch-report/evidence/{quote(row['item_id'], safe='')}"
                row["images"] = {role: f"{prefix}/{role}" for role in ("pan", "nosr")}
        return report
    path = _batch_report_path(goal["goal_id"]).resolve()
    root = (batch_manifest.artifact_root() / "reports").resolve()
    if root not in path.parents:
        raise HTTPException(403, "report path is outside the batch artifact root")
    if not path.is_file():
        raise HTTPException(404, "batch report is not available yet")
    return FileResponse(path, media_type="application/json",
                        headers={"Cache-Control": "no-cache"})


@router.get("/{goal_id}/batch-report/evidence/{item_id}/{role}")
def batch_report_evidence(goal_id: str, item_id: str, role: str, request: Request):
    item = request.app.state.store.get_goal_item(goal_id, item_id)
    qc = ((item or {}).get("checkpoint") or {}).get("quality_closure") or {}
    value = ((qc.get("evidence") or {}).get("images") or {}).get(role)
    if role not in {"pan", "nosr"} or not value or not value.startswith("data:image/png;base64,"):
        raise HTTPException(404, "ROI evidence not available")
    return Response(base64.b64decode(value.split(",", 1)[1]), media_type="image/png",
                    headers={"Cache-Control": "private, max-age=3600"})

@router.get("/{goal_id}/events")
def events(goal_id: str, request: Request, after: Optional[int] = None,
           before: Optional[int] = None, limit: int = 500):
    """Paged Goal events.

    Forward (``after``) is the SSE catch-up direction; backward (``before``)
    is the recent-first history direction.  ``next_after``/``next_before`` are
    the client's only legal cursors: ``last_seq`` is a snapshot watermark, not
    a place the client may jump to without replaying the gap.
    """
    store = request.app.state.store
    if not store.get_goal(goal_id):
        raise HTTPException(404, "goal not found")
    try:
        return store.list_goal_events_page(
            goal_id, after=after, before=before, limit=min(limit, 1000))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

def _stream_finished(goal) -> bool:
    if not goal or goal["status"] not in TERMINAL:
        return False
    # A batch keeps emitting Monitor facts after PAUSED/CANCELLED.  Close the
    # stream only once the Monitor has actually settled, not when the Goal
    # status first becomes terminal.
    if goal.get("kind") == "batch":
        return batch_snapshot.monitoring_done(goal)
    return True


@router.get("/{goal_id}/events/stream")
async def event_stream(goal_id: str, request: Request, after: int=0):
    store = request.app.state.store
    if not await run_in_threadpool(store.get_goal, goal_id): raise HTTPException(404,"goal not found")

    async def gen():
        cursor=int(after)
        while True:
            rows=await run_in_threadpool(store.list_goal_events, goal_id, after=cursor, limit=100)
            if rows:
                for row in rows:
                    cursor=row["seq"]
                    yield "data: "+json.dumps(row,ensure_ascii=False)+"\n\n"
            goal=await run_in_threadpool(store.get_goal, goal_id)
            if _stream_finished(goal) and not rows: break
            if await request.is_disconnected(): break
            await asyncio.sleep(1)
    return StreamingResponse(gen(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@router.get("/{goal_id}/steps")
def steps(goal_id: str, request: Request):
    if not request.app.state.store.get_goal(goal_id): raise HTTPException(404,"goal not found")
    return request.app.state.store.list_goal_steps(goal_id)


@router.get("/{goal_id}/items")
def items(goal_id: str, request: Request, after_ordinal: int = 0,
          status: Optional[str] = None, limit: int = 200):
    """Business projection of batch Item steps; never returns artifact bytes."""
    goal = request.app.state.store.get_goal(goal_id)
    if not goal:
        raise HTTPException(404, "goal not found")
    statuses = [s for s in (status or "").split(",") if s] or None
    items = request.app.state.store.list_goal_items(
        goal_id, statuses=statuses, after_ordinal=after_ordinal, limit=limit)
    return {
        "goal_id": goal_id,
        "workflow": (goal.get("checkpoint") or {}).get("workflow"),
        "items": items,
        "next_after_ordinal": items[-1]["ordinal"] if items else after_ordinal,
    }


def _quality_item(request,goal_id,item_id):
    item=request.app.state.store.get_goal_item(goal_id,item_id)
    if not item: raise HTTPException(404,"batch item not found")
    return item


@router.get("/{goal_id}/quality-reviews")
def quality_reviews(goal_id:str,request:Request):
    store=request.app.state.store
    if not store.get_goal(goal_id): raise HTTPException(404,"goal not found")
    reviews=[]
    for item in store.list_goal_items(goal_id):
        review=batch_quality.review_for_item(store,item,verify=False)
        if not review: continue
        reasons=[]
        try: batch_quality.validate_current(store,review)
        except (ValueError,OSError,KeyError) as e: reasons.append(str(e))
        reviews.append({"review_id":review["review_id"],"item_id":item["item_id"],"name":item["name"],
            "scene_name":Path(item["checkpoint"]["scene_ref"]).name,"ordinal":item["ordinal"],
            "job_id":review["job_id"],"status":item["status"],"scene_decision":review["scene_decision"],
            "review_kind":review["binding"].get("kind","repair"),
            "version":review["version"],"current":not reasons,"reasons":reasons,
            "counts":{key:sum(r["decision"]==key for r in review["regions"]) for key in ("approved","rejected","pending")}})
    return {"goal_id":goal_id,"reviews":reviews}


@router.get("/{goal_id}/items/{item_id}/quality-review")
def quality_review(goal_id:str,item_id:str,request:Request,comparison:Optional[str]=None):
    from backend.api import paths
    from backend.services.batch_snapshot import current_effect_review
    store=request.app.state.store; item=_quality_item(request,goal_id,item_id)
    review=batch_quality.review_for_item(store,item,verify=False)
    if not review: raise HTTPException(404,"quality review not found")
    try: batch_quality.validate_current(store,review)
    except (ValueError,OSError,KeyError) as e: raise HTTPException(409,str(e)) from e
    b=review["binding"]
    effect = current_effect_review(item)
    images=[]
    pair = (("output", "pan"), ("nosr", "nosr"))
    if comparison == "effect":
        if not effect or not b.get("backup"):
            raise HTTPException(404, "paired effect evidence not found")
        pair = (("output", "pan"), ("backup", "pan"))
    for name,role in pair:
        file=b[name]; path=Path(file["path"])
        images.append({"id":paths.scene_id_abs(path),"name":path.name,"kind":"input" if role=="pan" else "nosr",
            "exists":True,"W":file["width"],"H":file["height"],"srcRev":file["revision"],
            "sizeBytes":file["size"],"rel":None,"hasPreview":False,"previewDiv":None,"mtime":None,"jpgUrl":None,
            "tourIdentity":batch_quality.image_identity(path,Path(b["output"]["path"]).parent.as_posix(),role),
            "image_key":file["image_key"]})
    audit=store._db().execute("SELECT request_key,payload,created_at FROM batch_quality_events WHERE review_id=? ORDER BY created_at",(review["review_id"],)).fetchall()
    return {**review,"images":images,"scene_path":Path(b["output"]["path"]).parent.as_posix(),
        **({"effect_review": effect} if effect else {}),
        "audit":[{"request_key":row[0],"payload":json.loads(row[1]),"created_at":row[2]} for row in audit]}


@router.post("/{goal_id}/items/{item_id}/quality-review")
async def quality_review_decide(goal_id:str,item_id:str,request:Request):
    body = await request.json()
    return await run_in_threadpool(_quality_review_decide_sync, goal_id, item_id, request, body)


def _quality_review_decide_sync(goal_id, item_id, request, body):
    if not isinstance(body,dict): raise HTTPException(400,"body must be an object")
    try:
        return batch_quality.decide(request.app.state.store,goal_id,item_id,body)
    except KeyError as e: raise HTTPException(404,str(e)) from e
    except (batch_quality.ReviewConflict,OSError) as e: raise HTTPException(409,str(e)) from e
    except ValueError as e: raise HTTPException(400,str(e)) from e

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _batch_overlay_refs(goal_id: str, item_id: str, request: Request):
    """Resolve one published batch Overlay through the artifact-root guard.

    The endpoint never accepts a path from the client.  The path comes from the
    Item checkpoint, must resolve inside the batch artifact root, and its
    content digest must match the manifest written next to it.  Only the small
    overlay PNG is served; the full-size Mask is not exposed to the Viewer.
    """
    store = request.app.state.store
    goal = store.get_goal(goal_id)
    if not goal:
        raise HTTPException(404, "goal not found")
    item = store.get_goal_item(goal_id, item_id)
    if not item:
        raise HTTPException(404, "batch item not found")
    cp = item.get("checkpoint") or {}
    mask = (cp.get("candidate_mask") if cp.get("land_constraint") else cp.get("mask")) or {}
    overlay_ref = mask.get("overlay") or {}
    overlay_value = overlay_ref.get("path")
    if not overlay_value:
        raise HTTPException(404, "item has no published Overlay")
    root = batch_manifest.artifact_root().resolve()
    overlay_path = Path(str(overlay_value)).resolve()
    if root not in overlay_path.parents:
        raise HTTPException(403, "Overlay path is outside the batch artifact root")
    if overlay_path.suffix.lower() != ".png" or not overlay_path.is_file():
        raise HTTPException(404, "Overlay file is missing")
    doc_path = overlay_path.parent / "overlay.json"
    try:
        doc = json.loads(doc_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(409, "Overlay manifest is unreadable") from exc
    if not isinstance(doc, dict):
        raise HTTPException(409, "Overlay manifest is malformed")
    if doc.get("contract_version") != "overlay.v1":
        raise HTTPException(409, "Overlay manifest version is unsupported")
    if doc.get("item_id") != item_id:
        raise HTTPException(409, "Overlay does not belong to this Item")
    doc_overlay = doc.get("overlay") or {}
    if Path(str(doc_overlay.get("file") or "")).name != overlay_path.name:
        raise HTTPException(409, "Overlay manifest names a different file")
    actual_sha = _sha256_file(overlay_path)
    if actual_sha != overlay_ref.get("sha256"):
        raise HTTPException(409, "Overlay digest does not match the checkpoint")
    if actual_sha != doc_overlay.get("sha256"):
        raise HTTPException(409, "Overlay digest does not match its manifest")
    doc_mask = doc.get("mask") or {}
    mask_name = Path(str(doc_mask.get("file") or "")).name
    mask_path = overlay_path.parent / mask_name
    if not mask_name or not mask_path.is_file():
        raise HTTPException(409, "Mask referenced by the Overlay is missing")
    mask_sha = _sha256_file(mask_path)
    if mask_sha != doc_mask.get("sha256") or mask_sha != mask.get("sha256"):
        raise HTTPException(409, "Mask digest does not match the Overlay/checkpoint")
    source_image_key = mask.get("source_image_key")
    source_revision = mask.get("source_revision")
    if not source_image_key or not source_revision:
        raise HTTPException(409, "Overlay is not bound to a frozen source image")
    image_size = doc.get("image_size") or {}
    if (image_size.get("width") != mask.get("width")
            or image_size.get("height") != mask.get("height")):
        raise HTTPException(409, "Overlay image size disagrees with the Mask")
    return item, mask, doc, overlay_path


@router.get("/{goal_id}/items/{item_id}/overlay")
def item_overlay(goal_id: str, item_id: str, request: Request):
    """Overlay metadata bound to Goal/Item/source identity.

    The Viewer matches ``source.image_key`` and ``source.revision`` against the
    image it is displaying; a newer PAN after a successful repair must not draw
    an older Overlay over it.
    """
    item, mask, doc, overlay_path = _batch_overlay_refs(
        goal_id, item_id, request)
    overlay = doc.get("overlay") or {}
    return {
        "contract_version": doc.get("contract_version"),
        "goal_id": goal_id,
        "item_id": item_id,
        "item_version": item.get("version"),
        "item_status": item.get("status"),
        "source": {
            "image_key": mask.get("source_image_key"),
            "revision": mask.get("source_revision"),
            "width": mask.get("width"),
            "height": mask.get("height"),
        },
        "image_size": doc.get("image_size"),
        "coordinate_space": doc.get("coordinate_space"),
        "scale": doc.get("scale"),
        "provenance": doc.get("provenance"),
        "detector_name": doc.get("detector_name"),
        "detector_version": doc.get("detector_version"),
        "candidates": doc.get("candidates") or [],
        "diagnostics": doc.get("diagnostics") or [],
        "mask": {
            "sha256": mask.get("sha256"),
            "width": mask.get("width"),
            "height": mask.get("height"),
            "foreground_pixels": mask.get("foreground_pixels"),
        },
        "overlay": {
            "url": (f"/api/goals/{quote(goal_id, safe='')}/items/"
                    f"{quote(item_id, safe='')}/overlay.png"),
            "sha256": overlay.get("sha256"),
            "width": overlay.get("width"),
            "height": overlay.get("height"),
            "scale": doc.get("scale"),
            "kind": "png",
        },
    }


@router.get("/{goal_id}/items/{item_id}/overlay.png")
def item_overlay_png(goal_id: str, item_id: str, request: Request):
    item, mask, doc, overlay_path = _batch_overlay_refs(
        goal_id, item_id, request)
    sha = (doc.get("overlay") or {}).get("sha256") or ""
    return FileResponse(
        overlay_path,
        media_type="image/png",
        headers={"Cache-Control": "no-cache", "ETag": f'"{sha}"'},
    )


@router.post("/{goal_id}/tool-intents")
async def tool_intent(goal_id: str, request: Request):
    body = await request.json()
    return await run_in_threadpool(_tool_intent_sync, goal_id, request, body)


def _tool_intent_sync(goal_id, request, body):
    if not request.app.state.store.get_goal(goal_id): raise HTTPException(404,"goal not found")
    name=str(body.get("tool_name") or "")
    if not name or "args" not in body: raise HTTPException(400,"tool_name and args are required")
    key=str(body.get("idempotency_key") or "")
    if not key: raise HTTPException(400,"idempotency_key is required")
    return request.app.state.store.create_tool_intent(goal_id=goal_id,step_id=body.get("step_id"),tool_name=name,args=body["args"],idempotency_key=key,side_effect_class=body.get("side_effect_class","READ_ONLY"),replay_policy=body.get("replay_policy","REPLAY_READ"))

@router.post("/{goal_id}/external-job")
async def external_job(goal_id: str, request: Request):
    """Associate an already submitted SR job after its id is durably known."""
    body = await request.json()
    return await run_in_threadpool(_external_job_sync, goal_id, request, body)


def _external_job_sync(goal_id, request, body):
    job_id=body.get("job_id")
    if job_id is None: raise HTTPException(400,"job_id is required")
    old=request.app.state.store.get_goal(goal_id)
    if not old: raise HTTPException(404,"goal not found")
    if old["status"] in TERMINAL: raise HTTPException(409,"goal is terminal")
    if old["status"] == "WAITING_USER": raise HTTPException(409,"answer the pending clarification first")
    if not request.app.state.store.get_sr_task_by_job(int(job_id)):
        raise HTTPException(400,"job must have a durable sr_tasks record")
    cp={**(old.get("checkpoint") or {}),"external_job_id":int(job_id)}
    result=request.app.state.store.transition_goal(goal_id,"WAITING_EXTERNAL",phase="waiting_external",checkpoint=cp,next_wake_at=time.time(),event_type="external_job_attached",event_payload={"job_id":int(job_id)},expected_version=old["version"],release=True)
    if result is None: raise HTTPException(409,"goal changed; reload before attaching job")
    return result

def _transition(goal_id, request, target):
    store=request.app.state.store; old=store.get_goal(goal_id)
    if not old: raise HTTPException(404,"goal not found")
    if target not in ALLOWED.get(old["status"], set()): raise HTTPException(409,f"invalid transition {old['status']} -> {target}")
    result=store.transition_goal(goal_id,target,phase=target.lower(),event_type=f"goal_{target.lower()}",expected_version=old["version"])
    if result is None: raise HTTPException(409,"goal changed; reload before transition")
    return result


async def _control(goal_id: str, request: Request, action: str):
    """One endpoint family for both Goal kinds.

    Batch Goals use the independent ``control_revision`` (not ``goal.version``,
    which the scheduler bumps every tick).  Ordinary Goals keep the legacy
    status-transition behavior.
    """
    raw = await request.body()
    return await run_in_threadpool(_control_sync, goal_id, request, action, raw)


def _control_sync(goal_id, request, action, raw):
    store = request.app.state.store
    goal = store.get_goal(goal_id)
    if not goal:
        raise HTTPException(404, "goal not found")
    if goal.get("kind") != "batch":
        if action == "pause":
            return _transition(goal_id, request, "PAUSED")
        if action == "resume":
            return _transition(goal_id, request, "QUEUED")
        if goal["status"] in TERMINAL:
            return goal
        return store.transition_goal(goal_id, "CANCELLED", phase="cancelled",
                                     event_type="goal_cancelled")

    body = {}
    if raw:
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, "body must be valid JSON") from exc
        if not isinstance(body, dict):
            raise HTTPException(400, "body must be an object")
    expected = body.get("expected_version", body.get("expected_revision"))
    try:
        result = store.batch_control(goal_id, action, expected)
    except BatchControlConflict as exc:
        detail = {
            "message": str(exc), "reason": exc.reason,
            "control_revision": (batch_snapshot.control_revision(exc.goal)
                                 if exc.goal else None),
        }
        raise HTTPException(
            400 if exc.reason == "missing_revision" else 409, detail) from exc
    if result is None:
        raise HTTPException(404, "batch goal not found")
    updated = result["goal"]
    return {
        "goal": updated,
        "changed": result["changed"],
        "control_revision": batch_snapshot.control_revision(updated),
        "monitoring_done": batch_snapshot.monitoring_done(updated),
    }


@router.post("/{goal_id}/pause")
async def pause(goal_id: str, request: Request):
    return await _control(goal_id, request, "pause")


@router.post("/{goal_id}/resume")
async def resume(goal_id: str, request: Request):
    return await _control(goal_id, request, "resume")


@router.post("/{goal_id}/cancel")
async def cancel(goal_id: str, request: Request):
    return await _control(goal_id, request, "cancel")



@router.post("/{goal_id}/items/{item_id}/review")
async def review_batch_item(goal_id: str, item_id: str, request: Request):
    body = await request.json()
    return await run_in_threadpool(_review_batch_item_sync, goal_id, item_id, request, body)


def _review_batch_item_sync(goal_id, item_id, request, body):
    if not isinstance(body, dict) or type(body.get("expected_version")) is not int:
        raise HTTPException(400, "expected_version is required")
    if not isinstance(body.get("decision"), str) or body.get("decision") not in {"approve", "exclude"}:
        raise HTTPException(400, "decision must be approve or exclude")
    try:
        return request.app.state.store.review_batch_item(
            goal_id, item_id, body["expected_version"], body["decision"], region_id=body.get("region_id"))
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
