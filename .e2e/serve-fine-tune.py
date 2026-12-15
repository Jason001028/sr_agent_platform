"""Run a disposable Viewer + real 8192² UInt16 BigTIFF on loopback."""
import json
import mimetypes
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np
import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from osgeo import gdal, osr

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from SR_code.variants import repair_sr
from backend.api.app import create_app
from backend.api.paths import scene_id_abs
from backend.services.preview_jpg import source_revision
from backend.tests import allowed_roots_env

EDGE = 8192


def fixture(root):
    scene = root / 'fine-sample'
    debug = scene / 'Debug'
    debug.mkdir(parents=True)
    (scene / 'fine-sample_meta.xml').write_text('<SolarAzimuth/>', encoding='utf-8')
    pan, mask = scene / 'PAN.tif', scene / 'mask.tif'
    driver = gdal.GetDriverByName('GTiff')
    pan_ds = driver.Create(str(pan), EDGE, EDGE, 1, gdal.GDT_UInt16,
                           options=['BIGTIFF=YES', 'BLOCKYSIZE=8'])
    mask_ds = driver.Create(str(mask), EDGE, EDGE, 1, gdal.GDT_Byte,
                            options=['COMPRESS=DEFLATE', 'BLOCKYSIZE=64'])
    pan_ds.SetGeoTransform((375000, .5, 0, 3900000, 0, -.5))
    crs = osr.SpatialReference()
    if crs.ImportFromEPSG(32650):
        osr.SetPROJSearchPaths([os.path.relpath(Path(gdal.__file__).parent / 'data' / 'proj')])
    assert crs.ImportFromEPSG(32650) == 0
    pan_ds.SetProjection(crs.ExportToWkt())
    pan_band, mask_band = pan_ds.GetRasterBand(1), mask_ds.GetRasterBand(1)
    pan_band.SetNoDataValue(0)
    x = np.arange(EDGE, dtype=np.float32)[None, :] - EDGE / 2
    rng = np.random.default_rng(87)
    for top in range(0, EDGE, 256):
        y = np.arange(top, top + 256, dtype=np.float32)[:, None] - EDGE / 2
        bank = x + .56 * y + 95 * np.sin(y / 114) + 24 * np.cos((x + y) / 32)
        ripple = np.sin(x / 31 + np.sin(y / 58) * 2.4) + np.sin(y / 150 + x / 83)
        terrain = 2150 + 340 * ripple + 210 * np.sin((y + x) / 13)
        water = 820 + 90 * np.sin((x - y) / 170) + 50 * np.cos(y / 24)
        dn = np.clip(np.where(bank > 0, terrain, water)
                     + rng.normal(0, 25, size=(256, EDGE)), 1, 65535).astype(np.uint16)
        selection = ((x - 105) / 330) ** 2 + ((y + 10) / 215) ** 2 < 1
        pan_band.WriteArray(dn, 0, top)
        mask_band.WriteArray(selection.astype(np.uint8) * 255, 0, top)
    if '--batch' in sys.argv:
        from scripts.bench_block_tuning import scene as stripe
        cases = [(120, 'combo'), (-60, 'sharp'), (240, ''), (-120, 'low'), (0, ''), (30, 'blur')]
        for i in range(16):
            delta, kind = cases[i % 6]
            sample, _ = stripe(delta, kind=kind)
            pixels = sample[0]
            if kind == 'sharp':
                core = pixels[96:192, 96:672]
                core[:] = np.rint(core.mean() + 1.2*(core-core.mean()))
            pan_band.WriteArray(pixels, 2560 + 768*(i % 4), 3520 + 288*(i // 4))
    if '--band' in sys.argv:
        y, x = np.indices((480, 960))
        water = np.rint(1024+15*np.sin(.14*x+.09*y)+rng.normal(0, 3, x.shape)).astype('uint16')
        water[222:225, 260:700] -= 120
        water[262:264, 300:680] += 120
        pan_band.WriteArray(water, 3616, 3856)
    if '--score' in sys.argv:
        y, x = np.indices((288, 768))
        for i in range(3):
            waves = 9*np.sin(.49*x+.21*y)+6*np.cos(.85*x-.37*y)+3*np.cos(.12*x+.02*y)
            pixels = np.rint(1000+waves+rng.normal(0, 3, x.shape)).astype('uint16')
            if i == 2:
                pixels[x > 340 + y*.25] += 170
            pixels[96:192,96:672] += 55
            if i == 1:
                pixels[190:192,160:240] -= 55
                if '--restore' in sys.argv:
                    pixels[130:157,330:374] -= 55
                    pixels[112:162,640:672] -= 55
                    pixels[140:145,350:353] += 120
            pan_band.WriteArray(pixels, 2560+768*i, 3520)
    if '--block' in sys.argv:
        from scripts.bench_block_tuning import scene as stripe
        sample, _ = stripe(240)
        pan_band.WriteArray(sample[0], EDGE//2-384, EDGE//2-144)
    pan_band = mask_band = pan_ds = mask_ds = None
    config = root / 'fixture.xml'
    config.write_text(f'<x><DatarootLQ>{scene}</DatarootLQ><RepairMode>{repair_sr.MODE}</RepairMode>'
                      f'<MaskPath>{mask}</MaskPath></x>', encoding='utf-8')
    repair_sr.receipt_path(config).write_text(json.dumps({
        'mode': repair_sr.MODE, 'output': str(pan), 'output_signature': repair_sr.signature(pan),
        'publication_mask': {'path': str(mask), 'identity': repair_sr.pan_identity(mask)},
    }), encoding='utf-8')
    return scene, pan, config


with TemporaryDirectory(prefix='sr-fine-tune-') as folder:
    root = Path(folder)
    os.environ.update(allowed_roots_env(root))
    os.environ.update(SR_AGENT_DB=str(root / 'app.db'), SR_LLM_MOCK='1', SR_BATCH_WORKER_ENABLED='0',
                      SR_GOAL_WORKER_ENABLED='0', SR_SLURM_FAKE='1', SR_QUEUE_POLL_SEC='60')
    scene, pan, config = fixture(root)
    app = create_app()
    app.state.store.put_sr_task('fine-fixture', {'lq_path': str(scene)}, status='COMPLETED', config_xml=str(config))
    dist = Path(__file__).resolve().parents[1] / 'frontend' / 'dist'

    @app.get('/e2e/fine-source')
    def image():
        return {'name': 'PAN', 'W': EDGE, 'H': EDGE, 'sceneId': scene_id_abs(pan),
                'lqPath': str(scene), 'sceneDir': str(scene), 'srcRev': source_revision(pan)}

    @app.get('/viewer')
    def viewer():
        return FileResponse(dist / 'index.html')

    mimetypes.add_type('text/css', '.css')
    app.mount('/', StaticFiles(directory=dist))
    uvicorn.run(app, host='127.0.0.1', port=8796)
