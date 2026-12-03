"""Viewer fine-tuning API. Job and mask identities are server resolved."""
from __future__ import annotations

import json
import secrets
import struct
import threading
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StrictInt

from SR_code.variants import repair_sr
from backend.api.paths import scene_id_abs
from backend.pathguard import PathDeniedError, ensure_allowed, is_preview_only
from backend.services import fine_tune as tune, scene_search
from backend.services.preview_jpg import source_revision
from backend.services.raster_window import RasterUnavailable


class SourceRequest(BaseModel):
    scene_id: str
    revision: str | None = None


class OpenRequest(SourceRequest):
    center: tuple[StrictInt, StrictInt]
    polygon: list[tuple[StrictInt, StrictInt]] | None = None


class SessionRequest(BaseModel):
    token: str


class ApplyRequest(SessionRequest):
    brightness: StrictInt
    sharpness: StrictInt
    contrast: StrictInt


def fine_tune_router(resolve):
    router = APIRouter(prefix='/api/fine-tune')
    sessions = {}
    guard = threading.Lock()

    def put(binding, center, polygon, upper):
        token = secrets.token_urlsafe(24)
        with guard:
            expires = time.monotonic()
            for key in list(sessions):
                if sessions[key][0] <= expires:
                    del sessions[key]
            while len(sessions) >= 96:
                del sessions[next(iter(sessions))]
            sessions[token] = expires + 1800, binding, center, polygon, upper
        return token

    def handle(call, *args):
        try:
            return call(*args)
        except (BlockingIOError, FileExistsError) as exc:
            raise HTTPException(409, '场景正在执行 SR 或微调写入，请稍后重试') from exc
        except tune.FineTuneConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except PathDeniedError as exc:
            raise HTTPException(404, '当前影像无法访问') from exc
        except RasterUnavailable as exc:
            raise HTTPException(503, '服务端原生 TIFF 读取不可用') from exc
        except OSError as exc:
            raise HTTPException(409, '读写 TIFF 失败，请核对磁盘空间、权限和版本记录') from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    def source_body(req):
        source = ensure_allowed(resolve(req.scene_id), kind='file')
        if is_preview_only(source):
            raise tune.FineTuneConflict('当前影像仅供预览')
        pinned = 'PAN.tif' if scene_search.gf07_pan_body(source.parent) else None
        _, body = repair_sr.repair_body(source.parent, pinned)
        if body != source:
            raise tune.FineTuneConflict('请打开已完成局部 SR 的正式 PAN')
        return body

    def assert_revision(req, body):
        if req.revision and source_revision(body) != req.revision:
            raise tune.FineTuneConflict('Viewer 中的 PAN 已过期，请刷新影像后重试')

    def eligible(store, req):
        try:
            body = source_body(req)
            assert_revision(req, body)
            tune.bind(store, body, tune.read_state(body))
        except (OSError, PathDeniedError, RuntimeError, ValueError):
            return {'eligible': False}
        return {'eligible': True}

    def preview(store, req, recover=False):
        body = source_body(req)
        state = tune.read_state(body)
        if state['pending']:
            if not recover:
                return None
            with repair_sr.repair_run_directory(body.parent / 'Debug', body):
                state = tune.read_state(body)
                tune.recover(body, state)
        assert_revision(req, body)
        binding = tune.bind(store, body, state)
        pixels, flags, meta = tune.frozen_window(binding, req.center, req.polygon)
        token = put(binding, req.center, req.polygon, meta['upper'])
        metadata = json.dumps({**meta, **tune.describe(body, state),
                               'scene_id': scene_id_abs(body), 'token': token}).encode('utf-8')
        # Align the first UInt16 to a four-byte boundary.
        metadata += b' ' * (-len(metadata) % 4)
        return Response(struct.pack('<I', len(metadata)) + metadata
                        + pixels.astype('<u2', copy=False).tobytes() + flags.tobytes(),
                        media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})

    def submit(store, req, undo):
        with guard:
            session = sessions.get(req.token)
        if not session or session[0] <= time.monotonic():
            raise tune.FineTuneConflict('微调会话已过期，请重新打开')
        _, binding, center, polygon, upper = session
        if undo:
            params = None
        else:
            if not (-upper <= req.brightness <= upper
                    and 0 <= req.sharpness <= 100 and -100 <= req.contrast <= 100):
                raise ValueError('微调参数超出范围')
            params = {'brightness': req.brightness, 'sharpness': req.sharpness, 'contrast': req.contrast}
        result = tune.transact(binding, center, polygon, params, undo=undo)
        token = ''
        try:
            newest = tune.bind(store, binding.body, tune.read_state(binding.body))
            if (source_revision(binding.body) == result['revision']
                    and repair_sr.pan_identity(binding.body) == newest.identity):
                token = put(newest, center, polygon, upper)
        except (OSError, tune.FineTuneConflict):
            pass
        return {**result, 'scene_id': scene_id_abs(binding.body), 'token': token,
                'undo_available': bool(token) and result['undo_available']}

    @router.post('/eligibility')
    async def eligibility(req: SourceRequest, request: Request):
        state = request.app.state
        return await state.heavy_work.read(eligible, state.store, req)

    @router.post('/open')
    async def open_region(req: OpenRequest, request: Request):
        state = request.app.state
        result = await state.heavy_work.read(handle, preview, state.store, req)
        if result is None:
            return await state.heavy_work.run(handle, preview, state.store, req, True)
        return result

    @router.post('/apply')
    async def apply_region(req: ApplyRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, False)

    @router.post('/undo')
    async def undo_region(req: SessionRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, True)

    return router
