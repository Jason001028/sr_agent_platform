"""Loopback-only audit server. The source, assets and all writes are synthetic."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import secrets
import sys
from threading import local
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
import numpy as np
from PIL import Image
import tifffile
import uvicorn

from backend.api.paths import scene_id_abs
from backend.services import image_open
from backend.services.heavy_work import HeavyWork
from backend.services.image_tiles import TILE_HEADERS
from backend.services.source_match import verify_source
from backend.tests import allowed_roots_env

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=True)
source = root / 'preview-audit-strip.tif'
size = 10001
if not source.exists():
    grid = np.add.outer(np.arange(size, dtype=np.uint8), np.arange(size, dtype=np.uint8))
    tifffile.imwrite(source, grid, rowsperstrip=8, photometric='minisblack')
    del grid
os.environ.update({**allowed_roots_env(root), 'SR_IMAGE_CACHE_ROOT': str(root / 'cache'),
                   'SR_SCENES_ROOT': str(root), 'SR_PREVIEW_ROOTS': '', 'SR_TILE_WORKERS': '2'})

manager = image_open.ImageOpen()
heavy = HeavyWork()
trace_context = ContextVar('preview_audit_trace', default=None)
worker = local()


@asynccontextmanager
async def lifespan(app):
    yield
    await manager.tiles.close()
    await heavy.close()


app = FastAPI(lifespan=lifespan)
app.state.heavy_work = heavy
app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['*'], allow_headers=['*'],
                   expose_headers=['X-SR-Image-W', 'X-SR-Image-H', 'X-SR-Preview-W', 'X-SR-Preview-H',
                                   'X-SR-Preview-Plan', 'Server-Timing', *TILE_HEADERS])
app.include_router(image_open.router_for(manager))


def meter(owner, name, metric, only=None):
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        trace = getattr(worker, 'trace', None)
        if trace is None or (only and not only(*args, **kwargs)):
            return original(*args, **kwargs)
        start = perf_counter()
        try:
            return original(*args, **kwargs)
        finally:
            trace[metric] = trace.get(metric, 0) + (perf_counter() - start) * 1000

    setattr(owner, name, wrapped)


meter(manager, 'asset_source', 'source')
meter(image_open, 'build_preview_pixels', 'sample')
meter(Image.Image, 'save', 'encode', lambda *args, **kwargs: kwargs.get('format') == 'JPEG')


def queue_meter(name, label):
    original = getattr(heavy, name)

    async def wrapped(fn, *args, **kwargs):
        trace = trace_context.get()
        if trace is None:
            return await original(fn, *args, **kwargs)
        start = perf_counter()

        def run(*values):
            begun = perf_counter()
            trace[label + '-wait'] = trace.get(label + '-wait', 0) + (begun - start) * 1000
            worker.trace = trace
            try:
                return fn(*values)
            finally:
                worker.trace = None
                trace[label] = trace.get(label, 0) + (perf_counter() - begun) * 1000

        return await original(run, *args, **kwargs)

    setattr(heavy, name, wrapped)


queue_meter('read', 'cache')
queue_meter('run', 'heavy')


@app.middleware('http')
async def trace_preview(request, call_next):
    watch = request.url.path.endswith('/preview')
    trace = {} if watch else None
    token = trace_context.set(trace)
    start = perf_counter()
    try:
        response = await call_next(request)
    finally:
        trace_context.reset(token)
    if watch:
        trace['api'] = (perf_counter() - start) * 1000
        response.headers['Server-Timing'] = ','.join(f'{key};dur={ms:.3f}' for key, ms in trace.items())
    response.headers['Timing-Allow-Origin'] = '*'
    return response


@app.post('/api/scenes/resolve')
async def resolve_local(request: Request):
    body = await request.json()
    try:
        await heavy.resolve(verify_source, source, body.get('source_fingerprint'))
    except (OSError, ValueError) as error:
        raise HTTPException(409, str(error)) from error
    return {'row': {'id': scene_id_abs(source), 'name': source.name, 'W': size, 'H': size,
                    'srcRev': image_open.source_revision(source)},
            'resolved': {'dir': str(root), 'read_only': True, 'preview_only': True, 'sr_capable': False}}


@app.post('/fixture/asset')
def fresh_asset():
    # Same bytes, new private test-cache namespace. OS pages stay warm.
    return manager.asset(source, ident=secrets.token_hex(32))


@app.post('/fixture/expire/{ident}')
def expire_asset(ident: str):
    meta = manager.metadata(ident)
    assert Path(meta['path']) == source
    meta['expires'] = 0
    manager.save(ident, meta)
    return {'expired': True}


@app.get('/fixture/activity')
async def activity():
    return {'tile_workers': len(manager.tiles.running), 'heavy': heavy.snapshot()}


uvicorn.run(app, host='127.0.0.1', port=8766, log_level='warning')
