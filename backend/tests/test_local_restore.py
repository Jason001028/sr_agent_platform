from contextlib import asynccontextmanager
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import pytest

from backend.api.fine_tune import fine_tune_router
from backend.services import fine_tune as tune, local_restore
from backend.services.heavy_work import HeavyWork
from backend.services.preview_jpg import source_revision
from backend.tests.test_fine_tune import pan_scene


@pytest.mark.parametrize('joint', [False, True, 'edge'], ids=['history','joint','smart'])
def test_restore_transaction(pan_scene, joint, monkeypatch):
    pan, _, before, _, _, store = pan_scene
    before[100:450,100:500] = 1000
    before[202:320,200:400] += 120
    before[240:260,240:260] = 1000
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
        return json.loads(buf[4:n]), np.frombuffer(buf[n:n+(len(buf)-n)//7*6],'<u2') if action == 'restore' else None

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
        params.update(edge_compensation=joint=='edge',regions=[region(240,240)])
        if joint=='edge':
            params.update(gamma=1.1,midTexture=20,denoise=10,sharpness=5,contrast=3)
        if joint:
            assert post('restore',history=True,**params).status_code == 409
        info,data = binary('restore',history=not joint,**params)
        original,current,out = data.reshape(3,h,w)
        assert info['core']==400
        if joint!='edge':
            assert info['padding']==0
        assert (out[240-y:260-y,240-x:260-x]==1000).all()
        expected=base.copy()
        expected[y:y+h,x:x+w]=out
        if joint:
            info,_=binary('edge-preview',**params)
        assert post('apply',**dict(params,regions=[region(241,240)]),candidate=info['candidate']).status_code==409
        response=post('apply',**params,candidate=info['candidate'])
        assert response.status_code==200,response.text
        assert np.array_equal(read(),expected)
        assert post('undo',token=response.json()['token']).status_code==200
        assert np.array_equal(read(),base)


def region(x,y,s=100,p=4):
    return dict(x=x,y=y,width=20,height=20,strength=s,padding=p)


def test_overlap_shift_and_masks():
    a=np.full((80,80),1240,'uint16')
    a[12:40,10:40]=1000
    a[20,20]=4200
    b=a-240
    valid=np.ones_like(b,bool)
    valid[17,17]=False
    def run(rs,k=0):
        return local_restore.blend(a+k,b+k,valid,(0,0,80,80),rs)[0]
    rs=[region(10,12),region(20,20,40),region(42,42),region(60,60)]
    out=run(rs)
    assert np.array_equal(out,run(rs[::-1]))
    assert np.array_equal(out+300,run(rs,300))
    assert np.array_equal(out-300,run(rs,-300))
    assert np.array_equal(out,run(rs+rs))
    assert out[17,17]==760 and out[20,20]==4200 and out[39,39]==856
    assert np.array_equal(run([region(10,12,0)]),b)
    assert np.array_equal(run([region(10,12,100,0)])[32:],b[32:])
    assert np.array_equal(run([]),b)
    assert np.array_equal(run(rs)[0],b[0])


def test_nodata_and_exact_bounds():
    a=np.full((64,64),1010,'uint16')
    b=a-20
    valid=np.ones_like(a,bool)
    for strength in (50,100):
        out,_=local_restore.blend(a,b,valid,(0,0,64,64),[region(5,5,strength,0)],1000)
        expected=b.copy()
        if strength==100:
            expected[5:25,5:25]=1010
        assert np.array_equal(out,expected)
        assert not (out==1000).any()

