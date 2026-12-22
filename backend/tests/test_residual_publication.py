from contextlib import asynccontextmanager
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from backend.api.fine_tune import fine_tune_router
from backend.services import fine_tune as tune, residual_band
from backend.services.heavy_work import HeavyWork
from backend.services.preview_jpg import source_revision
from backend.tests.test_fine_tune import pan_scene


def test_brush_publishes_only_the_last_preview(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from backend.api import fine_tune as api
    pan = tmp_path / 'pan.tif'
    binding = SimpleNamespace(body=pan, polygon_only=True)
    pixels = np.full((256, 320), 1200, np.uint16)
    pixels[130, 180] = 1550
    flags = np.full(pixels.shape, 7, np.uint8)
    meta = dict(rectangle=True, box=[0,0,320,256], region=[0,0,320,256], upper=4095, nodata=0)
    writes = []
    def transact(*args, **kwargs):
        writes.append(kwargs['prepared'][0][0][1])
        return dict(revision='new', undo_available=True)
    monkeypatch.setattr(api, 'source_revision', lambda _: 'old')
    monkeypatch.setattr(api, 'scene_id_abs', lambda _: 'scene')
    monkeypatch.setattr(tune, 'published_body', lambda _: pan)
    monkeypatch.setattr(tune, 'read_state', lambda _: {'pending':False})
    monkeypatch.setattr(tune, 'describe', lambda *_: {})
    monkeypatch.setattr(tune, 'bind_compression_block', lambda *_: binding)
    monkeypatch.setattr(tune, 'assert_binding', lambda _: None)
    monkeypatch.setattr(tune, 'frozen_window', lambda *_: (pixels, flags, meta))
    monkeypatch.setattr(tune, 'transact', transact)
    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = None
        try:
            yield
        finally:
            await app.state.heavy_work.close()
    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune_router(lambda _: pan))
    with TestClient(app) as client:
        def post(action, **data):
            return client.post('/api/fine-tune/'+action, json=data)
        def binary(action, **data):
            response = post(action, **data)
            assert response.status_code == 200, response.content[:180]
            end = 4+int.from_bytes(response.content[:4], 'little')
            return json.loads(response.content[4:end]), response.content[end:]
        opened, _ = binary('open', scene_id='pan', revision='old', compression_block=True,
                           center=[0,0], polygon=[[0,0],[319,0],[319,255],[0,255]])
        assert opened['residualBrush']
        params = dict(token=opened['token'], brightness=0, contrast=0, sharpness=0)
        options = dict(params, texture=True, include_detected=False, sensitivity=50, width=8,
                       direction='auto', stamps=[[180,130,5]])
        first, _ = binary('residual', strength=50, **options)
        last, data = binary('residual', strength=100, **options)
        assert last['changed'] == 1
        assert post('apply', candidate=first['candidate'], **params).status_code == 409
        assert not writes
        assert post('apply', candidate=last['candidate'], **params).status_code == 200
        assert len(writes) == 1 and writes[0][130,180] == 1200
        assert np.array_equal(writes[0].ravel(), np.frombuffer(data,'<u2',pixels.size,pixels.nbytes))


@pytest.mark.parametrize('joint', [False, True, 'edge'], ids=['T17', 'T18', 'T18-edge'])
def test_residual_transaction(pan_scene, joint, monkeypatch):
    pan, _, before, _, _, store = pan_scene
    before[100:450,100:500] = 1000
    before[202:320,200:400] += 120
    before[320:322,210:390] += 120
    with tune.raster(pan, update=True) as ds:
        ds.GetRasterBand(1).WriteArray(before)

    @asynccontextmanager
    async def lifespan(app):
        app.state.heavy_work = HeavyWork()
        app.state.store = store
        try:
            yield
        finally:
            await app.state.heavy_work.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(fine_tune_router(lambda _: pan))

    def post(action, **data):
        return client.post('/api/fine-tune/'+action, json=data)

    def binary(action, **data):
        response = post(action, **data)
        assert response.status_code == 200, response.content[:180]
        buf = response.content
        n = 4+int.from_bytes(buf[:4],'little')
        return json.loads(buf[4:n]), np.frombuffer(buf[n:n+(len(buf)-n)//5*4],'<u2') if action == 'residual' else None

    def read():
        with tune.raster(pan) as ds:
            return ds.GetRasterBand(1).ReadAsArray()

    def select(left,top,right,bottom):
        return binary('open', scene_id='pan', revision=source_revision(pan), compression_block=True,
                      center=[left,top],polygon=[[left,top],[right,top],[right,bottom],[left,bottom]])[0]

    with TestClient(app) as client:
        meta = select(200,200,399,319)
        params = dict(token=meta['token'], brightness=-120, sharpness=0, contrast=0, edge_compensation=False)
        if not joint:
            assert post('apply',**params).status_code == 200
            meta = select(170,180,420,350)
            params.update(token=meta['token'], brightness=0)
        base = read()
        x,y,w,h = meta['box']
        settings = dict(params, sensitivity=50, direction='auto', width=8)
        if joint:
            if joint == 'edge':
                edge,_ = binary('edge-preview', **params)
                settings.update(candidate=edge['candidate'])
            settings.update(search=[170-x,180-y,251,171])
        stale, zero = binary('residual', **settings, strength=0)
        assert np.array_equal(*zero.reshape(2,h,w))
        with monkeypatch.context() as cache_check:
            cache_check.setattr(residual_band, 'detect', lambda *args: pytest.fail('strength reran detector'))
            stats, data = binary('residual', **settings, strength=100)
        assert stats['outside'] == (360 if joint else 0)
        assert stats['changed'] == (360 if joint == 'edge' else 760)
        expected = base.copy()
        expected[y:y+h,x:x+w] = data.reshape(2,h,w)[1]
        assert (expected[180:350,170:420] == 1000).all()
        assert post('apply',**params,candidate=stale['candidate']).status_code == 409
        assert np.array_equal(base,read())
        response = post('apply',**params,candidate=stats['candidate'])
        assert response.status_code == 200, response.text
        assert np.array_equal(read(),expected)
        assert post('undo',token=response.json()['token']).status_code == 200
        assert np.array_equal(read(),base)
