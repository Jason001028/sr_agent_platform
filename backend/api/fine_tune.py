"""Viewer fine-tuning API. Job and mask identities are server resolved."""
from __future__ import annotations

import json
import re
import secrets
import struct
import threading
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, StrictBool, StrictInt

from SR_code.variants import repair_sr
from backend.api.paths import scene_id_abs
from backend.pathguard import PathDeniedError
from backend.services import fine_tune as tune, repair_auto_tune
from backend.services.heavy_work import WorkCapacityError, until_disconnect
from backend.services.preview_jpg import source_revision
from backend.services.raster_window import RasterUnavailable


class SourceRequest(BaseModel):
    scene_id: str
    revision: str | None = None


class OpenRequest(SourceRequest):
    center: tuple[StrictInt, StrictInt]
    polygon: list[tuple[StrictInt, StrictInt]] | None = None
    compression_block: StrictBool = False


class RegionRequest(OpenRequest):
    viewport: tuple[StrictInt, StrictInt, StrictInt, StrictInt]


class CompareRequest(SourceRequest):
    probe: bool = False


class SessionRequest(BaseModel):
    token: str


class ApplyRequest(SessionRequest):
    brightness: StrictInt
    sharpness: StrictInt
    contrast: StrictInt


class BlockSelection(BaseModel):
    center: tuple[StrictInt, StrictInt]
    polygon: list[tuple[StrictInt, StrictInt]]


class ApplyBlocksRequest(ApplyRequest):
    blocks: list[BlockSelection]


def fine_tune_router(resolve):
    router = APIRouter(prefix='/api/fine-tune')
    sessions = {}
    guard = threading.Lock()
    active_tunes = set()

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
        return tune.published_body(resolve(req.scene_id))

    def assert_revision(req, body):
        if req.revision and source_revision(body) != req.revision:
            raise tune.FineTuneConflict('Viewer 中的 PAN 已过期，请刷新影像后重试')

    def eligible(store, req):
        try:
            body = source_body(req)
            assert_revision(req, body)
            binding = tune.bind(store, body, tune.read_state(body))
            if isinstance(req, RegionRequest):
                return {'eligible': tune.region_eligible(binding, req.center, req.polygon, req.viewport)}
        except (OSError, PathDeniedError, RuntimeError, ValueError):
            return {'eligible': False}
        return {'eligible': True}

    def comparison(manager, req):
        body = source_body(req)
        assert_revision(req, body)
        revision = source_revision(body)
        state = tune.read_state(body)
        current = state['current']
        version = state['active']
        if (state['pending'] or not current or not isinstance(version, str)
                or not re.fullmatch(r'[a-f0-9]{32}', version) or current['identity'] != repair_sr.pan_identity(body)):
            return {'available': False}
        record = next((row for row in reversed(state['events'])
                       if row['id'] == version and row['action'] == 'apply'), None)
        folder = tune.repository(body)
        name = version + '.before.tif'
        if not record or record['backup'] != name or folder.resolve() != folder:
            return {'available': False}
        before = folder / name
        if (before.is_symlink() or not before.is_file()
                or repair_sr.pan_identity(before) != record['backup_identity']):
            return {'available': False}
        if req.probe:
            return {'available': True}
        with tune.raster(before) as old, tune.raster(body) as new:
            if tune.properties(old) != tune.properties(new):
                raise tune.FineTuneConflict('微调版本的空间网格不一致')
        old_asset = manager.asset(before)
        new_asset = manager.asset(body)
        latest = tune.read_state(body)
        if (new_asset['sourceRev'] != revision or source_revision(body) != revision
                or repair_sr.pan_identity(before) != record['backup_identity']
                or latest['pending'] or latest['active'] != version):
            raise tune.FineTuneConflict('微调对比版本已变化')
        return {'available': True, 'version': version, 'revision': revision,
                'before': {**old_asset, 'serverPath': None}, 'after': new_asset}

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
        if req.compression_block and (not req.revision or not req.polygon):
            raise ValueError('请选择当前 PAN 版本中的一个压缩块掩码')
        bind = tune.bind_compression_block if req.compression_block else tune.bind
        binding = bind(store, body, state)
        pixels, flags, meta = tune.frozen_window(binding, req.center, req.polygon)
        token = put(binding, req.center, req.polygon, meta['upper'])
        metadata = json.dumps({**meta, **tune.describe(body, state),
                               'scene_id': scene_id_abs(body), 'token': token}).encode('utf-8')
        # Align the first UInt16 to a four-byte boundary.
        metadata += b' ' * (-len(metadata) % 4)
        return Response(struct.pack('<I', len(metadata)) + metadata
                        + pixels.astype('<u2', copy=False).tobytes() + flags.tobytes(),
                        media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})

    def get_session(token):
        with guard:
            session = sessions.get(token)
        if not session or session[0] <= time.monotonic():
            raise tune.FineTuneConflict('微调会话已过期，请重新打开')
        return session

    def submit(store, req, undo):
        _, binding, center, polygon, upper = get_session(req.token)
        if undo:
            params = None
        else:
            if not (-upper <= req.brightness <= upper
                    and -100 <= req.sharpness <= 100 and -100 <= req.contrast <= 100):
                raise ValueError('微调参数超出范围')
            params = {'brightness': req.brightness, 'sharpness': req.sharpness, 'contrast': req.contrast}
        if isinstance(req, ApplyBlocksRequest):
            if abs(req.brightness) > 60:
                raise ValueError('压缩块修复的亮度须在 ±60 DN 内')
            result = tune.transact(binding, center, polygon, params,
                                   blocks=[(block.center, block.polygon) for block in req.blocks])
        else:
            result = tune.transact(binding, center, polygon, params, undo=undo)
        token = ''
        try:
            bind = tune.bind_compression_block if getattr(binding, 'polygon_only', False) else tune.bind
            newest = bind(store, binding.body, tune.read_state(binding.body))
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

    @router.post('/region-eligibility')
    async def region_eligibility(req: RegionRequest, request: Request):
        state = request.app.state
        return await until_disconnect(request, state.heavy_work.read(eligible, state.store, req))

    @router.post('/open')
    async def open_region(req: OpenRequest, request: Request):
        state = request.app.state
        result = await state.heavy_work.read(handle, preview, state.store, req)
        if result is None:
            return await state.heavy_work.run(handle, preview, state.store, req, True)
        return result

    @router.post('/compare')
    async def compare(req: CompareRequest, request: Request):
        state = request.app.state
        return await state.heavy_work.read(handle, comparison, state.image_open, req)

    @router.post('/apply')
    async def apply_region(req: ApplyRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, False)

    @router.post('/apply-blocks')
    async def apply_blocks(req: ApplyBlocksRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, False)

    @router.post('/auto-tune/availability')
    async def auto_tune_availability(req: SessionRequest, request: Request):
        _, binding, _, _, _ = handle(get_session, req.token)
        work = request.app.state.heavy_work
        return await until_disconnect(request, work.resolve(handle, repair_auto_tune.check_reference, binding))

    @router.post('/auto-tune')
    async def auto_tune_region(req: ApplyRequest, request: Request):
        _, binding, center, polygon, upper = handle(get_session, req.token)
        if not (-upper <= req.brightness <= upper
                and -100 <= req.sharpness <= 100 and -100 <= req.contrast <= 100):
            raise HTTPException(422, '微调参数超出范围')
        if req.token in active_tunes or len(active_tunes) >= 2:
            raise WorkCapacityError('智能调参正在计算，请稍后重试')
        work = request.app.state.heavy_work
        stopped = threading.Event()

        def checkpoint():
            if stopped.is_set():
                raise InterruptedError('智能调参已取消')

        async def estimate():
            samples = await work.run(handle, repair_auto_tune.load_samples, binding, center, polygon,
                                     checkpoint, background=True, cancel_unobserved=True)
            result = await work.score(handle, repair_auto_tune.score_samples, samples,
                                      (req.brightness, req.sharpness, req.contrast), checkpoint)
            _, _, nosr_path, nosr_identity, _ = samples
            await work.resolve(handle, repair_auto_tune.verify_samples, binding, nosr_path, nosr_identity)
            return result

        active_tunes.add(req.token)
        try:
            return await until_disconnect(request, estimate(), stopped.set)
        finally:
            active_tunes.discard(req.token)

    @router.post('/undo')
    async def undo_region(req: SessionRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, True)

    return router
