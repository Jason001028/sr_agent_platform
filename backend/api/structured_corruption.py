"""Read-only PAN inspection API and independently cached detection products."""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import secrets
from threading import Event
import time
from typing import Optional

from fastapi import HTTPException, Response
from PIL import Image

from backend.pathguard import PathDeniedError
from backend.services import scene_search, structured_corruption as detector
from backend.services.image_open import _cache_root
from backend.services.preview_jpg import probe_tiff, source_revision
from backend.services.raster_window import RasterInfo, RasterReadError, RasterUnavailable, RasterWindowReader, SparseStrips, raster_revision
from backend.services.spatial_identity import resource_identity
from backend.services.smart_compare import source_roi


class Stopped(ValueError):
    pass


@dataclass
class Job:
    result_id: str
    stop: Event
    status: str = 'running'
    detail: str = ''
    presence: bool = False
    result: Optional[dict] = None
    progress: dict = field(default_factory=dict)
    last_poll: float = field(default_factory=time.monotonic)


def install(app, resolve):
    reader = RasterWindowReader()
    jobs = OrderedDict()
    tasks = set()
    log = logging.getLogger('uvicorn.error.sr.structured')
    try:
        workers = max(1, min(4, int(os.environ.get('SR_STRUCTURED_EDGE_WORKERS', '1'))))
    except ValueError:
        workers = 1
    pool = ThreadPoolExecutor(workers, thread_name_prefix='pan-edges') if workers > 1 else None

    def cache_file(ident):
        if len(ident) != 64 or any(char not in '0123456789abcdef' for char in ident):
            raise HTTPException(404, '检测结果不存在')
        return _cache_root() / 'structured-corruption' / f'{ident}.json'

    def bind(scene, revision):
        if not isinstance(scene, str) or not scene or not isinstance(revision, str) or not revision:
            raise ValueError('需要可访问的 PAN 原始 TIFF 和源版本')
        try:
            path = Path(resolve(scene)).resolve()
        except PathDeniedError as exc:
            raise HTTPException(404, 'PAN 源影像不可访问') from exc
        pan = scene_search.body_path(path.parent)
        is_pan = path == pan.resolve() if pan else path.stem.lower() == 'pan'
        if path.suffix.lower() not in ('.tif', '.tiff') or not is_pan:
            raise ValueError('压缩块检测需要 PAN 本体原始 TIFF')
        if source_revision(path) != revision:
            raise HTTPException(409, 'PAN 源版本已改变，请重新加载影像')
        return path, raster_revision(path, revision), resource_identity(path)['image_key']

    def load(ident):
        try:
            result = json.loads(cache_file(ident).read_bytes())
        except FileNotFoundError:
            return None
        source = result['source']
        _, stamp, key = bind(source['sceneId'], source['sourceRevision'])
        if stamp != source['rasterRevision'] or key != source['resource']:
            raise HTTPException(409, 'PAN 源版本已改变，请重新加载影像')
        return result

    def prepare(body):
        spec = body.get('image')
        if not isinstance(spec, dict) or body.get('image_a') is not None or body.get('image_b') is not None:
            raise ValueError('压缩块检测仅接受一张 PAN')
        scene, revision = spec.get('sceneId'), spec.get('sourceRevision')
        options = detector.Options.parse(body.get('structuredOptions', {}))
        path, stamp, key = bind(scene, revision)
        probe = probe_tiff(path)
        sparse = None if path.with_name(path.name+'.aux.xml').exists() else SparseStrips.open(path, probe)
        if sparse is None:
            info = reader.info(path, revision=stamp)
        else:
            info = RasterInfo(probe['W'], probe['H'], 1, sparse.dtype.name, probe['nodata'], 'strip',
                              'NONE', (probe['W'], sparse.rows_per_strip), ())
        if info.band_count != 1 or (spec.get('sourceWidth'), spec.get('sourceHeight')) != (info.width, info.height):
            raise ValueError('PAN 必须是与当前影像尺寸一致的单波段 TIFF')
        bounds = (0, 0, info.width, info.height)
        if body.get('roi') is not None:
            bounds = source_roi(body['roi'], info.width, info.height, max_edge=2048)
        source = dict(sceneId=scene, sourceRevision=revision, rasterRevision=stamp,
                      resource=key, width=info.width, height=info.height)
        identity = (detector.VERSION, source, bounds, asdict(options))
        ident = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        return ident, source, path, info, bounds, options, sparse

    work = app.state.heavy_work

    def scan_steps(prepared, check, job=None):
        ident, source, path, info, bounds, options, sparse = prepared
        check()
        presence = job is not None and job.presence
        cached = None if presence else load(ident)
        if cached is not None:
            return cached
        started = time.perf_counter()

        def read(x, y, w, h):
            return reader.read_window(path, x, y, w, h, revision=source['rasterRevision'], checkpoint=check).dn

        native_windows = (detector.NativeStripWindows(path, info, sparse, check,
                                                     full_scene=bounds == (0, 0, info.width, info.height))
                          if sparse is not None else nullcontext(read))
        diagnostics = job.progress if presence else {}
        with native_windows as read_native:
            if presence:
                result = yield from detector.detect_steps(
                    read_native, bounds, options, nodata=info.nodata, dtype=info.dtype,
                    checkpoint=check, presence=True, diagnostics=diagnostics)
                check()
                _, stamp, key = bind(source['sceneId'], source['sourceRevision'])
                if stamp != source['rasterRevision'] or key != source['resource']:
                    raise HTTPException(409, 'PAN source changed')
                return result
            regions = yield from detector.detect_steps(read_native, bounds, options, nodata=info.nodata,
                                                       dtype=info.dtype, checkpoint=check, executor=pool,
                                                       in_flight=2*workers, diagnostics=diagnostics)
        x, y, r, b = bounds
        result = dict(id=ident, strategy='structured_corruption', algorithmVersion=detector.VERSION,
                      status='completed', source=source, scannedBounds=[x, y, r, b], regions=regions,
                      options=asdict(options), mask=dict(tileSize=detector.TILE, encoding='binary-png',
                                                         url=f'/api/diff/structured/{ident}/mask/{{tx}}/{{ty}}'),
                      elapsedMs=round((time.perf_counter()-started)*1000))
        log.info('structured_scan id=%s pixels=%s workers=%s wall_ms=%s stages=%s',
                 ident[:12], (r-x)*(b-y), workers, result['elapsedMs'], diagnostics)
        target = cache_file(ident)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix('.' + secrets.token_hex(8) + '.tmp')
        try:
            temporary.write_text(json.dumps(result, allow_nan=False), encoding='utf-8')
            check()
            _, stamp, key = bind(source['sceneId'], source['sourceRevision'])
            if stamp != source['rasterRevision'] or key != source['resource']:
                raise HTTPException(409, '检测期间 PAN 源版本发生变化')
            check()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        try:
            files = sorted(target.parent.glob('*.json'), key=lambda file: file.stat().st_mtime_ns, reverse=True)
            for expired in files[96:]:
                if expired != target:
                    expired.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning('Could not prune PAN inspection cache', exc_info=True)
        return result

    def scan_roi(prepared, check):
        steps = scan_steps(prepared, check)
        result = detector.advance(steps)
        while result is None:
            result = detector.advance(steps)
        return result

    async def run_job(prepared, job):
        started = time.monotonic()
        reason = 'failed'

        def check():
            # A lost submit response or closed tab must not leave an orphan scan.
            if job.presence and time.monotonic() - job.last_poll > 120:
                raise TimeoutError()
            if job.stop.is_set():
                raise Stopped('检测已取消')
        steps = scan_steps(prepared, check, job)
        try:
            result = None
            while result is None:
                check()
                result = await work.run(detector.advance, steps, background=True)
            check()
            if job.presence:
                job.result = result
            job.status = 'completed'
        except asyncio.CancelledError:
            job.stop.set()
            # A shielded scheduler call may still be using the generator.
            steps = None
            raise
        except Stopped:
            job.status = 'cancelled'
        except TimeoutError:
            job.status = 'failed'
            reason = 'timeout'
            job.detail = '检测超时'
        except (ValueError, OSError, RasterUnavailable, HTTPException) as exc:
            job.status = 'failed'
            if isinstance(exc, (OSError, RasterUnavailable, RasterReadError)):
                reason = 'read_failed'
            job.detail = str(exc.detail if isinstance(exc, HTTPException) else exc)
        except Exception:
            job.status = 'failed'
            job.detail = 'PAN 检测失败，请查看服务端日志'
            logging.getLogger(__name__).exception('PAN inspection failed')
        finally:
            if job.presence:
                if job.result is None:
                    if job.stop.is_set():
                        reason = 'cancelled'
                    job.result = detector.presence_result(job.progress.get('coverage', 0), reason=reason)
                job.result.update(source=prepared[1], scannedBounds=prepared[4],
                                  elapsedMs=round((time.monotonic()-started)*1000))
            if steps is not None:
                steps.close()

    async def analyze(body, check):
        try:
            prepared = await work.resolve(prepare, body)
            check()
            ident = prepared[0]
            presence = body.get('presenceOnly') is True
            cached = None if presence else await work.read(load, ident)
            if cached is not None:
                return cached
            if not presence and body.get('roi') is not None:
                return await work.run(scan_roi, prepared, check, cancel_unobserved=True)
            if len(tasks) >= 4:
                raise HTTPException(503, '整景检测队列已满，请稍后重试')
            if len(jobs) >= 64:
                expired = next(key for key, item in jobs.items() if item.status != 'running')
                del jobs[expired]
            handle = secrets.token_hex(32)
            job = jobs[handle] = Job(ident, Event(), presence=presence)
            task = asyncio.create_task(run_job(prepared, job))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            return {'id': handle, 'status': 'running'}
        except RasterUnavailable as exc:
            raise HTTPException(503, 'PAN 原始窗口读取需要 GDAL') from exc

    @app.get('/api/diff/structured/{ident}')
    async def status(ident: str):
        cache_file(ident)
        job = jobs.get(ident)
        if job is not None and job.presence:
            job.last_poll = time.monotonic()
            if job.result is not None:
                return dict(id=ident, **job.result)
        if job is not None and job.status != 'completed':
            return {'id': ident, 'status': job.status, 'detail': job.detail}
        result = await work.read(load, job.result_id if job is not None else ident)
        if result is not None:
            return result
        raise HTTPException(404, '检测结果不存在')

    @app.delete('/api/diff/structured/{ident}')
    async def cancel(ident: str):
        job = jobs.get(ident)
        if job is not None and job.status == 'running':
            job.stop.set()
        return Response(status_code=204)

    def mask_png(ident, tx, ty):
        result = load(ident)
        if result is None:
            raise HTTPException(404, '检测结果不存在')
        x, y = tx*detector.TILE, ty*detector.TILE
        source = result['source']
        w, h = min(detector.TILE, source['width']-x), min(detector.TILE, source['height']-y)
        if min(tx, ty) < 0 or min(w, h) <= 0:
            raise HTTPException(404, 'Mask 瓦片超出影像范围')
        mask = detector.mask_window(result['regions'], x, y, w, h)
        buffer = io.BytesIO()
        Image.fromarray(mask).save(buffer, 'PNG')
        return buffer.getvalue()

    @app.get('/api/diff/structured/{ident}/mask/{tx}/{ty}')
    async def mask(ident: str, tx: int, ty: int):
        return Response(await work.read(mask_png, ident, tx, ty), media_type='image/png',
                        headers={'Cache-Control': 'no-cache'})

    async def close():
        for job in jobs.values():
            job.stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if pool is not None:
            await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)

    return analyze, close
