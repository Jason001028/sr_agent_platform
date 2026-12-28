"""FastAPI app — 阶段4 场景检索/预览 + 阶段5 平台 API（chat/queue/masks/tools）。

启动：`uvicorn backend.api.app:create_app --factory`（env 式 config）。
测试用 `from backend.api.app import create_app` 后自行注入 env 再构造。

Env
---
SR_SCENES_ROOT    盘阵场景根（unset → fake 回退）
SR_PREVIEWS_ROOT  可选预览缓存根（须在 scenes 根内，长期缓存）
SR_PREVIEW_ROOTS  盘阵**之外**、只允许预览读取的前缀（`;` 分隔，缺省空）。
                  只放行看图 / ROI / Agent 读图；提交 SR、写掩码、场景检索
                  仍只认 SR_ALLOWED_ROOTS（见 backend/pathguard.py）。
SR_PREVIEW_CACHE_ROOT 盘阵外预览源的缓存根（缺省 = SR_TEMP_PREVIEWS_ROOT/generic）。
                  文件按源绝对路径的哈希命名，不与盘阵内的缓存混用。
SR_TEMP_PREVIEWS_ROOT 拖拽入口的**兜底**预览缓存根（1 天 TTL，每日 0 点清）；
                  仅在场景目录不可写时才用，默认系统临时目录
                  （见 services/preview_cache.py 的约定）

预览下采样档位：三条入口（拖入 / 场景库 / 粘盘阵路径）都由查询参数 `div` 指定，
取值限 `preview_jpg.PREVIEW_DIVISORS`（各边 ÷2…÷32），缺省 2（= 旧行为，逐字节不变）。
「默认 ÷4」只是**前端**的 UI 默认值，不是本层的契约。
SR_AGENT_DB       SQLite 路径（chat 会话 + sr_tasks 同一库）
SR_LLM_MOCK       =1 → 聊天走固定脚本假 LLM（api-contract.md §5.1）
SR_SLURM_FAKE     =1 → 提交走内存假调度器（§5.2）
SR_QUEUE_POLL_SEC 队列后台校准广播周期，缺省 2s
SR_PRODUCT_PREVIEW_DIV
                  作业转 COMPLETED 后服务端主动生成**产物**预览用哪一档（÷N）；
                  **0 = 关**（只留打开时的惰性路径），缺省 4。取值非法当 0 处理。
                  与前端 DEFAULT_PREVIEW_DIV 是两个独立的 4，互不联动 —— 浏览器
                  的档位在 localStorage，服务端看不见，所以急生成必须有服务端默认档。
SR_PRODUCT_PREVIEW_MAX_AGE_SEC
                  只生成 `finished_at` 在这个窗口内的 COMPLETED 行，缺省 86400。
                  这是升级当天不把历史 COMPLETED 行全生成一遍的唯一屏障。
SR_API_HOST/PORT  仅 `python -m backend.api` 直启用
"""

from __future__ import annotations
from typing import Optional

import asyncio
import io
import hmac
import secrets
import json
import threading
import logging
import os
import sqlite3
import stat
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from backend.api import paths
from backend.api.paths import PathDeniedError
from backend.api.platform import (
    _broadcast, _json_body, _run_dataroot, _task_state, derived_mask_path,
    router as platform_router)
from backend.config import load_config, sr_runtime
from SR_code.variants import repair_sr as pan_repair
from backend.pathguard import (
    ensure_allowed, ensure_preview_allowed, flat_scene_layout, infer_scene_paths,
    is_allowed, is_preview_only, is_within, looks_like_scene_name,
    parse_scene_date, production_tree_depth,
    strip_raster_ext, to_posix_array_path)
from backend.services import image_diff
from backend.services import platform_settings
from backend.services.heavy_work import HeavyWork, WorkCapacityError, until_disconnect
from backend.services.async_work import run_sync
from backend.services import preview_cache
from backend.services.image_open import (ImageOpen, clear_mapped_previews, mapped_preview_snapshot, retier_preview_response,
                                         router_for as image_open_router, purge_loop as image_open_purge_loop)
from backend.services.image_tiles import TILE_HEADERS
from backend.services import scene_resolve
from backend.services.repair_restore import inspect_scene as inspect_repair_restore
from backend.runtime_context import AppContext
from backend.tools import build_builtin_registry
from backend.services import preview_clear
from backend.services import plugins as plugin_svc
from backend.services import run_sr as run_sr_svc
from backend.services import goal_runtime, goal_worker, batch_worker, evidence_worker, repair_agent
from backend.api import repair as repair_api
from backend.api.fine_tune import fine_tune_router
from backend.api.repair_restore import repair_restore_router
from backend.api.gpu_telemetry import TelemetryCache, router as gpu_telemetry_router
from backend.services import scene_search, store as store_mod
from backend.services.preview_jpg import (PREVIEW_DIVISORS, PREVIEW_JPG_QUALITY,
                                          PreviewError, build_preview_pixels,
                                          cache_hit, cache_meta,
                                          configured_preview_max_edge,
                                          ensure_preview_jpg,
                                          preview_candidates, preview_max_edge, preview_pixel_key,
                                          preview_plan, preview_source, scene_dims,
                                          source_revision, write_preview_jpg, versioned_preview_path,
                                          preview_read_threads, purge_scene_preview_versions, track_scene_preview)

# W/H 探测缓存：LRU，key = (绝对路径, mtime)，header 级读取很廉价但盘阵文件多
_DIMS_CACHE: dict[tuple[str, int, int], dict] = {}
_DIMS_CACHE_MAX = 1024

_FAKE_W = [20000, 4096, 12000, 8192, 16000, 24000]
_FAKE_H = [20000, 2048, 6000, 8192, 8000, 12000]


def _cached_dims(abs_path: Path) -> Optional[dict]:
    """影像尺寸（带 LRU 缓存）；**文件不在/读不出 → None**，不抛。

    None 而不是抛异常，是和 `scene_dims` 对齐的：这个函数的语义是「能读就读，
    读不出就不知道」，而「不知道」在调用方那里都有明确且正确的去向（行不带 W/H、
    比较判不出就不换图）。以前这里是直接 stat，调用方全都先验证过文件存在所以
    从没撞上；`_raster_preview` 是第一个可能拿到不存在路径的调用方
    （盘阵那份显示件 jpg 被删/改名，用户手上只有本地副本）—— 那种情况该退化成
    「不换图」，不该把整个 resolve 打成 500。
    """
    try:
        stat = abs_path.stat()
    except OSError:
        return None
    key = (str(abs_path), stat.st_mtime_ns, stat.st_size)
    hit = _DIMS_CACHE.get(key)
    if hit is not None:
        return hit
    if len(_DIMS_CACHE) >= _DIMS_CACHE_MAX:
        _DIMS_CACHE.clear()
    dims = scene_dims(str(abs_path), prefer_tiff=True)
    if dims is not None:
        _DIMS_CACHE[key] = dims
    return dims


# 预览有效性缓存：LRU，key = (预览 JPG 路径, mtime, 源身份, 长边上限)。值 =(可用, 档位)。
# 与 _DIMS_CACHE 同一范式 —— 只读 JPEG 注释头、不解码像素，但列表路径上逐行都要来
# 一次，仍值得缓存。源身份进 key：源换了（size / mtime_ns 变）就不该再认旧结论。
# 长边上限也进 key：设置改了之后，同一份 JPG 的有效性结论必须重新算。
_PREVIEW_STATE_CACHE: dict[tuple[str, float, str, int], tuple[bool, Optional[int]]] = {}
_PREVIEW_STATE_CACHE_MAX = 1024


def _preview_cache_state(jpg: Path, source: Path) -> tuple[bool, Optional[int]]:
    """盘上这份预览是否**确实由 `source` 按当前规则**生成；返回 (可用, 档位)。

    只看「文件在 + 戳里解得出档位」是不够的：旧戳没有 `;src=`、源也可能已经被
    换成另一份内容。那种情况下若行上仍回 `hasPreview=true` / `previewDiv=4`，
    前端就会跳过 `/preview` 直接读静态 JPG —— 错图照样被展示。这里把源身份
    一并核对，无效就让 `hasPreview=false`、`previewDiv=null`，前端据此重生成。
    """
    try:
        mtime = jpg.stat().st_mtime_ns
    except OSError:
        return False, None
    rev = source_revision(source)
    key = (str(jpg), mtime, rev or "", configured_preview_max_edge())
    if key in _PREVIEW_STATE_CACHE:
        return _PREVIEW_STATE_CACHE[key]
    if len(_PREVIEW_STATE_CACHE) >= _PREVIEW_STATE_CACHE_MAX:
        _PREVIEW_STATE_CACHE.clear()
    state: tuple[bool, Optional[int]] = (False, None)
    if rev is not None:
        meta = cache_meta(jpg, source_rev=rev)
        if meta is not None:
            state = (True, meta["div"])
    _PREVIEW_STATE_CACHE[key] = state
    return state


def _check_div(div: int) -> int:
    """校验下采样档位，非法 → 400（而不是烘出一张奇怪尺寸的图）。"""
    if div not in PREVIEW_DIVISORS:
        raise HTTPException(
            status_code=400,
            detail=f"下采样档位非法：{div}（只认 "
                   f"{'/'.join(map(str, PREVIEW_DIVISORS))}）")
    return div


def _source_preview_plan(source, div, cap):
    dims = _cached_dims(source)
    if not dims:
        return None
    return preview_plan(dims["W"], dims["H"], div, cap)


def _plan_size(plan):
    return plan["width"], plan["height"]


def _reuse_shared_preview(source: Path, destination: Path, div: int):
    """Reuse a tier across mirror/drop destinations without decoding again.

    Only fixed known paths are probed. The outer raster queue owns writes;
    immutable variant bytes and the source revision are checked before reuse.
    """
    from backend.services.preview_jpg import _copy_preview, publish_preview_snapshot
    rev = source_revision(source)
    cap = configured_preview_max_edge()
    plan = _source_preview_plan(source, div, cap)
    if not rev or not plan:
        return
    size = _plan_size(plan)
    local = preview_candidates(destination, rev, div, size, cap=cap)
    target = local[0]
    if any(cache_hit(candidate, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size)
           for candidate in local):
        return
    candidates = []
    try:
        candidates.append(paths.preview_jpg_for(source, paths.scenes_root()))
    except (PreviewError, PathDeniedError):
        # The drop endpoint keeps its own destination even when the optional
        # mirror is misconfigured. Its destination is validated independently.
        pass
    if not is_preview_only(source):
        candidates.append(paths.drop_preview_path(source))
    for base in candidates:
        if base == destination:
            continue
        for candidate in preview_candidates(base, rev, div, size, cap=cap):
            if cache_hit(candidate, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size):
                destination.parent.mkdir(parents=True, exist_ok=True)
                _copy_preview(candidate, target)
                _copy_preview(target, destination)
                return
    data = mapped_preview_snapshot(source, rev, size)
    if data is not None and source_revision(source) == rev:
        destination.parent.mkdir(parents=True, exist_ok=True)
        publish_preview_snapshot(target, data)
        publish_preview_snapshot(destination, data)


def _ensure_shared_preview(source_path, jpg_path, div=2):
    _reuse_shared_preview(Path(source_path), Path(jpg_path), div)
    return ensure_preview_jpg(source_path, jpg_path, div=div)


def _diff_source_path(scene_id: str, root: Optional[Path]) -> Path:
    """场景 id → 用于差异分析的源文件（显示件 jpg 优先换成同名栅格）。"""
    abs_path = paths.scene_id_to_abs(scene_id, root, allow_preview=True)
    raster = _display_sibling_raster(abs_path)
    if raster is not None:
        abs_path = ensure_preview_allowed(raster, kind="file")
    return abs_path


def _diff_load_scene(scene_id: str, root: Optional[Path]):
    """供 Batch Goal / Agent 复用的「读预览像素」入口。

    与查看器自己传 PNG 的那条路等价：盘阵栅格走**已有预览缓存**
    （缺省 ÷4，可由 ``SR_DIFF_PREVIEW_DIV`` 配），显示件 jpg 直接读。
    """
    abs_path = _diff_source_path(scene_id, root)
    warnings: list[str] = []
    if abs_path.suffix.lower() in (".tif", ".tiff"):
        try:
            div = int(os.environ.get("SR_DIFF_PREVIEW_DIV", "4"))
        except ValueError:
            div = 4
        if div not in PREVIEW_DIVISORS:
            div = 4
        jpg = paths.preview_jpg_for(abs_path, root)
        try:
            out = _ensure_shared_preview(str(abs_path), str(jpg), div=div)
        except PreviewError as e:
            raise image_diff.DiffError(f"预览生成失败：{e}") from e
        read_path = Path(out["path"])
        warnings.append(f"影像 {abs_path.name} 读取自服务端预览 JPG（÷{div}）。")
    else:
        read_path = abs_path
        warnings.append(f"影像 {abs_path.name} 读取自显示件 JPG。")
    gray, valid = image_diff.load_gray_image(read_path)
    return gray, valid, warnings


def _diff_source_roi(body: dict, root: Optional[Path]) -> dict:
    """原始分辨率 ROI 差异（可选路径）。

    两个影像都必须有 ``sceneId``（本地浏览器文件没有服务端路径）。ROI 用 **A 的
    原始像素坐标**；B 按同一地面范围换算。只支持无压缩条带 TIFF，压缩 / tiled
    由服务层明确拒绝，前端据此退回预览分析。
    """
    specs = []
    for key, label in (("image_a", "A"), ("image_b", "B")):
        spec = body.get(key)
        if not isinstance(spec, dict) or not spec.get("sceneId"):
            raise image_diff.DiffError(f"原始 ROI 分析需要影像 {label} 的盘阵场景")
        specs.append(spec)
    sa, sb = specs
    path_a = _diff_source_path(str(sa["sceneId"]), root)
    path_b = _diff_source_path(str(sb["sceneId"]), root)
    if path_a.suffix.lower() not in (".tif", ".tiff") or path_b.suffix.lower() not in (".tif", ".tiff"):
        raise image_diff.DiffError("原始 ROI 分析需要两张影像都是 TIFF")
    roi = body.get("roi")
    if not isinstance(roi, dict):
        raise image_diff.DiffError("缺少 ROI 参数")
    try:
        x, y, w, h = (int(roi["x"]), int(roi["y"]), int(roi["w"]), int(roi["h"]))
    except (KeyError, TypeError, ValueError) as e:
        raise image_diff.DiffError(f"ROI 参数格式不正确：{e}") from e
    max_edge = image_diff.resolve_max_edge(body.get("maxEdge"))
    a, va, dims_a, rect_a = image_diff.read_source_window(
        path_a, x, y, x + w, y + h, max_edge=max_edge)
    ax0, ay0, ax1, ay1 = rect_a
    aw, ah = ax1 - ax0, ay1 - ay0
    ra = aw / a.shape[1] if a.shape[1] else 1.0
    # B 与 A 同一地面范围：按**实际读取**的 A 窗口换算到 B 的源尺寸。
    dims_b_meta = scene_dims(str(path_b)) or {}
    bw, bh = int(dims_b_meta.get("W", 0)), int(dims_b_meta.get("H", 0))
    if not bw or not bh:
        raise image_diff.DiffError("无法读取影像 B 的尺寸")
    ax, ay = dims_a[0], dims_a[1]
    bx, by = int(round(ax0 * bw / ax)), int(round(ay0 * bh / ay))
    bw2 = max(1, int(round(aw * bw / ax)))
    bh2 = max(1, int(round(ah * bh / ay)))
    b, vb, dims_b, rect_b = image_diff.read_source_window(
        path_b, bx, by, bx + bw2, by + bh2, max_edge=max_edge)
    if a.shape != b.shape:
        b, vb = image_diff.resize_to(a.shape, b, vb)
    result = image_diff.analyze_arrays(
        a, b, valid_a=va, valid_b=vb,
        method=body.get("method"), sensitivity=body.get("sensitivity"),
        threshold=body.get("threshold"),
        min_area_px=body.get("minAreaPx", image_diff.DEFAULT_MIN_AREA_PX),
        blur=bool(body.get("blur", True)),
        open_kernel=body.get("openKernel", 5),
        close_kernel=body.get("closeKernel", 7),
        ssim_window=body.get("ssimWindow", 7),
        ssim_gaussian=bool(body.get("ssimGaussian", False)),
        source="source-roi",
        auto_mask=body.get("autoMask") is True,
        auto_mask_margin=body.get("autoMaskMargin", "standard"),
        auto_mask_geometry_policy=body.get("autoMaskGeometryPolicy"),
        debug_morphology=body.get("debugMorphology") is True,
        tone_priority=body.get('toneWeight') if type(body.get('toneWeight')) is bool else None,
        cancel_check=body.get('_cancel_check'),
        geometry_budget=body.get('_geometry_budget'),
        scale_a=(ra, ah / a.shape[0]),
        scale_b=(dims_b[0] / b.shape[1], dims_b[1] / b.shape[0]),
        warnings=["原始 ROI 分析：按原始分辨率重算该区域，区域外仍是预览结果。"],
    )
    if (ax0, ay0, ax1, ay1) != (x, y, x + w, y + h):
        result["warnings"].append(
            f"请求的 ROI 超出影像范围，实际分析窗口已夹紧到 "
            f"[{ax0},{ay0},{aw},{ah}]。")
    result["imageA"] = {
        "id": sa.get("id"), "name": sa.get("name") or path_a.name,
        "sourceWidth": dims_a[0], "sourceHeight": dims_a[1],
        "thumbWidth": sa.get("thumbWidth"), "thumbHeight": sa.get("thumbHeight"),
        "gridWidth": a.shape[1], "gridHeight": a.shape[0],
    }
    result["imageB"] = {
        "id": sb.get("id"), "name": sb.get("name") or path_b.name,
        "sourceWidth": dims_b[0], "sourceHeight": dims_b[1],
        "thumbWidth": sb.get("thumbWidth"), "thumbHeight": sb.get("thumbHeight"),
        "gridWidth": b.shape[1], "gridHeight": b.shape[0],
    }
    # 区域坐标已经是 ROI 局部坐标（analyze_arrays 不再加全图偏移），origin 只
    # 记录这块 ROI 在源图里的位置；sourceRoi 必须是实际读取范围。
    result["analysisGrid"].update({"mode": "source", "origin": [ax0, ay0],
                                    "sourceRoi": [ax0, ay0, aw, ah],
                                    "imageASource": [dims_a[0], dims_a[1]],
                                    "imageBSource": [dims_b[0], dims_b[1]]})
    result["operation"] = "difference-localization"
    if body.get("autoMask") is True:
        from backend.services.auto_mask_geometry import bind_auto_mask
        try:
            bind_auto_mask(result, (sa, sb), source_windows=(rect_a, rect_b),
                           cancel_check=body.get('_cancel_check'), budget=body.get('_geometry_budget'))
        except (ValueError, TypeError, KeyError) as e:
            raise image_diff.DiffError(str(e)) from e
    return result


def _fake_dims(sid: str) -> tuple[int, int]:
    """Deterministic placeholder W/H for fake rows (no real file)."""
    acc = sum(ord(c) for c in sid)
    return _FAKE_W[acc % len(_FAKE_W)], _FAKE_H[acc % len(_FAKE_H)]


def _norm_dir(path) -> str:
    """目录路径归一成 POSIX、去尾斜杠 —— 跨来源比对用（提交侧存的是 POSIX 形态）。"""
    return scene_search.dir_key(path or "")


def _hidden_dirs(store) -> set[str]:
    """服务端持久化的隐藏场景目录键集合（场景库「清除/隐藏」与检索共用）。"""
    try:
        return {e["scene_dir"] for e in store.list_hidden_scenes()}
    except Exception:  # noqa: BLE001 — 读不到隐藏集合不该让整页检索失败
        return set()


def _raster_preview(abs_path: Path, root: Optional[Path]) -> Optional[dict]:
    """显示件 jpg 的「同名栅格」预览信息；不适用 → None。

    盘阵里预生成的显示件（`PAN.jpg` / `<编号>.jpg`，长边约 8192）配着一张同名栅格
    （`PAN.tif` / `<编号>.tif`）。服务端从那张栅格生成出来的图可能比这张 jpg 更清晰
    （`max_edge = round(max(W,H)/div)` 与这张 jpg 的长边比大小，见 api-contract
    「显示源比较规则」）——所以这一项存在的意义就是**把比较所需的两个尺寸交给前端**：
    栅格 W/H 与 jpg W/H 都得后端读（前端拿不到库外文件，也不该为此多发一次请求）。

    落点与栅格行**同一份** `<stem>_preview.jpg`（名字只由源 stem 拼，对 jpg 与 tif 是
    同一个文件名），所以 `jpgUrl` 指的就是栅格行会用的那个 URL —— 同一份缓存，不重复生成。

    `rel` 只在栅格落在 SR_SCENES_ROOT 之下才有（库外没有静态 URL，与行本身的
    `rel/jpgUrl` 同一条规则）；`id` 跟着走：库内用 rel 的 id，库外用 `~` 形态的
    绝对路径 id，两种 `/api/scenes/{id}/preview` 都认。

    尺寸任一侧读不出 → None（**保守**：宁可继续显示那张 jpg，也不拿一个算不准的
    比较结果把图换掉）。
    """
    if abs_path.suffix.lower() not in (".jpg", ".jpeg"):
        return None
    raster = scene_search.sibling_raster_path(abs_path)
    if raster is None:
        return None
    rdims = _cached_dims(raster)
    jdims = _cached_dims(abs_path)
    if not rdims or not jdims:
        return None
    jpg = paths.preview_jpg_for(raster, root)
    has_preview, preview_div = _preview_cache_state(jpg, raster)
    out = {
        "id": paths.scene_id_abs(raster),
        "name": raster.name,
        "rel": None, "jpgUrl": None,
        "rasterW": rdims["W"], "rasterH": rdims["H"],
        "jpgW": jdims["W"], "jpgH": jdims["H"],
        "hasPreview": has_preview,
        "previewDiv": preview_div,
        # 源身份随行下发给前端：预览 blob 的本地缓存键带上它，源换过就自然失效
        # （见 frontend/src/lib/scene.ts::previewCacheKey）。
        "srcRev": source_revision(raster),
    }
    if root is not None and is_within(raster, root):
        out["rel"] = paths.rel_of_scene(raster, root)
        out["id"] = paths.scene_id(out["rel"])
        if is_within(jpg, root):
            out["jpgUrl"] = paths.rel_url(jpg, root)
    return out


def _thumbnail_url(source: Path, root: Optional[Path]) -> Optional[str]:
    """Reuse one scene thumbnail for input/PAN/ORI/NOSR list cards only.

    The shared thumbnail is a browsing aid, never the stage's analysis pixels.
    """
    if root is None or not scene_search.is_scene_dir(source.parent):
        return None
    stem = source.stem.lower()
    base = source.parent.name.lower()
    if not (stem in (base, "pan", "ori", base + "_ori", "pan_ori")
            or stem == base + "_nosr" or stem == "pan_nosr"
            or (stem.startswith((base + "_", "pan_")) and stem.endswith("_nosr"))):
        return None
    thumb = source.parent / (source.parent.name + "_thumb.jpg")
    if not is_within(thumb, root) or not thumb.is_file():
        return None
    return paths.rel_url(thumb, root)


def _scene_row(scene: dict, root: Optional[Path]) -> dict:
    """Wrap one search_scenes row with W/H + jpgUrl (opaque id, no abs file path).

    `id` 是供 /api/scenes/{id}/preview 解析的**不透明 id**（base64url rel），
    fake 行不可解析保留原串；`name` = 可读文件名（stem）。
    仅 disk 行补只读 `lq_path`（scene 文件**父目录**绝对路径，无文件名）——供前端
    viewer 上下文侧舱把 /api/queue 任务行关联回场景；场景文件本身绝对路径不泄露。
    """
    stem = scene["id"]
    row = {
        "id": stem,
        "name": stem,
        "satellite": scene.get("satellite"),
        "sensor": scene.get("sensor"),
        "date": scene.get("date"),
        "size_bytes": scene.get("size_bytes", 0),
        "fake": bool(scene.get("fake")),
        "W": None, "H": None,
        "rel": None, "jpgUrl": None, "hasPreview": False,
        # 盘上那份预览是按哪一档生成的（null = 没有/旧格式/读不出/源已变）。前端据
        # 它与当前档位比对，决定要不要重生成 —— hasPreview 不认档位，只看它不够。
        "previewDiv": None,
        # 源文件身份（路径哈希 + 字节数 + mtime_ns）。前端预览 blob 的缓存键带上它，
        # 源换了一份就自然失效；NULL = 没有源（fake / 文件读不到）。
        "srcRev": None,
        # 阶段5 viewer 上下文侧舱任务关联用：scene 文件父目录（= run_sr 的 lq_path，
        # queue 行 params.lq_path 与之同值）。只读字段，仅 disk 行非空；fake 恒 null。
        "lq_path": None,
        # 显示件 jpg 的同名栅格（见 _raster_preview）。**只对 jpg 源非空**，其余
        # 行恒 null —— 它是「要不要改从栅格生成」的比较依据，不是这一行自己的预览。
        "rasterPreview": None,
    }
    if scene.get("fake") or root is None:
        w, h = _fake_dims(stem)
        row["W"], row["H"] = w, h
        return row

    # disk 行：路径必须过白名单（扫描本身已保证在根内，双保险再拦一次）
    abs_path = paths.ensure_within(scene["path"], root)
    dims = _cached_dims(abs_path)
    if dims:
        row["W"], row["H"] = dims["W"], dims["H"]
    rel = paths.rel_of_scene(abs_path, root)
    row["rel"] = rel
    row["id"] = paths.scene_id(rel)
    # lq_path 一律盘阵 POSIX 形态：它会与 /api/queue 行 params.lq_path（提交侧
    # 归一化的 POSIX 值）逐字比对，宿主形态在 Windows 开发机上永远比不中。
    # Linux 上 as_posix() 与 str() 同值，生产行为不变。
    row["thumbnail_url"] = _thumbnail_url(abs_path, root)
    row["lq_path"] = abs_path.parent.as_posix()
    row["srcRev"] = source_revision(abs_path)
    if abs_path.suffix.lower() in (".jpg", ".jpeg"):
        # 盘阵里的 JPG 就是显示就绪图本身（§4.7）：不需要预览生成预览，
        # jpgUrl 直接指向源文件，前端拿到即开（不再走 /preview 生成端点）。
        row["hasPreview"] = True
        row["jpgUrl"] = paths.rel_url(abs_path, root)
        # previewDiv 留 None：这不是生成出来的预览，不参与档位（前端靠 jpgUrl
        # 是不是 `_preview.jpg` 结尾就能分辨，所以这里不需要额外哨兵值）。
        #
        # 上面三个字段的语义**一个字都不动**（gui-experience §9.2 的红线：这张 jpg
        # 就是这一行的显示源）。同目录若有同名栅格，它生成出来可能更清晰 —— 那件事
        # 由 rasterPreview 单独表达，由前端按「谁清晰用谁」决定，**不改这里的指向**。
        row["rasterPreview"] = _raster_preview(abs_path, root)
        return row
    jpg = paths.preview_jpg_path(abs_path, root)
    # **按实际源核对缓存**：只判 jpg.is_file() 会让旧戳 / 换过源的缓存继续以
    # `hasPreview=true` 通向静态 URL，前端于是跳过 /preview、展示错图。
    row["hasPreview"], row["previewDiv"] = _preview_cache_state(jpg, abs_path)
    row["jpgUrl"] = paths.rel_url(jpg, root)
    return row


def _same_file(a: Path, b: Path) -> bool:
    """两个路径是否指向同一个文件。

    不能直接用 `Path.__eq__`：它在 Windows 上是**大小写敏感**的字符串比较，而
    文件系统不是 —— 用户把盘符写成小写就会假阴性（把可提交的场景判成不可提交）。
    先试 `samefile`（stat 级判定，最准），失败再退回规范化字符串比较。
    """
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _capabilities(*, sr_capable: bool, scene_dir: Optional[Path],
                  in_array: bool, preview_only: bool) -> dict:
    """把「这张图能做什么」显式写出来，而不是让调用方从来源去猜。

    浏览类能力（预览 / ROI / Agent 读图）对任何能打开的影像都开放；生产类能力
    只认盘阵前缀（`SR_ALLOWED_ROOTS`）里的合法场景。**盘阵外的预览源即使能
    打开，也不会因为这一行而获得 SR 提交或写掩码的权限。**

    ``in_array`` / ``preview_only`` 由调用方算好传进来：同一个请求里已经判过
    一次，不再重复 resolve（解析结果也要落进响应，不能让两处算法漂移）。
    """
    prod_ok = bool(sr_capable and in_array and scene_dir is not None)
    return {
        "preview": True,
        "roi": True,
        # Agent 的空间批注与视觉问答是只读的：有场景 id 就能绑定身份。
        "agent": True,
        "mask_write": prod_ok,
        "sr_submit": prod_ok,
        "scene_search": prod_ok,
        "preview_only": preview_only,
    }


def _manual_row(abs_path: Path, dir_path: Path, root: Optional[Path]) -> dict:
    """手工场景行（用户手填/反推的盘阵路径），与 `/api/scenes` 行同形。

    差别只有三处：`id` 是 `~` + base64url(绝对路径)（库行是 rel 的 base64url，
    两者靠前缀区分）；`rel` 只在源恰好落在 SR_SCENES_ROOT 之下时才有；`manual`
    恒为 True。后端不列举任何目录，`W/H` 来自文件头探测。
    """
    meta = scene_search.parse_filename(abs_path)
    row = {
        "id": paths.scene_id_abs(abs_path),
        "name": abs_path.stem,
        "satellite": meta["satellite"],
        "sensor": meta["sensor"],
        "date": meta["date"],
        "size_bytes": abs_path.stat().st_size,
        "fake": False,
        "W": None, "H": None,
        "rel": None, "jpgUrl": None, "hasPreview": False,
        # 同 _scene_row：盘上那份预览是按哪一档生成的（null = 没有/旧格式/读不出/源已变）。
        "previewDiv": None,
        # 同 _scene_row：源身份，前端预览 blob 缓存键的一部分。
        "srcRev": None,
        # 同 _scene_row：lq_path 一律 POSIX（它会被原样带进提交表单）。
        "lq_path": dir_path.as_posix(),
        "manual": True,
        "thumbnail_url": _thumbnail_url(abs_path, root),
        # 同 _scene_row：显示件 jpg 的同名栅格（只对 jpg 源非空）。
        "rasterPreview": _raster_preview(abs_path, root),
    }
    # hasPreview 一律填真值（缓存到底在不在），与是否在库内无关：库外没有静态
    # URL，但前端要靠它判断「这次会不会触发首次预览生成」并提示用户等待，所以不能
    # 因为「库外用不上」就一律留 False。
    jpg = paths.preview_jpg_for(abs_path, root)
    # 与 _scene_row 同一条判据：缓存存在还不够，必须确认它确实由这份源按当前
    # 规则生成；否则 `hasPreview` 会骗过前端，让它跳过 /preview 直接展示旧图。
    row["hasPreview"], row["previewDiv"] = _preview_cache_state(jpg, abs_path)
    row["srcRev"] = source_revision(abs_path)
    if root is not None and is_within(abs_path, root):
        # 恰好也在场景库根之下（例如用户手填了库内路径）：静态预览 URL 可用，
        # 与库行行为对齐，省掉一次 /preview 生成。
        row["rel"] = paths.rel_of_scene(abs_path, root)
        row["jpgUrl"] = paths.rel_url(jpg, root)
    return row


async def _poll_loop(state) -> None:
    """队列后台校准广播（api-contract.md §4.3）：周期扫 job_id 非空任务，
    slurm.job_status 状态变化 → 写回 sr_tasks.status + 广播 job_update."""
    failures = 0
    while True:
        await asyncio.sleep(state.poll_sec)
        try:
            await run_sync(_poll_once, state)
            failures = 0
        except asyncio.CancelledError:
            raise
        except Exception:
            failures += 1
            if failures & (failures - 1) == 0:
                logging.getLogger(__name__).exception("Queue polling failed (%s consecutive failures)", failures)


def _poll_once(state) -> None:
    limit = 64
    tasks = state.store.list_sr_tasks_to_poll(after_id=state.queue_poll_after, limit=limit)
    state.queue_poll_after = tasks[-1]["task_id"] if len(tasks) == limit else 0
    active_snapshot = None
    if tasks and sr_runtime().executor == "slurm":
        from backend.services.demo_exec import MARKER
        from backend.services.slurm import active_queue_snapshot
        demo = [task for task in tasks if (task.get("params") or {}).get(MARKER) == 1]
        if len(demo) != len(tasks):
            try:
                active_snapshot = active_queue_snapshot()
            except Exception:
                for task in demo:
                    _task_state(state, task)
                raise
    for task in tasks:
        _task_state(state, task, active_snapshot=active_snapshot)
    from backend.services.run_sr import task_failure_reason
    for task in state.store.list_sr_tasks_missing_failure_reason():
        reason = task_failure_reason(task, {})
        state.store.save_legacy_sr_failure_reason(task["task_id"], task["job_id"], reason)


# --------------------------------------------------------------------------
# 产物预览急生成（api-contract.md §4.x）
# --------------------------------------------------------------------------
#: 急生成的默认档位（÷4）。与前端 `DEFAULT_PREVIEW_DIV` **数值相同但互不联动**：
#: 浏览器的档位在 localStorage 里，服务端看不见 —— 这就是急生成必须有自己缺省的原因。
#: 两者改一个不会带动另一个，要同步得两边都改。
DEFAULT_PRODUCT_PREVIEW_DIV = 4

#: 急生成只处理 `finished_at` 落在这么久以内的 COMPLETED 行。
DEFAULT_PRODUCT_PREVIEW_MAX_AGE_SEC = 86400.0

#: 每轮最多扫多少条候选（不是每轮生成多少 —— 那恒为 1）。不开成 env：配置面越小越好。
_EAGER_SCAN_LIMIT = 20


def _product_preview_div() -> int:
    """产物急生成用哪一档；**0 = 关**。

    **每次调用读 env**，不要在 create_app 里快照 —— 测试要能按用例改档位，真机上
    也不必为了关掉急生成而重启（改 service 文件后 restart 是常规操作，但少一次总好）。

    非法值（不在 `PREVIEW_DIVISORS` 里、或不是数字）**当 0 处理**而不是抛异常：
    配置写错不该让服务起不来，代价只是「这轮不生成」。
    """
    raw = (os.environ.get("SR_PRODUCT_PREVIEW_DIV") or "").strip()
    if not raw:
        return DEFAULT_PRODUCT_PREVIEW_DIV
    try:
        div = int(raw)
    except ValueError:
        return 0
    return div if div in PREVIEW_DIVISORS else 0


def _product_preview_max_age() -> float:
    """急生成的年龄窗口（秒）。读不出 / 负数 → 默认值。

    这是升级当天不把历史 COMPLETED 行全生成一遍的**唯一**屏障：`preview_state` 补列
    后老行全是 NULL，而 NULL 的含义就是「没生成过」。
    """
    raw = (os.environ.get("SR_PRODUCT_PREVIEW_MAX_AGE_SEC") or "").strip()
    try:
        val = float(raw) if raw else DEFAULT_PRODUCT_PREVIEW_MAX_AGE_SEC
    except ValueError:
        return DEFAULT_PRODUCT_PREVIEW_MAX_AGE_SEC
    return val if val > 0 else DEFAULT_PRODUCT_PREVIEW_MAX_AGE_SEC


def _source_sig(path: Path) -> tuple[float, int]:
    """源文件的身份 (mtime, size)，用来在落盘前复核它有没有被改写。"""
    st = path.stat()
    return (st.st_mtime, st.st_size)


async def _eager_preview_loop(state) -> None:
    """产物预览急生成的后台循环。

    与 `_poll_loop` 同形（睡一轮 → `to_thread` 干一轮 → 单轮失败不 kill 循环）。
    **第一件事是 sleep**，不和启动抢盘：服务刚起来还要做别的（校准队列、清缓存桶），
    而这里一动就是要读遍一个 GB 级文件。

    `SR_QUEUE_POLL_SEC` 在这里复用为「两件之间的间隔」：生成一份 40000² 产物真机要
    几十秒，2 秒的间隔等于每 ~30 秒一件，够快也不会把磁盘占满。
    """
    pending_nosr = None

    def background_bake(fn, *args):
        token = preview_read_threads.set(2)
        try:
            return fn(*args)
        finally:
            preview_read_threads.reset(token)

    async def bake_pair():
        nonlocal pending_nosr
        if pending_nosr is None:
            pending_nosr = await state.heavy_work.run(background_bake, _eager_bake_tick, state, True, background=True)
        if pending_nosr is not None:
            await state.heavy_work.run(background_bake, _bake_nosr_and_log, *pending_nosr, background=True)
            pending_nosr = None

    while True:
        await asyncio.sleep(state.poll_sec)
        baking = asyncio.create_task(bake_pair())
        try:
            await asyncio.shield(baking)
        except asyncio.CancelledError:
            await asyncio.gather(baking, return_exceptions=True)
            raise
        except WorkCapacityError:
            continue
        except Exception:  # noqa: BLE001 — 单轮失败不 kill 循环
            pending_nosr = None
            logging.getLogger(__name__).exception("Background preview failed")


def _eager_bake_tick(state, defer_nosr=False):
    """生成一件产物预览。后台循环独立派发 NOSR，给交互读取留出调度机会。"""
    div = _product_preview_div()
    if not div:
        return
    for cand in state.store.list_preview_candidates(
            max_age_sec=_product_preview_max_age(), limit=_EAGER_SCAN_LIMIT):
        task = state.store.claim_preview_bake(cand["task_id"], expected_job_id=cand["job_id"])
        if task is None:
            continue        # 被别处抢先认领，或这行在认领的空隙里被重交了
        _bake_product_preview(state, task, div)
        if defer_nosr:
            return task, div
        _bake_nosr_and_log(task, div)
        return


def _bake_nosr_and_log(task, div):
    print(f"[nosr-preview] task={task.get('task_id')} {_bake_nosr_preview(task, div)}")


def _finish_preview(state, task: dict, state_name: str, note: str) -> None:
    """写回急生成结局并广播。任何结局都要走这里，不然行会永远停在 `running`。"""
    row = None
    try:
        row = state.store.finish_preview_bake(task, state_name, note)
    except Exception:  # noqa: BLE001 — 写库失败不该让这一轮炸掉
        return
    if row is None:
        return
    # 单独的帧类型，不混进 job_update：那是「作业状态变了」。预览生成好了是另一件事，
    # 混在一起前端收到就得重取整行，而预览与作业状态无关。
    _broadcast(state, {"type": "preview_update", "task_id": row["task_id"],
                       "state": row.get("preview_state"),
                       "note": row.get("preview_note")})


def _display_sibling_raster(path: Path) -> Optional[Path]:
    """显示件 jpg 的同名栅格；**显式 TIFF 原样返回 None**。

    `sibling_raster_path` 的候选顺序是 `.tif` 在前，对 `same.tiff` 会先命中
    `same.tif` —— 只该用于「这张 jpg 要不要改从栅格生成」这条业务规则。用户显式
    打开 `same.tiff` 时替换成另一份文件，会把预览、空间标识都绑到错的源上。
    """
    if path.suffix.lower() not in (".jpg", ".jpeg"):
        return None
    return scene_search.sibling_raster_path(path)


class _PreviewSnapshotError(Exception):
    """预览 JPG 在生成与读取之间被另一个请求换掉了（档位 / 源对不上）。"""


def _jpeg_snapshot(path: Path, *, div: int, source_rev: Optional[str] = None,
                   headers: Optional[dict] = None, plan=None, cache=None) -> Response:
    """把预览 JPG 读成**字节快照**再返回（而不是交给 FileResponse 延迟打开）。

    `FileResponse` 在响应发送阶段才按路径打开文件，而预览落点是「换档位原地覆盖
    同一路径」—— 端点 A 生成完返回响应对象、端点 B 随后覆盖同名文件（同一源换
    档位，或落点名万一撞在一起的另一份源），A 最终发出去的就会是 B 的像素。这里
    在端点内把字节读定，并核对戳里的**档位与源身份**；对不上（确实被并发换掉）
    由调用方重试一次。

    只核对档位不够：同档位的另一份源写进同一个落点时，档位天然相等，图却是错
    的。`source_rev` 传调用方在生成后算出的源身份，必须与戳里的 `;src=` 逐字
    相同才放行。

    字节量就是一张预览 JPEG（压缩显示件），不会像原图那样占几百 MB。
    """
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise HTTPException(status_code=422,
                            detail=f"预览读取失败：{e}") from e
    size = _plan_size(plan) if plan else None
    if not source_rev or cache_hit(io.BytesIO(data), PREVIEW_JPG_QUALITY, div,
                                   source_rev=source_rev, size=size) is None:
        raise _PreviewSnapshotError("预览缓存的源修订、实际尺寸或生成规则已变化")
    h = dict(headers or {})
    if plan is not None:
        h["X-SR-Preview-Plan"] = json.dumps(
            {**plan, "cache": cache, "artifactId": preview_pixel_key(source_rev, size)},
            separators=(",", ":"))
        h["X-SR-Preview-W"], h["X-SR-Preview-H"] = map(str, size)
        h["X-SR-Image-W"] = str(plan["source"]["width"])
        h["X-SR-Image-H"] = str(plan["source"]["height"])
    h["Content-Length"] = str(len(data))
    return Response(content=data, media_type="image/jpeg", headers=h)


def _sweep_legacy_preview(jpg: Path, source: Path) -> None:
    """把改名前的点号那份删掉（2026-09-22 起预览只有一个名字）。

    只在**这次真的处理到这份栅格**时调用（算出落点之后 / 写盘或命中缓存之后），
    不列目录、不做全盘扫描 —— 「后端不列目录」那条红线照旧。删不掉（权限、被占用）
    就算了：这是纯清理，不是任何结论的前提。源自己就叫那个点号名时跳过。
    """
    legacy = paths.legacy_preview_path(jpg)
    if legacy == jpg or legacy == Path(source):
        return
    try:
        legacy.unlink()
    except OSError:
        pass


def _bake_product_preview(state, task: dict, div: int) -> None:
    """把一条 COMPLETED 任务的**产物**预览生成出来（本函数只管产物这一份）。

    只生成产物，不生成输入影像：输入影像那份的「用户到底要不要看」在打开之前无法知道，
    而产物是刚刚跑完的、几乎一定会被打开。三份落点天然独立
    （输入影像 `<stem>_preview.jpg`、产物 `<产物 stem>_preview.jpg`、
    NOSR `…_NOSR_preview.jpg`），
    各生成各的，互不覆盖。**未超分那一份由 `_bake_nosr_preview` 另生成**（2026-09-21
    用户口径），本函数的结论一个字都不为它改 —— 两份的结局各自独立。

    落点与拖入链、未超分那两份**同一个名字**（`<产物 stem>_preview.jpg`）——
    2026-09-22 起点号那份（`<产物 stem>.preview.jpg`）不再产出，由
    `_sweep_legacy_preview` 顺手删掉。
    """
    if not state.store.owns_preview_bake(task):
        return
    params = task.get("params") or {}
    lq_path = params.get("lq_path")
    suffix = str(params.get("suffix") or "")
    if not lq_path or not suffix:
        _finish_preview(state, task, "skipped",
                        "no_suffix: 任务行里没有 lq_path/suffix，拼不出产物名")
        return

    # 沙箱判据**必须是 `_run_dataroot`**，不能直接比 `SR_SANDBOX_ROOT`。
    # `_run_dataroot` 内部走 run_sr.sandbox_scene_paths，而那条在 SR_EXECUTOR=local
    # 时恒返回 None —— 真机当前正是「配了 SR_SANDBOX_ROOT + local executor」这条
    # 路线，直接比 env 会把本可以生成的产物判成「沙箱内」而永不生成。反过来，真在沙箱
    # 里跑时产物落在私有副本上，生成了用户也看不到，还往临时盘撒文件。
    dataroot = _run_dataroot(task)
    if dataroot is None:
        # `_run_dataroot` 只在沙箱开着、且 SR_SANDBOX_ROOT / fingerprint 不合法时
        # 返回 None。这时产物落在哪**不可知**，宁可如实跳过也不猜。
        _finish_preview(state, task, "skipped",
                        "sandbox: 沙箱根配置不可用，无法确定产物落在盘阵还是副本里，未生成")
        return
    if _norm_dir(dataroot) != _norm_dir(lq_path):
        _finish_preview(state, task, "skipped",
                        f"sandbox: 这次跑在沙箱私有副本上（{_norm_dir(dataroot)}），"
                        "盘阵里没有产物，未生成")
        return

    scene_dir = Path(_norm_dir(dataroot))
    inp = scene_search.input_scene_path(scene_dir)
    if inp is None:
        _finish_preview(state, task, "skipped",
                        f"product_missing: {scene_dir} 里找不到输入影像"
                        "（缺 <目录名>_meta.xml 或缺影像文件）")
        return

    cands = ([scene_dir / 'PAN.tif'] if params.get('repair')
             else scene_search.product_candidates(inp, suffix))
    product = next((c for c in cands if c.is_file()), None)
    if product is None:
        # COMPLETED 但没有产物是**正常结局**（云限额跳过就是一个合法 COMPLETED），
        # 所以必须把试过的候选名报出来，好让运维一眼分辨「名字猜错了」还是
        # 「作业本身没产出」。
        _finish_preview(state, task, "skipped",
                        "product_missing: 试过 "
                        + " / ".join(c.name for c in cands) + "，都不存在")
        return

    # 目录不可写就如实跳过，**不退回 SR_TEMP_PREVIEWS_ROOT**：那份按天清，而急生成
    # 的意义是长期命中；更要命的是急生成**没有 HTTP 响应头**能告诉用户「这次退化了」，
    # 静默退化等于骗人。留给打开时的兜底路径去处理。
    if not os.access(str(product.parent), os.W_OK):
        _finish_preview(state, task, "skipped",
                        f"unwritable: {product.parent} 对服务账号不可写，"
                        "留给打开时的兜底路径")
        return

    jpg = paths.preview_jpg_for(product, state.scenes_root)
    # 老点号那份在这里就该消失（本次要么覆盖它、要么它本来就没人读了）
    _sweep_legacy_preview(jpg, product)
    # 用户在急生成动手之前先打开过这份产物：盘上那份已是当前档位，重生成纯属白干
    # （几十秒 + 读遍 GB 级文件）。判据与惰性路径**同一个函数**，没有第二套。
    try:
        _reuse_shared_preview(product, jpg, div)
        if jpg.is_file() and os.path.getmtime(jpg) >= os.path.getmtime(product):
            rev = source_revision(product)
            cap = configured_preview_max_edge()
            plan = _source_preview_plan(product, div, cap)
            size = _plan_size(plan) if plan else None
            hit = (cache_hit(versioned_preview_path(jpg, rev, div, max_edge=cap, size=size),
                             PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size)
                   or cache_hit(jpg, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size))
            if hit is not None:
                _finish_preview(state, task, "done",
                                f"cached: 盘上那份已是 ÷{div}"
                                f"（{hit['w']}×{hit['h']}）")
                return
    except OSError:
        pass        # 读不了 mtime 就当没命中，往下走正常流程

    try:
        before = _source_sig(product)
        before_rev = source_revision(product)
        # 上限读一次：像素尺寸用它算，规则戳记它本身（小图时两者不同）。
        cap = configured_preview_max_edge()
        max_edge = preview_max_edge(product, div, cap=cap)
        pixels = build_preview_pixels(str(product), max_edge)
        # **落盘前复核**：同一 suffix 重跑会覆盖同一个产物路径。若不复核，一次
        # 「读的时候是旧产物、写的时候新产物已经在写」就会把一张半截图永久留在盘上，
        # 而缓存判据是「不比源旧」—— 新的 mtime 可能仍晚于我们刚写的 jpg，它不会自愈。
        if _source_sig(product) != before:
            _finish_preview(state, task, "skipped",
                            "source_changed: 产物在预览生成途中被改写，本次一个字节都没写")
            return
        def check_publication():
            if not state.store.owns_preview_bake(task):
                raise PreviewError("预览认领已过期或作业已变更")
            if _source_sig(product) != before or source_revision(product) != before_rev:
                raise PreviewError("产物在预览编码途中已变更")

        out = write_preview_jpg(jpg, pixels, div=div, source=product, source_rev=before_rev,
                                max_edge=cap, before_publish=check_publication)
        _finish_preview(state, task, "done",
                        f"baked: ÷{div}（{out['w']}×{out['h']}）")
    except (PreviewError, OSError) as e:
        _finish_preview(state, task, "failed", f"failed: {e}")
    except Exception as e:  # noqa: BLE001 — 后台循环不该被一行拖死
        _finish_preview(state, task, "failed", f"failed: {type(e).__name__}: {e}")


def _bake_nosr_preview(task: dict, div: int) -> str:
    """顺带生成一份**未超分**那份栅格的预览 → `<场景目录>/<输入 stem>_NOSR_preview.jpg`。

    用户口径（2026-09-21 提出，2026-09-24 定名）：没超分的那份 tif 叫
    `<输入影像的 stem>_NOSR.tif` —— SC 场景是 `<目录名>_NOSR.tif`，RC 场景是
    `PAN_NOSR.tif`。名字**只由 `scene_search.nosr_candidates` 一处给出**（候选
    有序，次选是 `writeTiff` 改名留下的上一次产物），本函数不再自己拼名字 ——
    以前这里硬编码成 `PAN_NOSR.tif`，SC 场景于是永远走 `skipped`。
    按**全局档位**下采样即可，不分支。落点直接复用拖入链那条规则
    （`paths.drop_preview_path`：`<源同目录>/<源 stem>_preview.jpg`），所以文件名
    天然是 `<输入 stem>_NOSR_preview.jpg` —— 与「一份栅格一份预览、名字由源 stem
    拼」这条既有约定同源，不是另立规矩。

    与产物那一份（`_bake_product_preview`）的两点不同，都是有意为之：

    * **不看沙箱**：这一份是盘阵上的既有文件，与这次跑在盘阵还是私有副本上无关
      —— 沙箱跑时它照样在，照样该生成（产物那一份才需要判沙箱，因为它刚被写出来）。
    * **不动行的结论**：`preview_state` / `preview_note` 那一列描述的是**产物**预览，
      一个字段说不出两份文件的结局。这里只写盘，结局由调用方打一行 stdout。

    返回一行状态（`baked:` / `cached:` / `skipped:` / `failed:`），调用方与测试都看它。
    """
    lq_path = (task.get("params") or {}).get("lq_path")
    if not lq_path:
        return "skipped: 任务行里没有 lq_path"
    scene_dir = Path(_norm_dir(lq_path))
    cands = scene_search.nosr_candidates(scene_dir,
                                         scene_search.input_scene_path(scene_dir))
    source = next((c for c in cands if c.is_file()), None)
    if source is None:
        # 如实报「没这份」而不是静默返回：把**试过哪些名字**一起报出来，真机 `ls`
        # 一次就能核对口径（这两个名字长期对不上，见 current-question 的待核条目）。
        names = "、".join(c.name for c in cands)
        return f"skipped: {scene_dir} 里没有未超分那份（找过 {names}）"
    if not os.access(str(scene_dir), os.W_OK):
        return f"skipped: {scene_dir} 对服务账号不可写"
    out = paths.drop_preview_path(source)
    _sweep_legacy_preview(out, source)      # 老点号那份（打开过这张图才有）顺手删掉
    # 盘上那份已是当前档位就不重生成（同 suffix 反复迭代时省掉每次读遍 GB 级文件）。
    # 判据与打开链/产物那份**同一个** cache_hit，没有第二套。
    try:
        _reuse_shared_preview(source, out, div)
        if out.is_file() and os.path.getmtime(out) >= os.path.getmtime(source):
            rev = source_revision(source)
            cap = configured_preview_max_edge()
            plan = _source_preview_plan(source, div, cap)
            size = _plan_size(plan) if plan else None
            hit = (cache_hit(versioned_preview_path(out, rev, div, max_edge=cap, size=size),
                             PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size)
                   or cache_hit(out, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size))
            if hit is not None:
                return f"cached: {out.name} 已是 ÷{div}（{hit['w']}×{hit['h']}）"
    except OSError:
        pass        # 读不了 mtime 就当没命中，往下走正常流程
    try:
        before = _source_sig(source)
        before_rev = source_revision(source)
        # 同上：上限读一次，像素按 min(上限, 源长边/div)，戳记上限。
        cap = configured_preview_max_edge()
        max_edge = preview_max_edge(source, div, cap=cap)
        pixels = build_preview_pixels(str(source), max_edge)
        # 落盘前复核，理由同产物那一份：读到一半源被改写会留下半截图
        if _source_sig(source) != before:
            return "skipped: 源在预览生成途中被改写，本次一个字节都没写"
        res = write_preview_jpg(out, pixels, div=div, source=source, source_rev=before_rev,
                                max_edge=cap)
        return f"baked: {out.name} ÷{div}（{res['w']}×{res['h']}）"
    except (PreviewError, OSError) as e:
        return f"failed: {e}"
    except Exception as e:  # noqa: BLE001 — 一份生成不动不该影响别的事
        return f"failed: {type(e).__name__}: {e}"


def _latest_completed_suffix(store, lq_path: str) -> Optional[str]:
    """该场景目录最近一条 **COMPLETED** 任务的 suffix；没有则 None。

    只认 COMPLETED：FAILED 已经动过产物路径，名字拼得出来但内容是半截 —— 让它进
    界面只会让人以为「这就是本次结果」。

    比对用归一化后的 POSIX 路径（提交侧存进 params 的就是 POSIX 形态，Windows 开发
    机上的宿主形态永远比不中）。走 `list_sr_tasks` 的内存过滤而不是 SQL LIKE：路径里
    的下划线在 LIKE 里是通配符，生产目录名全是下划线，靠转义兜着不如不写这条 SQL。
    """
    want = _norm_dir(lq_path)
    for row in store.list_sr_tasks():
        if (row.get("status") or "").upper() != "COMPLETED":
            continue
        p = row.get("params") or {}
        if _norm_dir(p.get("lq_path")) != want:
            continue
        s = p.get("suffix")
        if s:
            return str(s)
    return None


# --------------------------------------------------------------------------
# 人工清除预览缓存（场景库「清除选定 / 全部清除」，2026-09-22）
# --------------------------------------------------------------------------
#: 一次最多清多少个场景 id（前端「全部清除」按当前检索结果发，limit 上限 500）。
_CLEAR_MAX_IDS = 500

#: 找「这一景的任务行」时最多看多少条任务（见 `_completed_rows_for_dir` 里
#: 关于这个上界的代价说明）。
_CLEAR_TASK_SCAN_LIMIT = 1000


def _clear_note() -> str:
    """标进 `preview_note` 的人话（沿用 `<slug>: <人话>` 形态，见 api-contract §3.3）。

    带时间是因为这条动作**不碰 `updated_at`**（那一列属于作业、不属于预览，抬它会让
    队列页的「最近写回」说谎），于是这里的时间戳就是「什么时候清的」的唯一记录。
    """
    return (f"cleared: {datetime.now():%Y-%m-%d %H:%M} 场景库人工清除缓存，"
            "下次打开会重新预览生成")


def _clear_result(sid: str, status: str, reason: Optional[str]) -> dict:
    """一条 id 的结论骨架：明细三列表恒在（空列表，不是缺键）。

    前端要按 id 批量渲染明细，缺键就得处处判 `?? []` —— 形状固定住更省事。
    """
    return {"id": sid, "status": status, "reason": reason, "dir": None,
            "removed": [], "skipped": [], "failed": [], "marked": 0}


def _completed_rows_for_dir(store, scene_dir) -> list[dict]:
    """这个场景目录的 COMPLETED 任务行（该目录下**所有** suffix、所有历史行）。

    **必须全都要，不能只找「有产物预览的那一行」。** 急生成循环（`_eager_bake_tick`，
    缺省每 2 秒一轮）认领的是 `preview_state IS NULL` 的 COMPLETED 行 —— 同目录只要
    还剩任何一行没被标掉，它下一轮就把预览重新生成回来，用户看到的是「清了又回来」。
    同目录多行多半出自不同 suffix（`sr`/`sr2`…），各自对应一份产物预览。

    扫描范围**有界**（最近 `_CLEAR_TASK_SCAN_LIMIT` 条，`list_sr_tasks` 缺省只有
    200，这里显式放大）。落在范围外的代价要说清：某行若创建得很早、但刚跑完（长
    作业），它的 `preview_state` 改不到，急生成仍会把它生成回来 —— 代价是**多生成一次、
    多一份文件**，不是数据损坏，再点一次「清除」即可。

    比对口径与 `_latest_completed_suffix` 完全一致（`_norm_dir` 归一后的 POSIX）。
    走内存过滤而不是 SQL LIKE：生产目录名里全是下划线，LIKE 的通配符得靠转义兜着。
    """
    want = _norm_dir(scene_dir)
    out = []
    for row in store.list_sr_tasks(limit=_CLEAR_TASK_SCAN_LIMIT):
        if (row.get("status") or "").upper() != "COMPLETED":
            continue
        if _norm_dir((row.get("params") or {}).get("lq_path")) == want:
            out.append(row)
    return out


def _clear_dirs_for(abs_path: Path, root: Optional[Path]) -> list[Path]:
    """这一景的预览可能落在哪些目录（保序去重，第 0 个是场景目录本身）。

    **两个落点都得列**，只清一个会留下另一半：
      * **场景目录** —— 拖入链（`preview_drop`）与未超分那份（`_bake_nosr_preview`）
        恒落源同目录，不吃 `SR_PREVIEWS_ROOT`；
      * **镜像树** —— 配了 `SR_PREVIEWS_ROOT` 时，`GET /preview` 的惰性链与急生成的
        产物那份走 `preview_jpg_path`，落 `<previews_root>/<rel dir>/`。

    镜像目录由 `paths.preview_jpg_path` 算（落点规则的唯一来源），这里不另写一遍；
    库外的手工路径不在白名单内，只有场景目录一个落点。

    源是显示件 jpg 且配着同名栅格时 `/preview` 会改从栅格生成 —— 这里**不必**跟着换：
    落点名字只由 stem 拼（`PAN.jpg` 与 `PAN.tif` 同名同目录）。
    """
    dirs = [abs_path.parent]
    if root is not None and is_within(abs_path, root):
        mirror = paths.preview_jpg_path(abs_path, root).parent
        if not _same_dir(mirror, dirs[0]):
            dirs.append(mirror)
    return dirs


def _same_dir(a: Path, b: Path) -> bool:
    """两个目录是不是同一个（大小写不敏感的宿主形态归一后比字符串）。

    只用来避免把同一个目录列举两遍 —— 比错了的代价只是多一次 `iterdir`（第二次
    必然报「无需清除」），所以不上 `resolve()` 那套真路径比对。
    """
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _clear_one_scene(state, dirs: list[Path], scene_dir) -> dict:
    """清一景的预览：**先标状态，再删文件**（顺序即正确性，见下方各分支注释）。

    返回 `{"status", "reason", "dirs", "removed", "skipped", "failed", "marked"}`，
    status ∈ `cleared` / `nothing` / `skipped` / `failed`。
    """
    rows = _completed_rows_for_dir(state.store, scene_dir)

    # 后台正在生成这一景 → 整景不动。删了也会被那个正在跑的 `_bake_product_preview`
    # 在几十秒后写回来（它是先写临时文件再 rename），用户只会看见「清了又回来」，
    # 然后怀疑这个功能是假的。如实说「稍后再清」比删一半诚实。
    note = _clear_note()
    marked_ids = []
    if rows:
        with state.store.worker_transaction():
            current = []
            for row in rows:
                fresh = state.store.get_sr_task_by_id(row["task_id"])
                if fresh and fresh["job_id"] == row["job_id"] and fresh["status"] == "COMPLETED":
                    current.append(fresh)
            now = time.time()
            if any(row["preview_state"] == "running" and (row["preview_lease_until"] or 0) > now
                   for row in current):
                return {"status": "skipped", "dirs": dirs, "marked": 0,
                        "reason": "后台正在预览生成这一景（preview_state=running）",
                        "removed": [], "skipped": [], "failed": []}
            marked_ids = [row["task_id"] for row in current
                          if state.store.mark_preview_cleared(row["task_id"], note)]
    for task_id in marked_ids:
        _broadcast(state, {"type": "preview_update", "task_id": task_id,
                           "state": "cleared", "note": note})
    marked = len(marked_ids)

    removed, skipped, failed = [], [], []
    for d in dirs:
        res = preview_clear.clear_dir_previews(d)
        # 名字在「场景目录 + 镜像树」两处会重样，明细里带上目录才分得清是哪一份。
        posix = d.as_posix()
        removed += [{"name": n, "dir": posix} for n in res["removed"]]
        skipped += [{"name": n, "reason": why, "dir": posix}
                    for n, why in res["skipped"]]
        failed += [{"name": n, "reason": why, "dir": posix}
                   for n, why in res["failed"]]
    mapped_removed, mapped_failed = clear_mapped_previews(Path(scene_dir))
    removed.extend(mapped_removed)
    failed.extend(mapped_failed)

    out = {"dirs": dirs, "removed": removed, "skipped": skipped,
           "failed": failed, "marked": marked, "reason": None}
    if failed:
        out["status"] = "failed"
        out["reason"] = (f"{len(failed)} 个文件删不掉（多半是权限或文件被占用，"
                         "见明细）")
    elif removed or marked:
        out["status"] = "cleared"
        if skipped:
            # 删到了东西，但同目录里还有同名件没被认成缓存（无规则签名 / 是场景源）。
            # 结论仍是 cleared，但不能让它悄悄消失在明细里 —— 用户看到「已清除」
            # 之后多半不会再展开明细，而「有一份没删」正是他该知道的事。
            out["reason"] = (f"另有 {len(skipped)} 个同名文件不是本平台的缓存"
                             "（见明细），没删")
    elif skipped:
        # 目录里有同名件、但一个都不是我们的缓存。**这不能报成 `nothing`**
        # （「盘上本来就没有」）—— 那句话是假的，而且前端按结论决定行去留：
        # 报 nothing 会把这一行从列表里摘掉，可盘上那份文件明明还在，
        # 重新检索又出现「已生成」，看起来像清除没生效。
        out["status"] = "skipped"
        out["reason"] = (f"{len(skipped)} 个同名文件不是本平台的预览缓存"
                         "（无 srprev: 规则签名 / 是场景源），一个都没删")
    else:
        out["status"] = "nothing"
        out["reason"] = "盘上本来就没有这一景的预览缓存"
    return out


def _seconds_to_next_midnight(now: Optional[datetime] = None) -> float:
    """到下一个**本地** 0 点的秒数（临时预览缓存的清扫时刻）。

    用 `combine(明天, min.time())` 而不是「now + 1 天再抹掉时分秒」：后者是在
    加了 24 小时之后取的日期，夏令时切换日会多/少一小时。这里只是决定什么时候
    删过期桶，差一小时无害，但算对更省事。下界 1s，避免时钟跳变导致的忙循环。
    """
    now = now or datetime.now()
    nxt = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
    return max(1.0, (nxt - now).total_seconds())


async def _tmp_preview_purge_loop() -> None:
    """临时预览缓存清扫（services/preview_cache.py）：**启动先清一次**，
    之后每天本地 0 点清一次，只留当天的桶。

    为什么放在后台任务里而不是请求路径上：`purge_temp_previews` 要 iterdir
    缓存根，而 `tests/test_scene_resolve.py::TestNeverListsDirectories` 在请求
    作用域内把 `os.listdir/scandir/walk` 与 `Path.rglob/glob/iterdir` 全打成了
    AssertionError ——「禁止扫盘」是硬约束，请求里碰不得。

    「算下一个 0 点」也放进 try：它若抛异常，任务会带着异常静默死掉，之后再没
    人清理（服务照跑，缓存无限涨）。单轮失败只该跳过这一轮。
    """
    while True:
        try:
            await asyncio.to_thread(preview_cache.purge_temp_previews)
            await asyncio.to_thread(preview_cache.purge_generic_versions, paths.generic_preview_root())
            delay = _seconds_to_next_midnight()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 清理失败不 kill 循环
            delay = 3600.0   # 算不出 0 点就退化成每小时试一次
        await asyncio.sleep(delay)


def _parse_anchors(raw, notes: list[str]) -> list[str]:
    """`resolve` 请求里的 `anchor`（可选）→ 归一化后的盘阵 POSIX 目录列表。

    锚定目录是**提示，不是断言**：它由前端从「当前打开的那一景」递过来，用途只有一个
    —— 名字里没有场景身份时（RC 场景的产物 `PAN_<suffix>.jpg` 是典型）给反推一条
    可 stat 的落点。所以这里对坏值一律**跳过并记原因**，不 400/403：一条陈旧的记录
    不该把整次拖拽打回。唯一不能松的是白名单 —— 名单外的路径连「在不在」都不说
    （`ensure_allowed` 只判前缀，不探存在性），否则这个字段就成了任意路径探测窗口。

    接受单个字符串或字符串数组（分屏时前端会把两块格子里的场景目录都递过来），
    按给过来的顺序试，**第一个成立的算数**。上限 4 条：它是提示，不该被拿来灌请求。
    """
    out: list[str] = []
    items = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    for a in items[:4]:
        if not isinstance(a, str) or not a.strip():
            continue
        try:
            posix = to_posix_array_path(a)
            ensure_allowed(posix)
        except PathDeniedError as e:
            notes.append(f"{a}：不在允许的盘阵前缀内（{e}）")
            continue
        if posix not in out:
            out.append(posix)
    return out


def _anchor_stage_hit(dirs: list[str], name: str,
                      notes: list[str]) -> Optional[tuple[Path, Path, str, str, Path]]:
    """在锚定目录里认这份 jpg → 与 `resolve_scene` 里 `scan` 同一个五元组；都不成立则 None。

    判据就是 `scan` 里那条「这份 jpg 是哪个环节」，**但不过 `_fingerprint_mismatch`**：
    名字与场景目录名那一半比的是「这份 jpg 是不是这个场景的显示件」，而走到锚定这条路
    的名字里根本没有场景身份（`PAN_260318.jpg`）—— 没有可比的对象。真正的门是
    `stage_of_jpg` 的第 2 条：**这一环节自己的栅格躺在同级**。拿错一景当锚时它过不去
    （那份 `<stem>.tif` 不在别人的目录里），所以锚定错了也不会静默关联上。

    每一条不成立的原因都写进 `notes`（并入 400 的说明，好让用户看到试过哪儿）。
    """
    for cand in dirs:
        d = Path(cand)
        if not d.is_dir():
            notes.append(f"{d}：目录不存在")
            continue
        inp = scene_search.input_scene_path(d)
        if inp is None:
            notes.append(f"{d}：不是可提交的场景目录（缺 meta.xml 或输入影像）")
            continue
        stage = scene_search.stage_of_jpg(d, inp, Path(name).stem)
        if stage is None:
            notes.append(f"{d}：这一景里没有 {Path(name).stem}.tif/.tiff"
                         f"（认不出 {Path(name).name} 属于哪一景）")
            continue
        return (d, inp, *stage)
    return None


def _fingerprint_mismatch(inp: Path, name: str, size_bytes: int) -> Optional[str]:
    """拖拽入口的身份门：拖进来的是**栅格**时比「名字 + 字节数」，是 **jpg** 时只比名字。
    返回人话原因（并入 404 的候选清单），None = 吻合。

    栅格为什么名字这一半不能省：`scene_search.input_candidates` 的次序是
    `<目录名>.{tif,tiff,img}` 在前、`PAN.{tif,tiff,img}` 在后，
    `input_scene_path` 返回第一个存在的。RC 场景的输入影像是 `PAN.tif`，但同
    目录里往往还躺着 `<目录名>.tif`（上游 SC 步骤的产物）。用户拖的若是后者，
    只比字节数就可能通过 —— 而 SR 在盘阵上跑的是 `PAN.tif`，用户画的掩码坐标
    会整片落在另一张图上。名字对不上一律不认，宁可退回浏览器本地解码。

    **栅格与 JPG 比的是两个不同的对象**，别混：

    * 拖进来的是栅格（.tif/.tiff/.img）：比 `<输入影像 stem>` + 字节数。两份都
      是栅格产物，字节数这一半是有意义的。
    * 拖进来的是 JPG：比 `<场景目录名>`，且**只**比它。盘阵上那份 jpg 是显示件
      （8bit 就绪的预览，见 `scene_search._IMAGE_EXTS`），SR 从来不在它上面跑，
      所以拿它的名字去比栅格输入的 stem 是比错了对象 —— 纯 RC 场景（目录里只有
      `PAN.tif`）下 `inp.stem` 是 `PAN`，而显示件叫 `<目录名>.jpg`（生产全名），
      永远比不过，于是「拖 jpg」这条入口恰恰在 SR 真要跑的那些场景上恒 404
      （2026-09-18 复现确认）。字节数那一半对 JPG 本就无意义（两份不同产物），
      照旧不比。
    """
    want = strip_raster_ext(name)
    if Path(name).suffix.lower() in (".jpg", ".jpeg"):
        # 比的是**场景目录名**。默认模板下候选目录名就是由这个名字（去后缀）拼出来
        # 的，所以 dir 存在时这条必然成立 —— 它挡的不是「这份 jpg 不属于这个场景」，
        # 而是「换了 SR_SCENE_PATH_TEMPLATE、场景目录改了命名」的部署（那种情况下
        # `<目录名>.jpg` 与推断出的目录名对不上）。真正把派生件（`_cloud.jpg`、
        # `_preview.jpg`）挡在外面的是候选目录根本不存在。
        # 大小写按 `scene_search.is_scene_file` 的口径（Windows 上用户拖进来的名字
        # 大小写不保证）。
        if want.lower() == inp.parent.name.lower():
            return None
        return (f"{inp.parent}：拖入的 {want} 与场景目录名 {inp.parent.name} "
                f"不是同一个名字（盘阵上这份显示件叫 {inp.parent.name}.jpg）")
    if inp.stem != want:
        return (f"{inp.parent}：目录里的输入影像是 {inp.name}，与拖入的 {want} "
                "不是同一个文件（SR 在这个目录上跑的是前者）")
    # 这一层不泛化成「后缀不同就放行」：那会连 SC.tiff 与 SC.tif 也放过，而拖错
    # 后缀（本机另存过一份 TIFF）恰恰是字节数这一半要挡的。
    try:
        actual = inp.stat().st_size
    except OSError as e:
        return f"{inp.parent}：读不到输入影像的大小（{e}）"
    if actual != size_bytes:
        return (f"{inp.parent}：输入影像 {inp.name} 的字节数与拖入的文件不一致"
                f"（盘阵 {actual} vs 拖入 {size_bytes}）")
    return None


#: 六层生产树里日期目录以下的三层；场景目录就是最深那层，目录名即**完整生产名**。
_SCENE_LEVELS = ("<卫星型号>", "<段级目录>", "<景级目录>")
#: 摆一个完整生产名，比抽象描述好认（用户回传的真机形态）。
_SCENE_NAME_EXAMPLE = "JXGF07D03_PMS_20260622052600_200516571_101_0006_001_L1_MSS"

#: 被粘目录在生产树里的位置（404 措辞按它分派）。
_LEVEL_DAY = "day"      # 日期目录 `<年>/<月>/<日>`
_LEVEL_SAT = "sat"      # 卫星型号层
_LEVEL_MID = "mid"      # 段级产品目录（景级目录名去掉景号那段）
_LEVEL_SCENE = "scene"  # 景级 = 场景目录
_LEVEL_BELOW = "below"  # 场景目录内部的子目录
_LEVEL_FLAT = "flat"    # 旧扁平形态里的场景目录（`<年>/<月>/<日>/<生产名>`）

_LEVEL_DESC = {
    _LEVEL_DAY: "这是日期目录（<年>/<月>/<日>）",
    _LEVEL_SAT: "这是生产树的卫星型号层",
    _LEVEL_MID: "这是段级产品目录（景级目录名去掉「景号」那一段所得）",
}
#: 各层之下、直到景级场景目录的那几层（404 消息里要指名道姓地列出来）。
_LEVEL_BELOW_LEVELS = {
    _LEVEL_DAY: _SCENE_LEVELS,
    _LEVEL_SAT: _SCENE_LEVELS[1:],
    _LEVEL_MID: _SCENE_LEVELS[2:],
}


def _dir_level(d: Path) -> Optional[str]:
    """被粘目录在生产树里的位置 —— 纯词法（pathguard 两个原语），不 stat、不列举。"""
    depth = production_tree_depth(d)
    if depth is None:
        return None
    if flat_scene_layout(d):
        return _LEVEL_FLAT if depth == 1 else _LEVEL_BELOW
    return {0: _LEVEL_DAY, 1: _LEVEL_SAT, 2: _LEVEL_MID,
            3: _LEVEL_SCENE}.get(depth, _LEVEL_BELOW)


def _why_not_scene_dir(d: Path) -> str:
    """目录在、却不是场景目录时，说清**差在哪一层**（并进 404 的原因清单）。

    这里以前一律报「缺 <目录名>_meta.xml」，于是粘日期目录
    （`…/PRODUCT/2026/09/18`）得到的是「缺 18_meta.xml」：`<目录名>_meta.xml`
    的前缀是**完整生产名**（含 14 位成像时刻），`18` 这类前缀根本不可能构成它，
    用户读完也仍不知道该怎么办。

    层数由 `production_tree_depth` + `flat_scene_layout`（纯词法）判、名字由
    `looks_like_scene_name` 判，**两者都不参与准入** —— 准入仍是
    `<目录名>_meta.xml` 在不在（与 SR 的 `osp.basename(lq_path) + "_meta.xml"`
    同一口径，非生产树部署里的短名场景目录照样认）。
    """
    name = d.name
    level = _dir_level(d)
    # 目录就该是场景目录（扁平形态的它 / 六层树的景级层），或名字本身就是完整
    # 生产名 → 只差一份 meta，照实说。**段级层是唯一的例外**：它的名字也带 14 位
    # 成像时刻，光看名字会误报「缺 <段级名>_meta.xml」。
    if level in (_LEVEL_FLAT, _LEVEL_SCENE) or (
            level is None and looks_like_scene_name(name)):
        return f"{d}：缺 {name}_meta.xml（SR 靠它判 RC/SC，没有就跑不起来）"
    if level in _LEVEL_DESC:
        below = _LEVEL_BELOW_LEVELS[level]
        return (f"{d}：{_LEVEL_DESC[level]}，场景目录在它下面 {len(below)} 层 "
                f"{'/'.join(below)} —— 目录名 = 完整生产名（如 "
                f"{_SCENE_NAME_EXAMPLE}），里面的输入影像与 <目录名>_meta.xml 才成套")
    if level == _LEVEL_BELOW:
        return (f"{d}：这是场景目录内部的子目录 —— 请直接粘场景目录本身"
                f"（目录名 = 完整生产名，如 {_SCENE_NAME_EXAMPLE}）")
    return (f"{d}：目录名「{name}」不是完整生产名（生产名含 14 位成像时刻，如 "
            f"{_SCENE_NAME_EXAMPLE}）—— 场景目录是 {'/'.join(_SCENE_LEVELS)} 里"
            f"最深那层，<目录名>_meta.xml 的前缀取的就是它")


def create_app() -> FastAPI:
    root = paths.scenes_root()
    pan_prepare = None
    pan_prepare_key = None

    async def maintain_pan_cache():
        while True:
            try:
                await asyncio.to_thread(pan_repair.purge_pan_cache)
            except OSError:
                logging.getLogger(__name__).exception("PAN cache cleanup failed")
            await asyncio.sleep(30)

    async def maintain_scene_previews():
        while True:
            await asyncio.sleep(300)
            try:
                await asyncio.to_thread(purge_scene_preview_versions)
            except Exception:
                logging.getLogger(__name__).exception("Scene preview cache cleanup failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from backend.services import local_exec
        from backend.services.session_titles import title_loop
        # Local jobs outlive the API process: reload the durable queue before
        # the scheduler starts, so queued work resumes and a live child is
        # adopted by PID instead of being reported UNKNOWN.
        if sr_runtime().executor == "local":
            try:
                recovered = local_exec.recover()
                if recovered["adopted"] or recovered["resumed"]:
                    logging.getLogger(__name__).info(
                        "local executor recovered %s",
                        recovered)
            except Exception:              # noqa: BLE001 — never block startup
                logging.getLogger(__name__).exception(
                    "local executor recovery failed")
        # 任务列表而不是单个 poller：漏 cancel 一个，它会在 app 关闭后继续跑
        # （测试里就是往下一个用例的 env 上写）。
        app.state.tasks = [
            asyncio.create_task(app.state.heavy_work.monitor()),
            asyncio.create_task(evidence_worker.evidence_loop(app.state)),
            asyncio.create_task(title_loop(app.state)),
            asyncio.create_task(_poll_loop(app.state)),
            asyncio.create_task(_tmp_preview_purge_loop()),
            asyncio.create_task(maintain_scene_previews()),
            asyncio.create_task(image_open_purge_loop(app.state.image_open)),
            asyncio.create_task(_eager_preview_loop(app.state)),
        ]
        if pan_repair.pan_cache() is not None:
            app.state.tasks.append(asyncio.create_task(maintain_pan_cache()))
        if os.environ.get("SR_GOAL_WORKER_ENABLED", "1") != "0":
            app.state.tasks.append(asyncio.create_task(goal_worker.goal_loop(app.state)))
        if os.environ.get("SR_BATCH_WORKER_ENABLED", "1") != "0":
            app.state.tasks.append(asyncio.create_task(batch_worker.batch_loop(app.state)))
        app.state.tasks.append(asyncio.create_task(repair_agent.repair_agent_loop(app.state)))
        # Warm the production preflight once at startup when the operator has
        # opened production (Python imports + nvidia-smi can take seconds).
        # Plan-card polling then reads the cache instead of probing again.
        if (sr_runtime().executor == "local"
                and os.environ.get("SR_BATCH_PRODUCTION") == "1"):
            app.state.tasks.append(asyncio.create_task(
                asyncio.to_thread(local_exec.preflight, True)))
        yield
        for t in app.state.tasks:
            t.cancel()
        for t in app.state.tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        # Stop accepting requests first (ASGI server shutdown), then let ordinary
        # Runs finish persistence before closing their Store. No SSE owns them.
        if app.state.chat_workers:
            await asyncio.gather(*(asyncio.shield(w) for w in tuple(app.state.chat_workers)))
        if pan_prepare is not None:
            await pan_prepare
        await close_structured_corruption()
        await app.state.image_open.tiles.close()
        await app.state.heavy_work.close()
        app.state.store.close()

    app = FastAPI(title="sr_agent_platform api", version="0.5.0",
                  lifespan=lifespan)
    # 盘阵直连 IP:端口；前端另配 staticBase/apiBase，CORS 全放（内网）。
    # expose_headers 必须显式给：跨源响应里前端**读不到**自定义头（CORS 规范），
    # `allow_headers` 管的是请求方向，管不到这个。e2e 与前后端分源的部署都是跨源，
    # 不列这里的话 X-SR-Preview-Fallback 恒为 null，那条提示就是死代码。
    app.add_middleware(CORSMiddleware, allow_origins=["*"],
                       allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-SR-Preview-Fallback", "X-SR-Image-W", "X-SR-Image-H", "X-SR-Preview-W", "X-SR-Preview-H", "X-SR-Preview-Plan", *TILE_HEADERS])

    # 阶段5 运行时状态：create_app 即建（env 已就绪）；lifespan 只额外启轮询。
    app.state.store = store_mod.Store()          # SR_AGENT_DB，懒打开
    plugin_svc.sync_catalog(app.state.store)
    plugin_svc.ensure_machine(
        app.state.store, plugin_svc.LOCAL_MACHINE_ID,
        name="API 本机", status="online", default_state="enabled")
    app.state.cfg = load_config()
    app.state.tool_registry = build_builtin_registry()
    app.state.heavy_work = HeavyWork()
    app.state.image_open = ImageOpen()
    app.include_router(image_open_router(app.state.image_open))
    from backend.api.structured_corruption import install as install_structured_corruption
    analyze_structured_corruption, close_structured_corruption = install_structured_corruption(
        app, lambda scene_id: _diff_source_path(scene_id, root))
    app.state.chat_locks = {}                    # session_id → asyncio.Lock
    app.state.chat_workers = set()               # rounds may outlive an SSE connection
    app.state.subscribers = set()                # /api/queue/events 订阅者
    app.state.queue_poll_after = 0
    app.state.poll_sec = float(os.environ.get("SR_QUEUE_POLL_SEC", "2"))
    # 场景根快照：`/api/scenes` 一直用的是 create_app 时的这个值，急生成循环在模块级
    # 函数里跑、拿不到闭包，所以放到 state 上让两条路看同一个根。
    app.state.scenes_root = root
    app.state.context = AppContext(
        config=app.state.cfg,
        store=app.state.store,
        tool_registry=app.state.tool_registry,
        scenes_root=root,
        poll_sec=app.state.poll_sec,
        raster_runner=lambda fn: app.state.heavy_work.background_executor().submit(fn).result(),
        score_runner=lambda fn: asyncio.run_coroutine_threadsafe(
            app.state.heavy_work.score(fn), app.state.heavy_work.loop).result(),
    )
    from backend.api.demo_gif import router as demo_gif_router
    app.include_router(demo_gif_router)
    app.include_router(platform_router)
    # Durable goals are opt-in for callers; mounting the read/write API is
    # backward compatible and the worker only advances persisted goals.
    app.include_router(goal_runtime.router)
    from backend.api.evidence_reports import router as evidence_router
    app.include_router(evidence_router)
    # Unified repair entry shared by the tool panel and the Agent tools.
    app.include_router(repair_api.router)
    app.include_router(fine_tune_router(lambda scene_id: _diff_source_path(scene_id, root)))
    app.include_router(repair_restore_router(lambda scene_id: _diff_source_path(scene_id, root)))
    app.state.gpu_telemetry = TelemetryCache()
    app.include_router(gpu_telemetry_router)

    @app.get("/api/health")
    def health():
        return {"ok": True, "source": "disk" if root else "fake"}

    @app.post("/api/diff/analyze")
    async def diff_analyze(request: Request, response: Response):
        """智能差异定位（只读）：两张影像 → 连续差异图、二值掩码、候选区域。

        两种输入：

        * 默认 —— 前端把预览灰度采样到共同分析网格后以 PNG 传入（快速模式）；
        * ``precision='source-roi'`` —— 两端都给 ``sceneId``，服务端按原始分辨率
          读取候选区域的 TIFF 窗口重新计算（可选精细模式）。

        本端点不写盘、不触发 SR，结果可以给 Viewer / Batch Goal / Agent 共用。
        """
        # Reject oversized PNG envelopes while streaming, before JSON/base64
        # decoding. Existing heavy_work bounds CPU/disk concurrency.
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > 48 * 1024 * 1024:
                raise HTTPException(413, "差异分析请求超过 48 MiB")
            chunks.extend(chunk)
        try:
            body = json.loads(chunks)
        except (ValueError, UnicodeError) as e:
            raise HTTPException(400, "请求体必须是 JSON 对象") from e
        if not isinstance(body, dict):
            raise HTTPException(400, "请求体必须是 JSON 对象")
        cancelled = threading.Event()
        started = time.monotonic()
        deadline = started + 120
        request_id = secrets.token_hex(6)
        response.headers["X-Diff-Request-Id"] = request_id
        phases = [("queued", started)]

        def mark_phase(phase):
            phases.append((phase, time.monotonic()))

        def check_cancelled():
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError()
            if cancelled.is_set():
                raise image_diff.DiffError("检测已取消")
        body["_cancel_check"] = check_cancelled
        from backend.services.auto_mask_geometry import GeometryBudget
        body["_geometry_budget"] = GeometryBudget(deadline, mark=mark_phase)

        def _run():
            check_cancelled()
            mark_phase("input")
            from backend.services.adaptive_polygon import geometry_policy
            try:
                geometry_policy(body.get("autoMaskGeometryPolicy"))
            except ValueError as exc:
                raise image_diff.DiffError(str(exc)) from exc
            body["method"] = image_diff._method(body.get("method"))
            if body.get("precision") == "workbench-ssim":
                from backend.services import batch_difference
                from backend.services.spatial_identity import resource_identity
                specs = [body.get(key) for key in ("image_a", "image_b")]
                if body["method"] != "ssim" or not all(
                        isinstance(spec, dict) and spec.get("sceneId") for spec in specs):
                    raise image_diff.DiffError("Workbench SSIM requires two server images")
                pair = [_diff_source_path(spec["sceneId"], root) for spec in specs]
                refs = [{"path": str(path), "width": spec.get("sourceWidth"),
                         "height": spec.get("sourceHeight"), "revision": spec.get("sourceRevision"),
                         "image_key": resource_identity(path)["image_key"]}
                        for path, spec in zip(pair, specs)]
                pan, nosr, *_ = batch_difference.validate_pair(*refs)
                return batch_difference.analyze_workbench(
                    pan, nosr, specs, body, root=root, check=check_cancelled)
            if body.get("method") == "smart" or body.get("compare") is True:
                from backend.services import smart_compare
                precision = body.get("precision") or "source-grid"
                if precision not in ("preview", "source-grid", "source-roi", "source-tiled"):
                    raise image_diff.DiffError("不支持的LTD分析精度")
                if body.get("compare") is True and precision != "source-grid":
                    raise image_diff.DiffError("三算法对照需要共享原始 DN 分析网格")
                resolve = lambda sid: _diff_source_path(sid, root)
                if body.get("precision") == "source-tiled":
                    return smart_compare.analyze_native_scan(body, resolve)
                if body.get("precision") == "source-roi":
                    return smart_compare.analyze_roi(body, resolve)
                if body.get("precision") != "preview":
                    return smart_compare.analyze_grid(body, resolve)
                if body.get("compare") is True:
                    raise image_diff.DiffError("三算法对照需要共享原始 DN 分析网格")
                body["source"] = "preview"
            if str(body.get("precision") or "") == "source-roi":
                return _diff_source_roi(body, root)
            return image_diff.analyze_payload(
                body, load_scene=lambda sid: _diff_load_scene(sid, root))

        try:
            # SSIM、形态学、PNG 编码与原始 TIFF 窗口读取都是同步 CPU/磁盘工作，
            # 放到工作线程，避免阻塞事件循环与同一 worker 上的 SSE 请求。
            outcome = "failed"
            try:
                if body.get("strategy") == "structured_corruption":
                    mark_phase("structured_corruption")
                    operation = analyze_structured_corruption(body, check_cancelled)
                else:
                    operation = app.state.heavy_work.run(_run, cancel_unobserved=True)
                result = await until_disconnect(
                    request, asyncio.wait_for(
                        operation, timeout=120),
                    cancelled.set)
                outcome = "cancelled" if cancelled.is_set() else "completed"
                return result
            except asyncio.TimeoutError as e:
                outcome = "timed_out"
                phase = phases[-1][0]
                if phase == "queued":
                    detail = "等待分析资源超过 120 秒，请稍后重试"
                elif phase == "structured_corruption":
                    detail = "压缩块检测请求超过 120 秒，请缩小当前视野或稍后重试"
                elif phase.startswith("preview_") or phase == "input":
                    detail = "读取影像时超时，请稍后重试"
                else:
                    detail = "差异分析超过 120 秒，请缩小分析范围后重试"
                raise HTTPException(504, detail, headers={"X-Diff-Request-Id": request_id}) from e
            finally:
                cancelled.set()
                timeline = [*phases, ("response", time.monotonic())]
                timings = [(phase, round((end - begin) * 1000))
                           for (phase, begin), (_, end) in zip(timeline, timeline[1:])]
                logging.getLogger("uvicorn.error.sr.diff").info(
                    "diff_analyze id=%s outcome=%s phases_ms=%s", request_id, outcome, timings)
        except image_diff.DiffError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except PathDeniedError as e:
            raise HTTPException(status_code=404,
                                detail=f"场景不可访问：{e}") from e
        except PreviewError as e:
            raise HTTPException(status_code=422,
                                detail=f"预览生成失败：{e}") from e
        except OSError as e:
            raise HTTPException(status_code=409,
                                detail=f"源影像读取失败：{e}") from e
        except (TypeError, ValueError) as e:
            # 条带布局/影像尺寸等 DetectionError 属于 ValueError 子类，
            # 原先落到未映射分支时前端只拿到无正文的 HTTP 500。
            raise HTTPException(status_code=400,
                                detail=f"{type(e).__name__}: {e}") from e
        except MemoryError as e:
            raise HTTPException(status_code=503,
                                detail="差异分析内存不足，请缩小 ROI 或改用预览精度重试") from e

    from backend.services.scene_library import install as install_scene_library
    install_scene_library(app, root, _manual_row, _cached_dims)

    @app.get("/api/scenes")
    def list_scenes(
        query: str = "",
        satellite: Optional[str] = Query(default=None),
        sensor: Optional[str] = Query(default=None),
        date_from: Optional[str] = Query(default=None, alias="dateFrom"),
        date_to: Optional[str] = Query(default=None, alias="dateTo"),
        limit: int = Query(default=20, ge=1, le=500),
    ):
        # 这里不吞异常：读不到隐藏集合时宁可报错，也不能当成「没有隐藏」把
        # 用户明确藏起来的场景放回列表（与工具层同一取舍；`/api/scene-library`
        # 也是严格读）。
        hidden = {e["scene_dir"] for e in app.state.store.list_hidden_scenes()}
        out = scene_search.search_scenes(
            str(root) if root else None, query=query, satellite=satellite,
            sensor=sensor, date_from=date_from, date_to=date_to, limit=limit,
            exclude_dirs=hidden)
        rows = [_scene_row(s, root) for s in out["results"]]
        return {"source": out["source"], "scanned": out["scanned"],
                "count": out["count"], "results": rows,
                # 服务端隐藏总数（不是这份结果里的）：场景库「恢复已隐藏 (N)」用。
                "hidden": len(hidden)}

    discovery_key = secrets.token_bytes(32)
    discovery_slot = asyncio.Semaphore(1)

    def discovery_signature(scene_id: str, expires: int, revision: str) -> str:
        return hmac.digest(discovery_key, f"{expires}:{scene_id}:{revision}".encode(), "sha256").hex()

    def discovery_grant(result: dict, source: Path) -> dict:
        revision = result["row"].get("srcRev")
        if revision and source.suffix.lower() in (".tif", ".tiff"):
            expires = int(time.time()) + 60
            scene_id = result["row"]["id"]
            result["discovery"] = f"{expires}.{revision}.{discovery_signature(scene_id, expires, revision)}"
        return result

    def discover_tiffs(scene_id: str, revision: str) -> list[dict]:
        source = paths.scene_id_to_abs(scene_id, root)
        directory = scene_resolve.validated_tiff_directory(source.parent)
        if source.resolve(strict=True).parent != directory or source.is_symlink():
            raise PathDeniedError("TIFF 不在当前场景目录")
        if source_revision(source) != revision:
            return []
        return scene_resolve.discover_tiffs(directory, paths.scene_id_abs)

    @app.get("/api/scenes/{scene_id}/tiff-files")
    async def scene_tiff_files(scene_id: str, grant: str = Query(max_length=160)):
        """List one verified production scene without entering the raster queue."""
        expires_text, _, signed = grant.partition(".")
        revision, _, signature = signed.partition(".")
        if (not expires_text.isascii() or not expires_text.isdecimal()
                or int(expires_text) < time.time() or not signature.isascii()
                or not hmac.compare_digest(signature, discovery_signature(scene_id, int(expires_text), revision))):
            raise HTTPException(403, "场景发现授权无效")
        async def scan():
            try:
                async with discovery_slot:
                    return await app.state.heavy_work.resolve(discover_tiffs, scene_id, revision)
            except (OSError, RuntimeError, PathDeniedError):
                return []

        task = asyncio.create_task(scan())
        done, _ = await asyncio.wait({task}, timeout=2)
        if not done:
            task.cancel()
            return {"files": []}
        return {"files": task.result()}

    def _resolve_bare_tif(src: Path) -> dict:
        """裸 `.tif` 文件路径的 resolve 结果（与目录分支同形的响应）。

        用户可能只想看一张图，并不关心它是不是一个可提交的 SR 场景。所以这里
        **不做场景目录判定**：目录里的输入影像、meta.xml、掩码一概不要求。

        代价是「能不能提交 SR」必须显式区分：`sr_capable` 只在**父目录恰好是合法
        场景目录、且该目录的输入影像就是这一个文件**时才为真。否则用户随手粘一个
        tif 就会拿到一条可提交的 rec，提交后 SR 在盘阵上跑不起来。
        `row.lq_path` 与它同源同真假 —— 场景库入口直接拿的是 row.lq_path。
        """
        dims = _cached_dims(src)
        if not dims:
            raise HTTPException(
                status_code=422,
                detail=f"读不到影像尺寸（{src}）—— 前端开图需要 W/H")
        parent = src.parent
        scene_dir = None
        inp = scene_search.input_scene_path(parent)
        if inp is not None and src.stem.lower() != "pan_ori" and inp.resolve() == src.resolve():
            scene_dir = parent
        # 能不能提交 SR 有两道门：父目录得是合法场景目录，**且**这个文件在盘阵
        # 前缀里。第二道是为 `SR_PREVIEW_ROOTS` 加的 —— 盘阵外的一张 TIFF 可以
        # 打开、可以给 Agent 看，但不能因为目录里恰好有 meta.xml 就变成可提交场景。
        in_array = is_allowed(src)
        can_submit = scene_dir is not None and in_array
        preview_only = is_preview_only(src)
        kind, suffix = "input", ""
        if inp is not None and not _same_file(inp, src):
            gf07_stage = scene_search.gf07_tiff_stage(parent, src, inp)
            if scene_search.is_scene_mask_tiff(parent, src):
                kind = "mask"
            elif gf07_stage:
                kind, suffix = gf07_stage
            else:
                stage = scene_search.stage_of_jpg(parent, inp, src.stem)
                if stage is not None and _same_file(stage[2], src):
                    kind, suffix = stage[:2]
        row = _manual_row(src, parent, root)
        row["W"], row["H"] = dims["W"], dims["H"]
        if not can_submit:
            # 与 sr_capable 同源：没有可提交的目录就没有 lq_path。
            row["lq_path"] = None
        mask_path = derived_mask_path(str(scene_dir)) if can_submit else None
        return {
            "source": "manual",
            "row": row,
            "resolved": {
                "dir": parent.as_posix(),
                "input": src.as_posix(),
                "input_name": src.name,
                "mask_path": mask_path,
                "mask_exists": bool(mask_path) and Path(mask_path).is_file(),
                "writable": os.access(str(parent), os.W_OK),
                "sr_capable": can_submit,
                "preview_only": preview_only,
                **({} if can_submit else {
                    "read_only": True,
                    "viewer_role": "reference" if src.stem.lower() == "pan_ori"
                                   else "stage" if kind != "input" else "other",
                }),
                "kind": kind,
                "suffix": suffix,
                "capabilities": _capabilities(
                    sr_capable=can_submit, scene_dir=scene_dir,
                    in_array=in_array, preview_only=preview_only),
            },
        }

    @app.post("/api/scenes/resolve")
    async def resolve_scene(request: Request):
        """把用户给的盘阵路径（或「文件名 + 日期」）解析成一条可打开的场景行。

        路径只能来自用户输入：后端**只 stat 用户给的那一个目录，绝不列举**
        （盘阵数据量极大）。猜错必须报错 —— 200 只在真的找到一个合法场景目录
        时才返回，其余一律 4xx，`detail` 里写清试过哪些候选、各自为什么不行。

        请求体二选一：`{path}`（`W:\\GSHC2IMPS\\...` 或 `/DiskArray/...`）或
        `{name}`（+ 可选 `date = YYYY-MM-DD`，不给就由后端从文件名里的成像
        时间戳自己取）。

        `{path}` 还接受**单个 `.tif/.tiff` 文件**（用户只想看一张图，不关心它
        是不是可提交场景）：不做场景目录判定，但 `resolved.sr_capable` /
        `row.lq_path` 只在父目录确实是合法场景目录时才给，免得被误当可提交场景。

        错误码分工：**400** 形态非法或压根反推不出来（相对路径 / `..` / UNC /
        未知盘符 / 日期格式 / 名字里没有时间戳 / 名字不符合生产命名规则 /
        路径指向非 TIFF 文件）· **403** 越白名单 · **404** 反推成立但盘阵上
        没有合法场景目录或没有输入影像 · **422** 场景成立但读不到影像尺寸
        （前端开图要 W/H）。

        请求体：`{path}` 精确路径，或 `{name, date?}` 裸文件名（日期可由后端
        从文件名里取；它是**成像日**，反推会在这一天和次日各找一次 —— 盘阵按
        生产日建目录，深夜成像的景记在第二天）。`{name}` 可再带 `size_bytes`
        （拖拽入口用，见 `_fingerprint_mismatch`）：给了就要求**名字与字节数都对得上** —— 栅格名
        比输入影像的 stem、jpg 名比场景目录名（两份产物，比的对象不同）—— 否则
        这条候选记原因后跳过（最终仍是 404 并列出原因）；不给则只看目录/影像存
        不存在。`{path}` 分支是精确路径，不收这个字段。

        `{name}` 还可带 `anchor`（可选，拖拽入口用）：一个或几个**盘阵目录**，
        前端把「当前打开的那一景」递过来。只在名字里**没有场景身份**时用它 ——
        RC 场景的产物 `PAN_<suffix>.jpg` 是一例（产物名按输入影像名拼，没有卫星段
        也没有成像时刻）：反推无从下手，而在用户正开着的那一景里 stat 一下
        `<stem>.tif` 是不猜的。名字自己能反推时它连 stat 都不花；给了坏值一律
        跳过（只有白名单是硬的：名单外的路径不读、也不说存在性）。

        `{name}` 还可带 `product`（可选，《待修复清单》面板用）：那一行写着的
        **影像类型**（`PAN` / `MSS`，大小写不限）。清单上的名字**约定俗成省掉产品段**
        （写 `…_001_L1`，盘阵上却是 `…_001_L1_PAN`），补哪一段就按它；没给或认不出
        （`PMS`、`全色`…）则 `_PAN` 在先、`_MSS` 在后 —— 用户口径「默认按照 _PAN 打开
        即可」。原样那个名字**恒在最先**试，所以真机形态（名字自带产品段）行为不变。
        只有 `{path}` 分支不收：精确路径没有反推，也就没有可补的段。
        """
        body = await _json_body(request)
        submitted=time.monotonic()
        def measured():
            started=time.monotonic();timings={}
            try:
                return _resolve_scene_sync(request,body,timings)
            finally:
                elapsed=time.monotonic()-started
                logging.getLogger(__name__).log(logging.WARNING if elapsed>2 or started-submitted>2 else logging.INFO,
                    'scene_resolve mode=%s wait_ms=%.0f run_ms=%.0f sample_ms=%.0f dims_ms=%.0f row_ms=%.0f',
                    'path' if body.get('path') else 'name',(started-submitted)*1000,
                    elapsed*1000,timings.get('sample',0)*1000,
                    timings.get('dims',0)*1000,timings.get('row',0)*1000)
        return await app.state.heavy_work.resolve(measured)

    def _resolve_scene_sync(request: Request, body: dict, timings=None):
        timings={} if timings is None else timings
        def timed(key,fn,*args):
            start=time.monotonic()
            try:return fn(*args)
            finally:timings[key]=timings.get(key,0)+time.monotonic()-start
        # 拖拽入口的可选双指纹（{name} 分支才用得上，见 _fingerprint_mismatch）：
        # 给了就必须是正整数；不给则一切照旧（粘路径 / 场景库不走这里）。
        size_bytes = body.get("size_bytes")
        if size_bytes is not None and (
                isinstance(size_bytes, bool) or not isinstance(size_bytes, int)
                or size_bytes <= 0):
            raise HTTPException(
                status_code=400,
                detail=f"size_bytes 须为正整数（收到 {size_bytes!r}）")
        name = ""       # 仅 name 分支赋值；path 分支是精确路径，无需指纹
        # 第二阶段的候选（(目录, 指纹名) 两元组）：带产物尾段的 JPG 或 TIFF 可尝试
        # 同景目录，且只在第一阶段全落空时展开（见下面两处 scan 调用）。在这里先置空
        # 是因为 path 分支不经过构造它的那段代码。
        late: list[tuple[str, str]] = []
        candidate_info = None
        kf_stage_parents: list[str] = []
        # 404 的补充说明：反推按「成像日 + 次日」找了**两天**时，得让用户知道
        # 这件事，否则他看见两条只差一天的路径只会更懵（见 infer_scene_paths）。
        day_note = ""
        # 同理，名字缺产品段（清单的常态）时 404 里会多出几条自己补的目录名，
        # 得说明它们是怎么来的（见 scene_name_products）。
        product_note = ""

        def finish(hit) -> dict:
            """命中 → 200 的响应体（`row` 描述的是**这一环节自己的栅格**）。

            提成函数是为了让「锚定目录」那条早退路径与反推那条共用同一段收尾 ——
            两条路的命中形状都是 `(场景目录, 本体输入影像, 环节, suffix, 该环节的栅格)`。
            """
            d, inp, kind, suffix, raster = hit
            if "source_fingerprint" in body:
                from backend.services.source_match import verify_source
                try:
                    ensure_allowed(raster, kind="file")
                    if raster.resolve(strict=True).parent != d.resolve(strict=True):
                        raise PathDeniedError("源 TIFF 不在已定位场景内")
                    timed('sample', verify_source, raster, body["source_fingerprint"])
                except (PathDeniedError, OSError, RuntimeError) as exc:
                    raise HTTPException(403, "源 TIFF 超出场景读取边界") from exc
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            dims = timed('dims',_cached_dims,raster)
            if not dims:
                raise HTTPException(
                    status_code=422,
                    detail=f"场景成立但读不到影像尺寸（{raster}）—— 前端开图需要 W/H")
            # 生产权限的第二道门：目录必须在盘阵前缀里（`SR_PREVIEW_ROOTS` 里的
            # 目录即便碰巧带 meta.xml 也不算可提交场景）。
            in_array = is_allowed(d)
            can_submit = kind == "input" and in_array
            preview_only = is_preview_only(d)
            # 这一行描述的是**这一环节自己的栅格**（本体 / 产物 / NOSR）：产物的
            # W/H 是本体的倍数，拿本体的尺寸建画布，整张图的比例都是错的。
            row = timed('row',_manual_row,raster,d,root)
            row["W"], row["H"] = dims["W"], dims["H"]
            if not can_submit:
                # **中间产物不可修复**，而这条服务的形状是「能不能提交 / 掩码写哪」，
                # 所以在这里就把口径定死，不指望前端记得住：
                # `lq_path` 置空 → 前端那颗「提交 SR」与「保存掩码到盘阵」都拿不到落点
                # （`bakeMaskToServer` 是拿 rec.lqPath + rec.W/H 去 POST /api/masks 的，
                # 产物尺寸的掩码配本体的 lq_path，后端会把一张产物尺寸的掩码静默写到
                # 本体的掩码文件上）。前端另有一道 stageKind 门，这里是第一道。
                row["lq_path"] = None
            # 拖 jpg 进来时这一行描述的是**栅格**（`_manual_row(raster, ...)`，上面的
            # id/W/H/hasPreview 全都指向那份 tif/jpg 同名的栅格），所以 `_manual_row` 里
            # 那句按栅格算的 rasterPreview 必然是 None（它只对 jpg 源非空）。
            #
            # 但「要不要改从栅格生成」这个比较恰恰是这条入口最需要的：用户拖进来的
            # `<目录名>.jpg` 就是盘阵那份 8192 显示件，而更清晰的底图是同一目录的栅格。
            # 比较的对象只能是**盘阵那张 jpg**（`d / name`）的尺寸，不能拿用户本地那份
            # 来量 —— 指纹对 jpg 只比名字，本地那份可能另存过、缩过（见
            # `_fingerprint_mismatch`），平台口径是「盘阵上的才是基准」。
            #
            # 盘阵上没有这份 jpg（删了/改名了，只有本地副本）时 `_cached_dims` 读不出
            # → None → 前端老实显示本地那份。保守方向是对的。
            if Path(name).suffix.lower() in (".jpg", ".jpeg"):
                row["rasterPreview"] = _raster_preview(d / Path(name).name, root)
            # 中间产物没有「可提交的场景」这一说（上面把 row.lq_path 置了空），掩码路径
            # 也就无从推起 —— 推出来的那份是本体的掩码，与这张产物毫无关系。
            # 盘阵外的预览源同理：没有写掩码的权限。
            mask_path = derived_mask_path(str(d)) if can_submit else None
            result = {
                "source": "manual",
                "row": row,
                "resolved": {
                    # 盘阵 POSIX 形态（与 mask_path / 提交侧归一化同一口径）：
                    # dir 会被原样带进队列表单的 lq_path，宿主形态在开发机上与
                    # 归一化结果对不上。Linux 上 as_posix() 与 str() 同值。
                    "dir": d.as_posix(),
                    # 本体的输入影像：**恒指本体**（`inp`），即便这次拖进来的是产物。
                    # 它的语义是「SR 跑的是哪份文件」，不是「这一行描述哪张图」——
                    # 后者看 row（row 指向环节自己的栅格）。
                    "input": inp.as_posix(),
                    "input_name": inp.name,
                    "mask_path": mask_path,
                    "mask_exists": bool(mask_path) and Path(mask_path).is_file(),
                    # 服务账号对场景目录的写权限：meta.xml 回写、Debug/ 日志、掩码、
                    # 预览缓存四处都要写。提前告知，好过提交后 422。
                    "writable": os.access(str(d), os.W_OK),
                    # 可提交 = 本体影像 **且** 目录在盘阵前缀内。裸 .tif 分支、
                    # 中间产物（kind != 'input'）与盘阵外的预览源恒为 False ——
                    # 前端据此不给提交/写掩码的入口。
                    "sr_capable": can_submit,
                    # 这张图只在 `SR_PREVIEW_ROOTS` 之下（盘阵外只读预览源）。
                    "preview_only": preview_only,
                    # 浏览能力 / 生产能力分开列，调用方不必从来源反推。
                    "capabilities": _capabilities(
                        sr_capable=can_submit, scene_dir=d,
                        in_array=in_array, preview_only=preview_only),
                    # 这一次拖进来的影像是场景里的哪个环节（2026-09-21 起中间产物也能
                    # 关联）。只有 `input` 是可修复对象 —— 掩码与 SR 都建在
                    # 本体影像的网格上，产物的尺寸是它的倍数（见 lib/stage.ts）。
                    "kind": kind,
                    # 中间产物的 suffix：从**文件名本身**切出来的那一段（不查任务库也
                    # 不查配置 —— SR 常在平台外跑，库里没记录照样得认得出）。本体为空串。
                    "suffix": suffix,
                },
            }

            return discovery_grant(result, raster) if "source_fingerprint" in body else result

        def verify_directory_tiff(path: Path, filename: str) -> dict:
            if (not isinstance(filename, str) or not filename
                    or any(c in filename for c in ("/", chr(92), ":", chr(0)))):
                raise HTTPException(400, "TIFF 文件名无效")
            try:
                directory = scene_resolve.validated_tiff_directory(path)
                target = scene_resolve.direct_tiff(directory, filename)
                actual_size = target.stat().st_size
            except (PathDeniedError, OSError, RuntimeError) as exc:
                raise HTTPException(404, {"code": "tiff_unlinked", "message": "当前场景内没有可关联的同名 TIFF"}) from exc
            from backend.services.source_match import verify_source
            try:
                if size_bytes is not None and actual_size != size_bytes:
                    raise ValueError("文件字节数不符，不能关联")
                timed('sample', verify_source, target, body["source_fingerprint"])
            except (ValueError, OSError) as exc:
                raise HTTPException(409, str(exc)) from exc
            return discovery_grant(timed('row', _resolve_bare_tif, target), target)

        raw_path = body.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            try:
                posix = to_posix_array_path(raw_path)
            except PathDeniedError as e:
                raise HTTPException(status_code=400,
                                    detail=f"路径形态非法：{e}") from e
            try:
                # 只读预览范围 = 盘阵前缀 ∪ SR_PREVIEW_ROOTS。盘阵外的 TIFF 能
                # 打开看图，但下面的 can_submit 仍只认盘阵前缀。
                ensure_preview_allowed(posix)
            except PathDeniedError as e:
                raise HTTPException(
                    status_code=403,
                    detail=f"路径不在允许的盘阵或预览前缀内：{e}") from e
            target = Path(posix)
            if target.is_file():
                # 裸文件形态：只接受 TIFF。别的文件（.jpg 源、meta.xml、掩码…）
                # 一律 400 说清，而不是掉进下面按目录处理的逻辑里报「目录不存在」。
                if target.suffix.lower() not in (".tif", ".tiff"):
                    raise HTTPException(
                        status_code=400,
                        detail=f"路径指向文件 {target.name}，但它不是 .tif/.tiff"
                               " —— 请粘场景目录，或粘单个 .tif 文件路径")
                if "source_fingerprint" in body:
                    from backend.services.source_match import verify_source
                    try:
                        timed('sample',verify_source,target,body["source_fingerprint"])
                    except ValueError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                result = timed('row', _resolve_bare_tif, target)
                return discovery_grant(result, target) if "source_fingerprint" in body else result
            if "source_fingerprint" in body:
                fingerprint = body["source_fingerprint"]
                filename = fingerprint.get("name") if isinstance(fingerprint, dict) else None
                return verify_directory_tiff(target, filename)
            tried = [(posix, "")]
        else:
            name, date = body.get("name") or "", body.get("date")
            if not isinstance(name, str) or not name.strip():
                raise HTTPException(
                    status_code=400,
                    detail="需给 path，或给 name（可选 date = YYYY-MM-DD）")
            # 锚定目录（可选，只有拖拽入口会带）：名字里**没有场景身份**的 jpg ——
            # RC 场景的产物 `PAN_<suffix>.jpg`、裸 `PAN.jpg` 都是这一类 —— 反推不出
            # 它在哪一天哪一景的目录下，唯一不猜的接法是把「用户当前打开的那一景」
            # 递过来，在这一层里直接 stat 环节自己的栅格（见 `_anchor_stage_hit`）。
            #
            # **只在名字自己生不出场景身份时才用它**：能反推的一律走反推 —— 名字
            # 指的是哪一景是它自己说的，比「用户当时在看哪一景」权威。所以今天所有
            # 生产全名的行为一个字节都不变，锚定目录对它们连 stat 都不花。
            anchor_notes: list[str] = []
            raw_anchors = body.get("anchor")
            # 试过锚定目录却不成 → 把「试过哪儿、为什么不成」并进下面那几条 400 的
            # 说明里。不说的话用户只看见「认不出这份 jpg」，而他自己明明开着那一景。
            # 没试过（名字自己能反推）时这段话恒为空 —— 那几条 400 的措辞不变。
            if (Path(name).suffix.lower() in (".tif", ".tiff")
                    and not parse_scene_date(name) and "source_fingerprint" in body):
                if size_bytes is None:
                    raise HTTPException(400, "须提供 TIFF 字节数")
                current_anchor = raw_anchors[:1] if isinstance(raw_anchors, list) else raw_anchors
                tiff_anchor = _parse_anchors(current_anchor, [])
                if not tiff_anchor:
                    raise HTTPException(404, {"code": "tiff_unlinked", "message": "未关联场景"})
                return verify_directory_tiff(Path(tiff_anchor[0]), name)

            anchors = _parse_anchors(raw_anchors, anchor_notes)
            anchor_note = ""
            if anchors and not parse_scene_date(name) \
                    and Path(name).suffix.lower() in (".jpg", ".jpeg"):
                anchored = _anchor_stage_hit(anchors, name, anchor_notes)
                if anchored is not None:
                    return finish(anchored)
                if anchor_notes:
                    anchor_note = ("；另外，当前打开的场景：" + "；".join(anchor_notes))
            if not isinstance(date, str) or not date.strip():
                # 日期可由后端自己从文件名取 —— 前端不必再实现一套同样的正则
                date = parse_scene_date(name) or ""
            if not date:
                # 拖进来的是 jpg：反推的唯一依据就是文件名，而这份名字里没有生产
                # 全名（含 14 位成像时刻）—— 也就无从知道该去 `<年>/<月>/<日>` 哪
                # 一天找。平台**不猜目录**（猜错就是拿着另一景的 lq_path 提交），
                # 所以这里如实说清「认不出来 + 该怎么办」。
                if Path(name).suffix.lower() in (".jpg", ".jpeg"):
                    raise HTTPException(
                        status_code=400,
                        detail=f"这张 jpg 的名字里没有生产全名（缺 14 位成像时刻）："
                               f"{name} —— 平台不猜目录。能关联的 jpg 只有名字与场景"
                               f"目录名一致的那份（<目录名>.jpg），以及它的中间产物"
                               f"（SC 场景叫 <目录名>_<suffix>.jpg；RC 场景的产物叫"
                               f" PAN_<suffix>.jpg，那个名字里同样没有成像时刻，"
                               f"认不出是哪一景）。两份都要求同级有同名栅格；"
                               f"改过名、另存过、或叫 PAN.jpg 这类都不认。"
                               f"把该场景目录粘进「盘阵场景」栏打开再拖一次，"
                               f"平台就能照那一景认这份图" + anchor_note)
                raise HTTPException(
                    status_code=400,
                    detail=f"反推路径失败：文件名里没有 14/8 位成像时间戳"
                           f"（{name}）—— 请把该场景目录粘进「盘阵场景」栏打开"
                           + anchor_note)
            # 名字可以**缺产品段**（《待修复清单》第一列的约定：写 `…_101_0020_001_L1`，
            # 而盘阵上的景级目录叫 `…_101_0020_001_L1_PAN`；那一行的第二列写着
            # 「影像类型:pan」）。缺了它反推出来的**景级与段级两层目录名都少一段**，
            # 两条日期候选一起落空 —— 整批清单因此一行也打不开（2026-09-27 用户报的
            # bug）。补法：`product` 给了 PAN/MSS 就按它，没给或认不出就 PAN 在先
            # （用户口径「默认按照 _PAN 打开即可」）。**只在这里补**：`{path}` 分支是
            # 精确路径，用户指哪打哪。
            product_hint = body.get("product")
            if product_hint is not None and not isinstance(product_hint, str):
                raise HTTPException(
                    status_code=400,
                    detail=f"product 须为字符串（收到 {product_hint!r}）")
            try:
                # 候选构造与 Batch 导入共用 scene_resolve：两边必须对同一个名字
                # 得出同一组目录，否则预览能打开、后台批任务却找不到。
                # 第一个候选组（**原样那个名字**）单独留着：下面「反推不出来」的 400
                # 与 day_note 的判据都只看它 —— 补产品段是给能反推的名字多几条候选，
                # 不该改动这两条既有措辞的判据（自定模板只有一天时尤其明显）。
                candidate_info = scene_resolve.name_candidates(
                    name, date=date, product=product_hint)
                products = candidate_info["products"]
                base_cands = candidate_info["base_candidates"]
                tried = candidate_info["candidates"]
            except (PathDeniedError, scene_resolve.SceneLookupError) as e:
                raise HTTPException(status_code=400,
                                    detail=f"反推路径失败：{e}") from e
            if not tried:
                raise HTTPException(
                    status_code=400,
                    detail=f"反推路径失败：{name} 不符合生产命名规则"
                           "（缺段号/景号段，拆不出卫星型号与段级目录）—— "
                           "请把场景目录粘进「盘阵场景」栏打开" + anchor_note)
            if len(base_cands) > 1:
                day_note = ("（成像日与次日都找过 —— 盘阵按生产日建目录，"
                            "深夜成像的景常记在次日）")
            if len(products) > 1:
                # 404 的候选清单里会多出几条自己拼的目录名，得先说清它们是哪儿来的
                # （顺序即优先级：清单写了影像类型就它在先，否则 _PAN 在先）。
                product_note = ("（名字里没有产品段，按 " + "、".join(
                    "_" + code for _stem, code in products[1:]) + " 依次各试了一遍）")
            # 第二阶段的候选（**只在第一阶段全落空时才展开**，见下面 scan 的两处调用）：
            # 拖进来的 jpg 若是中间产物（`<目录名>_sr.jpg` / `<目录名>_sr_NOSR.jpg`），
            # 多出来的尾段会让反推出的目录名带上尾巴（`…/<目录名>_sr`）—— 盘阵上
            # 根本没有那个目录，真正该去的是**去掉尾段**的那条。尾段两种形态各给一条
            # 候选：去掉末尾一段、以及先去 `_NOSR` 再去末尾一段（`sr_2` 这类带下划线的
            # suffix 也能整段切掉 —— 按段数猜会切错）。
            #
            # 名字仍由 pathguard 同一套模板渲染（日期 / 卫星型号 / 段级目录照旧反推），
            # 前端与这里都不自拼路径；尾巴先过 `jpg_stage_name` 那套字符约束，切不出
            # 干净尾段（` - 副本`、`.preview` 那种）就一条候选都不生成。
            #
            # 为什么分两阶段而不是一开始就一起试：第一阶段（今天的全部行为）命中的
            # 常见情形**一个 stat 都不多花** —— 钉住探测量上限的那几条用例正走在上面。
            ext = Path(name).suffix.lower()
            if ext in (".tif", ".tiff"):
                kf_stage_parents = scene_search.kf_tiff_parent_stems(name)
                stem = Path(name).stem
                bases = kf_stage_parents
                if stem.lower().endswith("_mask"):
                    base = stem[:-5]
                    bases = [base]
                    if base.lower().endswith("_pan"):
                        bases.append(base[:-4])
                elif not bases and stem.lower().endswith("_old"):
                    bases = [stem[:-4]]
                for base in bases:
                    late.extend((cand, name) for cand in infer_scene_paths(base + ext, date))
            if Path(name).suffix.lower() in (".jpg", ".jpeg"):
                for stem in scene_search.de_suffixed_stems(name):
                    for cand in infer_scene_paths(stem + Path(name).suffix, date):
                        if all(cand != c for c, _ in tried) and \
                                all(cand != c for c, _ in late):
                            late.append((cand, stem + Path(name).suffix))
            for cand, _ in tried:
                try:
                    ensure_allowed(cand)
                except PathDeniedError as e:
                    raise HTTPException(
                        status_code=403,
                        detail=f"路径不在允许的盘阵前缀内：{e}") from e

        reasons: list[str] = []

        # 命中四元组：场景目录 / 本体输入影像 / 环节 / 该环节**自己的栅格**。
        # 独立产物保留自己的环节与 TIFF 源，提交权限仍由本体判定。
        hit: Optional[tuple[Path, Path, str, str, Path]] = None

        def scan(cands: list[tuple[str, str]], *, require_unique: bool = False
                 ) -> Optional[tuple[Path, Path, str, str, Path]]:
            """按顺序挑第一条成立的候选；每条不成立的原因都记进 `reasons`。

            候选是 `(目录, 指纹用的名字)` 两元组。名字那一半是给
            `_fingerprint_mismatch` 用的：**它按后缀分流**，去尾变体必须连原后缀
            一起给（`<目录名>.jpg`），给裸 stem 会掉进「栅格」那一支去比字节数，
            于是每条候选都被判「字节数不符」—— 明明名字都对上了。
            """
            found = None
            for cand, fp_name in cands:
                try:
                    ensure_allowed(cand)
                except PathDeniedError as e:
                    raise HTTPException(
                        status_code=403,
                        detail=f"路径不在允许的盘阵前缀内：{e}") from e
                d = Path(cand)
                if not d.is_dir():
                    reasons.append(f"{d}：目录不存在")
                    continue
                inp = scene_search.input_scene_path(d)
                if inp is None:
                    if not (d / (d.name + "_meta.xml")).is_file():
                        reasons.append(_why_not_scene_dir(d))
                    else:
                        names = "、".join(c.name
                                          for c in scene_search.input_candidates(d))
                        reasons.append(f"{d}：目录里没有输入影像（找过 {names}）")
                    continue
                kind, suffix, raster = "input", "", inp
                if fp_name and scene_search.is_scene_mask_tiff(d, Path(fp_name)):
                    try:
                        raster = scene_resolve.direct_tiff(d.resolve(strict=True), Path(fp_name).name)
                    except (PathDeniedError, OSError, RuntimeError):
                        reasons.append(f"{d}：掩码 {Path(fp_name).name} 不可访问")
                        continue
                    kind = "mask"
                elif (fp_name and Path(fp_name).suffix.lower() in (".tif", ".tiff")
                        and Path(fp_name).stem.lower() == d.name.lower() + "_old"):
                    old_raster = d / Path(fp_name).name
                    if not old_raster.is_file():
                        reasons.append(f"{d}: missing OLD raster {old_raster.name}")
                        continue
                    kind, suffix, raster = "product", "old", old_raster
                elif (fp_name and Path(fp_name).suffix.lower() in (".tif", ".tiff")
                        and scene_search.gf07_tiff_stage(d, Path(fp_name), inp) == ("product", "SC")):
                    # The delivered SC product has its own file and grid. Match
                    # its fingerprint while keeping PAN.tif as the repair input.
                    product = d / Path(fp_name).name
                    if product.is_file():
                        kind, suffix, raster = "product", "SC", product
                elif d.name in kf_stage_parents and fp_name == name:
                    candidate = d / Path(fp_name).name
                    stage = scene_search.stage_of_jpg(d, inp, candidate.stem)
                    if not stage or stage[0] == "input" or stage[2].stem != candidate.stem or not candidate.is_file():
                        reasons.append(f"{d}：{candidate.name} 不是可读取的同景中间产物")
                        continue
                    kind, suffix, raster = stage[0], stage[1], candidate
                if size_bytes is not None and fp_name:
                    why = _fingerprint_mismatch(raster, fp_name, size_bytes)
                    if why:
                        # 指纹不认就当作**这条候选**不合格，接着试下一条（次日那条），
                        # 不要立刻 404 —— 报错口径仍由下面统一出。
                        reasons.append(why)
                        continue
                if fp_name and Path(fp_name).suffix.lower() in (".jpg", ".jpeg"):
                    # 拖 jpg：除了目录还得认**这份 jpg 是哪个环节**。目录名对不上
                    # 环节名（`_cloud` / `.preview` / `- 副本` 那些），或该环节自己
                    # 的栅格不在同级 → 这条候选不合格（见 scene_search.stage_of_jpg）。
                    # 判据喂的是**用户拖进来那个名字**（`name`，带着尾段），不是
                    # `fp_name`：后者是反推目录用的去尾名（见上面 late 的构造），
                    # 拿它去判环节，任何产物都会被认成本体的显示件。
                    stage = scene_search.stage_of_jpg(d, inp, Path(name).stem)
                    if stage is None:
                        reasons.append(
                            f"{d}：{Path(name).name} 这个名字不是本景的输入件或"
                            f"中间产物（输入件叫 {d.name}.jpg，SC 场景的中间产物"
                            f"叫 <目录名>_<suffix>.jpg / <目录名>_<suffix>_NOSR.jpg，"
                            f"且同级要有同名栅格）")
                        continue
                    kind, suffix, raster = stage
                if not require_unique:
                    return d, inp, kind, suffix, raster
                if found is not None:
                    raise HTTPException(409, "GF07 完整景名命中多个生产目录，请用实际景级目录打开")
                found = d, inp, kind, suffix, raster
            return found

        hit = scan(tried)
        if hit is None and late:
            hit = scan(late)
        if hit is None and candidate_info is not None:
            try:
                discovered = scene_resolve.gf07_fallback_candidates(candidate_info, name)
            except scene_resolve.SceneLookupError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if discovered is not None:
                hit = scan(discovered, require_unique=True)
                if hit is None:
                    day_note += "；" + scene_resolve.GF07_FALLBACK_MISS
        if hit is None:
            raise HTTPException(status_code=404,
                                detail="没找到合法场景目录 —— "
                                       + "；".join(reasons) + day_note + product_note)
        return finish(hit)

    @app.get("/api/scenes/{scene_id}/spatial-identity")
    def spatial_identity(scene_id: str):
        from backend.services.spatial_identity import resource_identity
        try:
            # 只读：盘阵外的预览源同样要给 Agent 一个稳定的图像身份，否则空间
            # 批注只能退回会话内临时键。这里不涉及任何写盘。
            source = paths.scene_id_to_abs(scene_id, root, allow_preview=True)
            raster = _display_sibling_raster(source)
            if raster is not None:
                # 换过路径也要重新过权限：候选的 `.tif` 可能是指向前缀外的符号链接。
                source = ensure_preview_allowed(raster, kind="file")
            return resource_identity(source)
        except (PathDeniedError, OSError) as exc:
            raise HTTPException(status_code=404, detail="Scene resource unavailable") from exc

    def _water_plan(scene_id):
        from backend.services.mss_water import plan_pan_water
        return plan_pan_water(_diff_source_path(scene_id, root))

    @app.post("/api/scenes/{scene_id}/mss-water")
    async def mss_water(scene_id: str):
        from backend.services.mss_water import WaterUnavailable, generate_water
        try:
            plan, radius = await app.state.heavy_work.read(_water_plan, scene_id)
            return await app.state.heavy_work.run(generate_water, plan, radius, background=True,
                                                  key=('mss-water', plan[0]))
        except WaterUnavailable as exc:
            return {'status': 'unavailable', 'reason': exc.code, 'detail': str(exc)}
        except (PathDeniedError, scene_resolve.SceneLookupError):
            return {'status': 'unavailable', 'reason': 'scene_unavailable', 'detail': 'PAN 或对应 MSS 场景不可访问'}
        except OSError:
            return {'status': 'unavailable', 'reason': 'io_error', 'detail': '无法读取 MSS 源或写入水体产物'}

    @app.get("/api/scenes/{scene_id}/mss-water/{revision}/rpc-window.png")
    async def rpc_water_window(scene_id: str, revision: str, x: int = Query(ge=0), y: int = Query(ge=0),
                               w: int = Query(ge=1), h: int = Query(ge=1),
                               step: int = Query(default=1, ge=1, le=32)):
        from backend.services.mss_water import WaterUnavailable
        from backend.services.pan_water_grid import GridUnavailable
        from backend.services.rpc_water_preview import render

        if max(w, h) > 2048 * step:
            raise HTTPException(422, 'RPC 预览窗口输出超过 2048 像素')

        def read_window():
            plan, _ = _water_plan(scene_id)
            key, output, (pan, mss, *_), *_ = plan
            metadata = output / 'metadata.json'
            if key != revision or not metadata.is_file():
                raise HTTPException(404, 'RPC 预览版本已变更或不可用')
            alignment = json.loads(metadata.read_text(encoding='utf-8'))['alignment']
            if alignment['status'] != 'rpc_ready':
                raise HTTPException(404, 'RPC 预览不可用')
            size = alignment['width'], alignment['height']
            if x + w > size[0] or y + h > size[1]:
                raise HTTPException(422, 'RPC 预览窗口超出 PAN 像素范围')
            png, _ = render(pan, mss, output / 'water.tif', size, (x, y, w, h), step=step,
                            registration=alignment.get('sc_registration'))
            if _water_plan(scene_id)[0][0] != revision:
                raise HTTPException(404, 'RPC 预览版本已变更')
            return png

        try:
            png = await app.state.heavy_work.run(read_window, background=True,
                                                 key=('rpc-water-window', scene_id, revision, x, y, w, h, step))
        except (GridUnavailable, WaterUnavailable, PathDeniedError, scene_resolve.SceneLookupError, OSError) as exc:
            raise HTTPException(404, 'RPC 预览窗口不可用') from exc
        return Response(png, media_type='image/png', headers={'Cache-Control': 'no-store'})

    @app.head("/api/scenes/{scene_id}/mss-water/{revision}/{asset}", include_in_schema=False)
    @app.get("/api/scenes/{scene_id}/mss-water/{revision}/{asset}")
    async def mss_water_asset(scene_id: str, revision: str, asset: str, request: Request):
        from backend.services.mss_water import ASSETS, WaterUnavailable
        if asset not in ASSETS:
            raise HTTPException(404, '水体产物不存在')
        try:
            def find_asset():
                (key, output, *_), _radius = _water_plan(scene_id)
                if revision == key and (output / 'metadata.json').is_file() and (output / asset).is_file():
                    return output / asset
                return None
            path = await app.state.heavy_work.read(find_asset)
        except (PathDeniedError, scene_resolve.SceneLookupError, WaterUnavailable, OSError) as exc:
            raise HTTPException(404, '水体产物源不可访问') from exc
        if path is None:
            raise HTTPException(404, '水体产物不存在或对应的源版本已更改')
        if request.method == "HEAD":
            return Response(headers={'Cache-Control': 'no-store'})
        inline = asset in ('overlay.png', 'mss-preview.png')
        media = 'image/png' if inline else 'application/json' if asset == 'metadata.json' else 'image/tiff'
        return FileResponse(path, media_type=media, headers={'Cache-Control': 'no-store'},
                            filename=None if inline else asset)

    def _valid_surface_candidates(candidates, limit):
        return (isinstance(candidates, list) and 1 <= len(candidates) <= limit
                and all(isinstance(poly, list) and 3 <= len(poly) <= 24
                        and all(isinstance(p, list) and len(p) == 2
                                and all(type(v) is int for v in p) for p in poly)
                        for poly in candidates))

    async def _surface_clip(request, operation):
        cancelled = threading.Event()
        deadline = time.monotonic() + 90

        def check():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise asyncio.TimeoutError()

        try:
            return await until_disconnect(request, asyncio.wait_for(operation(check), timeout=90), cancelled.set)
        except asyncio.TimeoutError as exc:
            raise HTTPException(504, '水陆裁剪超时，请缩小分析范围后重试') from exc
        finally:
            cancelled.set()

    @app.post("/api/scenes/{scene_id}/mss-land/clip")
    async def clip_mss_land(scene_id: str, body: dict, request: Request):
        from backend.services import mss_land
        from backend.services.water_auto_draw import MAX_POLYGONS

        candidates, adaptive = body.get('candidates'), body.get('adaptive')
        source_revision = body.get('source_revision')
        if (not _valid_surface_candidates(candidates, MAX_POLYGONS) or type(adaptive) is not bool
                or not isinstance(source_revision, str) or not source_revision):
            raise HTTPException(422, '陆地裁剪参数无效')

        selection = body.get('selection')
        if selection is not None:
            if not isinstance(selection, dict):
                raise HTTPException(422, '陆地候选排序无效')
            ranks, limit = selection.get('ranks'), selection.get('limit')
            if (type(limit) is not int or not 1 <= limit <= MAX_POLYGONS
                    or not isinstance(ranks, list) or len(ranks) != len(candidates)
                    or any(not isinstance(group, list) or any(type(rank) is not int or rank < 0
                           for rank in group) for group in ranks)):
                raise HTTPException(422, '陆地候选排序无效')

        async def draw_land(check):
            def clip_land():
                check()
                pan = _diff_source_path(scene_id, root)
                return mss_land.clip_candidates(pan, source_revision, candidates, adaptive, cancel_check=check,
                                                selection=selection)

            revision, polygons = await app.state.heavy_work.run(clip_land, cancel_unobserved=True)
            return {'status': 'ready', 'policy': 'land-intersection-v1',
                    'land_revision': revision, 'polygons': polygons}

        try:
            return await _surface_clip(request, draw_land)
        except mss_land.WaterUnavailable as exc:
            return {'status': 'unavailable', 'reason': exc.code, 'detail': str(exc)}
        except (PathDeniedError, scene_resolve.SceneLookupError, OSError, ValueError, TypeError, IndexError, StopIteration):
            return {'status': 'unavailable', 'detail': '无法读取 PAN 或核验同景 MSS 陆地约束'}

    @app.head("/api/scenes/{scene_id}/mss-land/{revision}")
    async def check_mss_land(scene_id: str, revision: str):
        from backend.services import mss_land

        def preflight():
            return mss_land.preflight(_diff_source_path(scene_id, root))['revision']

        try:
            current = await app.state.heavy_work.read(preflight)
        except (PathDeniedError, scene_resolve.SceneLookupError, mss_land.WaterUnavailable, OSError) as exc:
            raise HTTPException(404, 'MSS 陆地约束不可用') from exc
        if revision != current:
            raise HTTPException(404, 'MSS 陆地约束已改变')
        return Response(headers={'Cache-Control': 'no-store'})

    whole_water_jobs = {}

    @app.post("/api/scenes/{scene_id}/mss-water/clip")
    async def clip_mss_water(scene_id: str, body: dict, request: Request):
        from backend.services.mss_water import WaterUnavailable, generate_water
        from backend.services.water_auto_draw import MAX_POLYGONS, POLICY, clip_product

        requested = body.get('candidates')
        whole_scene = body.get('whole_scene') is True
        selection_format = body.get('selection_format')
        as_runs = whole_scene and selection_format == 'pan-runs-v1'
        deferred = as_runs and body.get('deferred') is True
        if selection_format is not None and not as_runs:
            raise HTTPException(422, '水域选区格式无效')
        radius = body.get('radius')
        adaptive = body.get('adaptive')
        if type(radius) is not int or not 0 <= radius <= 16 or type(adaptive) is not bool:
            raise HTTPException(422, '水域裁剪参数无效')
        if whole_scene:
            if requested is not None:
                raise HTTPException(422, '整景水域生成不能同时指定差异候选')
        elif not _valid_surface_candidates(requested, MAX_POLYGONS):
            raise HTTPException(422, '水域裁剪参数无效')

        def checked_plan():
            plan, shoreline_radius = _water_plan(scene_id)
            if body.get('source_revision') != plan[3]['pan']['preview_revision']:
                raise WaterUnavailable('source_changed', 'PAN 版本已改变，请重新加载影像并分析')
            return plan, shoreline_radius

        async def draw_water(check, prepared=None, output=None):
            # Stage timings are the only way to tell「生成水体产物」与「按网格裁剪」谁超时：
            # 90 秒预算同时覆盖两段，客户端只看到一句「水陆裁剪超时」。
            water_log = logging.getLogger('uvicorn.error.sr.water')
            started = time.monotonic()
            mode = 'whole' if as_runs else 'candidates'
            water_log.info('water_clip scene=%s mode=%s candidates=%d radius=%d adaptive=%s stage=start',
                           scene_id, mode, len(requested or []), radius, adaptive)
            plan, shoreline_radius = prepared or await app.state.heavy_work.read(checked_plan)
            cached = (plan[1] / 'metadata.json').is_file()
            water_log.info('water_clip scene=%s stage=plan ms=%.0f cached=%s',
                           scene_id, (time.monotonic() - started) * 1000, cached)
            water_log.info('water_clip scene=%s stage=generate_start cached=%s', scene_id, cached)
            generated = time.monotonic()
            try:
                water = await app.state.heavy_work.run(generate_water, plan, shoreline_radius,
                                                       background=True, key=('mss-water', plan[0]),
                                                       cancel_unobserved=True)
                check()
            except asyncio.TimeoutError as exc:
                water_log.info('water_clip scene=%s stage=generate timeout', scene_id)
                raise HTTPException(504, '水陆裁剪超时：生成水体产物超过 90 秒，请稍后重试') from exc
            except asyncio.CancelledError:
                water_log.info('water_clip scene=%s stage=generate cancelled', scene_id)
                raise
            alignment = water['alignment']
            water_log.info('water_clip scene=%s stage=generate ms=%.0f alignment=%s',
                           scene_id, (time.monotonic() - generated) * 1000, alignment['status'])
            if alignment['status'] not in ('aligned', 'rpc_ready'):
                raise WaterUnavailable('unaligned', alignment['detail'])
            if any(not (0 <= x < alignment['width'] and 0 <= y < alignment['height'])
                   for poly in (requested or []) for x, y in poly):
                raise HTTPException(422, '水域裁剪候选超出 PAN 原图范围')
            def clip_water():
                check()
                started_clip = time.monotonic()
                produced = clip_product(plan, alignment, requested, radius, adaptive,
                                        cancel_check=check, as_runs=as_runs)
                # 请求超时后栅格线程会继续跑完；这条日志用来记录真实裁剪耗时。
                water_log.info('water_clip scene=%s stage=clip_done ms=%.0f output=%s',
                               scene_id, (time.monotonic() - started_clip) * 1000,
                               len(produced['rows']) if as_runs and produced else len(produced or ()))
                if output is not None:
                    current, _ = checked_plan()
                    if current[0] != plan[0]:
                        raise WaterUnavailable('source_changed', 'MSS 或 PAN 已改变，请重新自动绘制')
                    response = {'status': 'ready', 'policy': POLICY, 'water_revision': plan[0],
                                'validation_asset': 'water.tif' if alignment['status'] == 'rpc_ready' else 'pan-water.tif',
                                'selection': produced}
                    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
                        staged = Path(scratch) / output.name
                        with staged.open('w', encoding='utf-8') as stream:
                            json.dump(response, stream, separators=(',', ':'))
                        staged.replace(output)
                    return None
                return produced

            clipped = time.monotonic()
            try:
                result = await app.state.heavy_work.run(clip_water, background=output is not None,
                                                        cancel_unobserved=True)
            except asyncio.TimeoutError as exc:
                water_log.info('water_clip scene=%s stage=clip timeout', scene_id)
                raise HTTPException(504, '水陆裁剪超时：水域矢量裁剪超过 90 秒，请缩小分析范围或减少候选区域') from exc
            except asyncio.CancelledError:
                water_log.info('water_clip scene=%s stage=clip cancelled', scene_id)
                raise
            if output is not None:
                return
            water_log.info('water_clip scene=%s stage=clip ms=%.0f output=%s',
                           scene_id, (time.monotonic() - clipped) * 1000,
                           len(result['rows']) if as_runs and result else len(result or ()))
            current, _ = await app.state.heavy_work.read(checked_plan)
            if current[0] != plan[0]:
                raise WaterUnavailable('source_changed', 'MSS 或 PAN 已改变，请重新自动绘制')
            asset = 'water.tif' if alignment['status'] == 'rpc_ready' else 'pan-water.tif'
            if as_runs:
                return {'status': 'ready', 'policy': POLICY, 'water_revision': plan[0],
                        'validation_asset': asset, 'selection': result}
            return {'status': 'ready', 'policy': POLICY, 'water_revision': plan[0],
                    'validation_asset': asset, 'polygons': result[:MAX_POLYGONS],
                    'truncated': len(result) > MAX_POLYGONS}

        try:
            if deferred:
                prepared = await app.state.heavy_work.read(checked_plan)
                plan, _ = prepared
                output = plan[1] / f'whole-water-runs-v1-r{radius}.json'
                if output.is_file():
                    return FileResponse(output, media_type='application/json', headers={'Cache-Control': 'no-store'})
                task = whole_water_jobs.get(output)
                if task is not None and task.done():
                    whole_water_jobs.pop(output)
                    task.result()
                    if output.is_file():
                        return FileResponse(output, media_type='application/json', headers={'Cache-Control': 'no-store'})
                    task = None
                if task is None:
                    for key, previous in list(whole_water_jobs.items()):
                        if previous.done() and (previous.cancelled() or previous.exception() is None
                                                or len(whole_water_jobs) >= app.state.heavy_work.limit):
                            whole_water_jobs.pop(key)
                    if len(whole_water_jobs) >= app.state.heavy_work.limit:
                        raise HTTPException(503, '整景水域绘制队列已满，请稍后重试')

                    def check_running():
                        if app.state.heavy_work.closed:
                            raise WaterUnavailable('service_stopping', '影像服务正在重启，请稍后重试')

                    task = asyncio.create_task(draw_water(check_running, prepared, output))
                    task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                    whole_water_jobs[output] = task
                return JSONResponse({'status': 'processing'}, status_code=202, headers={'Retry-After': '2'})
            return await _surface_clip(request, draw_water)
        except WaterUnavailable as exc:
            # 与陆地裁剪一致地回 reason，前端据 execution_profile 识别「缺少 Profile」。
            return {'status': 'unavailable', 'reason': exc.code, 'detail': str(exc)}
        except (PathDeniedError, scene_resolve.SceneLookupError, OSError):
            return {'status': 'unavailable', 'detail': '无法读取 PAN 或同景 MSS 水体掩膜'}

    @app.get("/api/work-status")
    async def work_status():
        work = app.state.heavy_work
        return {**work.snapshot(), "event_loop_delay_ms": work.loop_delay_ms,
                "read_admitted": work.read_admitted, "resolve_admitted": work.resolve_admitted,
                "tiles": app.state.image_open.tiles.snapshot()}

    from backend.services import production_search

    def collection_source(scene_id):
        try:
            src = paths.scene_id_to_abs(scene_id, root)
            if src.is_symlink() or scene_search.input_scene_path(src.parent) != src:
                raise HTTPException(404, "场景本体已变化")
            ensure_allowed(src.resolve(), kind="file")
            return src
        except (PathDeniedError, OSError) as exc:
            raise HTTPException(404, "场景暂不可用") from exc

    @app.get("/api/scenes/{scene_id}/collection-thumb")
    def collection_thumb(scene_id: str):
        try:
            return Response(production_search.jpeg(collection_source(scene_id)), media_type="image/jpeg",
                            headers={"Cache-Control": "private, no-cache"})
        except (ValueError, OSError) as exc:
            raise HTTPException(404, "缩略图不可用") from exc

    @app.get("/api/scenes/{scene_id}/collection-card")
    def collection_card(scene_id: str, request: Request):
        src = collection_source(scene_id)
        result = _resolve_scene_sync(request, {"path": src.parent.as_posix()})
        if result["row"]["id"] != paths.scene_id_abs(src):
            raise HTTPException(409, "场景本体已变化")
        if production_search.thumbnail(src):
            result["row"]["thumbnail_url"] = f"/api/scenes/{scene_id}/collection-thumb"
        return discovery_grant(result, src)

    @app.post("/api/scene-collection/{token}/pause")
    def pause_collection(token: str):
        return {"stopped": production_search.pause(token)}

    @app.post("/api/scene-collection/{token}/stop")
    def stop_collection(token: str):
        return {"stopped": production_search.stop(token)}

    @app.get("/api/scenes/{scene_id}/card-status")
    async def scene_card_status(scene_id: str, response: Response):
        def read():
            try:
                source = paths.scene_id_to_abs(scene_id, root, allow_preview=True, require_file=False)
            except PathDeniedError as exc:
                raise HTTPException(403, "无法核对影像来源") from exc
            try:
                info = source.stat()
            except FileNotFoundError:
                # A missing scene directory may indicate an unavailable mount.
                if not source.parent.is_dir():
                    raise HTTPException(503, "场景目录暂不可访问")
                return {"exists": False}
            except OSError as exc:
                raise HTTPException(503, "暂时无法读取影像状态") from exc
            if not stat.S_ISREG(info.st_mode):
                return {"exists": False}
            result = {"exists": True, "name": source.name}
            if source.suffix.lower() in (".tif", ".tiff") and not is_preview_only(source):
                body = scene_search.body_path(source.parent)
                if body is not None and _same_file(body, source):
                    result["mtfcAdded"] = inspect_repair_restore(source.parent).get("mtfc_added", False)
            return result

        response.headers["Cache-Control"] = "no-store"
        return await app.state.heavy_work.read(read)

    @app.get("/api/scenes/{scene_id}/preview-status")
    async def preview_status(scene_id: str, div: int = Query(2), progress_only: bool = False):
        div = _check_div(div)
        if progress_only:
            return {"state": app.state.heavy_work.preview_progress(("scene", scene_id, div))}
        try:
            ready = await app.state.heavy_work.read(_ready_preview, scene_id, div, True)
            if ready is not None:
                return {"state": "ready"}
            key = await app.state.heavy_work.read(_preview_job_key, scene_id, div, False)
        except PathDeniedError as exc:
            raise HTTPException(404, f"场景不可访问：{exc}") from exc
        return {"state": app.state.heavy_work.states.get(key, "missing")}

    @app.get("/api/scenes/{scene_id}/preview")
    async def preview(scene_id: str, request: Request, div: int = Query(2), ready_only: bool = False):
        div = _check_div(div)
        try:
            cached = await app.state.heavy_work.read(_ready_preview, scene_id, div, ready_only)
            if cached is not None:
                return cached
            key = await app.state.heavy_work.read(_preview_job_key, scene_id, div, ready_only)
        except PathDeniedError as exc:
            raise HTTPException(404, f"场景不可访问：{exc}") from exc
        if ready_only:
            return await app.state.heavy_work.run(_preview_sync, scene_id, div, ready_only, key=key)
        app.state.heavy_work.track_preview(("scene", scene_id, div), key)
        result = await app.state.heavy_work.preview_request(request, _preview_sync, scene_id, div, ready_only, key=key)
        return await retier_preview_response(result, div)

    def _preview_job_key(scene_id, div, ready_only):
        source = _diff_source_path(scene_id, root)
        plan = _source_preview_plan(source, div, configured_preview_max_edge())
        return ("preview", str(source), source_revision(source), _plan_size(plan) if plan else div, ready_only)

    def _serve_preview(path, source, div, rev, plan, cache, headers=None):
        if plan is not None:
            plan = {**plan, "source": preview_source(
                source, plan["source"]["width"], plan["source"]["height"], rev)}
        return _jpeg_snapshot(path, div=div, source_rev=source_revision(source),
                              plan=plan, cache=cache, headers=headers)

    def _ready_preview(scene_id, div, ready_only):
        source = _diff_source_path(scene_id, root)
        if source.suffix.lower() in (".jpg", ".jpeg"):
            return {"ready": True} if ready_only else FileResponse(str(source), media_type="image/jpeg")
        jpg = paths.preview_jpg_for(source, root)
        track_scene_preview(source, jpg)
        rev = source_revision(source)
        cap = configured_preview_max_edge()
        plan = _source_preview_plan(source, div, cap)
        if not rev or not plan:
            return None
        size = _plan_size(plan)
        for candidate in preview_candidates(jpg, rev, div, size, cap=cap):
            if cache_hit(candidate, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size) is None:
                continue
            if ready_only:
                return {"ready": True}
            try:
                return _serve_preview(candidate, source, div, rev, plan, "hit")
            except _PreviewSnapshotError:
                continue
            except HTTPException as exc:
                if exc.status_code != 422:
                    raise
        return None

    def _preview_sync(scene_id: str, div: int = Query(2), ready_only: bool = False):
        """场景预览 JPG（响应体即字节）。`?div=` 选下采样档位（各边 ÷div）。

        落点：源同目录（或 `SR_PREVIEWS_ROOT` 镜像树）的 `<stem>_preview.jpg`，
        作为兼容名称；实际响应从源修订、规则和档位对应的版本件读取。
        盘阵外、`SR_PREVIEW_ROOTS` 之下的源改用隔离缓存根
        （`SR_PREVIEW_CACHE_ROOT`，文件名带源路径哈希），不往外部目录写文件。

        前端「一键解析」（《待修复清单》批量预览生成，2026-09-27）每景就是打这一个端点
        两次（本体 + 未超分那份），**不要为它加批量端点**：同步业务由有界影像队列执行，
        请求断开只分离等待者，不能停止原生生成；而「试过哪些
        候选、各自为什么不行」的真源在 `scene_search` / `resolve_scene`，批量端点
        重写一遍就是新增一个「静默换路径」的入口。串行由前端保证（并发恒为 1）。
        """
        div = _check_div(div)
        try:
            # 预览是只读链路：盘阵内、盘阵外的授权预览源都从这里取图。
            abs_path = paths.scene_id_to_abs(scene_id, root, allow_preview=True)
        except PathDeniedError as e:
            raise HTTPException(status_code=404,
                                detail=f"场景不可访问：{e}") from e
        # 源是显示件 jpg、但同目录配着同名栅格：改从**栅格**生成。落点不需要变 ——
        # 名字只由源 stem 拼，对 `PAN.jpg` 与 `PAN.tif` 是同一个文件名，
        # 也就是栅格行用的那一份，所以「前端调 jpg 行的 id」与「栅格行自己打开」
        # 命中同一份缓存，不会生成两次。换不换由后端在这一层决定，前端不必知道。
        # 前端只在「栅格生成出来更清晰」时才走到这里（见 api-contract「显示源比较规则」）。
        raster = _display_sibling_raster(abs_path)
        if raster is not None:
            try:
                abs_path = ensure_preview_allowed(raster, kind="file")
            except PathDeniedError as e:
                raise HTTPException(status_code=404,
                                    detail=f"场景不可访问：{e}") from e
        if abs_path.suffix.lower() in (".jpg", ".jpeg"):
            # 源就是显示就绪图（§4.7）：直接回源文件，不必（也无法）预览生成预览。
            # 正常路径下前端拿 hasPreview/jpgUrl 走静态 URL，不会打到这里，
            # 这是契约兜底：/preview 对任何场景行都返回可显示的 JPEG。
            return {"ready": True} if ready_only else FileResponse(str(abs_path), media_type="image/jpeg")
        jpg = paths.preview_jpg_for(abs_path, root)
        if ready_only:
            try:
                out = _ensure_shared_preview(str(abs_path), str(jpg), div=div)
            except PreviewError as e:
                raise HTTPException(status_code=422,
                                    detail=f"预览生成失败：{e}") from e
            _sweep_legacy_preview(jpg, abs_path)   # 老点号那份没有任何读者了
            return {"ready": True}
        # 生成到响应发送之间可能被另一个请求原地覆盖（同一源换档位；同 stem 的
        # `.tif/.tiff` 已由落点名分开）。字节快照 + 档位复核保证发出去的就是
        # 这次确认过的那一份；真被抢换就再生成一次。
        last: Optional[_PreviewSnapshotError] = None
        for _ in range(2):
            try:
                out = _ensure_shared_preview(str(abs_path), str(jpg), div=div)
            except PreviewError as e:
                raise HTTPException(status_code=422,
                                    detail=f"预览生成失败：{e}") from e
            _sweep_legacy_preview(jpg, abs_path)   # 老点号那份没有任何读者了
            # 生成后现算源身份再比对（不是生成前算好的那份）：源在这两步之间
            # 被换掉时，戳里仍是旧身份 → 判废重生成，不会把旧字节发出去。
            try:
                rev = source_revision(abs_path)
                plan = _source_preview_plan(abs_path, div, configured_preview_max_edge())
                return _serve_preview(Path(out["path"]), abs_path, div, rev, plan, out["status"])
            except _PreviewSnapshotError as e:
                last = e
        raise HTTPException(
            status_code=503,
            detail=f"预览在生成与读取之间被并发改写，请重试：{last}")

    @app.post("/api/scenes/{scene_id}/loading-gifs", status_code=202)
    def loading_gifs(scene_id: str, div: int = 4, x: int = Query(25, ge=0, le=100),
                     y: int = Query(25, ge=0, le=100)):
        from backend.services.loading_gifs import enqueue
        source = paths.scene_id_to_abs(scene_id, root)
        if source.suffix.lower() not in (".tif", ".tiff"):
            raise HTTPException(415, "GIF export requires a production TIFF")
        if div not in PREVIEW_DIVISORS:
            raise HTTPException(422, "Invalid preview divisor")
        return {"queued": enqueue(source, (x, y), div)}

    @app.get("/api/scenes/{scene_id}/preview-drop")
    async def preview_drop(scene_id: str, request: Request, div: int = Query(2)):
        div = _check_div(div)
        try:
            cached, key = await app.state.heavy_work.read(_ready_drop_preview, scene_id, div)
        except PathDeniedError as exc:
            raise HTTPException(404, f"场景不可访问：{exc}") from exc
        if cached is not None:
            return cached
        result = await app.state.heavy_work.preview_request(request, _preview_drop_sync, scene_id, div, key=key)
        return await retier_preview_response(result, div)

    def _ready_drop_preview(scene_id, div):
        # Keep drop's write-capable whitelist, including sibling substitution.
        source = paths.scene_id_to_abs(scene_id, root)
        raster = _display_sibling_raster(source)
        if raster is not None:
            source = ensure_allowed(raster, kind="file")
        headers = {"Cache-Control": "no-store"}
        if source.suffix.lower() in (".jpg", ".jpeg"):
            return FileResponse(str(source), media_type="image/jpeg", headers=headers), None
        rev = source_revision(source)
        main = paths.drop_preview_path(source)
        track_scene_preview(source, main)
        tmp = preview_cache.tmp_preview_path(source, create=False)
        key = ("preview-drop", str(source), rev, div, str(main), str(tmp))
        if rev is None:
            return None, key
        cap = configured_preview_max_edge()
        plan = _source_preview_plan(source, div, cap)
        if not plan:
            return None, key
        size = _plan_size(plan)
        key = ("preview-drop", str(source), rev, size, str(main), str(tmp))
        for base, fallback in ((main, False), (tmp, True)):
            for candidate in preview_candidates(base, rev, div, size, cap=cap):
                if cache_hit(candidate, PREVIEW_JPG_QUALITY, div, source_rev=rev, size=size) is None:
                    continue
                try:
                    response = _serve_preview(candidate, source, div, rev, plan, "hit", headers={**headers,
                            **({"X-SR-Preview-Fallback": "tmp"} if fallback else {})})
                    return response, key
                except _PreviewSnapshotError:
                    continue
                except HTTPException as exc:
                    if exc.status_code != 422:
                        raise
                    # A concurrent clear may remove the candidate after its
                    # header check; regenerate through the owned queue.
        return None, key

    def _preview_drop_sync(scene_id: str, div: int = Query(2)):
        """拖入链的预览图：**写回源所在的盘阵场景目录**，`<stem>_preview.jpg`。

        **名字与 `/preview` 那条完全一样**（2026-09-22 起点号那份不再产出），差别只剩
        目录：那份是「平台自己的缓存」（源同目录，配了 `SR_PREVIEWS_ROOT` 就搬进镜像
        树），这份**恒落生产场景目录**、跟着场景数据长期活 —— 拖入的场景就该生成一次长期
        可用，而不是每天第一次拖入重生成一遍。

        兜底：场景目录不可写（服务账号没有写权限）时退回
        `SR_TEMP_PREVIEWS_ROOT/<今天>/`，并回 `X-SR-Preview-Fallback: tmp`
        让界面如实说明「这次没落盘阵」。两条都失败才 422。

        「一键解析」批量预览生成**不**走这一条（它要的是「平台自己的缓存」，与所有打开路径
        一致，于是「批量生成过 → 点开即出图」成立）；走这里会让每张卡第一次打开再生成一遍。

        `Cache-Control: no-store`：URL 按 scene id 稳定、内容随档位变，不加这句
        浏览器会按启发式缓存端上旧档位的字节。
        """
        div = _check_div(div)
        headers = {"Cache-Control": "no-store"}
        try:
            abs_path = paths.scene_id_to_abs(scene_id, root)
        except PathDeniedError as e:
            raise HTTPException(status_code=404,
                                detail=f"场景不可访问：{e}") from e
        # 同 /preview：显示件 jpg 若配着同名栅格，改从栅格生成。拖入链的落点是
        # `<stem>_preview.jpg`，对 jpg 与 tif 也是同一个文件名。
        raster = _display_sibling_raster(abs_path)
        if raster is not None:
            try:
                abs_path = ensure_allowed(raster, kind="file")
            except PathDeniedError as e:
                raise HTTPException(status_code=404,
                                    detail=f"场景不可访问：{e}") from e
        if abs_path.suffix.lower() in (".jpg", ".jpeg"):
            # 源本身就是显示就绪图：回源文件即可（build_preview_pixels 只认
            # TIFF，不给这行短路会抛「仅支持 TIFF 生成预览」）。
            return FileResponse(str(abs_path), media_type="image/jpeg",
                                headers=headers)
        main_jpg = paths.drop_preview_path(abs_path)

        def bake_and_serve(path: Path) -> Response:
            """生成/命中后读成字节快照；并发抢换档位则整轮再试一次。"""
            last: Optional[_PreviewSnapshotError] = None
            for _ in range(2):
                out = _ensure_shared_preview(str(abs_path), str(path), div=div)
                _sweep_legacy_preview(path, abs_path)
                try:
                    rev = source_revision(abs_path)
                    plan = _source_preview_plan(abs_path, div, configured_preview_max_edge())
                    return _serve_preview(Path(out["path"]), abs_path, div, rev, plan, out["status"], headers)
                except _PreviewSnapshotError as e:
                    last = e
            raise PreviewError(f"预览在生成与读取之间被并发改写：{last}")

        # 主落点与兜底包在**同一个 try** 里：兜底自己也要 mkdir + 原子写，临时根
        # 同样可能不可写（配到只读盘、磁盘满），漏掉就是 500 逃出请求。
        try:
            if not os.access(str(main_jpg.parent), os.W_OK):
                raise PreviewError(f"场景目录不可写：{main_jpg.parent}")
            return bake_and_serve(main_jpg)
        except (PreviewError, OSError) as e:
            try:
                tmp_jpg = preview_cache.tmp_preview_path(abs_path)
                headers["X-SR-Preview-Fallback"] = "tmp"
                return bake_and_serve(tmp_jpg)
            except (PreviewError, OSError) as e2:
                raise HTTPException(
                    status_code=422,
                    detail=f"预览生成失败：场景目录不可写（{e}）；"
                           f"临时缓存也不可用（{e2}）") from e2

    @app.post("/api/scenes/clear-preview")
    async def clear_scene_previews(request: Request):
        """人工清除若干场景的预览 JPG 缓存（场景库「清除选定 / 全部清除」）。

        请求体 `{"ids": [...]}`，id 两种形态都吃（库行的 rel id、手工行的 `~` 绝对
        路径 id）。**200 = 请求被受理**，逐条结论在 `results` 里 —— 这不等于「全都
        清了」：`nothing`（盘上本来就没有）/ `skipped`（不能清，带原因）/ `failed`
        （删不掉，带原因）都是合法结局，前端按 id 决定哪些行从列表移除。

        删除判据全在 `services/preview_clear.py`（只列这一层 + 名字两种形态 + JPEG
        规则签名 + 不是场景源 + 不是符号链接）；这里只管编排：解析 id、按目录归并、
        标库挡急生成、删、广播、汇总。

        **同一景的两行只清一次是设计，不是漏删**：`<目录名>.tif` 与 `PAN.tif` 指向
        同一个场景目录，预览也是同一批文件；按父目录归并后逐目录处理，两个 id 各自
        拿到本目录的结论。

        fake 行 / 坏 id / 白名单外**不是 5xx**：它们进 `skipped` 带原因，与「动手失败」
        （`failed`）分开 —— 前者是这条请求本身没意义，后者是盘上没删成。
        """
        body = await _json_body(request)
        return await app.state.heavy_work.run(_clear_scene_previews_sync, request, body)

    def _clear_scene_previews_sync(request: Request, body: dict):
        raw = body.get("ids")
        if not isinstance(raw, list) or not raw:
            raise HTTPException(status_code=400, detail="ids 须为非空数组")
        if len(raw) > _CLEAR_MAX_IDS:
            raise HTTPException(
                status_code=400,
                detail=f"一次最多清 {_CLEAR_MAX_IDS} 个场景（收到 {len(raw)}）—— "
                       "请缩小检索范围后分批清")

        per_id: dict[str, dict] = {}
        order: list[str] = []
        resolved: list[tuple[str, Path]] = []
        for sid in raw:
            # 非字符串（JSON 里混进数字/null）与重复 id 一并安静跳过：它们既不是
            # 「清掉了」也不是「清不掉」，报进明细只会让用户去猜自己发了什么。
            if not isinstance(sid, str) or not sid or sid in per_id:
                continue
            if sid in order:
                continue
            order.append(sid)
            try:
                abs_path = paths.scene_id_to_abs(sid, root)
            except PathDeniedError as e:
                per_id[sid] = _clear_result(sid, "skipped", f"场景不可访问：{e}")
                continue
            resolved.append((sid, abs_path))

        # 目录 → 结论。同一个目录被多个 id 指到只处理一次（`_clear_one_scene` 会
        # 真删文件，重复跑第二遍只会报「无需清除」，还会把明细里的跳过项重复一遍）。
        outcomes: dict[str, dict] = {}
        hidden_entries: list[dict] = []
        for sid, abs_path in resolved:
            dirs = _clear_dirs_for(abs_path, root)
            key = os.path.normcase(str(dirs[0]))
            if key not in outcomes:
                try:
                    outcomes[key] = _clear_one_scene(app.state, dirs, dirs[0])
                except sqlite3.Error:
                    logging.getLogger(__name__).exception("Cannot mark previews cleared for %s", dirs[0])
                    outcomes[key] = {"status": "failed", "reason": "无法写入预览缓存清除状态",
                                     "removed": [], "skipped": [], "failed": [], "marked": 0}
            o = outcomes[key]
            per_id[sid] = {**_clear_result(sid, o["status"], o["reason"]),
                           "dir": dirs[0].as_posix(),
                           "removed": o["removed"], "skipped": o["skipped"],
                           "failed": o["failed"], "marked": o["marked"]}
            # 「清除」= 清预览缓存 + 从场景库隐藏（服务端持久化）。与前端
            # rowsAfterClear 同判据：cleared / nothing 算成功摘行，skipped /
            # failed 留着让用户看见原因，不隐藏。
            if o["status"] in ("cleared", "nothing"):
                hidden_entries.append({"scene_dir": scene_search.dir_key(dirs[0]),
                                       "name": dirs[0].name})
        if hidden_entries:
            app.state.store.hide_scenes(hidden_entries)

        results = [per_id[sid] for sid in order]
        summary = {"cleared": 0, "nothing": 0, "skipped": 0, "failed": 0}
        for r in results:
            summary[r["status"]] = summary.get(r["status"], 0) + 1
        # 这三个数按**去重后的目录**算：两个 id 指同一景时文件只有一批，按结果累加
        # 会把它数成两份，汇总行就会说「清了 4 个文件」而盘上只少了 2 个。
        summary["dirs"] = len(outcomes)
        summary["files"] = sum(len(o["removed"]) for o in outcomes.values())
        summary["marked"] = sum(o["marked"] for o in outcomes.values())
        # 这次新隐藏的场景目录数 + 服务端当前隐藏总数（恢复入口的计数用）。
        summary["hidden"] = len({e["scene_dir"] for e in hidden_entries})
        summary["hidden_total"] = len(_hidden_dirs(app.state.store))
        return {"results": results, "summary": summary}

    @app.post("/api/scenes/hide")
    async def hide_scenes(request: Request):
        """从场景库隐藏若干场景（卡片垃圾篓；不删盘上任何文件）。

        与 clear-preview 的区别只有一处：这里**不碰预览缓存**，只写服务端隐藏集合。
        隐藏后 `/api/scenes`、`/api/scene-library` 与 Agent 的 `search_scenes` 都不再
        返回这些场景；`POST /api/scenes/restore-hidden` 可恢复。
        """
        body = await _json_body(request)
        return await run_in_threadpool(_hide_scenes_sync, request, body)

    def _hide_scenes_sync(request: Request, body: dict):
        raw = body.get("ids")
        if not isinstance(raw, list) or not raw:
            raise HTTPException(status_code=400, detail="ids 须为非空数组")
        if len(raw) > _CLEAR_MAX_IDS:
            raise HTTPException(
                status_code=400,
                detail=f"一次最多隐藏 {_CLEAR_MAX_IDS} 个场景（收到 {len(raw)}）")
        entries, skipped, seen = [], [], set()
        ok_ids: list[str] = []
        for sid in raw:
            if not isinstance(sid, str) or not sid or sid in seen:
                continue
            seen.add(sid)
            try:
                abs_path = paths.scene_id_to_abs(sid, root)
            except PathDeniedError as e:
                skipped.append({"id": sid, "reason": f"场景不可访问：{e}"})
                continue
            entries.append({"scene_dir": scene_search.dir_key(abs_path.parent),
                            "name": abs_path.parent.name})
            ok_ids.append(sid)
        hidden = app.state.store.hide_scenes(entries)
        # hidden_ids 是**真正写进隐藏集合**的 id：前端只摘这些行，跳过项留在
        # 列表里并提示原因，否则界面显示已隐藏、服务端却没记录，刷新又回来了。
        return {"hidden": hidden, "hidden_total": len(_hidden_dirs(app.state.store)),
                "hidden_ids": ok_ids, "skipped": skipped}

    @app.get("/api/scenes/hidden")
    def list_hidden_scenes():
        """当前服务端隐藏集合（场景库「恢复已隐藏」与排查用）。"""
        items = app.state.store.list_hidden_scenes()
        return {"count": len(items), "items": items}

    # ---- 平台级设置（服务端持久化，所有客户端机器共用） ----
    def _settings_view(values: dict) -> dict:
        return {"settings": values,
                "options": {
                    platform_settings.PREVIEW_MAX_EDGE_KEY:
                        list(platform_settings.PREVIEW_MAX_EDGE_OPTIONS),
                    **{key: {"min": minimum, "max": maximum}
                       for key, (_, minimum, maximum, _) in platform_settings.REPAIR_COMPENSATION.items()},
                }}

    @app.get("/api/settings")
    def get_platform_settings():
        """当前平台设置 + 可选值。

        `refresh=True`：另一台机器刚改过时，这台一打开设置面板就能看到新值，
        不必等进程内 2 秒缓存过期。
        """
        return _settings_view(
            platform_settings.load_settings(app.state.store, refresh=True))

    @app.put("/api/settings")
    async def put_platform_settings(request: Request):
        """写入平台设置，供后续预览及作业提交读取。"""
        body = await _json_body(request)
        try:
            values = await run_in_threadpool(
                platform_settings.save_settings, body, app.state.store)
        except platform_settings.SettingsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _settings_view(values)

    @app.post("/api/scenes/restore-hidden")
    async def restore_hidden_scenes(request: Request):
        """恢复隐藏场景；body 省略 `keys` 或传空数组 = 全部恢复。

        `keys` 就是隐藏集合里的 `scene_dir` 键。恢复只删记录，不碰盘上文件。
        """
        body = await _json_body(request)
        return await run_in_threadpool(_restore_hidden_scenes_sync, request, body)

    def _restore_hidden_scenes_sync(request: Request, body: dict):
        keys = body.get("keys")
        if keys is not None and not isinstance(keys, list):
            raise HTTPException(status_code=400, detail="keys 须为数组")
        wanted = [k for k in (keys or []) if isinstance(k, str) and k] or None
        restored = app.state.store.restore_hidden_scenes(wanted)
        return {"restored": restored,
                "hidden_total": len(_hidden_dirs(app.state.store))}

    def prepare_scene_pan(scene_id, revision):
        try:
            source = ensure_allowed(_diff_source_path(scene_id, root), kind="file")
            scene = source.parent
            if is_preview_only(source) or source.suffix.lower() not in (".tif", ".tiff"):
                return "unavailable"
            pinned = "PAN.tif" if scene_search.gf07_pan_body(scene) else None
            _, body = pan_repair.repair_body(scene, pinned)
            if (source != body or not scene_search.repair_nosr_path(scene).is_file()
                    or (scene / "Debug" / "_SRREPAIR.lock").exists()
                    or any((scene / (body.stem + suffix)).exists()
                           for suffix in ("_old_latest.tif", "_old_2.tif"))):
                return "unavailable"
            identity = pan_repair.pan_identity(body)
            if source_revision(body) == revision:
                return pan_repair.prepare_pan_candidate(body, identity)
        except (PathDeniedError, ValueError):
            logging.getLogger(__name__).debug("PAN precopy unavailable", exc_info=True)
        except OSError:
            logging.getLogger(__name__).debug("PAN precopy failed", exc_info=True)
            return "busy"
        return "unavailable"

    @app.post("/api/scenes/{scene_id}/prepare-pan")
    async def prepare_pan(scene_id: str, revision: str = Query(max_length=128)):
        nonlocal pan_prepare, pan_prepare_key
        runtime = sr_runtime()
        if (pan_repair.pan_cache() is None
                or (runtime.executor != "local" and runtime.sandbox_root)):
            return {"status": "unavailable"}
        key = (scene_id, revision)
        if pan_prepare is not None and not pan_prepare.done():
            if pan_prepare_key != key:
                return {"status": "busy"}
        else:
            pan_prepare_key = key
            pan_prepare = asyncio.create_task(app.state.heavy_work.run(
                prepare_scene_pan, scene_id, revision, background=True))
        return {"status": await asyncio.shield(pan_prepare)}

    @app.get("/api/scenes/{scene_id}/siblings")
    def scene_siblings(scene_id: str, request: Request,
                       suffix: Optional[str] = Query(default=None),
                       tour: bool = Query(default=False),
                       includeMask: bool = Query(default=False),
                       known: list[str] = Query(default=[])):
        """这个场景的三类图：输入影像 / 本轮超分产物 / NOSR。

        **纯只读**：固定候选名的 `is_file()` + 尺寸探测 + 读 JPEG 注释里的档位。
        永不预览生成、永不写盘、永不列举目录 —— 它回答的是「三份各叫什么、在不在、
        各自的场景 id 是什么」，**找不到也是回答**（`productCandidates` /
        `nosrCandidates` 说明试过哪些名字，`exists: false` 说明结果）。

        每一类都直接拿它自己的 id 调 `GET /api/scenes/{id}/preview?div=N` 就能看图
        （三类各有自己的 `<stem>_preview.jpg` 落点，天然不撞名），所以这个端点
        **不新增任何预览生成入口**。前端「一键解析」的 NOSR 那一步也走这里：由
        `api.nosrItemOf` 挑出 `kind == 'nosr'` 且 `exists` 的那条（**没有那份就
        什么都不显示**，是既定的用户口径），名字的真源始终只有本端点的
        `nosr_candidates` 一处 —— 批量那条路不另外拼名字。

        `suffix` 取值顺序：`?suffix=`（用户断言）→ 该 `lq_path` 最近一条 COMPLETED
        任务的 `params.suffix`（权威：跑的就是它）→ `run_sr.default_suffix()`
        （配置缺省）。**`suffixFrom` 如实回报用到的是哪一个** —— 「按配置猜的名字」
        与「真跑过的名字」看起来一样，不标出来就分不清。没有可用的 suffix 时
        **只有产物那一类**不出现（拼不出名字就不编）；NOSR 那一类与 suffix 无关
        （它的名字由输入影像的 stem 拼，见 `scene_search.nosr_candidates`），照旧回报。

        NOSR 两类名字的来源不同，**候选顺序即优先级**（2026-09-24 用户口径）：
        先试 `<输入 stem>_NOSR.tif/.tiff`（SC 场景是 `<目录名>_NOSR.tif`，RC 场景是
        `PAN_NOSR.tif` —— 用户口径里「未超分那份」就是它），最后才试
        `<产物 stem>_NOSR.tif/.tiff`（`SR_code/util.py::writeTiff` 的改名规则推出来的
        **上一次产物**，只在同一 suffix 跑过两次以上时才存在，真机尚未实证）。
        命中哪一个由回报的 `name` 说明，两者同时存在时先认输入 stem 那条。
        """
        try:
            abs_path = paths.scene_id_to_abs(scene_id, root)
        except PathDeniedError as e:
            raise HTTPException(status_code=404,
                                detail=f"场景不可访问：{e}") from e
        scene_dir = abs_path.parent
        suffix_from: Optional[str] = None
        if suffix:
            if not run_sr_svc.SUFFIX_RE.match(suffix):
                raise HTTPException(
                    status_code=400,
                    detail=f"suffix 非法：{suffix!r}（{run_sr_svc.SUFFIX_RULE}）")
            suffix_from = "query"
        else:
            suffix = _latest_completed_suffix(request.app.state.store,
                                              scene_dir.as_posix())
            suffix_from = "task" if suffix else None
            if not suffix:
                suffix = run_sr_svc.default_suffix()
                suffix_from = "default" if suffix else None

        def item(kind: str, p: Optional[Path]) -> dict:
            """一类图。`p` 为 None = 这一类拼不出名字（没有可用的 suffix）。"""
            row = {"kind": kind, "id": None, "name": None, "rel": None,
                   "exists": False, "sizeBytes": None, "mtime": None,
                   "W": None, "H": None,
                   "hasPreview": False, "previewDiv": None, "jpgUrl": None,
                   "srcRev": None}
            if p is None:
                return row
            row["thumbnail_url"] = _thumbnail_url(p, root) if kind != "product" else None
            row["name"] = p.name
            if root is not None and is_within(p, root):
                row["rel"] = paths.rel_of_scene(p, root)
                row["id"] = paths.scene_id(row["rel"])
            else:
                row["id"] = paths.scene_id_abs(p)
            try:
                st = p.stat()
            except OSError:
                st = None
            row["exists"] = st is not None
            if st is not None:
                row["sizeBytes"] = st.st_size
                row["mtime"] = st.st_mtime
                dims = _cached_dims(p)
                if dims:
                    row["W"], row["H"] = dims["W"], dims["H"]
            jpg = paths.preview_jpg_for(p, root)
            row["srcRev"] = source_revision(p)
            row["hasPreview"], row["previewDiv"] = _preview_cache_state(jpg, p)
            if root is not None and is_within(jpg, root):
                row["jpgUrl"] = paths.rel_url(jpg, root)
            return row

        def whitelist(cands: list[Path], what: str) -> None:
            """拼完的名字再过一道白名单：SUFFIX_RE 挡得住分隔符，挡不住「全是合法
            字符、却拼到白名单外」的想象。suffix 会进文件名，两道是纪律。"""
            for c in cands:
                try:
                    ensure_allowed(c.as_posix())
                except PathDeniedError as e:
                    raise HTTPException(
                        status_code=403,
                        detail=f"{what}路径不在允许的盘阵前缀内：{e}") from e

        inp = scene_search.input_scene_path(scene_dir)
        items = [item("input", inp)]
        cand_names: list[str] = []
        product: Optional[Path] = None
        repaired = any((r.get('params') or {}).get('repair')
                       for r in _completed_rows_for_dir(request.app.state.store, scene_dir.as_posix())[:1])
        if inp is not None and suffix:
            if suffix == "old":
                # 新旧顺序：<完整生产名>_old（上一轮产物）→ <本体 stem>_old_latest
                # （本次修复前）→ 本体（修复后）。本体随场景步骤变：RC 是 PAN.tif，
                # SC 是 <目录名>.tif。旧平台写过的 PAN_old_2 仍在候选里，让已修复
                # 场景的 old 卡片不因改名消失；但新任务只写 <本体 stem>_old_latest。
                body = scene_search.body_path(scene_dir)
                names = [run_sr_svc.REPAIR_BACKUP_NAME,
                         *run_sr_svc.LEGACY_REPAIR_BACKUP_NAMES]
                if body is not None:
                    names += [body.stem + "_old_latest.tif",
                              body.stem + "_old_2.tif"]
                names += [base + "_old" + ext
                          for base in dict.fromkeys([scene_dir.name, inp.stem])
                          for ext in (".tif", ".tiff")]
                cands = list(dict.fromkeys(scene_dir / name for name in names))
            else:
                cands = ([scene_search.body_path(scene_dir) or (scene_dir / 'PAN.tif')]
                         if repaired and suffix_from != 'query'
                         else scene_search.product_candidates(inp, suffix))
            cand_names = [c.name for c in cands]
            whitelist(cands, "产物")
            # 没有一个存在时回报第一个候选（`.tif`）并置 exists: false —— 报错口径
            # 由 productCandidates + exists 一起给出，不在这里编一个"差不多"的路径。
            product = next((c for c in cands if c.is_file()), cands[0])
            items.append(item("product", product))
        nosr_names: list[str] = []
        if inp is not None:
            nosr_cands = scene_search.nosr_candidates(scene_dir, inp, product)
            nosr_names = [c.name for c in nosr_cands]
            whitelist(nosr_cands, "未超分那份的")
            items.append(item("nosr",
                              next((c for c in nosr_cands if c.is_file()),
                                   nosr_cands[0])))
        # Bounded production names, never directory discovery. Keep the legacy
        # three items intact; tours expose all existing candidates for selection.
        from backend.services.tour_identity import image_identity
        tour_items = []
        tour_diagnostics = []
        body = scene_search.body_path(scene_dir) if tour else None
        if tour and (body is not None or inp is not None):
            body = body or inp
            explicit_aliases = {}
            fixed = [("pan", body)]
            if inp is not None:
                fixed.append(("pan", inp))
            fixed += [("nosr", p) for p in scene_search.nosr_candidates(scene_dir, inp or body, product)]
            stems = dict.fromkeys([body.stem, scene_dir.name, product.stem if product else body.stem])
            fixed += [("ori", scene_dir / (stem + "_ori" + ext))
                      for stem in stems for ext in (".tif", ".tiff")]
            fixed += [("old", scene_dir / (stem + tail + ext))
                      for stem in dict.fromkeys([body.stem, scene_dir.name])
                      for tail in ("_old", "_old_latest", "_old_2")
                      for ext in (".tif", ".tiff")]
            fixed += [("ori", p) for p in scene_search.kf_ori_candidates(scene_dir, body)]
            # Read only explicitly opened Scene IDs, never enumerate a directory.
            # Classification reuses the production stage contract, not card labels.
            if len(known) > 32:
                raise HTTPException(400, detail="巡览显式候选最多 32 张")
            for sid in dict.fromkeys([scene_id, *known]):
                try:
                    p = paths.scene_id_to_abs(sid, root)
                except PathDeniedError:
                    tour_diagnostics.append("已忽略不可访问的已打开影像")
                    continue
                if p.parent != scene_dir:
                    tour_diagnostics.append("已忽略不属于当前生产场景的已打开影像")
                    continue
                stem = scene_search.strip_preview_tail(p.stem)
                # ori is a named backup, old remains a separate role.
                if stem in [base + "_ori" for base in stems]:
                    role = "ori"
                else:
                    classified = scene_search.stage_of_jpg(scene_dir, inp or body, stem)
                    if classified is None:
                        tour_diagnostics.append(f"{p.name}：生产环节身份未确认")
                        continue
                    kind, stage_suffix, raster = classified
                    role = ("pan" if kind == "input" else "nosr" if kind == "nosr"
                            else "old" if stage_suffix.lower() in ("old", "old_latest", "old_2") else None)
                    if role is None:
                        tour_diagnostics.append(f"{p.name}：不属于 PAN/NOSR/ori/old 配对角色")
                        continue
                    if p.suffix.lower() in (".jpg", ".jpeg"):
                        p = raster
                if p.suffix.lower() not in (".tif", ".tiff"):
                    continue
                explicit_aliases.setdefault(p.resolve(), []).append(sid)
                fixed.append((role, p))
            whitelist([p for _, p in fixed], "巡览配对")
            seen = set()
            for role, p in fixed:
                if p in seen or not p.is_file():
                    continue
                seen.add(p)
                entry = item("nosr" if role == "nosr" else "input" if role == "pan" else "product", p)
                entry["tourIdentity"] = image_identity(p, scene_dir.as_posix(), role)
                entry["aliases"] = explicit_aliases.get(p.resolve(), [])
                tour_items.append(entry)
        elif tour:
            tour_diagnostics.append("场景元数据未能确定生产本体，请核对 Scene 关联")
        mask_item = None
        if includeMask and inp is not None:
            for p in dict.fromkeys((Path(derived_mask_path(scene_dir)), scene_dir / 'mask.tif')):
                try:
                    if p.is_file() and p.resolve().parent == scene_dir.resolve() and is_allowed(p):
                        mask_item = item('product', p)
                        break
                except OSError:
                    continue  # An unreadable optional mask must not block the scene.
        return {
            "tourItems": tour_items,
            "tourDiagnostics": tour_diagnostics,
            "sceneId": scene_id,
            "lqPath": scene_dir.as_posix(),
            "suffix": suffix, "suffixFrom": suffix_from,
            # 服务端急生成用的档位，仅供界面标注「服务端已生成成 ÷N」——
            # **不参与任何前端决策**（前端的档位是用户滑块那个）。
            "div": _product_preview_div(),
            "items": items,
            **({"mask": mask_item} if includeMask else {}),
            "productCandidates": cand_names,
            "nosrCandidates": nosr_names,
        }

    return app
