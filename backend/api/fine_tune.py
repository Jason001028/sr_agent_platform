"""Viewer fine-tuning API. Job and mask identities are server resolved."""
from __future__ import annotations

import numpy as np
import json
import re
import secrets
import struct
from typing import Literal
import threading
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, StrictFloat, field_validator, BaseModel, ConfigDict, StrictBool, StrictInt

from SR_code.variants import repair_sr
from backend.api.paths import scene_id_abs
from backend.pathguard import PathDeniedError
from backend.services import local_restore, residual_band, fine_tune as tune, repair_auto_tune, block_tuning
from backend.services.heavy_work import WorkCapacityError, until_disconnect
from backend.services import block_alignment
from backend.services.preview_jpg import source_revision
from backend.services.raster_window import RasterUnavailable


class SourceRequest(BaseModel):
    scene_id: str
    revision: str | None = None


class OpenRequest(SourceRequest):
    center: tuple[StrictInt, StrictInt]
    polygon: list[tuple[StrictInt, StrictInt]] | None = None
    compression_block: StrictBool = False
    token: str | None = None


class RegionRequest(OpenRequest):
    viewport: tuple[StrictInt, StrictInt, StrictInt, StrictInt]


class CompareRequest(SourceRequest):
    probe: bool = False


class SessionRequest(BaseModel):
    token: str


class QualityCheck(SessionRequest):
    revision: str
    candidates: list[str]


class Advanced(BaseModel):
    sharpScale: Literal[3, 7, 15] = 3
    gamma: StrictFloat = Field(1., ge=.5, le=2.)
    midTexture: StrictInt = Field(0, ge=-100, le=100)
    denoise: StrictInt = Field(0, ge=0, le=100)

    @field_validator('gamma')
    @classmethod
    def hundredths(cls, value):
        return round(value, 2)


class Region(BaseModel):
    x: StrictInt = Field(ge=0)
    y: StrictInt = Field(ge=0)
    width: StrictInt = Field(gt=0)
    height: StrictInt = Field(gt=0)
    strength: StrictInt = Field(ge=0, le=100)
    padding: StrictInt = Field(ge=0, le=16)


class ApplyRequest(SessionRequest, Advanced):
    regions: list[Region] = Field(default_factory=list, max_length=128)
    edge_compensation: StrictBool = True
    brightness: StrictInt
    sharpness: StrictInt
    contrast: StrictInt
    candidate: str | None = None


class ResidualRequest(ApplyRequest):
    texture: StrictBool = False
    include_detected: StrictBool = True
    stamps: list[tuple[StrictInt, StrictInt, StrictInt]] = Field(default_factory=list, max_length=4096)
    direction: Literal['auto', 'horizontal', 'vertical']
    sensitivity: StrictInt = Field(ge=0, le=100)
    width: StrictInt = Field(ge=1, le=16)
    strength: StrictInt = Field(ge=0, le=100)
    search: tuple[StrictInt, StrictInt, StrictInt, StrictInt] | None = None


class BlockSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    center: tuple[StrictInt, StrictInt]
    polygon: list[tuple[StrictInt, StrictInt]]


class ApplyBlocksRequest(ApplyRequest):
    blocks: list[BlockSelection]


class BlockAdjustment(BlockSelection, Advanced):
    regions: list[Region] = Field(default_factory=list, max_length=128)
    block_id: str
    brightness: StrictInt
    sharpness: StrictInt
    contrast: StrictInt
    edge_compensation: StrictBool
    candidate: str | None = None


class IndependentRequest(SessionRequest):
    blocks: list[BlockAdjustment]


class AutoRequest(ApplyRequest):
    searchScales: StrictBool = False
    adaptive: StrictBool = False
    block: BlockSelection | None = None
    smart: StrictBool = False
    neighbors: list[BlockSelection] = []


class EdgeRequest(ApplyRequest):
    block: BlockSelection | None = None
    neighbors: list[BlockSelection] = []
    blocks: list[BlockSelection] | None = None
    confirm: StrictBool = False


class RestoreRequest(EdgeRequest):
    history: StrictBool = False


def fine_tune_router(resolve):
    router = APIRouter(prefix='/api/fine-tune')
    sessions = {}
    candidates = {}
    residuals = {}
    restores = {}
    active_cache = {}
    windows = {}
    latest = {}

    def remember_window(token, polygon, sample):
        pixels, flags, _ = sample
        size = pixels.nbytes + flags.nbytes
        if size > 64*1024**2:
            return
        with guard:
            while windows and (len(windows) >= 32 or sum(v[0] for v in windows.values())+size > 64*1024**2):
                del windows[next(iter(windows))]
            windows[token, tuple(polygon)] = size, sample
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
            for old in list(latest):
                if old[0] in sessions:
                    continue
                latest.pop(old)
                candidates.pop(old, None)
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
        if req.token:
            _, original, *_ = get_session(req.token)
            if (not req.compression_block or not original.polygon_only or original.body != body
                    or original.identity != binding.identity):
                raise tune.FineTuneConflict('压缩块会话与 PAN 不匹配')
            binding = original
            pixels, flags, meta = snapshot_window(req.token, binding, req.center, req.polygon)
        else:
            pixels, flags, meta = tune.frozen_window(binding, req.center, req.polygon)
        token = req.token or put(binding, req.center, req.polygon, meta['upper'])
        if not req.token and meta.get('rectangle'):
            remember_window(token, req.polygon, (pixels, flags, meta))
        if req.compression_block:
            meta = {**meta, 'image_name': body.name}
        metadata = json.dumps({**meta, **tune.describe(body, state), 'multiScale': True, 'residualBrush': True,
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

    def parameters(req, upper):
        if not (-upper <= req.brightness <= upper
                and -100 <= req.sharpness <= 100 and -100 <= req.contrast <= 100):
            raise ValueError('微调参数超出范围')
        params = dict(brightness=req.brightness, sharpness=req.sharpness, contrast=req.contrast)
        if req.sharpScale != 3 and req.sharpness:
            params['sharpScale'] = req.sharpScale
        if not isinstance(req, AutoRequest) and (req.gamma != 1 or req.midTexture or req.denoise):
            params.update(gamma=req.gamma, midTexture=req.midTexture, denoise=req.denoise,
                          edge_compensation=req.edge_compensation)
        if req.regions and not isinstance(req, AutoRequest):
            params.update(regions=[r.model_dump() for r in req.regions],
                          algorithm=local_restore.VERSION, edge_compensation=req.edge_compensation)
        return params

    def block_session(req):
        _, binding, center, polygon, upper = get_session(req.token)
        if req.block:
            if not binding.polygon_only:
                raise ValueError('仅压缩块会话支持独立调参')
            center, polygon = req.block.center, req.block.polygon
        return binding, center, polygon, upper

    def snapshot_window(token, binding, point, shape):
        tune.assert_binding(binding)
        with guard:
            cached = windows.get((token, tuple(shape)))
        if cached:
            return cached[1]
        sample = tune.frozen_window(binding, point, shape)
        remember_window(token, shape, sample)
        return sample

    def edge(req):
        started = time.perf_counter()
        binding, center, polygon, upper = block_session(req)
        slot = req.token, tuple(polygon or ())
        key = secrets.token_urlsafe(18)
        with guard:
            # Keep in-flight generations separate from the bounded patch cache.
            while len(latest) >= 96 and slot not in latest:
                oldest = next(iter(latest))
                latest.pop(oldest)
                candidates.pop(oldest, None)
            latest[slot] = key
            candidates.pop(slot, None)
        params = parameters(req, upper)
        blocks = [(b.center, b.polygon) for b in req.blocks] if req.blocks else [(center, polygon)]
        if blocks[0] != (center, polygon):
            raise ValueError('首块必须与当前预览一致')
        def snapshot(point, shape):
            sample = snapshot_window(req.token, binding, point, shape)
            if not req.neighbors:
                return sample
            pixels, flags, meta = sample
            valid = block_tuning.exclude_neighbors(flags, meta, [b.polygon for b in req.neighbors if b.polygon != shape])
            flags = flags.copy()
            flags[~valid] = 0
            return pixels, flags, meta

        tune.assert_binding(binding)
        cache = None
        if 'gamma' in params:
            with guard:
                if slot not in active_cache:
                    active_cache.clear()
                    active_cache[slot] = {}
                cache = active_cache[slot]
        patches, changed, reports = tune.edge_preview(binding, blocks, params, req.confirm, snapshot, cache)
        size = sum(data.nbytes for _, data in patches)
        with guard:
            if latest.get(slot) != key:
                raise tune.FineTuneConflict('已有更新的补偿预览')
            while candidates and (len(candidates) >= 96 or sum(c[0] for c in candidates.values())+size > 128*1024**2):
                del candidates[next(iter(candidates))]
            # Show pending medium pixels even when their unconfirmed DN would be NoData.
            if not any(r['invalid'] for r in reports):
                candidates[slot] = size, key, params, blocks, patches, changed
        info = json.dumps(dict(candidate=key, reports=reports, changed=changed)).encode()
        info += b' ' * (-len(info) % 4)
        body = struct.pack('<I', len(info)) + info + patches[0][1].astype('<u2', copy=False).tobytes()
        elapsed = (time.perf_counter() - started) * 1000
        return Response(body, media_type='application/octet-stream',
                        headers={'Cache-Control': 'no-store', 'Server-Timing': f'preview;dur={elapsed:.2f}'})

    def check_quality(req):
        _, binding, *_ = get_session(req.token)
        if not binding.polygon_only or len(req.candidates) > 16:
            raise ValueError('仅支持当前压缩块会话')
        tune.assert_binding(binding)
        assert_revision(req, binding.body)
        with guard:
            live = {entry[1] for slot, entry in candidates.items()
                    if slot[0] == req.token and latest.get(slot) == entry[1]}
            if not live.issuperset(req.candidates):
                raise tune.FineTuneConflict('补偿候选已过期，请重新预览')
        return {'valid': True}

    @router.post('/quality-check')
    async def quality_check(req: QualityCheck, request: Request):
        return await request.app.state.heavy_work.read(handle, check_quality, req)

    def restore(req):
        binding, center, polygon, upper = block_session(req)
        if not binding.polygon_only:
            raise ValueError('仅支持压缩块')
        pixels, flags, meta = snapshot_window(req.token, binding, center, polygon)
        if not meta['rectangle'] or pixels.size > 4194304:
            raise ValueError('请框选较小的矩形块（含上下文最多 4194304 像元）')
        params = parameters(req, upper)
        base = {k:v for k,v in params.items() if k not in ('regions','algorithm')}
        base['edge_compensation'] = req.edge_compensation
        signature = (polygon, base, req.history, req.confirm, req.neighbors)
        with guard:
            prior = restores.get(req.token)
        if prior and prior[0] == signature:
            original, current = prior[1:3]
        elif req.history:
            original = tune.previous_window(binding, meta['box'], compression=True)
            if original is None:
                raise tune.FineTuneConflict('当前版本缺少可核验的压缩块修复前备份，原始数据不可用')
            current = pixels
        else:
            original = pixels
            def snapshot(point, shape):
                masked = flags.copy()
                others = [b.polygon for b in req.neighbors if b.polygon != shape]
                if others:
                    masked[~block_tuning.exclude_neighbors(flags, meta, others)] = 0
                return pixels, masked, meta
            patches, _, _ = tune.edge_preview(binding, [(center,polygon)], base, req.confirm, snapshot)
            (x,y,w,h), patch = patches[0]
            ox, oy = meta['box'][:2]
            current = pixels.copy()
            current[y-oy:y-oy+h,x-ox:x-ox+w] = patch
        out, stats = local_restore.blend(original, current, (flags & tune.VALID) != 0,
                                         meta['box'], params.get('regions', []), meta['nodata'])
        key = 'restore.' + secrets.token_urlsafe(18)
        tune.assert_binding(binding)
        with guard:
            restores.pop(req.token, None)
            while restores and (len(restores)>=16 or sum(v[1].size for v in restores.values())+pixels.size>8388608):
                del restores[next(iter(restores))]
            restores[req.token] = signature, original, current, key, params, out, meta['box']
        info = json.dumps(dict(stats,candidate=key)).encode()
        info += b' ' * (-len(info)%4)
        return Response(struct.pack('<I',len(info))+info+np.nan_to_num(original).astype('<u2').tobytes()
                        +current.tobytes()+out.tobytes()+flags.tobytes(),media_type='application/octet-stream')

    @router.post('/restore')
    async def preview_restore(req: RestoreRequest, request: Request):
        return await request.app.state.heavy_work.read(handle, restore, req)

    def residual(req):
        _, binding, center, polygon, upper = get_session(req.token)
        if not binding.polygon_only:
            raise ValueError('请先框选 PAN')
        pixels, flags, meta = snapshot_window(req.token, binding, center, polygon)
        if not meta['rectangle'] or pixels.size > 4_194_304:
            raise ValueError('请选择较小的矩形区域（含上下文最多 4194304 像元）')
        ox, oy, w, h = meta['box']
        x, y, rw, rh = meta['region']
        core = np.s_[y-oy:y-oy+rh, x-ox:x-ox+rw]
        search = req.search or (x-ox, y-oy, rw, rh)
        a, b, sw, sh = search
        if min(a,b) < 0 or min(sw,sh) < 1 or a+sw > w or b+sh > h:
            raise ValueError('搜索范围超出预览窗口')
        params = parameters(req, upper)
        slot = req.token, tuple(polygon)
        signature = (req.candidate, params, search, req.direction, req.sensitivity, req.width,
                     req.texture, req.include_detected, req.stamps)
        if not req.texture and (req.stamps or not req.include_detected):
            raise ValueError('笔刷需要纹理融合模式')
        with guard:
            parent = candidates.get(slot)
            prior = residuals.get(req.token)
        if req.candidate and (not parent or parent[1:4] != (req.candidate, params, [(center, polygon)])):
            raise tune.FineTuneConflict('压缩块候选已变化')
        if prior and prior[0] == signature:
            current, detection = prior[1:3]
        else:
            current = pixels.copy()
            if req.candidate:
                current[core] = parent[4][0][1]
            elif 'gamma' in params:
                raise ValueError('高级调整需要准确预览')
            elif any(params.values()):
                current = tune.adjust(pixels, flags, meta, params)
            valid = (flags & tune.VALID) != 0
            detection = None
            if req.include_detected:
                original = pixels if req.search else tune.previous_window(binding, meta['box'])
                detection = residual_band.detect(current, valid, search,
                                                 req.direction, req.sensitivity, req.width, upper, original)
            if req.texture:
                detection = residual_band.texture_fill(current, valid, search, detection, req.stamps,
                                                       req.include_detected, upper)
        result, stats = residual_band.blend(current, detection, req.strength, meta['nodata'])
        changed = int(np.count_nonzero(result != pixels))
        outside = int(np.count_nonzero((result != current) & ((flags & tune.SELECTED) == 0)))
        key = 'band.' + secrets.token_urlsafe(18)
        tune.assert_binding(binding)
        with guard:
            residuals.pop(req.token, None)
            while residuals and (len(residuals) >= 16 or sum(v[1].size for v in residuals.values()) + pixels.size > 8388608):
                del residuals[next(iter(residuals))]
            residuals[req.token] = signature, current, detection, key, result, changed, meta['box'], req.strength
        info = json.dumps(dict(stats, candidate=key, outside=outside, total=changed)).encode()
        info += b' ' * (-len(info) % 4)
        return Response(struct.pack('<I', len(info))+info+current.astype('<u2', copy=False).tobytes()
                        +result.astype('<u2', copy=False).tobytes()+flags.tobytes(), media_type='application/octet-stream')

    @router.post('/residual')
    async def preview_residual(req: ResidualRequest, request: Request):
        return await request.app.state.heavy_work.read(handle, residual, req)

    @router.post('/edge-preview')
    async def preview_edges(req: EdgeRequest, request: Request):
        return await request.app.state.heavy_work.read(handle, edge, req)

    def independent(binding, req, upper):
        if not binding.polygon_only or not 1 <= len(req.blocks) <= 16:
            raise ValueError('请选择 1–16 个压缩块')
        if len({b.block_id for b in req.blocks}) != len(req.blocks):
            raise ValueError('压缩块编号重复')
        tune.assert_binding(binding)
        prepared = []
        settings = []
        for block in req.blocks:
            params = parameters(block, upper)
            patch = None
            if block.edge_compensation or 'gamma' in params or block.regions:
                slot = req.token, tuple(block.polygon)
                with guard:
                    cached = candidates.get(slot)
                if not cached or cached[1:4] != (block.candidate, params, [(block.center, block.polygon)]):
                    raise tune.FineTuneConflict(f'块 {block.block_id} 补偿预览已变化，请重新预览')
                patch = cached[4][0], cached[5]
            elif block.candidate is not None:
                raise ValueError('关闭补偿时不能提交补偿候选')
            prepared.append((params, patch))
            settings.append(dict(params, block_id=block.block_id, edge_compensation=block.edge_compensation))
        blocks = [(b.center, b.polygon) for b in req.blocks]
        patches = tune.prepare_block_patches(binding, blocks, None, independent=prepared)
        return tune.transact(binding, *blocks[0], settings, blocks=blocks, prepared=patches)

    def submit(store, req, undo):
        _, binding, center, polygon, upper = get_session(req.token)
        params = parameters(req, upper) if isinstance(req, ApplyRequest) else None
        if params and ('gamma' in params or req.regions) and (not binding.polygon_only or not req.candidate):
            raise ValueError('高级调整需要当前压缩块的准确预览')
        blocks = None
        if isinstance(req, ApplyBlocksRequest):
            blocks = [(block.center, block.polygon) for block in req.blocks]

        def validate_batch(patches):
            for i, ((point, shape), (_, patch)) in enumerate(zip(blocks, patches)):
                with guard:
                    cached = windows.get((req.token, tuple(shape)))
                sample = cached[1] if cached else tune.frozen_window(binding, point, shape)
                try:
                    block_tuning.check_batch(sample, patch, [p for _, p in blocks if p != shape])
                except ValueError as exc:
                    raise ValueError(f'第 {i+1} 块不适用当前参数。{exc}') from exc

        slot = req.token, tuple(polygon or ())
        if isinstance(req, IndependentRequest):
            result = independent(binding, req, upper)
        elif not undo and req.candidate and req.candidate.startswith('restore.'):
            with guard:
                item = restores.get(req.token)
            if (blocks is not None or not item or not item[0][2] or item[0][0] != polygon
                    or item[3] != req.candidate or item[4] != params):
                raise tune.FineTuneConflict('还原候选已变化，请重新预览')
            changed = int(np.count_nonzero(item[5] != item[2]))
            result = tune.transact(binding, center, polygon, dict(params, history=True),
                                   blocks=[(center, polygon)], prepared=([(item[6], item[5])], changed))
        elif not undo and req.candidate and req.candidate.startswith('band.'):
            with guard:
                preview = residuals.get(req.token)
                parent = latest.get(slot)
            if (blocks is not None or not preview or preview[3] != req.candidate
                    or preview[0][1] != params or (preview[0][0] and preview[0][0] != parent)):
                raise tune.FineTuneConflict('平滑预览已变化，请重新预览')
            signature, _, _, _, patch, changed, box, strength = preview
            result = tune.transact(binding, center, polygon, dict(params, residual=signature[2:], strength=strength),
                                   blocks=[(center, polygon)], prepared=([(box, patch)], changed))
        elif not undo and req.candidate is not None:
            with guard:
                cached = candidates.get(slot) if latest.get(slot) == req.candidate else None
            selected = blocks if blocks is not None else [(center, polygon)]
            if not cached or cached[1:4] != (req.candidate, params, selected):
                raise tune.FineTuneConflict('补偿预览已变化，请重新预览')
            if blocks is not None:
                validate_batch(cached[4])
            result = tune.transact(binding, center, polygon, params, blocks=selected, prepared=cached[4:])
        elif blocks is not None:
            prepared = tune.prepare_block_patches(binding, blocks, params)
            validate_batch(prepared[0])
            result = tune.transact(binding, center, polygon, params, blocks=blocks, prepared=prepared)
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
    async def apply_blocks(req: IndependentRequest | ApplyBlocksRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, False)

    @router.post('/auto-tune/availability')
    async def auto_tune_availability(req: SessionRequest, request: Request):
        _, binding, _, _, _ = handle(get_session, req.token)
        work = request.app.state.heavy_work
        if getattr(binding, 'polygon_only', False):
            await until_disconnect(request, work.resolve(handle, tune.assert_binding, binding))
            return {'available': True}
        return await until_disconnect(request, work.resolve(handle, repair_auto_tune.check_reference, binding))

    @router.post('/auto-tune')
    async def auto_tune_region(req: AutoRequest, request: Request):
        binding, center, polygon, upper = handle(block_session, req)
        slot = req.token, tuple(polygon or ())
        if not (-upper <= req.brightness <= upper
                and -100 <= req.sharpness <= 100 and -100 <= req.contrast <= 100):
            raise HTTPException(422, '微调参数超出范围')
        if slot in active_tunes or len(active_tunes) >= 2:
            raise WorkCapacityError('智能调参正在计算，请稍后重试')
        work = request.app.state.heavy_work
        stopped = threading.Event()

        def checkpoint():
            if stopped.is_set():
                raise InterruptedError('智能调参已取消')

        async def estimate():
            if getattr(binding, 'polygon_only', False):
                started = time.monotonic()
                sample = await work.run(handle, snapshot_window, req.token, binding, center, polygon,
                                        background=True, cancel_unobserved=True)
                neighbors = [b.polygon for b in req.neighbors if b.polygon != polygon]
                aligned = await work.score(handle, block_alignment.locate, sample, neighbors) if req.adaptive else None
                if aligned:
                    sample = await work.run(handle, snapshot_window, req.token, binding, aligned['center'],
                                            aligned['polygon'], background=True, cancel_unobserved=True)
                read_ms = round((time.monotonic() - started) * 1000)
                suggest = block_alignment.suggest if req.adaptive else block_tuning.suggest
                if req.searchScales:
                    sample = (*sample[:2], dict(sample[2], searchScales=True))
                result = await work.score(handle, suggest, sample, parameters(req, upper),
                                          req.smart, neighbors, checkpoint)
                if 'directions' in result:
                    values = result['directions']
                    result['message'] += ' 参考 ' + '、'.join(
                        f'{side}{values[side]:+.0f}' if side in values else side+'不可用'
                        for side in '上下左右') + ' DN。'
                if aligned and result['improved']:
                    offsets = aligned.pop('shifts')
                    result['message'] += ' 范围已校准 ' + '、'.join(
                        f'{side}向{"外" if d > 0 else "内"}{abs(d)} px' for side, d in offsets.items()) + '。'
                    result['aligned'] = aligned
                await work.resolve(handle, tune.assert_binding, binding)
                return dict(result, read_ms=read_ms)
            scale_args = (req.sharpScale,) if req.searchScales or req.sharpScale != 3 else ()
            samples = await work.run(handle, repair_auto_tune.load_samples, binding, center, polygon,
                                     checkpoint, *scale_args, background=True, cancel_unobserved=True)
            result = await work.score(handle, repair_auto_tune.score_samples, samples,
                                      (req.brightness, req.sharpness, req.contrast), checkpoint)
            _, _, nosr_path, nosr_identity, _ = samples
            await work.resolve(handle, repair_auto_tune.verify_samples, binding, nosr_path, nosr_identity)
            return result

        active_tunes.add(slot)
        try:
            return await until_disconnect(request, estimate(), stopped.set)
        finally:
            active_tunes.discard(slot)

    @router.post('/undo')
    async def undo_region(req: SessionRequest, request: Request):
        return await request.app.state.heavy_work.run(handle, submit, request.app.state.store, req, True)

    return router
