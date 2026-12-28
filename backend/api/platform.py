"""阶段5 API：工具直调 + 聊天(SSE) + 共享任务队列(REST/SSE) + 掩码落盘。

契约基准：docs/planning/api-contract.md（§2 端点清单总览 / §3 细节 / §4 机制）。
挂载在 create_app 返回的 FastAPI 实例上；运行时状态挂在 app.state
（store/cfg/会话锁/SSE 订阅者），由 create_app 初始化、lifespan
启动轮询。各端点只依赖 env + request.app.state —— 模块层不持有跨 app 状态。

实现要点
--------
* 聊天 SSE：`run_loop` 是同步阻塞函数 → `asyncio.to_thread` 跑；on_step 缝
  经 `loop.call_soon_threadsafe` 把事件推给本连接 asyncio.Queue，主协程逐帧
  yield 成 SSE（api-contract.md §4.1/§4.2）。会话串行：进程内 per-session
  asyncio.Lock，占用期再 POST → 409。
* 队列状态：SUBMITTING/PENDING/RUNNING/COMPLETED/FAILED/UNKNOWN（§3.3）。
  sr_tasks.status 列语义升级为展示状态（幂等层只读 job_id，无回归）。
  GET /api/queue 读取数据库快照。lifespan 轮询（SR_QUEUE_POLL_SEC）校准活动任务，
  状态变化持久化后广播。
* 队列「耗时」= 本次运行的时间窗（sr_tasks.started_at → finished_at，见
  _task_state 的两个锚点），不是行的年龄 —— 一行 = 一个指纹，重复提交复用同一行，
  行的 created_at 停在第一次提交（2026-09-18 修的正是把它当耗时用）。
* 广播 = 进程内 set[subscriber]，每订阅者持 (注册时运行 loop, asyncio.Queue)；
  `_broadcast` 从任意线程用 call_soon_threadsafe 入队，断开的订阅者被丢弃。

说明：为保持单个请求内清晰，各同步端点的参数统一命名 `request: Request`，
运行时状态解包成局部 `state = request.app.state`（Starlette State）；helper
一律收 `state`，不再出现 app/Request/State 混用。
"""

from __future__ import annotations
import logging
from typing import Optional

import asyncio
import contextlib
from dataclasses import replace
import json
import math
import re
import os
import stat
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from backend.agent import loop as loop_mod
from backend.api import paths
from backend.api.paths import PathDeniedError
from backend.config import sr_runtime
from backend.contracts.viewer_context import normalize_viewer_context
from backend.pathguard import (
    ensure_allowed, normalize_submit_path, to_posix_array_path)
from backend.services import chat_images
from backend.services import local_exec
from backend.services import mask as mask_svc
from backend.services import plugins as plugin_svc
from backend.services import run_sr as run_sr_svc
from backend.services import scene_search
from backend.services.skills import load_catalog
from backend.services.tool_results import STRUCTURED_HISTORY_TOOLS
from backend.services import slurm
from backend.services import sr_timing
from backend.services.async_work import run_sync
#: 掩码命名的唯一实现搬到了 services（REST 与 agent 工具两个入口都要用同一份
#: 推导，见 scene_search.derived_mask_path）；这里转出给既有调用方
#: （本模块 bake_mask / _norm_sr_params、api/app.py::resolve）。
from backend.services.scene_search import derived_mask_path, mask_stem
from backend.tools import build_builtin_registry, run_sr as run_sr_tool
from backend.tools.contract import list_tools

router = APIRouter()

_SENTINEL = object()


class _Subscriber:
    """One /api/queue/events connection: (注册时运行 loop, asyncio.Queue).

    Plain object so it is hashable (kept in a set); broadcast enqueues via its
    loop with call_soon_threadsafe (safe from any thread)."""

    __slots__ = ("loop", "q")

    def __init__(self, loop, q):
        self.loop = loop
        self.q = q


# --------------------------------------------------------------------------
# SSE framing + 广播
# --------------------------------------------------------------------------
def _frame(event: dict) -> str:
    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"


def _sse_headers() -> dict:
    return {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",     # nginx: 关缓冲，SSE 逐帧透传
        "Connection": "keep-alive",
    }


def _broadcast(state, event: dict) -> None:
    """Fan one event out to every connected /api/queue/events subscriber.

    Thread-safe: subscribers enqueue via the loop they were registered on
    (call_soon_threadsafe), so callers from threadpool / poller / event loop
    all work. A subscriber whose loop is gone (connection dropped) is dropped.
    """
    payload = _frame(event)
    for sub in list(state.subscribers):
        try:
            sub.loop.call_soon_threadsafe(sub.q.put_nowait, payload)
        except Exception:  # noqa: BLE001 — dead connection, drop it
            state.subscribers.discard(sub)


#: States a cancel can leave alone. Anything else — including UNKNOWN, which is
#: what a restarted sr-api reports for a job it no longer has a record of — must
#: not be answered with a bare "cancelled: false" (see cancel_queue).
_TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED")

#: 会写 finished_at 的显示态。UNKNOWN 不算：调度器一时没有记录、判定文件还没落盘
#: 都可能是**假的**「已结束」，之后还会翻成 COMPLETED/FAILED（§一 "C 方案"）。
_RUN_ENDED_STATES = ("COMPLETED", "FAILED")


def _queue_state(st: dict) -> str:
    """Map a slurm.job_status dict onto the queue display state machine (§3.3).

    squeue PENDING → PENDING；其它 active → RUNNING；sacct COMPLETED →
    COMPLETED；其它 terminal（FAILED/CANCELLED/TIMEOUT/OOM…）→ FAILED；
    调度器无记录 → UNKNOWN。
    """
    raw = (st.get("state") or "").upper()
    if raw == "UNKNOWN":
        return "UNKNOWN"
    if st.get("active"):
        return "PENDING" if raw == "PENDING" else "RUNNING"
    return "COMPLETED" if raw == "COMPLETED" else "FAILED"


def _task_state(state, task: dict, *, active_snapshot=None) -> tuple[str, bool, Optional[dict]]:
    """Calibrate one sr_task row against the scheduler.

    Returns (state, changed, fresh_row) — `fresh_row` 是这次**写回后**从库里读回的
    那一行（没写就是 None）。调用方必须拿它去答：传进来的 `task` 是写之前的快照，
    用它算/回显时间戳，第一次 GET 会给出写之前的值，与随后的 SSE 帧、下一次 GET
    都对不上。

    Persists a change before broadcasting a job_update frame. A task with no
    job_id (interrupted submit) has no scheduler record — surface its stored
    status verbatim and never invent a terminal state for it.

    以持久状态为基准，写失败由下一轮校准重试。
    """
    task_id = task["task_id"]
    if task["job_id"] is None:
        return (task.get("status") or "UNKNOWN").upper(), False, None
    prev = (task.get("status") or "").upper() or None
    try:
        # Terminal states come from the job's own verdict file, which lives in
        # the task's <DatarootLQ>/Debug/ — hence query_job_status(task=…)
        # rather than a bare slurm.job_status (§一 "C 方案").
        kwargs = {} if active_snapshot is None else {"active_snapshot": active_snapshot}
        st = run_sr_svc.query_job_status(task["job_id"], task=task, **kwargs)
    except Exception:  # noqa: BLE001 — scheduler hiccup → keep last known
        return prev or "UNKNOWN", False, None
    state_name = _queue_state(st)
    # Composition finishes before QC, while the scheduler still reports RUNNING.
    if state_name == "RUNNING" and (task.get("params") or {}).get("repair_quality") and state.subscribers:
        duration = _quality_sr_elapsed(task)
        if duration is not None:
            _broadcast(state, {"type": "sr_elapsed", "task_id": task_id,
                               "job_id": task["job_id"], "seconds": duration})
    if state_name == prev:
        return state_name, False, None
    reason = run_sr_svc.task_failure_reason(task, st) if state_name == "FAILED" else None
    try:
        # 本次运行的时间窗就钉在这两个转换点上：首次看到 RUNNING = 排队结束、真开始
        # 跑；看到终态 = 跑完。`prev != "RUNNING"` 让重排队（Slurm requeue）只以
        # 后一次 RUNNING 为起点，而重启后 prev 来自库里存的状态 —— 库已经是 RUNNING
        # 的（重启前就观测到过）不会被重新计时。
        fresh = state.store.set_sr_task_state(
            task_id, state_name,
            mark_started=state_name == "RUNNING" and prev != "RUNNING",
            mark_finished=state_name in _RUN_ENDED_STATES, failure_reason=reason,
            expected=(task["job_id"], task.get("status")))
    except Exception:
        logging.getLogger(__name__).exception("Queue state write failed for task %s", task_id)
        return state_name, False, None
    if fresh is None:
        return state_name, False, None
    frame = {"type": "job_update", "task_id": task_id,
             "job_id": task["job_id"], "state": state_name,
             "prev_state": prev,
             "ok": state_name in ("PENDING", "RUNNING", "COMPLETED"),
             "error": reason if state_name == "FAILED" else "state=UNKNOWN" if state_name == "UNKNOWN" else None}
    if state_name == "COMPLETED":
        params = task.get("params") or {}
        body_name = params.get("repair_body_name")
        if not body_name and params.get("lq_path"):
            try:
                body = scene_search.body_path(params["lq_path"])
                body_name = body.name if body and body.is_file() else None
            except OSError:
                logging.getLogger(__name__).warning("Cannot resolve SR body for task %s", task_id)
        if body_name and body_name.lower() == "pan.tif":
            frame["sc_reminder"] = True
    # 帧必须带上这次写库的时间戳（updated_at + 耗时用的 started_at/finished_at）。
    # 只推 state 的话，客户端手上的还是上一次 GET 的快照，耗时列要么退化成「0 秒」
    # （2026-09-17 真机），要么停在上一次运行的数字上。写库成功才带：写失败时库里
    # 没变，凭本地时钟发一个只会让界面与库对不上。
    if fresh is not None:
        for col in ("updated_at", "started_at", "finished_at"):
            frame[col] = fresh.get(col)
    _broadcast(state, frame)
    return state_name, True, fresh


def _run_dataroot(task: dict) -> Optional[str]:
    """The directory the job actually works in — its private copy when the
    sandbox is on, otherwise lq_path itself.

    Surfaced because the two differ: the queue row shows the path the user
    typed, but with SR_SANDBOX_ROOT set the product lands in the copy, so
    "where is my result" has to be answerable from the API. Never raises —
    the sandbox env may have changed since the task was created.
    """
    p = task.get("params") or {}
    try:
        sandbox = run_sr_svc.sandbox_scene_paths(p.get("lq_path"),
                                                 task.get("fingerprint"))
    except ValueError:
        return None
    return (sandbox or {}).get("scene") or p.get("lq_path")


def _task_view(task: dict) -> dict:
    """Project an sr_task row onto the /api/queue response shape (params subset)."""
    state_name = (task.get("status") or "UNKNOWN").upper()
    p = task.get("params") or {}
    return {
        "task_id": task["task_id"], "fingerprint": task["fingerprint"],
        "session_id": task["session_id"], "job_id": task["job_id"],
        "state": state_name,
        "failure_reason": (task.get("failure_reason") or None) if state_name == "FAILED" else None,
        "params": {
            "lq_path": p.get("lq_path"),
            "mask_path": p.get("mask_path"),
            "sr_scale": p.get("sr_scale", 2),
            "suffix": p.get("suffix", ""),
            "gpu": p.get("gpu", 0),
            "cloud_limit": p.get("cloud_limit", 80),
            "delete_ori": p.get("delete_ori", False),
            **({"normalize_uint16": True} if p.get("normalize_uint16") else {}),
            **({"model": p["model"]} if p.get("model") else {}),
            "grid_align": p.get("grid_align", True),
        },
        "run_dataroot": _run_dataroot(task),
        "config_xml": task["config_xml"], "batch_script": task["batch_script"],
        "log_dir": task["log_dir"],
        "created_at": task["created_at"], "updated_at": task["updated_at"],
        # 本次运行的时间窗（首次观测到 RUNNING → 终态落库）。NULL = 没观测到开始
        # （整段运行期间 sr-api 不在场，或这一行是加这两列之前建的）—— 客户端显示
        # 「—」，不拿 created_at 顶替：那个值是**行**的生日，复用行会退化成行龄。
        "started_at": task["started_at"], "finished_at": task["finished_at"],
        **({"sr_elapsed_seconds": _quality_sr_elapsed(task)} if p.get("repair_quality") else {}),
        # 产物预览的服务端急生成进度（api-contract §4.x）。null = 没生成过；
        # running / done / skipped / failed 见 `preview_note` 里那句人话。
        # 与 `state` 无关：作业跑完了、预览也可能因为沙箱/产物缺失/目录不可写而没生成。
        "preview_state": task.get("preview_state"),
        "preview_note": task.get("preview_note"),
    }


def _quality_sr_elapsed(task: dict) -> Optional[float]:
    from SR_code.variants import repair_quality

    config = task.get("config_xml")
    if not config:
        return None
    try:
        record = json.loads(repair_quality.journal_path(config).read_text(encoding="utf-8"))
        spec = task["params"]["repair_quality"]
        if any(record.get(key) != spec.get(key) for key in ("item_id", "version", "baseline")):
            return None
        duration = record.get("sr_elapsed_seconds")
        if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0:
            return duration
    except (OSError, ValueError, AttributeError):
        pass
    return None


# --------------------------------------------------------------------------
# 3.1 工具
# --------------------------------------------------------------------------
def _context(request: Request):
    context = getattr(request.app.state, "context", None)
    if context is not None:
        return context
    return None


def _tool_registry(request: Request):
    context = _context(request)
    if context is not None:
        return context.tool_registry
    registry = getattr(request.app.state, "tool_registry", None)
    return registry if registry is not None else build_builtin_registry()
def _machine_id(request: Request) -> str:
    """Resolve the caller's machine identity for tool/plugin selection.

    The header is intentionally explicit so a future machine Agent can use the
    same API without changing the REST shape. Authentication of this identity
    belongs to deployment middleware; this layer validates its syntax and keeps
    state machine-scoped.
    """
    try:
        headers = getattr(request, "headers", {})
        value = plugin_svc.machine_id_from_header(headers.get("X-Machine-ID"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    plugin_svc.ensure_machine(request.app.state.store, value)
    return value


def _developer_mode(request: Request) -> bool:
    return request.headers.get("X-Developer-Mode", "").strip() == "1"


def _guard_machine_access(request: Request, machine_id: str) -> None:
    """Normal users can only inspect/control the API host's machine."""
    if machine_id != plugin_svc.LOCAL_MACHINE_ID and not _developer_mode(request):
        raise HTTPException(status_code=403,
                            detail="只有开发者模式可以查看或控制其他机器")


def _visible_tools(request: Request):
    machine_id = _machine_id(request)
    allowed = plugin_svc.enabled_plugin_ids(request.app.state.store, machine_id)
    return [t for t in _tool_registry(request).list() if t.name in allowed]


@router.get("/api/tools")
def list_tools_endpoint(request: Request):
    return {"machine_id": _machine_id(request),
            "tools": [t.manifest_entry() for t in _visible_tools(request)]}


@router.get("/api/tools/by-machine")
def list_machine_tools_endpoint(request: Request):
    return {"machine_id": _machine_id(request),
            "tools": [t.manifest_entry() for t in _visible_tools(request)]}


@router.post("/api/tools/{name}")
async def call_tool_endpoint(name: str, request: Request):
    registry = _tool_registry(request)
    visible = await run_in_threadpool(_visible_tools, request)
    tool = next((t for t in visible if t.name == name), None)
    if tool is None:
        raise HTTPException(status_code=404,
                            detail=f"工具不存在或未在当前机器启用：{name}")
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="请求体须为合法 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体须为 JSON 对象")
    # 工具业务错误仍作为 HTTP 200 的契约结果返回；只有 JSON 语法、未知工具
    # 等传输层错误使用 HTTP 错误码。
    if name == "fix_bad_lines":
        from functools import partial
        return await request.app.state.heavy_work.run(
            partial(registry.invoke, name, body, source="rest"))
    return await run_in_threadpool(registry.invoke, name, body, source="rest")


@router.get('/api/skills')
def list_skills_endpoint():
    catalog = load_catalog()
    return {'schema_version': 1, 'skills': [s.metadata() for s in catalog.skills.values()],
            'diagnostics': catalog.diagnostics,
            'tools_url': '/api/tools', 'invoke_url_template': '/api/tools/{name}'}


@router.get('/api/skills/{name}')
def read_skill_endpoint(name: str, resource: str = 'SKILL.md'):
    catalog = load_catalog()
    if name not in catalog.skills:
        raise HTTPException(status_code=404, detail=f'unknown skill: {name}')
    try:
        return catalog.read(name, resource)
    except (ValueError, OSError, UnicodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/api/skills/{skill_name}/tools/{name}')
async def call_skill_tool_endpoint(skill_name: str, name: str, request: Request):
    if skill_name not in load_catalog().skills:
        raise HTTPException(status_code=404, detail=f'unknown skill: {skill_name}')
    # Exactly the same machine/plugin visibility and execution boundary as REST.
    return await call_tool_endpoint(name, request)


@router.post("/api/context/validate")
async def validate_context_endpoint(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="请求体须为合法 JSON 对象")
    try:
        context = normalize_viewer_context(body)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "schema_version": context["schema_version"], "context": context}


# --------------------------------------------------------------------------
# 3.1a 插件控制面
# --------------------------------------------------------------------------
@router.get("/api/machines")
def list_machines_endpoint(request: Request):
    machines = request.app.state.store.list_machines()
    if not _developer_mode(request):
        machines = [m for m in machines
                    if m["machine_id"] == plugin_svc.LOCAL_MACHINE_ID]
    return {"current_machine_id": plugin_svc.LOCAL_MACHINE_ID,
            "machines": machines}


@router.post("/api/machines/register", status_code=201)
async def register_machine_endpoint(request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_register_machine_endpoint_sync, request, body)


def _register_machine_endpoint_sync(request, body):
    machine_id = body.get("machine_id")
    if not isinstance(machine_id, str):
        raise HTTPException(status_code=400, detail="machine_id 必填")
    try:
        machine = plugin_svc.ensure_machine(
            request.app.state.store, machine_id,
            name=body.get("name"), status="online",
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return machine


@router.post("/api/machines/{machine_id}/heartbeat")
async def machine_heartbeat_endpoint(machine_id: str, request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_machine_heartbeat_endpoint_sync, machine_id, request, body)


def _machine_heartbeat_endpoint_sync(machine_id, request, body):
    try:
        machine = plugin_svc.ensure_machine(
            request.app.state.store, machine_id,
            name=body.get("name"), status="online",
            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return machine


@router.get("/api/plugins")
def list_plugins_endpoint(request: Request):
    machine_id = request.query_params.get("machine_id") or _machine_id(request)
    try:
        machine_id = plugin_svc.validate_machine_id(machine_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _guard_machine_access(request, machine_id)
    return {"machine_id": machine_id,
            "plugins": plugin_svc.catalog_with_machine_state(
                request.app.state.store, machine_id)}


@router.post("/api/machines/{machine_id}/plugins/{plugin_id}/actions")
async def plugin_action_endpoint(machine_id: str, plugin_id: str,
                                 request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_plugin_action_endpoint_sync, machine_id, plugin_id, request, body)


def _plugin_action_endpoint_sync(machine_id, plugin_id, request, body):
    try:
        machine_id = plugin_svc.validate_machine_id(machine_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _guard_machine_access(request, machine_id)
    action = body.get("action")
    if not isinstance(action, str):
        raise HTTPException(status_code=400,
                            detail="action 必须是 install/enable/disable/uninstall")
    try:
        op = plugin_svc.request_operation(
            request.app.state.store, machine_id, plugin_id,
            action=action, version=body.get("version"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return op


@router.get("/api/plugin-operations")
def list_plugin_operations_endpoint(request: Request):
    machine_id = request.query_params.get("machine_id")
    status = request.query_params.get("status")
    return {"operations": request.app.state.store.list_plugin_operations(
        machine_id=machine_id, status=status)}


@router.get("/api/machines/{machine_id}/plugin-operations")
def pending_plugin_operations_endpoint(machine_id: str, request: Request):
    """Queue consumed by a future machine Agent.

    ``claim=true`` changes PENDING to RUNNING atomically so two Agent polls do
    not execute the same installation twice.
    """
    try:
        machine_id = plugin_svc.validate_machine_id(machine_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    claim = request.query_params.get("claim", "false").lower() == "true"
    operations = (request.app.state.store.claim_plugin_operations(machine_id)
                  if claim else request.app.state.store.list_plugin_operations(
                      machine_id=machine_id, status="PENDING"))
    return {"machine_id": machine_id, "operations": operations}


@router.post("/api/plugin-operations/{operation_id}/result")
async def plugin_operation_result_endpoint(operation_id: int,
                                           request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_plugin_operation_result_endpoint_sync, operation_id, request, body)


def _plugin_operation_result_endpoint_sync(operation_id, request, body):
    status = body.get("status")
    actual_state = body.get("actual_state")
    if status not in {"COMPLETED", "FAILED"}:
        raise HTTPException(status_code=400, detail="status 必须为 COMPLETED 或 FAILED")
    if actual_state not in {"enabled", "disabled", "uninstalled", "unknown"}:
        raise HTTPException(status_code=400, detail="actual_state 无效")
    op = request.app.state.store.finish_plugin_operation(
        operation_id, status=status, actual_state=actual_state,
        result=body.get("result") if isinstance(body.get("result"), dict) else {},
        error=str(body.get("error")) if body.get("error") else None)
    if op is None:
        raise HTTPException(status_code=404, detail="插件操作不存在")
    return op


# --------------------------------------------------------------------------
# 3.2 聊天
# --------------------------------------------------------------------------
def _session_or_404(state, session_id: str) -> dict:
    sess = state.store.get_session(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return sess


_TOOL_FEEDBACK_FIELDS = {
    "manage_collection": ("action",),
    "control_viewer": ("action",),
    "production_report": ("action", "start", "end", "total", "counts", "daily",
                          "missing_days", "visual_checked", "unknown", "unchecked", "exported"),
    "search_scenes": ("count",),
    "get_current_image_info": (),
    "restore_repair": ("available", "reason", "body", "backup"),
    "sr_job_status": ("job_id", "state", "active", "exit_code"),
    "fix_bad_lines": ("count", "axis"),
    "read_skill": ("name",),
    "read_skill_resource": ("name", "resource"),
    "inspect_gf_repair_context": ("status",),
}
_TOOL_EXECUTION_CODES = ("not_executed", "external_unknown")


def _project_message(seq: int, wire: dict, name_of_call: dict) -> dict:
    """Map one wire message onto the frontend GET /messages projection."""
    role = wire["role"]
    if role == "user":
        content = wire.get("content", "")
        if not isinstance(content, list):
            # 纯文字的老形状：投影逐字不变（老行/纯文字回合都不该多出字段）
            return {"seq": seq, "role": "user", "content": content}
        # 带截图：content 是 OpenAI block 列表，拆成文本 + 图片 URL（§3.2.1）
        text, images = chat_images.split_content(content)
        out = {"seq": seq, "role": "user", "content": text}
        if images:
            out["images"] = images
        return out
    if role == "assistant":
        tcs = [{"id": tc.get('id'), "name": tc["function"]["name"],
                "arguments": loop_mod._parse_args(tc["function"]["arguments"])}
               for tc in wire.get("tool_calls") or []]
        return {"seq": seq, "role": "assistant",
                "content": wire.get("content"),
                "tool_calls": tcs or None}
    if role == "tool":
        try:
            payload = json.loads(wire["content"])
        except (TypeError, ValueError):
            payload = {"ok": False, "data": None, "error": str(wire["content"])}
        tool_name = name_of_call.get(wire.get("tool_call_id"))
        structured = tool_name in STRUCTURED_HISTORY_TOOLS | {
            'prepare_repair', 'start_repair', 'read_tool_result',
        }
        data = payload.get("data")
        if tool_name in _TOOL_FEEDBACK_FIELDS and isinstance(data, dict):
            structured = True
            facts = {key: data[key] for key in _TOOL_FEEDBACK_FIELDS[tool_name] if key in data}
            if tool_name == "fix_bad_lines":
                facts["output_written"] = bool(data.get("output_path"))
            if tool_name == "get_current_image_info" and isinstance(data.get("image"), dict):
                facts["image"] = {"name": data["image"].get("name")}
            if tool_name == "inspect_gf_repair_context":
                if data.get('status') in ('active_work', 'blocked', 'needs_reconciliation'):
                    for field, key in (('repair_target', 'scene_id'), ('repair_history', 'goal_id')):
                        source = data.get(field)
                        if isinstance(source, dict) and isinstance(source.get(key), str):
                            facts[field] = {key: source[key]}
                execution = data.get("execution")
                if isinstance(execution, dict):
                    facts["execution"] = {"next_action": execution.get("next_action")}
                if isinstance(data.get("blocking"), list):
                    facts["blocking"] = [{"message": row["message"][:250]} for row in data["blocking"][:5]
                                         if isinstance(row, dict) and isinstance(row.get("message"), str)]
            data = facts
        if tool_name == "search_scenes" and isinstance(payload.get("collection_trace"), dict):
            trace = payload["collection_trace"]
            structured = True
            data = {"source": "production", "count": trace["matched"], "collection_trace": trace}
        if (tool_name == "prepare_batch_repair" and not payload.get("_tool_result_budget")
                and isinstance(data, dict) and isinstance(data.get("candidates"), list)):
            structured = True
            data = {"draft_count": len(data["candidates"])}
        if tool_name == "run_sr" and isinstance(data, dict):
            structured = True
            data = {key: data[key] for key in ("job_id", "status", "state", "reused", "idempotent") if key in data}
        return {"seq": seq, "role": "tool",
                "tool_name": tool_name,
                "tool_call_id": wire.get("tool_call_id"),
                "content": (json.dumps(payload, ensure_ascii=False) if name_of_call.get(wire.get("tool_call_id")) == "present_spatial_annotations" else payload.get("content") or payload.get("error")),
                "ok": bool(payload.get("ok")),
                **({"error_class": payload["error_class"]}
                   if payload.get("error_class") in _TOOL_EXECUTION_CODES else {}),
                **({'data': data} if structured else {})}
    return {"seq": seq, "role": role}


@router.post("/api/chat/sessions", status_code=201)
def create_session(request: Request):
    return {"session_id": request.app.state.store.create_session()}


@router.get("/api/chat/sessions")
def list_sessions(request: Request):
    return {"sessions": request.app.state.store.list_sessions()}


@router.patch("/api/chat/sessions/{session_id}")
async def patch_session(session_id: str, request: Request):
    """会话属性更新（当前只有置顶 pinned）。"""
    body = await _json_body(request)
    return await run_in_threadpool(_patch_session_sync, session_id, request, body)


def _patch_session_sync(session_id, request, body):
    state = request.app.state
    _session_or_404(state, session_id)
    pinned = body.get("pinned")
    if 'title' in body:
        from backend.services.session_titles import validate_title
        try:
            title = validate_title(body['title'])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated = state.store.rename_session(session_id, title)
    elif isinstance(pinned, bool):
        updated = state.store.set_session_pinned(session_id, pinned)
    else:
        raise HTTPException(status_code=400, detail="pinned 必须为布尔值")
    if updated is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return updated


@router.delete("/api/chat/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str, request: Request):
    """删除会话及其消息/用量/轨迹；回合进行中拒绝，避免删掉正在写的会话。"""
    state = request.app.state
    lock = state.chat_locks.setdefault(session_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="会话正忙，回合结束后再删除")

    def remove():
        if not state.store.delete_session(session_id):
            raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
        chat_images.delete_session_images(session_id)

    async with lock:
        try:
            await run_sync(remove)
        finally:
            state.chat_locks.pop(session_id, None)
    return Response(status_code=204)


@router.get("/api/chat/sessions/{session_id}/messages")
def get_messages(session_id: str, request: Request, request_id: Optional[str] = None):
    state = request.app.state
    with state.store.read_snapshot():
        sess = _session_or_404(state, session_id)
        run = state.store.get_agent_run(_chat_run_id(session_id, request_id)) if request_id else None
        wire_msgs = state.store.get_messages(session_id)
        durations = state.store.tool_durations(session_id)
    # tool 行要还原工具名：先扫一遍建立 assistant tool_calls id → name 映射
    name_of_call = {}
    for wire in wire_msgs:
        for tc in (wire.get("tool_calls") or []):
            name_of_call[tc.get("id")] = tc["function"]["name"]
    # Older runs may only have persisted a budgeted model view. Recover the
    # original display data from the current session's archive when available.
    for wire in wire_msgs:
        if wire.get('role') != 'tool' or name_of_call.get(wire.get('tool_call_id')) not in STRUCTURED_HISTORY_TOOLS | {
            'prepare_repair', 'prepare_batch_repair', 'inspect_gf_repair_context',
        }:
            continue
        try:
            payload = json.loads(wire['content'])
            reference = (payload.get('_tool_result_budget') or {}).get('full_result') or {}
            if reference.get('available'):
                original = state.store.read_tool_result(session_id, reference.get('id'))
                if original is not None:
                    wire['content'] = json.dumps(original, ensure_ascii=False)
        except (TypeError, ValueError):
            pass
    projected = [_project_message(seq, wire, name_of_call)
                 for seq, wire in enumerate(wire_msgs, start=1)
                 if wire["role"] in ("user", "assistant", "tool")]
    # Some providers reuse call IDs across turns. Only pair complete groups in order.
    receipts = {}
    for msg in projected:
        if msg["role"] == "tool":
            receipts.setdefault((msg.get("tool_call_id"), msg.get("tool_name")), []).append(msg)
    for key, group in receipts.items():
        times = durations.get(key, [])
        if len(times) == len(group):
            for msg, ms in zip(group, times):
                if ms is not None:
                    msg["duration_ms"] = ms
    return {"session_id": session_id, "status": sess["status"], "messages": projected,
            **({"run": {key: run[key] for key in ("run_id", "status", "error")} if run else None}
               if request_id else {})}


@router.get("/api/chat/sessions/{session_id}/images/{filename}")
def get_chat_image(session_id: str, filename: str, request: Request):
    """聊天截图（§3.2.1）。文件名只有本平台生成的 uuid hex 形态能被取回。"""
    state = request.app.state
    _session_or_404(state, session_id)
    path = chat_images.image_path(session_id, filename)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/api/chat/sessions/{session_id}/usage")
def get_usage(session_id: str, request: Request):
    """Return provider-reported token usage for the conversation."""
    state = request.app.state
    _session_or_404(state, session_id)
    return {"session_id": session_id,
            "usage": state.store.summarize_llm_usage(session_id)}


@router.get("/api/chat/sessions/{session_id}/trajectory")
def get_trajectory(session_id: str, request: Request):
    """Return durable Agent runs and their append-only lifecycle events."""
    state = request.app.state
    _session_or_404(state, session_id)
    run_id = request.query_params.get("run_id")
    try:
        limit = min(2000, max(1, int(request.query_params.get("limit", "500"))))
        offset = max(0, int(request.query_params.get("offset", "0")))
    except ValueError as exc:
        raise HTTPException(status_code=400,
                            detail="limit/offset 须为整数") from exc
    return {
        "session_id": session_id,
        "runs": state.store.list_agent_runs(session_id),
        "events": state.store.list_trajectory_events(
            session_id, run_id=run_id, limit=limit, offset=offset),
    }


@router.post("/api/chat/sessions/{session_id}/trajectory-feedback", status_code=201)
async def add_trajectory_feedback(session_id: str, request: Request):
    """Store one optional human rating for a completed Agent run."""
    body = await _json_body(request)
    return await run_in_threadpool(_add_trajectory_feedback_sync, session_id, request, body)


def _add_trajectory_feedback_sync(session_id, request, body):
    state = request.app.state
    _session_or_404(state, session_id)
    run_id = body.get("run_id")
    rating = body.get("rating")
    reason = body.get("reason")
    if not isinstance(run_id, str) or not run_id:
        raise HTTPException(status_code=400, detail="run_id 必填")
    if rating not in {"positive", "negative"}:
        raise HTTPException(status_code=400, detail="rating 必须为 positive 或 negative")
    if reason is not None and not isinstance(reason, str):
        raise HTTPException(status_code=400, detail="reason 必须为字符串")
    run = state.store.get_agent_run(run_id)
    if run is None or run["session_id"] != session_id:
        raise HTTPException(status_code=404, detail="run 不存在")
    try:
        return state.store.add_trajectory_feedback(
            session_id, run_id, rating=rating, reason=reason)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _chat_run_id(session_id: str, request_id: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"chat:{session_id}:{request_id}").hex


@router.post("/api/chat/sessions/{session_id}/messages/{request_id}/stop")
def stop_chat_turn(session_id: str, request_id: str):
    from backend.agent import turn_stop
    event = turn_stop.active.get(_chat_run_id(session_id, request_id))
    if event:
        event.set()
    return {"stopped": event is not None}


@router.post("/api/chat/sessions/{session_id}/messages")
async def chat_send(session_id: str, request: Request):
    """发一条用户消息，POST 即流：SSE 逐事件返回一个回合的全部产出。

    一请求一回合（run_loop 一次）；mock/真实 LLM 均在此执行。同一会话并发
    回合 → 409（前端据此禁用发送 + 显示"正在思考"）。会话不存在 → 404。
    """
    state = request.app.state
    await run_in_threadpool(_session_or_404, state, session_id)
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="请求体须为合法 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    request_id = body.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch("[a-f0-9]{32}", request_id)):
        raise HTTPException(status_code=400, detail="Invalid request_id")
    run_id = _chat_run_id(session_id, request_id) if request_id else uuid.uuid4().hex
    thinking_profile = body.get("thinking_profile")
    if thinking_profile is not None and (not isinstance(thinking_profile, str) or thinking_profile not in {"fast", "low", "balanced", "deep"}):
        raise HTTPException(status_code=400, detail="Invalid thinking_profile")
    content = body.get("content") if isinstance(body, dict) else None
    images = body.get("images") if isinstance(body, dict) else None
    from backend.services.viewer_context import validate_snapshot
    try:
        viewer_snapshot = validate_snapshot(body.get("viewer_context"), len(images) if isinstance(images, list) else 0)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    stream_opt = body.get("stream") if isinstance(body, dict) else None
    content = content if isinstance(content, str) else ""
    if stream_opt is not None and not isinstance(stream_opt, bool):
        raise HTTPException(status_code=400, detail="stream 须为布尔值")
    # 「话术」与「截图」至少一样非空（纯图提问是合法用法，见 §3.2.1）。参数校验
    # 全部排在拿锁之前：400 不能把会话留在「正忙」状态上。先验类型再看非空 ——
    # `images: {}` 这种坏形状该报「须为数组」，不该被当成「没给图」。
    if images is not None and not isinstance(images, list):
        raise HTTPException(status_code=400, detail="images 须为数组")
    if not content.strip() and not images:
        raise HTTPException(status_code=400, detail="content 与 images 至少一项非空")
    if images and len(images) > chat_images.MAX_IMAGES:
        raise HTTPException(
            status_code=400,
            detail=f"最多 {chat_images.MAX_IMAGES} 张截图")

    lock = state.chat_locks.setdefault(session_id, asyncio.Lock())
    if lock.locked():                    # 无 await 间隙 → 单事件循环内原子
        raise HTTPException(status_code=409,
                            detail="会话正忙（同一会话已有回合在跑）")
    await lock.acquire()

    saved = []
    started = False
    try:
        await run_in_threadpool(_session_or_404, state, session_id)
        machine_id = await run_in_threadpool(_machine_id, request)
        if request_id and await run_in_threadpool(state.store.get_agent_run, run_id):
            raise HTTPException(status_code=409, detail="该回合已接收，请查询回合状态")
        prompt, viewer_snapshot = await run_sync(_prepare_chat_attachments, session_id, content,
                                                 images or [], viewer_snapshot, saved)
        response = _start_chat_run(request, session_id, run_id, machine_id, prompt,
                                   viewer_snapshot, thinking_profile, stream_opt, lock)
        started = True
        return response
    except chat_images.ChatImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException as exc:
        if exc.status_code == 404:
            state.chat_locks.pop(session_id, None)
        raise
    finally:
        if not started:
            try:
                if saved:
                    await run_sync(chat_images.discard_saved_images, session_id, saved)
            finally:
                lock.release()


def _prepare_chat_attachments(session_id, content, images, snapshot, saved):
    saved.extend(chat_images.save_images(session_id, images))
    from backend.services.spatial_annotations import validate_input
    from PIL import Image
    try:
        visual_inputs = []
        for attachment_index, (item, record) in enumerate(zip(images, saved)):
            if item.get('spatial') is None:
                continue
            path = chat_images.image_path(session_id, record['url'].rsplit('/', 1)[-1])
            if path is None:
                raise chat_images.ChatImageError('截图无法读取')
            with Image.open(path) as im:
                visual_inputs.append(dict(validate_input(item['spatial'], im.size), attachment_index=attachment_index, attachment_url=record['url']))
        if len({m['input_ref'] for m in visual_inputs}) != len(visual_inputs):
            raise ValueError('duplicate input_ref')
        if visual_inputs:
            snapshot = dict(snapshot or {'version': 1}, visual_inputs=visual_inputs)
    except OSError as exc:
        raise chat_images.ChatImageError('截图无法读取') from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise chat_images.ChatImageError(str(exc)) from exc
    return chat_images.user_content(content, saved), snapshot


def _start_chat_run(request, session_id, run_id, machine_id, prompt, viewer_snapshot,
                    thinking_profile, stream_opt, lock):
    state = request.app.state
    import threading
    q: asyncio.Queue = asyncio.Queue(maxsize=256)
    detached = threading.Event()
    pending = threading.BoundedSemaphore(256)

    def publish(item):
        # Bound both queued events and scheduled cross-thread callbacks.
        if detached.is_set() or not pending.acquire(blocking=False):
            return
        def deliver():
            pending.release()
            if not detached.is_set():
                if q.full():
                    q.get_nowait()
                q.put_nowait(item)
        try:
            loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            pending.release()
    loop = asyncio.get_running_loop()
    title_announced = False
    terminal_error = None

    def bridge(ev: dict):
        """on_step → SSE 事件；剥掉 loop 内部多余字段（turn），对齐 §3.2."""
        nonlocal title_announced, terminal_error
        if detached.is_set():
            return
        if not title_announced:
            try:
                sess = state.store.get_session(session_id)
            except Exception:
                sess = None  # Observation failure must not interrupt execution.
            if sess and sess['metadata'].get('title'):
                title_announced = True
                try:
                    publish({'type': 'session_update', 'session': sess})
                except RuntimeError:
                    pass
        t = ev.get("type")
        out = {}
        if t == "tool_call":
            out = {"type": "tool_call", "id": ev.get("id"), "name": ev["name"], "args": ev["args"]}
        elif t == "tool_result":
            out = {"type": "tool_result", "id": ev.get("id"), "name": ev["name"],
                   "ok": ev.get("ok"), "data": ev.get("data"),
                   "error": ev.get("error"), "duration_ms": ev.get("duration_ms")}
            if ev.get("error_class") in _TOOL_EXECUTION_CODES:
                out["error_class"] = ev["error_class"]
        elif t in {"tool_progress", "model_wait"}:
            out = ev
        elif t == "assistant":
            out = {"type": "assistant", "content": ev.get("content")}
        elif t == "llm_phase":
            out = {"type": "llm_phase", "phase": ev.get("phase")}
            if ev.get("name"):
                out["name"] = ev["name"]
        elif t == "reasoning":
            out = {"type": "reasoning", "delta": ev.get("delta", "")}
        elif t == "token":
            out = {"type": "token", "delta": ev.get("delta", "")}
        elif t == "error":
            terminal_error = ev.get("error")
            # Final errors bypass the lossy observation queue.
        elif t == "usage":
            out = {"type": "usage", "usage": ev.get("usage"),
                   "aggregate": ev.get("aggregate")}
        if out:
            try:
                publish(out)
            except RuntimeError:
                # Client disconnected and the stream loop is gone; the turn
                # still runs to completion (tools already started), but
                # there is no one left to receive observation events.
                pass

    def thread_main() -> dict:
        try:
            context = _context(request)
            cfg = state.cfg if context is None else context.config
            if thinking_profile is not None:
                cfg = replace(cfg, llm_thinking_profile=thinking_profile)
                if context is not None:
                    context = replace(context, config=cfg)
            # env SR_LLM_STREAM is the operator master switch; a request
            # may only turn streaming off, never force it on when the
            # endpoint was declared unable to stream.
            stream_on = bool(getattr(cfg, "llm_stream", True))
            if stream_opt is not None:
                stream_on = stream_on and stream_opt
            return loop_mod.run_loop(
                None if context is not None else cfg, prompt,
                store=None if context is not None else state.store,
                session_id=session_id, resume=True, on_step=bridge,
                registry=None if context is not None else getattr(state, "tool_registry", None),
                context=context, machine_id=machine_id, stream=stream_on, viewer_snapshot=viewer_snapshot, run_id=run_id)
        except Exception as e:  # noqa: BLE001 — 流上收尾，不让线程挂死
            try:
                state.store.set_session_status(session_id, "error")
                if state.store.get_agent_run(run_id) is None:
                    state.store.create_agent_run(session_id, run_id=run_id)
                state.store.finish_agent_run(run_id, status="failed", error=str(e))
            except Exception:
                pass
            bridge({"type": "error", "error": f"{type(e).__name__}: {e}"})
            return {"ok": False, "error": f"{type(e).__name__}: {e}",
                    "answer": None}

    result_box = {}
    worker = loop.create_future()

    completion_recorded = False

    def completed():
        nonlocal completion_recorded
        # Only this Run's completion callback releases its execution right.
        if completion_recorded:
            return
        completion_recorded = True
        lock.release()
        if not worker.done():
            worker.set_result(None)
        if not detached.is_set():
            if q.full():
                q.get_nowait()
            q.put_nowait(_SENTINEL)

    from backend.agent import turn_stop
    stop_event = threading.Event()

    def execute():
        turn_stop.current.set(stop_event)
        try:
            result_box['r'] = thread_main()
        finally:
            turn_stop.active.pop(run_id, None)
            try:
                loop.call_soon_threadsafe(completed)
            except RuntimeError:
                pass  # Process/event-loop shutdown: in-process ownership expires.

    async def gen():
        try:
            yield _frame({"type": "turn_start", "run_id": run_id,
                          "session_id": session_id})
            while True:
                item = await q.get()
                if item is _SENTINEL:
                    break
                yield item if isinstance(item, str) else _frame(item)
            await asyncio.shield(worker)
            r = result_box.get("r", {})
            if r.get("ok") and not r.get("error"):
                yield _frame({"type": "turn_done", "content": r.get("answer"),
                              "error": None, "usage": r.get("usage"),
                              "run_id": r.get("run_id")})
            else:
                yield _frame({"type": "error",
                              "error": r.get("error") or terminal_error or "Agent run failed",
                              "run_id": r.get("run_id") or run_id})
        finally:
            detached.set()
            while not q.empty():
                q.get_nowait()

    response = StreamingResponse(gen(), media_type="text/event-stream", headers=_sse_headers())
    thread = threading.Thread(target=execute, daemon=True, name="chat-execution")
    state.chat_workers.add(worker)
    worker.add_done_callback(state.chat_workers.discard)
    try:
        turn_stop.active[run_id] = stop_event
        thread.start()
    except BaseException:
        turn_stop.active.pop(run_id, None)
        state.chat_workers.discard(worker)
        raise
    return response


# --------------------------------------------------------------------------
# 3.3 共享任务队列
# --------------------------------------------------------------------------
#: <Suffix> validation and the default both live in the service module now
#: (run_sr_svc.SUFFIX_RE / .normalize_suffix): the agent tool has to apply the
#: exact same rules, and two copies would drift into two different task
#: fingerprints for the same logical submit.


def _leaf(path) -> str:
    """Last path component, on either separator.

    Array paths are POSIX and arrive POSIX-shaped, but this code also runs on
    the Windows dev machine (tests, local preview), where os.path.basename
    would still be right — splitting on both keeps it right either way.
    """
    return str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _norm_dir(path) -> str:
    """Trailing-slash-insensitive, symlink-resolved form for path comparison."""
    return os.path.realpath(str(path).replace("\\", "/").rstrip("/") or "/")


def _mask_target_dir(body: dict) -> Path:
    """`POST /api/masks` 要往哪儿写掩码 —— 返回**输入影像**的绝对路径。

    两种入口，都要过白名单：

    * `lq_path`：盘阵上任意一个合法场景目录（手工行用；Windows 形态 `W:\\...`
      也吃）。**不要求 SR_SCENES_ROOT**，这正是"打开任意场景目录"的前提。
      路径本身要存在（kind="dir"）。
    * `scene_id`：库行的不透明 id，沿用旧语义（需要 SR_SCENES_ROOT）。

    两条路都收敛到 `scene_search.input_scene_path`，掩码文件名再由
    `mask_stem` 取 —— 目录是不是场景目录，判断只此一处。
    """
    scene_id = body.get("scene_id")
    source = None
    if isinstance(scene_id, str) and scene_id:
        try:
            source = paths.scene_id_to_abs(scene_id, paths.scenes_root())
            if scene_id.startswith("~"):
                source = ensure_allowed(source, kind="file")
            canonical = scene_search.input_scene_path(source.parent)
            if (source.stem.lower() == "pan_ori"
                    or (scene_id.startswith("~") and canonical is None)
                    or (canonical is not None and source.resolve(strict=True) != canonical.resolve(strict=True))):
                raise HTTPException(403, "仅生产输入影像可写入掩码")
        except (PathDeniedError, OSError, RuntimeError) as e:
            raise HTTPException(404, "场景不可访问") from e

    lq_path = body.get("lq_path")
    if isinstance(lq_path, str) and lq_path.strip():
        try:
            d = ensure_allowed(to_posix_array_path(lq_path), kind="dir")
        except PathDeniedError as e:
            raise HTTPException(status_code=403,
                                detail=f"路径不可用：{e}") from e
        inp = scene_search.input_scene_path(d)
        if inp is None:
            cands = "、".join(c.name for c in scene_search.input_candidates(d))
            raise HTTPException(
                status_code=404,
                detail=f"不是合法场景目录：{d}"
                       f"（需含 <目录名>_meta.xml，且含 {cands} 之一）")
        if source is not None and source.resolve() != inp.resolve():
            raise HTTPException(403, "掩码目标与影像来源不一致")
        return inp
    if source is not None:
        return source
    raise HTTPException(status_code=400, detail="scene_id 或 lq_path 必填")


def _norm_sr_params(body: dict) -> dict:
    """Normalize POST /api/queue body onto the run_sr param dict + validate.

    Mirrors tools/run_sr.run_run_sr exactly (same defaults / same key set), so
    a REST submit and a tool submit of identical params produce the SAME
    task_fingerprint — the idempotency layer is shared across both entries.
    That parity is enforced, not just asserted in prose: both entries default
    the suffix through run_sr_svc.normalize_suffix and a test pins the two
    fingerprints equal (tests/test_run_sr.py::TestEntryPointParity).
    (The two extra rules below — locked directory, derived mask — are REST-only:
    they belong to the human-facing submit form, not to the agent tool.)

    Three prototype rules from docs/planning/sr-minimal-prototype-plan.md §4.3:

    * **Locked directory.** With SR_LOCKED_DIR set, `lq_path` must be that
      directory. The prototype is pinned to one test scene dir; a typo in a
      free-text box would otherwise aim a job at another scene.
    * **Derived mask.** A submit that carries no `mask_path` gets
      `<lq_path>/<input image stem>_mask.tif` *if that file exists*, else 400.
      Never a silent full-image run — the operator would believe the mask
      applied. The stem comes from the scene's input image (SC scenes:
      `<dirname>.tif`; RC scenes: `PAN.tif`), not from the directory name —
      see services/scene_search.mask_stem.
    * **Non-empty suffix.** An omitted one resolves through
      `run_sr_svc.normalize_suffix` to the `<Suffix>` in the SR team's own
      config inside SR_BUNDLE_DIR (falling back to "sr"); an explicit one must
      match run_sr_svc.SUFFIX_RE. Empty is never passed through: it means
      "rename the input".
    """
    rt = sr_runtime()
    try:
        lq_path = str(body["lq_path"]).strip()
        sr_scale = int(body.get("sr_scale", 2))
        gpu = int(body.get("gpu", 0))
        cloud_limit = int(body.get("cloud_limit", 80))
        suffix = str(body.get("suffix") or "").strip()
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"参数非法：{e}") from e
    if not lq_path:
        raise HTTPException(status_code=400, detail="lq_path 必填")
    bad = run_sr_tool._bad_path(lq_path)
    if bad:
        raise HTTPException(status_code=400, detail=f"lq_path {bad}")
    # 归一化到盘阵 POSIX 绝对路径（`W:\...` 也吃）。与 agent 工具入口共用
    # pathguard.normalize_submit_path —— 两个入口对同一次提交必须算出同一个
    # task_fingerprint，否则幂等层失效、重复投作业。
    try:
        lq_path = normalize_submit_path(lq_path)
    except PathDeniedError as e:
        raise HTTPException(status_code=400, detail=f"lq_path 不可用：{e}") from e
    if "scene_id" in body:
        source_id = body["scene_id"]
        if not isinstance(source_id, str) or not source_id:
            raise HTTPException(400, "scene_id 无效")
        _mask_target_dir({"lq_path": lq_path, "scene_id": source_id})
    if rt.locked_dir and _norm_dir(lq_path) != _norm_dir(rt.locked_dir):
        raise HTTPException(
            status_code=400,
            detail=f"lq_path 已锁死为 {rt.locked_dir}（SR_LOCKED_DIR），不接受 {lq_path}")
    mask_path = body.get("mask_path")
    if mask_path:
        bad = run_sr_tool._bad_path(str(mask_path).strip())
        if bad:
            raise HTTPException(status_code=400, detail=f"mask_path {bad}")
        try:
            mask_path = normalize_submit_path(str(mask_path).strip())
        except PathDeniedError as e:
            raise HTTPException(status_code=400,
                                detail=f"mask_path 不可用：{e}") from e
    else:
        mask_path = derived_mask_path(lq_path)
        if not os.path.isfile(mask_path):
            raise HTTPException(
                status_code=400,
                detail=f"该目录缺少掩码文件：{mask_path}"
                       f"（掩码须与影像同目录、按输入影像命名 "
                       f"{mask_stem(lq_path)}_mask.tif）")
    try:
        suffix = run_sr_svc.normalize_suffix(suffix)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if sr_scale < 1:
        raise HTTPException(status_code=400, detail="sr_scale 必须 >= 1")
    if gpu < 0:
        raise HTTPException(status_code=400, detail="gpu 必须 >= 0")
    if not (0 <= cloud_limit <= 100):
        raise HTTPException(status_code=400, detail="cloud_limit 须在 0..100")
    # 原型期禁用（见 run_sr.DELETE_ORI_MSG）。在这里拦是为了给出 400 + 人话原因，
    # 而不是让它落到 submit 里变成 422 的 "ValueError: ..."。
    if body.get("delete_ori"):
        raise HTTPException(status_code=400, detail=run_sr_svc.DELETE_ORI_MSG)
    normalize = body.get("normalize_uint16", False)
    if type(normalize) is not bool:
        raise HTTPException(status_code=400, detail="normalize_uint16 必须是布尔值")
    model = body.get("model")
    if model is not None:
        if model not in run_sr_svc.WEIGHTS:
            raise HTTPException(status_code=400, detail="未知的预训练权重")
        if body.get("options_yml"):
            raise HTTPException(status_code=400, detail="model 和 options_yml 不能同时指定")
    return run_sr_svc.repair_request({
        **({"normalize_uint16": True} if normalize else {}),
        **({"model": model} if model else {}),
        "lq_path": lq_path,
        "mask_path": mask_path,
        "sr_scale": sr_scale, "suffix": suffix, "gpu": gpu,
        "cloud_limit": cloud_limit,
        "delete_ori": bool(body.get("delete_ori", False)),
        "grid_align": bool(body.get("grid_align", True)),
        "options_yml": body.get("options_yml"),
        "repair": True,
    })


async def _json_body(request: Request, *, timings=None) -> dict:
    started = time.perf_counter()
    raw = await request.body()
    received = time.perf_counter()
    if timings is not None:
        timings.update(body_bytes=len(raw), body_read_ms=round((received - started) * 1000))
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="请求体须为合法 JSON 对象")
    if timings is not None:
        timings["json_parse_ms"] = round((time.perf_counter() - received) * 1000)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体须为 JSON 对象")
    return body


@router.get("/api/queue")
def list_queue(request: Request):
    state = request.app.state
    tasks = [_task_view(t) for t in state.store.list_sr_tasks()]
    return {"tasks": tasks, "server_now": time.time()}


@router.get("/api/queue/{task_id}/image-refresh")
def image_refresh(task_id: int, request: Request):
    from backend.services.image_refresh import discover
    task = request.app.state.store.get_sr_task_by_id(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    try:
        return discover(task, request.app.state.scenes_root)
    except (OSError, ValueError, PathDeniedError) as exc:
        return {"task_id": task_id, "state": "unavailable", "note": str(exc)}


@router.get("/api/queue/{task_id}/timing-report")
def download_timing_report(task_id: int, job_id: int, request: Request):
    task = request.app.state.store.get_sr_task_by_id(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if str(task.get("job_id")) != str(job_id):
        raise HTTPException(409, "作业已更新，请刷新任务后再下载")
    logs = sr_timing.job_logs(task)
    if not logs:
        raise HTTPException(404, "此作业暂无可下载的耗时报告")
    report = sr_timing.audit(task, logs)
    return Response(json.dumps(report, ensure_ascii=False, indent=2) + "\n", media_type="text/plain", headers={
        "Content-Disposition": f'attachment; filename="sr-timing-{task_id}-{job_id}.txt"',
        "Cache-Control": "no-store",
    })


@router.get("/api/queue/{task_id}/image-refresh/preview")
def image_refresh_preview(task_id: int, version: str, request: Request):
    from backend.services.image_refresh import preview_bytes
    task = request.app.state.store.get_sr_task_by_id(task_id)
    if not task:
        raise HTTPException(404, "task not found")
    try:
        data = preview_bytes(task, request.app.state.scenes_root, version)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except (OSError, ValueError, PathDeniedError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/sr-experiments", status_code=201)
async def submit_experiment(request: Request):
    from backend.services import sr_experiment
    body = await _json_body(request)
    try:
        return await run_in_threadpool(sr_experiment.submit, body)
    except (PathDeniedError, ValueError, RuntimeError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/api/sr-experiments/{job}/cancel")
def cancel_experiment(job: int):
    from backend.services import sr_experiment
    try:
        return sr_experiment.cancel(job)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/api/sr-experiments/{job}")
def experiment_progress(job: int):
    from backend.services import sr_experiment
    try:
        return sr_experiment.snapshot(job)
    except FileNotFoundError as exc:
        raise HTTPException(404, "本地实验记录不存在") from exc


@router.post("/api/queue", status_code=201)
async def submit_queue(request: Request):
    body = await _json_body(request)
    return await run_in_threadpool(_submit_queue_sync, request, body)

def _submit_queue_sync(request: Request, body: dict):
    state = request.app.state
    params = _norm_sr_params(body)
    try:
        data = run_sr_svc.submit_run_sr(params, store=state.store)
    except RuntimeError as e:
        msg = str(e)
        if "interrupted" in msg:
            raise HTTPException(
                status_code=409,
                detail="上次提交中断、job_id 未录——勿盲重试，请先核对调度器") from e
        raise HTTPException(status_code=422, detail=msg) from e
    except Exception as e:  # noqa: BLE001 — 其余一律生成/提交失败
        raise HTTPException(status_code=422,
                            detail=f"{type(e).__name__}: {e}") from e

    fingerprint = data["fingerprint"]
    task = state.store.get_sr_task(fingerprint)
    if data.get("status") == "SUBMITTED":
        state_name = "SUBMITTING"              # 刚提交，等校准器/GET 推进
        state.store.set_sr_task_state(task["task_id"], "SUBMITTING")
    else:                                       # RESUMED_ACTIVE / RESUMED_COMPLETED
        state_name, *_ = _task_state(state, task)
    out = {"task_id": task["task_id"], "job_id": data["job_id"],
           "status": data.get("status"), "state": state_name,
           "config_xml": data.get("config_xml"), "log_dir": data.get("log_dir")}
    for k in ("previous_state", "previous_exit_code", "previous_job_id"):
        if k in data:
            out[k] = data[k]
    # 就地写入提示（工作单 §4.2 最后一条）：没有沙箱时 SR 直接写 lq_path——输出 tif
    # 落在场景目录里，输入 tif 本身不改名也不删除（Suffix 恒非空、delete_ori 已禁用）；
    # 只有该目录里已存在同名输出时，SR 才把旧输出改名为 <输出名>_NOSR.tif 再覆盖
    # （util.writeTiff 的改名对象是输出路径上的同名文件，不是输入）。同一句话也写进
    # 作业日志（run_sr.build_batch_script 的 audit 段），两处都不能省。
    if run_sr_svc.sandbox_scene_paths(params["lq_path"], fingerprint) is None:
        out["in_place"] = True
        out["notice"] = (
            f"输出目录 = 输入目录（{params['lq_path']}）：SR 就地把结果写成 "
            f"<输入名>_{params['suffix']}.tif，输入 tif 不改名也不删除；"
            "该目录里已存在同名输出时，旧输出先被改名为 <同名>_NOSR.tif 再覆盖")
        if params.get("repair"):
            # 本体名随场景步骤变：RC 是 PAN.tif，SC 是 <目录名>.tif（判据同
            # SR 脚本）。判不出来时退回 PAN.tif，保持旧口径。
            body = scene_search.body_path(params["lq_path"])
            body_name = body.name if body is not None else "PAN.tif"
            nosr_name = params.get("repair_nosr_name") or Path(params["lq_path"]).name + "_NOSR.tif"
            out["notice"] = (
                f"场景目录 {params['lq_path']}：从同景 {nosr_name} 计算，仅在发布掩码内更新有效像素，"
                "保留其余本体像素，"
                f"保持当前本体 {body_name} 的尺寸与文件大小；校验后将旧 {body_name} 备份为 "
                f"{Path(body_name).stem}_old_latest.tif，新结果发布为 {body_name}。备份已存在则停止。")
    return out


@router.post("/api/queue/{task_id}/cancel")
def cancel_queue(task_id: int, request: Request):
    state = request.app.state
    task = state.store.get_sr_task_by_id(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"队列任务不存在：{task_id}")
    if task["job_id"] is None:
        raise HTTPException(status_code=400,
                            detail="该任务无 job_id（中断遗留），无法取消")
    # Which "scheduler" owns the job follows SR_EXECUTOR — the local executor
    # has its own process table; scancel knows nothing about it.
    if sr_runtime().executor == "local":
        cancelled = local_exec.cancel(task["job_id"])
    else:
        cancelled = slurm.cancel(task["job_id"])
    state_name, *_ = _task_state(state, task)
    if not cancelled and state_name not in _TERMINAL_STATES:
        # 200 + cancelled=false 会被当成"已经停下了"。走到这里说明本进程没有该 job
        # 的记录（sr-api 重启过），而子进程可能还在就地写 lq_path —— 操作员据此重新
        # 提交就会有两个 SR 进程同写一个目录。宁可给 409 也不要这个 200。
        script = os.path.basename(task.get("batch_script") or "") or "run_sr"
        raise HTTPException(
            status_code=409,
            detail=f"取消失败：本进程没有 job {task['job_id']} 的记录（sr-api 可能重启过），"
                   f"子进程可能仍在运行。先 `ps -ef | grep {script}` 确认，再手工 kill；"
                   "确认停止前不要重复提交同一目录")
    return {"task_id": task_id, "cancelled": cancelled, "state": state_name}


@router.get("/api/queue/events")
async def queue_events(request: Request):
    """SSE：订阅所有任务状态变化（lifespan 轮询 / GET 校准广播驱动）。"""
    state = request.app.state
    q: asyncio.Queue = asyncio.Queue()
    sub = _Subscriber(asyncio.get_running_loop(), q)
    state.subscribers.add(sub)

    async def gen():
        try:
            while True:
                try:
                    yield await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            state.subscribers.discard(sub)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers=_sse_headers())


# --------------------------------------------------------------------------
# 3.4 掩码落盘
# --------------------------------------------------------------------------
@router.post("/api/masks")
async def bake_mask(request: Request):
    started = time.perf_counter()
    timings = {}
    body = await _json_body(request, timings=timings)
    work = request.app.state.heavy_work
    if body.get("water_rows") is None:
        return await work.run(_bake_mask_sync, request, body)

    enqueued = time.perf_counter()

    def write_water():
        write_started = time.perf_counter()
        timings["wait_ms"] = round((write_started - enqueued) * 1000)
        try:
            return _bake_mask_sync(request, body, timings=timings)
        finally:
            timings["run_ms"] = round((time.perf_counter() - write_started) * 1000)

    status = "interrupted"
    try:
        result = await work.run(write_water)
        status = 200
        return result
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        timings["total_ms"] = round((time.perf_counter() - started) * 1000)
        logging.getLogger("uvicorn.error.sr.water").info(
            "water_mask_write status=%s %s", status,
            " ".join(f"{key}={value}" for key, value in timings.copy().items()))


def _bake_mask_sync(request: Request, body: dict, *, timings=None):

    scene_abs = _mask_target_dir(body)

    try:
        W = int(body["W"])
        H = int(body["H"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="W/H 必填且为整数")
    if W <= 0 or H <= 0:
        raise HTTPException(status_code=400, detail="W/H 须为正整数")
    polys_raw = body.get("polygons")
    water_rows = body.get("water_rows")
    if not isinstance(polys_raw, list) or not (polys_raw or water_rows is not None):
        raise HTTPException(status_code=400,
                            detail="polygons 须为至少一个多边形")
    polygons: list[list[list[float]]] = []
    for poly in polys_raw:
        if isinstance(poly, dict):
            poly = poly.get("points", [])
        if not isinstance(poly, list) or len(poly) < 3:
            raise HTTPException(status_code=400,
                                detail="每个多边形须 ≥3 个顶点")
        pts = []
        for v in poly:
            if not (isinstance(v, (list, tuple)) and len(v) >= 2):
                raise HTTPException(status_code=400,
                                    detail="多边形顶点须为 [x, y]")
            pts.append([float(v[0]), float(v[1])])
        polygons.append(pts)

    out_dir = scene_abs.parent
    # 与 derived_mask_path 同源（同一个 mask_stem）：写出去的名字和提交时去找的
    # 名字必须是同一个，否则 RC（PAN.tif）场景写进去也白写。
    stem = mask_stem(out_dir)
    tif_path = out_dir / f"{stem}_mask.tif"
    txt_path = out_dir / f"{stem}_mask.txt"
    try:
        if water_rows is not None:
            from backend.services.mss_water import plan_pan_water
            from backend.services.preview_jpg import scene_dims, source_revision
            if timings is not None:
                timings.update(width=W, height=H, polygons=len(polygons))

            def check_water_source():
                started = time.perf_counter()
                revision = body.get("water_source_revision")
                if not revision or revision != source_revision(scene_abs):
                    raise ValueError("PAN 源版本已变化，请重新生成水域选区")
                plan, _ = plan_pan_water(scene_abs)
                if plan[0] != body.get("water_revision"):
                    raise ValueError("MSS 水域约束已变化，请重新生成水域选区")
                if timings is not None:
                    timings["source_check_ms"] = timings.get("source_check_ms", 0) + round(
                        (time.perf_counter() - started) * 1000)

            check_water_source()
            dims = scene_dims(scene_abs, prefer_tiff=True) or {}
            if (dims.get("W"), dims.get("H")) != (W, H):
                raise ValueError("水域选区与 PAN 原图尺寸不一致")
            mask_svc.generate_water_mask(W, H, polygons, water_rows, tif_path, txt_path,
                                          check_source=check_water_source, timings=timings)
        else:
            mask_svc.generate_mask(W, H, polygons, str(tif_path), str(txt_path))
    except Exception as e:  # noqa: BLE001 — 栅格化/写盘失败
        raise HTTPException(status_code=422,
                            detail=f"掩码生成失败：{type(e).__name__}: {e}") from e

    # 回给前端的一律是盘阵 POSIX 形态（与提交侧 _norm_sr_params 存进 params 的
    # 那个字符串逐字节相同）。这里若回宿主形态，同一份掩码在"写入响应"与
    # "提交时推导"两条路上就是两个字符串，前端拿哪个显示都对不上。
    lq_path = out_dir.as_posix()
    mask_path = derived_mask_path(lq_path)     # 与上面写出去的必然是同一份
    # Draft prefilled into the queue form — never an empty suffix (§4.3: the
    # output name would equal the input name and SR would rename the input).
    # The value comes from the SR team's own config (services/run_sr.py::
    # default_suffix), so the form shows the suffix the submit would get.
    draft = {"lq_path": lq_path, "mask_path": mask_path,
             "sr_scale": 2, "suffix": run_sr_svc.default_suffix(), "gpu": 0,
             "cloud_limit": 80, "delete_ori": False, "grid_align": True}
    return {"mask_path": mask_path, "mask_txt": txt_path.as_posix(),
            "lq_path": lq_path, "task_draft": draft}


# --------------------------------------------------------------------------
# 3.7 《待修复清单》写回
# --------------------------------------------------------------------------
#: 允许写回的后缀。本端点的语义是**覆盖** —— 不设后缀门就等于「盘阵上任何存在的
#: 文件都能被它改写」，一颗写错的 bug 足以盖掉 .tif 或 meta.xml。
_QC_SUFFIXES = (".txt",)
#: mtime 护栏容差（秒）：网络盘与 FAT 的时间戳粒度能到两秒。
_QC_MTIME_TOL = 2.0


def _fmt_mtime(ts) -> str:
    """护栏拒绝时给用户看的时间（拿不到就退化成原值）。"""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)


def _write_atomic(dst: Path, data: bytes) -> None:
    """原子替换写：临时文件落在**同目录**（同文件系统才 replace 得动）→ 把原文件的
    权限位搬过来 → os.replace。

    不直接 `open(dst, "wb")` 就地写：这份 txt 是操作员一下午的标记，写到一半失败
    （磁盘满、进程被杀）会留下一个被截断的清单，那比写不进去严重得多。
    照 services/preview_jpg.py 那套（后端唯一的原子写先例）。

    ⚠️ 权限位能保留，**属主不能** —— 替换后文件归跑 API 的 nginx，nginx 无权 chown
    回去。质检那边还要直接改这份 txt 的话，清单所在目录得给组写权限（见 deploy/README.md）。
    """
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent),
                               prefix=dst.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        # mkstemp 出来的是 0600，直接 replace 会把原文件的权限一起换掉
        os.chmod(tmp, stat.S_IMODE(os.stat(str(dst)).st_mode))
        os.replace(tmp, str(dst))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@router.post("/api/qclist/write")
async def write_qclist(request: Request):
    """把《待修复清单》整份原地写回盘阵（契约见 docs/planning/api-contract.md §3.7）。

    为什么不让浏览器写：File System Access API 在规范里是 `[SecureContext]` 标的，
    Chrome 只在 https / localhost 的页面上暴露它，而真机是 nginx `listen 80` 的
    `http://内网IP` —— 那条路在真机上永远走不通。后端本来就以 nginx 身份写盘阵
    （掩码、SR 产物、预览 JPG），改走它既能在 http 下工作，也顺带把 GBK 清单写回
    GBK 做对了（浏览器编不出 GBK，旧前端只能降级成 UTF-8+BOM）。

    请求侧被拒一律 400（detail 说清是哪一种），只有写盘本身的 OSError 是 422 ——
    前端只把 detail 原样显示，分类没有消费者，不照搬 §3.5 那套 400/403/404。
    """
    body = await _json_body(request)
    return await run_in_threadpool(_write_qclist_sync, request, body)

def _write_qclist_sync(request: Request, body: dict):

    raw_path = body.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(status_code=400, detail="path 必填")
    try:
        target = ensure_allowed(to_posix_array_path(raw_path), kind="file")
    except PathDeniedError as e:
        raise HTTPException(status_code=400,
                            detail=f"写回目标不可用：{e}") from e
    if target.suffix.lower() not in _QC_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"只能写回 {'、'.join(_QC_SUFFIXES)} 文件：{target}")

    text = body.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text 必填且为字符串")
    enc = body.get("encoding", "utf-8")
    if enc not in ("utf-8", "gbk"):
        raise HTTPException(
            status_code=400,
            detail=f"encoding 只支持 utf-8 / gbk（收到 {enc!r}）")

    # —— 护栏：清单在**导入之后**被别人改过就不写 ——
    # 质检那边一天里会更新好几版，照写会把他们的新行整段盖掉。前端传的是导入那个
    # File 的 lastModified；不带这个字段（curl / e2e）护栏自动跳过。
    mtime = body.get("mtime")
    if mtime is not None:
        if isinstance(mtime, bool) or not isinstance(mtime, (int, float)):
            raise HTTPException(status_code=400, detail="mtime 须为数字（秒）")
        try:
            disk_mtime = target.stat().st_mtime
        except OSError as e:
            raise HTTPException(status_code=422,
                                detail=f"读目标文件状态失败：{e}") from e
        if abs(disk_mtime - float(mtime)) > _QC_MTIME_TOL:
            raise HTTPException(
                status_code=400,
                detail=f"这份清单在导入之后被改过（盘阵上 {_fmt_mtime(disk_mtime)}，"
                       f"你导入的是 {_fmt_mtime(mtime)}）—— 可能质检那边又更新了一版，"
                       f"重新导入再同步")

    # —— 写前查权限 ——
    # 原子替换**只需要目录可写**（文件自己的 mode 拦不住 os.replace），所以两个都得
    # 显式查一遍；不查的话用户拿到的是 EACCES 原文，看不出是目录还是文件的问题。
    if not os.access(str(target.parent), os.W_OK):
        raise HTTPException(status_code=400,
                            detail=f"目录不可写：{target.parent}")
    if not os.access(str(target), os.W_OK):
        raise HTTPException(status_code=400, detail=f"文件不可写：{target}")

    try:
        data = text.encode(enc)
    except UnicodeEncodeError as e:
        raise HTTPException(
            status_code=400,
            detail=f"正文里有 {enc} 编不出来的字符（第 {e.start} 个字符起）—— "
                   f"要按 {enc} 写回就得先把那些字改掉") from e

    try:
        _write_atomic(target, data)
    except OSError as e:
        raise HTTPException(
            status_code=422,
            detail=f"写盘失败：{type(e).__name__}: {e} —— "
                   f"多为目录不可写或文件被占用") from e

    return {"path": target.as_posix(), "bytes": len(data), "encoding": enc}
