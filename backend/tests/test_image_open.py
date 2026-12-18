import base64
import asyncio
import io
import json
import os
import tempfile
import time
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock, AsyncMock

import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.api.paths import scene_id_abs
from backend.services.image_open import ImageOpen, MARKER, router_for, purge_loop
from backend.services.heavy_work import HeavyWork
from backend.services.preview_jpg import build_preview_pixels, ensure_preview_jpg
from backend.tests import allowed_roots_env


def fingerprint(path):
    data=path.read_bytes();size=len(data)
    return dict(name=path.name,size=size,samples=[base64.b64encode(data[n:n+4096]).decode()
        for n in (0,max(0,(size-4096)//2),max(0,size-4096))])


class ImageOpenTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.data=self.root/'data';self.data.mkdir()
        env=allowed_roots_env(self.data)
        # 平台设置（真分辨率长边上限）从 SR_AGENT_DB 读；不隔离就会跟着开发者
        # 本地库里的值走，断言 32768 时会假红。
        env.update(SR_IMAGE_CACHE_ROOT=str(self.root/'cache'),SR_PREVIEW_ROOTS='',SR_IMAGE_CACHE_TTL_SEC='300',
                   SR_AGENT_DB=str(self.root/'db.sqlite'))
        env['SR_DRIVE_MAP']=env.get('SR_DRIVE_MAP','')+f';W:={self.data};X:={self.data}'
        self.env=patch.dict(os.environ,env);self.env.start()
        self.manager=ImageOpen()
        @asynccontextmanager
        async def lifespan(app):
            yield
            await app.state.heavy_work.close()
        app=FastAPI(lifespan=lifespan);app.state.heavy_work=HeavyWork();app.include_router(router_for(self.manager))
        self.client=TestClient(app);self.client.__enter__()
        self.source=self.data/'image.tif';Image.new('I;16',(32,16),7).save(self.source)

    def tearDown(self):
        self.client.__exit__(None,None,None);self.env.stop();self.temp.cleanup()

    def ticket(self):
        return self.client.post('/api/image-open/tickets').json()['token']

    def select(self,token,path=None):
        body=dict(name=self.source.name,size=self.source.stat().st_size,fingerprint=fingerprint(self.source))
        if path:body['path']=path
        response=self.client.post(f'/api/image-open/tickets/{token}/selection',json={'files':[body]})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()['files'][0]

    def test_experiment_round_preview_requires_unique_published_fingerprint(self):
        files = []
        for job, value in [('104', 1), ('109', 2), ('110', 2)]:
            folder = self.data / 'sr_experiments' / job / 'iterative'
            folder.mkdir(parents=True)
            path = folder / 'JXGF07B03_PAN_sr_round1.tif'
            Image.new('I;16', (32, 16), value).save(path)
            files.append(path)
            record = self.root / 'sr_experiments' / job
            record.mkdir(parents=True)
            (record / 'progress.json').write_text(json.dumps(dict(rows=[
                dict(output=str(path), state='RUNNING' if job == '110' else 'COMPLETED')])))
        with patch.dict(os.environ, SR_WORK_DIR=str(self.root)):
            body = dict(experimentOutput=True, fingerprint=fingerprint(files[1]))
            response = self.client.post('/api/image-open/assets', json=body)
            self.assertEqual(response.status_code, 200, response.text)
            asset = response.json()
            self.assertFalse(asset['uploaded'])
            self.assertEqual(Path(asset['serverPath']), files[1])
            preview = self.client.get("/api/image-open/assets/%s/preview?div=2" % asset['id'])
            self.assertEqual(preview.status_code, 200)
            files[0].write_bytes(files[1].read_bytes())
            self.assertEqual(self.client.post('/api/image-open/assets', json=body).status_code, 409)
            body['fingerprint']['samples'] = ['wrong'] * 3
            self.assertEqual(self.client.post('/api/image-open/assets', json=body).status_code, 409)

    def test_mapped_source_does_not_upload_or_write_production_directory(self):
        token=self.ticket();entry=self.select(token,'X:\\image.tif')
        self.assertEqual(entry['state'],'ready');self.assertEqual(entry['received'],0)
        asset=entry['asset'];self.assertFalse(asset['uploaded'])
        response=self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div=2")
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.headers['content-type'],'image/jpeg')
        self.assertEqual(Image.open(io.BytesIO(response.content)).size,(16,8))
        plan = json.loads(response.headers['X-SR-Preview-Plan'])
        self.assertEqual((plan['width'], plan['height'], plan['requestedDiv']), (16, 8, 2))
        self.assertEqual(plan['source'], asset['source'])
        self.assertEqual(plan['source']['dtype'], 'uint16')
        self.assertTrue(plan['source']['serverWindowRead'])
        self.assertEqual(list(self.data.iterdir()),[self.source])

    def test_asset_rejects_mask_replaced_while_dimensions_are_read(self):
        mask = self.data / 'PAN_mask.tif'
        Image.new('L', (32, 16), 255).save(mask)
        body = {'sceneId': scene_id_abs(mask)}

        def replace_after_header(path, **_):
            replacement = mask.with_name('replacement.tif')
            Image.new('L', (64, 32), 0).save(replacement)
            os.replace(replacement, path)
            return {'W': 32, 'H': 16}

        with patch('backend.services.image_open.scene_dims', side_effect=replace_after_header):
            conflict = self.client.post('/api/image-open/assets', json=body)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertIn('源文件在读取期间变化', conflict.json()['detail'])
        latest = self.client.post('/api/image-open/assets', json=body)
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual((latest.json()['W'], latest.json()['H']), (64, 32))

    def test_follow_mask_revision_requires_a_valid_scene_mask(self):
        (self.data / 'data_meta.xml').write_text('<SolarAzimuth/>', encoding='utf-8')
        pan = self.data / 'PAN.tif'
        mask = self.data / 'PAN_mask.tif'
        Image.new('I;16', (32, 16)).save(pan)
        Image.new('L', (32, 16), 255).save(mask)
        url = '/api/image-open/assets'
        body = {'sceneId': scene_id_abs(mask), 'followMaskRevision': True}
        first = self.client.post(url, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        Image.new('L', (32, 16), 0).save(mask)
        second = self.client.post(url, json=body)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertNotEqual(second.json()['sourceRev'], first.json()['sourceRev'])
        self.assertEqual(self.client.post(url, json={**body, 'sceneId': scene_id_abs(pan)}).status_code, 409)

    def test_status_reports_queue_state_without_starting_preview_or_reading_source_pixels(self):
        asset=self.manager.asset(self.source);ident=asset['id']
        with patch('backend.services.image_open.build_preview_pixels',side_effect=AssertionError('status must not generate')):
            self.client.app.state.heavy_work.states[self.manager.preview_key(ident,2)]='queued'
            response=self.client.get(f'/api/image-open/assets/{ident}/preview-status?div=2')
            self.assertEqual(response.json(),{'state':'queued'})
            self.assertEqual(self.client.get(f'/api/image-open/assets/{ident}/preview-status?div=3').status_code,400)
            work = self.client.app.state.heavy_work
            work.track_preview(("asset", ident, 2), self.manager.preview_key(ident, 2))
            with patch.object(self.manager, 'metadata', side_effect=AssertionError('progress must not validate disk')):
                response=self.client.get(f'/api/image-open/assets/{ident}/preview-status?div=2&progress_only=true')
                self.assertEqual(response.json(),{'state':'queued'})

    def test_asset_preview_revalidates_bytes_and_still_checks_source_revision(self):
        asset = self.manager.asset(self.source)
        url = f"/api/image-open/assets/{asset['id']}/preview?div=2"
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        headers = {'If-None-Match': first.headers['ETag']}
        with patch('backend.services.image_open._cached_jpeg', side_effect=AssertionError('304 must skip JPG bytes')):
            second = self.client.get(url, headers=headers)
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.content, b'')
        self.assertEqual(json.loads(second.headers['X-SR-Preview-Plan'])['requestedDiv'], 2)
        with self.source.open('ab') as stream:
            stream.write(b'changed')
        self.assertEqual(self.client.get(url, headers=headers).status_code, 409)

    def test_cache_only_preview_never_generates_a_missing_jpg(self):
        asset = self.manager.asset(self.source)
        url = f"/api/image-open/assets/{asset['id']}/preview?div=2"
        with patch('backend.services.image_open.build_preview_pixels', side_effect=AssertionError('cache-only generated pixels')):
            self.assertEqual(self.client.get(url + '&cache_only=true').status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 200)
        with patch('backend.services.image_open.build_preview_pixels', side_effect=AssertionError('cache-only regenerated pixels')):
            self.assertEqual(self.client.get(url + '&cache_only=true').status_code, 200)

    def test_browser_or_unmapped_path_upload_becomes_read_only_cached_jpg(self):
        token=self.ticket();entry=self.select(token,'C:\\Users\\anyone\\image.tif')
        self.assertEqual(entry['state'],'upload')
        data=self.source.read_bytes();split=len(data)//2
        url=f"/api/image-open/tickets/{token}/files/{entry['id']}/chunks"
        self.assertEqual(self.client.put(url+'?offset=0',content=data[:split]).status_code,200)
        self.assertEqual(self.client.put(url+'?offset=0',content=data[split:]).status_code,409)
        self.client.post(f'/api/image-open/tickets/{token}/state',json={'state':'paused'})
        self.assertEqual(self.client.put(url+f'?offset={split}',content=data[split:]).status_code,409)
        self.client.post(f'/api/image-open/tickets/{token}/state',json={'state':'running'})
        response=self.client.put(url+f'?offset={split}',content=data[split:])
        asset=response.json()['files'][0]['asset']
        self.assertTrue(asset['uploaded']);self.assertIsNone(asset['serverPath'])
        self.assertNotIn('sceneId',asset);self.assertNotIn('lqPath',asset)
        preview=self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div=4")
        self.assertEqual(preview.status_code,200,preview.text)
        self.assertEqual(Image.open(io.BytesIO(preview.content)).size,(8,4))

    def test_large_preview_is_bounded_and_same_effective_size_reuses_cache(self):
        with patch('backend.services.image_open.scene_dims',return_value={'W':49474,'H':49454}):
            asset=self.manager.asset(self.source)
        with patch('backend.services.image_open.build_preview_pixels',return_value=np.zeros((4,4),dtype=np.uint8)) as build:
            for div in (1,2):
                response=self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div={div}")
                self.assertEqual(response.status_code,200,response.text)
            # 默认上限 32768 下 div=1 / div=2 都先被画布面积压到同一长边 16387，
            # 所以第二次请求直接命中缓存，只生成一次。
            build.assert_called_once_with(self.source,max_edge=16387)

    def test_wrong_fingerprint_uploads_instead_of_linking_another_file(self):
        token=self.ticket();fp=fingerprint(self.source);fp['samples'][0]=''
        response=self.client.post(f'/api/image-open/tickets/{token}/selection',json={'files':[
            {'path':'W:\\image.tif','name':self.source.name,'size':self.source.stat().st_size,'fingerprint':fp}]})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['files'][0]['state'],'upload')

    def test_zero_length_selection_reports_the_received_size(self):
        token=self.ticket()
        response=self.client.post(f'/api/image-open/tickets/{token}/selection',
                                  json={'files':[{'name':'a.tif','size':0}]})
        self.assertEqual(response.status_code,413)
        self.assertIn('收到 0',response.json()['detail'])

    def test_four_gib_source_is_valid_and_enters_the_upload_path(self):
        """4.55 GB 不是上限问题：默认 8 GiB 上传上限下它应被判为 upload，
        而不是「文件大小无效」。"""
        token=self.ticket()
        response=self.client.post(f'/api/image-open/tickets/{token}/selection',
                                  json={'files':[{'name':'a.tif','size':4885525299}]})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['files'][0]['state'],'upload')

    def test_native_selection_does_not_clear_a_pause_requested_while_dialog_was_open(self):
        token=self.ticket();self.client.post(f'/api/image-open/tickets/{token}/state',json={'state':'paused'})
        self.select(token)
        self.assertEqual(self.client.get(f'/api/image-open/tickets/{token}?brief=true').json()['state'],'paused')

    def test_unicode_path_and_filename_are_preserved(self):
        self.source=self.data/'中文 影像.TIF';Image.new('I;16',(32,16),7).save(self.source)
        entry=self.select(self.ticket(),'X:\\中文 影像.TIF')
        self.assertEqual(entry['state'],'ready');self.assertEqual(entry['asset']['name'],self.source.name)

    def test_windows_unicode_filename_longer_than_linux_leaf_limit_uploads_to_opaque_name(self):
        token=self.ticket();name='影'*200+'.tif';fp=fingerprint(self.source);fp['name']=name
        selected=self.client.post(f'/api/image-open/tickets/{token}/selection',json={'files':[{'name':name,'size':self.source.stat().st_size,'fingerprint':fp}]}).json()['files'][0]
        response=self.client.put(f"/api/image-open/tickets/{token}/files/{selected['id']}/chunks?offset=0",content=self.source.read_bytes())
        asset=response.json()['files'][0]['asset']
        self.assertEqual(asset['name'],name);self.assertEqual(asset['fingerprint']['name'],name)
        self.assertEqual(self.client.get(f"/api/image-open/assets/{asset['id']}/preview").status_code,200)

    def test_expiry_only_removes_owned_inactive_cache(self):
        asset=self.manager.asset(self.source);directory=self.manager.directory(asset['id'])
        other=self.manager.root/('a'*64);other.mkdir();(other/'keep.tif').write_bytes(b'production')
        future=time.time()+self.manager.ttl+1
        with self.manager.protecting(asset['id']):
            self.manager.purge(future);self.assertTrue(directory.exists())
        self.manager.purge(future)
        self.assertFalse(directory.exists());self.assertTrue((other/'keep.tif').exists());self.assertTrue(self.source.exists())

    def test_cancel_and_capabilities_prevent_late_or_cross_ticket_upload(self):
        token=self.ticket();entry=self.select(token)
        other=self.ticket()
        suffix=f"/files/{entry['id']}/chunks?offset=0"
        self.assertEqual(self.client.put('/api/image-open/tickets/'+other+suffix,content=b'x').status_code,409)
        self.client.post(f'/api/image-open/tickets/{token}/state',json={'state':'cancelled'})
        self.assertEqual(self.client.put('/api/image-open/tickets/'+token+suffix,content=b'x').status_code,410)

    def test_source_change_invalidates_cached_preview(self):
        asset=self.manager.asset(self.source)
        self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div=2")
        self.source.write_bytes(self.source.read_bytes()+b'changed')
        self.assertEqual(self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div=2").status_code,409)

    def test_existing_verified_production_jpg_is_reused_without_reading_tiff_pixels(self):
        ensure_preview_jpg(self.source,self.source.with_name('image_preview.jpg'),div=2)
        asset=self.manager.asset(self.source)
        with patch('backend.services.image_open.build_preview_pixels',side_effect=AssertionError('must reuse JPG')):
            response=self.client.get(f"/api/image-open/assets/{asset['id']}/preview?div=2")
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(Image.open(io.BytesIO(response.content)).size,(16,8))

    def test_truncated_preview_is_rebuilt_even_when_its_jpeg_header_is_readable(self):
        asset = self.manager.asset(self.source)
        url = f"/api/image-open/assets/{asset['id']}/preview?div=2"
        production = self.source.with_name('image_preview.jpg')
        variant = Path(ensure_preview_jpg(self.source, production, div=2)['path'])
        original = self.client.get(url)
        self.assertEqual(original.status_code, 200)
        cached = next(self.manager.directory(asset['id']).glob('preview-*.jpg'))

        for path in (cached, production, variant):
            data = path.read_bytes()
            truncated = data[:data.index(b'\xff\xda') + 10]
            with Image.open(io.BytesIO(truncated)) as image:
                self.assertEqual(image.size, (16, 8))
                with self.assertRaises(OSError):
                    image.load()
            path.write_bytes(truncated)

        with patch('backend.services.image_open.build_preview_pixels', wraps=build_preview_pixels) as build:
            for expected_cache in ('generated', 'hit'):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(json.loads(response.headers['X-SR-Preview-Plan'])['cache'], expected_cache)
                with Image.open(io.BytesIO(response.content)) as image:
                    image.load()
                    self.assertEqual(image.size, (16, 8))
            build.assert_called_once()

        rebuilt = ensure_preview_jpg(self.source, production, div=2)
        self.assertEqual(rebuilt['status'], 'generated')
        with Image.open(rebuilt['path']) as image:
            image.load()
            self.assertEqual(image.size, (16, 8))

    def test_unc_requires_explicit_mapping_and_checks_complete_share_boundary(self):
        with patch.dict(os.environ,{'SR_UNC_MAP':f'\\\\host\\share={self.data}'}):
            self.assertEqual(self.select(self.ticket(),'\\\\host\\share\\image.tif')['state'],'ready')
            self.assertEqual(self.select(self.ticket(),'\\\\host\\share2\\image.tif')['state'],'upload')

    def test_cache_disk_scan_does_not_hold_ticket_status_lock(self):
        token=self.ticket();entry=self.select(token);entered=threading.Event();release=threading.Event()
        def slow_usage():
            entered.set();release.wait(3);return 0
        with patch.object(self.manager,'usage',side_effect=slow_usage),ThreadPoolExecutor(2) as pool:
            upload=pool.submit(self.manager.put,token,entry['id'],0,self.source.read_bytes())
            self.assertTrue(entered.wait(1))
            try:self.assertEqual(pool.submit(self.manager.view,token).result(timeout=1)['state'],'running')
            finally:release.set()
            self.assertEqual(upload.result(timeout=3)['files'][0]['state'],'ready')


class CleanupLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_cleanup_failure_does_not_stop_periodic_cleanup(self):
        manager=Mock()
        manager.purge.side_effect=[OSError('temporary filesystem failure'),None]
        sleep=AsyncMock(side_effect=[None,asyncio.CancelledError()])
        with patch('backend.services.image_open.asyncio',SimpleNamespace(sleep=sleep)),self.assertLogs('backend.services.image_open',level='ERROR'):
            with self.assertRaises(asyncio.CancelledError):
                await purge_loop(manager)
        self.assertEqual(manager.purge.call_count,2)


if __name__=='__main__':unittest.main()
