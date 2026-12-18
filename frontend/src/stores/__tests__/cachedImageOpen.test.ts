// @vitest-environment jsdom
import { beforeEach, afterEach, it, expect, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { getActivePinia } from 'pinia';
import DecodeOverlay from '../../components/DecodeOverlay.vue';
import ImagePickerDialog from '../../components/ImagePickerDialog.vue';
vi.mock('../../router/index.js',()=>({default:{}}));
vi.mock('../../lib/api.js',async original=>({...await original<typeof import('../../lib/api.js')>(),apiResolveScene:vi.fn(),fetchSceneJpg:vi.fn(),ensureScenePreviewReady:vi.fn()}));
vi.mock('../../lib/imageOpen',async original=>({...await original<typeof import('../../lib/imageOpen')>(),createPreviewAsset:vi.fn(),uploadPreviewFile:vi.fn(),fetchPreviewAsset:vi.fn(),waitPicker:vi.fn()}));
vi.mock('../../lib/fineTune', async original => ({ ...await original<typeof import('../../lib/fineTune')>(), writeFineTune: vi.fn(), prepareStagedBlocks: vi.fn() }));
vi.mock('../../lib/local_preview',async original=>({...await original<typeof import('../../lib/local_preview')>(),sourceFingerprint:vi.fn().mockResolvedValue({name:'a.tif',size:3,samples:['','','']})}));
vi.mock('../../lib/localDecodeWorker',()=>({decodeLocalFile:vi.fn()}));
import { createPreviewAsset, uploadPreviewFile, fetchPreviewAsset, ImageOpenError, waitPicker } from '../../lib/imageOpen';
import { writeFineTune, prepareStagedBlocks, type StagedBlock } from '../../lib/fineTune';
import type { PreviewAsset } from '../../lib/imageOpen';
import { apiResolveScene,fetchSceneJpg,ensureScenePreviewReady } from '../../lib/api';
import type { SceneResolveResult } from '../../lib/api';
import { decodeLocalFile } from '../../lib/localDecodeWorker';
import { browserKit } from '../../lib/browserKit';
import { sourceFingerprint } from '../../lib/local_preview';
import { useViewerStore } from '../viewer';
import { useQcListStore } from '../qclist';
import { useScenesStore } from '../scenes';
import { jpegPlans } from '../../lib/previewPlan';
import type { TileSource } from '../../lib/tileSource';
const asset=():PreviewAsset=>({id:'a'.repeat(64),name:'a.tif',W:64,H:32,size:3,uploaded:true,serverPath:null,sourceRev:'rev',fingerprint:{name:'a.tif',size:3,samples:['','','']}});
beforeEach(()=>{
  vi.clearAllMocks();localStorage.clear();sessionStorage.clear();setActivePinia(createPinia());
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 404 })));
  vi.mocked(sourceFingerprint).mockResolvedValue({name:'a.tif',size:3,samples:['','','']});
  vi.stubGlobal('createImageBitmap',vi.fn().mockResolvedValue({width:4,height:2,close(){}}));
  vi.stubGlobal('ImageData',class{constructor(public data:unknown,public width:number,public height:number){}});
  vi.spyOn(browserKit,'createCanvas').mockImplementation((width,height)=>({width,height,getContext:()=>({drawImage(){},putImageData(){},getImageData:()=>({data:new Uint8ClampedArray(width*height*4)})})} as never));
  vi.mocked(apiResolveScene).mockRejectedValue(new Error('not a scene'));
  vi.mocked(uploadPreviewFile).mockResolvedValue(asset());vi.mocked(createPreviewAsset).mockResolvedValue(asset());
  vi.mocked(fetchPreviewAsset).mockResolvedValue({blob:new Blob(['jpeg']),width:4,height:2});
});
afterEach(()=>{useViewerStore().stopImageLoad();useViewerStore().clearRecs();vi.restoreAllMocks();vi.unstubAllGlobals();});
it('restores grouped cards and favorites while loading only the previously active image', async () => {
  const beforeReload = useViewerStore();
  await beforeReload.restoreWorkspace();
  const base = { W: 64, H: 32, sceneDir: '/scenes/gf', lqPath: '/scenes/gf' };
  function insert(sceneId: string, name: string, stageKind: 'input' | 'nosr') {
    return beforeReload.insertSceneCard({ ...base, sceneId, name, stageKind }, {
      ...base, id: sceneId, name, size_bytes: 3, rel: null, lq_path: base.lqPath, jpgUrl: null, hasPreview: false,
      fake: false, satellite: null, sensor: null, date: null,
    });
  }
  const pan = insert('pan', 'PAN.tif', 'input');
  insert('ori', 'PAN_ori.tif', 'nosr');
  beforeReload.recs[0].fav = true;
  await beforeReload.activate(pan);
  await nextTick();
  vi.clearAllMocks();

  setActivePinia(createPinia());
  const afterReload = useViewerStore();
  await afterReload.restoreWorkspace();
  expect(afterReload.recs.map(({ sceneId, sceneDir, fav }) => ({ sceneId, sceneDir, fav }))).toEqual([
    { sceneId: 'pan', sceneDir: base.sceneDir, fav: true },
    { sceneId: 'ori', sceneDir: base.sceneDir, fav: undefined },
  ]);
  expect(afterReload.activeRec?.sceneId).toBe('pan');
  expect(afterReload.recs[1].thumb).toBeNull();
  expect(createPreviewAsset).toHaveBeenCalledTimes(1);
  expect(vi.mocked(createPreviewAsset).mock.calls[0][0]).toEqual({ sceneId: 'pan' });
});
it('keeps a launched native picker alive after its dialog component unmounts', async () => {
  const store = useViewerStore();
  let finish!: () => Promise<void>;
  vi.mocked(waitPicker).mockImplementation((_token, _control, _progress, ready) => new Promise(resolve => {
    finish = async () => { await ready(asset()); resolve(); };
  }));
  const root = document.createElement('div');
  const app = createApp(ImagePickerDialog).use(getActivePinia()!);
  app.mount(root);
  const pending = store.completeNativePicker('opened-token');
  const control = vi.mocked(waitPicker).mock.calls[0][1];
  app.unmount();
  expect(store.nativePicker.pending).toBe(true);
  expect(control.signal.aborted).toBe(false);
  await finish();
  await pending;
  expect(store.nativePicker.pending).toBe(false);
  expect(store.recs.some(rec => rec.previewAsset?.id === asset().id)).toBe(true);
});

it('stages by revision and writes all pending blocks once, retaining them on failure', async () => {
  const store = useViewerStore();
  store.recs.push({ id: 81, sceneId: 'pan', srcRev: 'v1', previewOnly: true } as never);
  store.activeId = 81;
  const entry = (x: number): StagedBlock => ({
    scene_id: 'pan', revision: 'v1', region: [x,0,5,5], block: { center: [x,0], polygon: [] },
    neighbors: [], params: { brightness: 1, sharpness: 0, contrast: 0 }, regions: [], smart: false, confirm: false,
  });
  store.stageBlock(entry(0));
  store.stageBlock(entry(0));
  expect(store.stageBlock(entry(2))).toContain('重叠');
  store.stageBlock(entry(10));
  expect(store.activeBlocks.map(item => item.region[0])).toEqual([10,0]);
  expect(writeFineTune).not.toHaveBeenCalled();
  vi.mocked(prepareStagedBlocks).mockRejectedValueOnce(new Error('expired'));
  expect(await store.applyStagedBlocks()).toBe(false);
  expect(store.activeBlocks).toHaveLength(2);
  const blocks = store.activeBlocks.map((item,i) => ({ ...item.block, ...item.params, block_id: String(i), edge_compensation: false, candidate: undefined }));
  vi.mocked(prepareStagedBlocks).mockResolvedValueOnce({ token: 'fresh', blocks });
  vi.mocked(writeFineTune).mockResolvedValueOnce({ token: 'latest', scene_id: 'pan', revision: 'new', undo_available: true, version: 'v', changed: 2 });
  expect(await store.applyStagedBlocks()).toBe(true);
  expect(writeFineTune).toHaveBeenCalledExactlyOnceWith('fresh', undefined, blocks);
  expect(store.activeBlocks).toHaveLength(0);
});

it('keeps the committed micro-adjustment receipt with no viewer canvas attached', async () => {
  const store = useViewerStore();
  let finish!: (result: Awaited<ReturnType<typeof writeFineTune>>) => void;
  vi.mocked(writeFineTune).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  store.setCanvasAttached(true);
  const pending = store.publishFineTune(81, 'current');
  store.setCanvasAttached(false);
  expect(store.fineTunePublication.busy).toBe(true);
  const result = { token: 'latest', scene_id: 'pan', revision: 'new', undo_available: true, version: 'v', changed: 1 };
  finish(result);
  expect(await pending).toBe(true);
  expect(store.lastFineTunePublication).toEqual({ id: 81, revision: result });
  expect(store.fineTunePublication.busy).toBe(false);
});
it('opens an unassociated local TIFF through server JPG instead of local sparse decoding',async()=>{
  const store=useViewerStore();store.addFiles(new File(['raw'],'a.tif'));
  await vi.waitFor(()=>expect(store.recs[0]?.route).toBe('jpg'));
  expect(uploadPreviewFile).toHaveBeenCalledOnce();expect(decodeLocalFile).not.toHaveBeenCalled();
  expect(store.recs[0].sceneId).toBeNull();expect(store.recs[0].lqPath).toBeNull();expect(store.recs[0].previewOnly).toBe(true);
  expect(store.recs[0].previewAsset?.id).toBe(asset().id);
});
it('native picker assets support cache-based tier changes without a scene identity',async()=>{
  const store=useViewerStore();await store.openPreviewAsset(asset());
  const rec=store.recs[0];expect(rec.sceneId).toBeNull();expect(rec.previewOnly).toBe(true);
  const div=store.previewDiv===2?4:2;store.setPreviewDiv(div);
  await vi.waitFor(()=>expect(rec.detailDiv).toBe(div));
  expect(fetchPreviewAsset).toHaveBeenLastCalledWith(expect.anything(),div,expect.any(AbortSignal));
  expect(uploadPreviewFile).not.toHaveBeenCalled();expect(decodeLocalFile).not.toHaveBeenCalled();
});

it('shows a ready SR product in click comparison before reloading its selected preview tier on revisit', async () => {
  const store = useViewerStore();
  store.setCanvasAttached(true);
  store.setPreviewDiv(4);
  const product = { ...asset(), name: 'PAN_sr.tif', uploaded: false, serverPath: '/scene/PAN_sr.tif' };
  const meta = { name: product.name, W: product.W, H: product.H, sceneId: 'sr', lqPath: null,
    sceneDir: '/scene', stageKind: 'product' as const, srcRev: product.sourceRev };
  const row = { id: meta.sceneId, name: meta.name, W: meta.W, H: meta.H, srcRev: meta.srcRev, previewDiv: 2 } as import('../../lib/scene').SceneRow;
  vi.mocked(createPreviewAsset).mockResolvedValue(product);
  const id = store.insertSceneCard(meta, row);
  await store.activate(id);
  expect(store.activeRec?.previewAsset?.id).toBe(product.id);
  const input = { ...meta, name: 'PAN', sceneId: 'pan', stageKind: 'input' as const, lqPath: '/scene' };
  await store.openSceneJpg(input, new Blob(['pan jpg']));
  const inputId = store.activeId!;
  store.setCompareMode('click');
  vi.mocked(fetchPreviewAsset).mockClear();

  expect(await store.displayImageRefresh(id, meta, row, async () => new Blob(['ready jpg']), () => true)).toBe(true);
  expect(store.activeRec?.detailDiv).toBe(2);
  expect(fetchPreviewAsset).not.toHaveBeenCalled();

  await store.activate(inputId);
  await store.activate(id);
  expect(store.activeRec?.detailDiv).toBe(4);
  expect(fetchPreviewAsset).toHaveBeenCalledWith(product, 4, expect.any(AbortSignal));
});

it('uses the selected ROI to anchor original-mask tuning without limiting it to that ROI', async () => {
  const store = useViewerStore();
  store.setCanvasSize(640, 480);
  await store.openSceneJpg({ name: 'PAN', W: 64, H: 32, sceneId: 'pan', srcRev: 'rev', lqPath: null }, new Blob(['jpeg']));
  store.activeRec!.maskRois = [[[0, 0], [2, 0], [0, 1]]];
  store.selectRoi(0);
  expect(store.fineTuneTarget()?.polygon).toEqual([[0, 0], [42, 0], [0, 31]]);
  expect(store.fineTuneMaskTarget()).toEqual({
    id: store.activeId, scene_id: 'pan', revision: 'rev', center: [21, 16],
  });
  store.clearRoiSel();
  store.view = { scale: 1, ox: -1000, oy: -1000 };
  expect(store.fineTuneTarget()).toBeNull();
  expect(store.fineTuneMaskTarget()?.center).toEqual([32, 16]);
});

it('targets the nearest visible drawn mask for compression repair without requiring a disk mask', async () => {
  const store = useViewerStore();
  store.setCanvasSize(640, 480);
  await store.openSceneJpg({ name: 'PAN', W: 64, H: 32, sceneId: 'pan', srcRev: 'rev', lqPath: null }, new Blob(['jpeg']));
  expect(store.compressionBlockSelection().target).toBeUndefined();
  expect(store.compressionBlockSelection([[28, 12, 9, 9]]).target?.polygon).toEqual([[28, 12], [36, 12], [36, 20], [28, 20]]);
  store.activeRec!.maskRois = [[[0, 0], [.5, 0], [0, .5]], [[1, 0], [2, 0], [2, 1], [1, 1]]];
  store.selectRoi(0);
  expect(store.compressionBlockSelection().target).toMatchObject({
    id: store.activeId, scene_id: 'pan', revision: 'rev', compression_block: true,
    polygon: [[21, 0], [42, 0], [42, 31], [21, 31]],
  });
  store.view = { scale: 1, ox: -1000, oy: -1000 };
  expect(store.compressionBlockSelection().target).toBeUndefined();
});

it('opens compression repair for a large hand-drawn mask on a linked GF07 PAN', async () => {
  const store = useViewerStore();
  store.setCanvasSize(640, 480);
  await store.openSceneJpg({ name: 'PAN.tif', W: 30000, H: 15000, sceneId: 'gf07-pan',
    srcRev: 'rev', lqPath: '/scenes/GF07B04_fixture', stageKind: 'input' }, new Blob(['control JPEG']));
  const rec = store.activeRec!;
  rec.maskRois = [[[1, 0], [2, 0], [2, 1], [1, 1]]];
  const { target } = store.compressionBlockSelection();
  expect(target).toMatchObject({ scene_id: 'gf07-pan', revision: 'rev', compression_block: true });
  expect(target!.polygon![1][0] - target!.polygon![0][0]).toBeGreaterThan(1280);
  expect(target!.center[0]).toBeGreaterThanOrEqual(target!.polygon![0][0]);
  rec.srcRev = null;
  expect(store.compressionBlockSelection()).toEqual({ reason: '请关联服务端可修复的 PAN 原图' });
});

it('opens a verified new PAN without JPEG and keeps the matching native tile source', async () => {
  const store = useViewerStore();
  store.setCanvasAttached(true);
  store.setCanvasSize(640, 480);
  const before = { name: 'PAN', W: 64, H: 32, sceneId: 'pan', sceneDir: '/scene', lqPath: '/scene', srcRev: 'old' };
  await store.openSceneJpg(before, new Blob(['old jpg']));
  const id = store.activeId!;
  const meta = { ...before, srcRev: 'new' };
  const row = { id: 'pan', name: 'PAN', W: 64, H: 32, srcRev: 'new', previewDiv: null } as import('../../lib/scene').SceneRow;
  const assetInfo = { ...asset(), sourceRev: 'new' };
  vi.mocked(createPreviewAsset).mockResolvedValue(assetInfo);
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    if (input.includes('/tiles?')) return Response.json({ width: 64, height: 32, tileSize: 512, maxLevel: 2,
      band: 1, band_count: 1, sourceVersion: 'new', rasterVersion: 'raster-new', stretchVersion: 'tone',
      displayProfiles: true, layout: 'strip', overviews: [] });
    if (input.includes('/tiles/0/0/0?')) return new Response('png', { headers: { 'Content-Type': 'image/png',
      'X-SR-Tile': JSON.stringify({ rasterVersion: 'raster-new', sourceWidth: 64, sourceHeight: 32,
        width: 64, height: 32, displayKey: 'equal', stretchVersion: 'tone' }) } });
    return new Response(null, { status: 404 });
  }));
  // No preview JPEG exists: the background upgrade probe must leave the
  // native tile overview in place.
  vi.mocked(fetchPreviewAsset).mockRejectedValue(new ImageOpenError('该档位尚无已生成的预览', 404));
  expect(await store.displayImageRefresh(id, meta, row, undefined, () => true)).toBe(true);
  expect(store.recs).toHaveLength(1);
  expect(store.activeRec?.tileSource?.info.sourceVersion).toBe('new');
  expect(store.activeRec?.tileOverviewKey).toBe(store.activeRec?.tileSource?.key);
  expect(store.activeRec?.previewPlan?.mode).toBe('tiles');
  expect(createPreviewAsset).toHaveBeenLastCalledWith({ sceneId: 'pan', expectedSourceRev: 'new' });
  const pan = store.activeRec!;
  pan.lqPath = null;
  expect(store.fineTuneTarget()?.revision).toBe('new');
  const next = { ...row, srcRev: 'next' };
  vi.mocked(createPreviewAsset).mockResolvedValue({ ...assetInfo, sourceRev: 'next' });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 404 })));
  await expect(store.displayImageRefresh(id, { ...meta, srcRev: 'next' }, next,
    async () => new Blob(['newer jpg']), () => true)).rejects.toThrow('原生瓦片尚不可读');
  expect(pan.srcRev).toBe('new');
  expect(pan.tileSource?.info.sourceVersion).toBe('new');
});

it('appends daily cards once, keeps the list after removal and prevents TXT writes', async () => {
  const viewer = useViewerStore();
  const qc = useQcListStore();
  qc.setTarget('old.txt');
  const name = 'JL1KF02B02_PMS03_20261128124514_200556275_101_0025_001_L1';
  const dir = '/scenes/' + name + '_PAN';
  const resolve = vi.spyOn(useScenesStore(), 'resolveByName').mockResolvedValue({
    row: { id: 'scene', name, W: 4, H: 2, lq_path: dir },
    resolved: { dir, kind: 'input', suffix: '' },
  } as SceneResolveResult);
  const rows = [{name, desc:'产品存在伪影 (问题类型:产品存在水面伪影 行列号:20930,6300 影像类型:PAN)', owner:'QC', document_status:'修复通过'}];
  const clear = vi.spyOn(viewer, 'clearRecs');
  await qc.importDaily('2026-12-16', rows);
  expect(qc.rowForScene(dir)?.row).toBe(20930);
  expect(qc.targetPath).toBe('');
  qc.setTarget('another.txt');
  expect(await qc.syncToTarget()).toBe(false);
  expect(viewer.recs.length).toBeGreaterThan(0);
  await qc.importDaily('2026-12-16', rows);
  expect(resolve).toHaveBeenCalledTimes(1);
  expect(clear).not.toHaveBeenCalled();
  viewer.removeRec(viewer.recs[0].id);
  expect(qc.loaded).toBe(true);
  setActivePinia(createPinia());
  expect(useQcListStore().daily).toBe(true);
});

it.each([false, true])('opens a newer binary mask after a source conflict (discovered: %s)', async discovered => {
  const source = { ...asset(), name: 'PAN_mask.tif', W: 4, H: 2 };
  const name = 'JXGF07D03_PMS_20260622052600_200516571_101_0020_001_L1';
  vi.mocked(createPreviewAsset).mockRejectedValueOnce(new ImageOpenError('源文件在读取期间变化', 409))
    .mockResolvedValue(source);
  vi.spyOn(useScenesStore(), 'resolveByName').mockResolvedValue({ row: { id: 'scene', name, W: 4, H: 2, lq_path: '/scene' },
    resolved: { dir: '/scene', kind: 'input', suffix: '', mask_path: '/scene/PAN_mask.tif' } } as SceneResolveResult);
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes('/siblings?includeMask=true')) return Response.json({ items: [], lqPath: '/scene',
      mask: { id: 'scene-mask', name: source.name, exists: true, kind: 'product', W: 4, H: 2, srcRev: 'previous' } });
    if (url.includes('/tiles?')) return Response.json({ width: 4, height: 2, tileSize: 512, maxLevel: 2,
      band: 1, band_count: 1, sourceVersion: 'rev', rasterVersion: 'raster', stretchVersion: 'tone', displayProfiles: true,
      layout: 'strip', overviews: [] });
    if (url.includes('/tiles/0/0/0?')) return new Response('png', { headers: { 'Content-Type': 'image/png',
      'X-SR-Tile': JSON.stringify({ rasterVersion: 'raster', sourceWidth: 4, sourceHeight: 2,
        width: 4, height: 2, displayKey: 'binary', stretchVersion: 'tone' }) } });
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', fetcher);
  const store = useViewerStore();
  const qc = useQcListStore();
  expect(qc.importText('qc.txt', `${name},\t产品存在伪影 (问题类型:产品存在伪影 行列号:1,1 影像类型:PAN )\tQC`, 'utf-8')).toBe(true);
  await qc.bakeAll();
  expect(store.recs).toHaveLength(2);
  expect(store.recs[1]).toMatchObject({ name: source.name, stageLabel: '掩码', previewOnly: true, thumb: null });
  const id = store.recs[1].id;
  store.recs[1].discoveredTiff = discovered;
  await store.activate(id);
  expect(store.activeRec).toMatchObject({ previewOnly: true, lqPath: null, tileDisplay: 'binary' });
  expect(store.activeRec?.card?.row.srcRev).toBe('rev');
  expect(store.activeRec?.card?.meta.srcRev).toBe('rev');
  expect(createPreviewAsset).toHaveBeenCalledTimes(2);
  expect(createPreviewAsset).toHaveBeenLastCalledWith({ sceneId: 'scene-mask', followMaskRevision: true }, expect.any(AbortSignal));
  expect(store.activeRec?.tileSource?.display).toBe('binary');
  expect(fetcher.mock.calls.some(([url]) => url.includes('display=binary'))).toBe(true);
  expect(fetchPreviewAsset).not.toHaveBeenCalled();
  store.setStretch('log');
  expect(store.activeRec?.tileDisplay).toBe('binary');
});
it.each(['strip', undefined])('uses the selected bounded JPEG overview for a large TIFF (layout: %s)', async layout => {
  const source = { ...asset(), name: 'PAN.tif', W: 49481, H: 32 };
  const fetcher = vi.fn((_url: string) => Promise.resolve(Response.json({ width: source.W, height: source.H, layout,
    tileSize: 512, band_count: 1, band: 1, sourceVersion: 'rev', rasterVersion: 'raster',
    displayProfiles: true, cacheOnlyPreview: true })));
  vi.stubGlobal('fetch', fetcher);
  vi.mocked(fetchPreviewAsset).mockResolvedValue({ blob: new Blob(['jpeg'], { type: 'image/jpeg' }), width: 3093, height: 2 });
  vi.mocked(createImageBitmap).mockResolvedValue({ width: 3093, height: 2, close() {} });
  const store = useViewerStore();
  store.setPreviewDiv(1);
  await store.openPreviewAsset(source);
  expect(store.previewDiv).toBe(1);
  expect(store.activeRec?.tileSource).toBeTruthy();
  expect(fetchPreviewAsset).toHaveBeenCalledTimes(1);
  if (layout === 'strip') {
    expect(fetchPreviewAsset).toHaveBeenCalledWith(source, 1, expect.any(AbortSignal), undefined, true);
    expect(fetcher.mock.calls.some(([url]) => /\/tiles\/\d+\//.test(url))).toBe(false);
  } else {
    expect(fetchPreviewAsset).toHaveBeenCalledWith(source, 16, expect.any(AbortSignal));
  }
  expect(store.activeRec?.thumb?.width).toBe(3093);
  expect(store.activeRec?.detailDiv).toBe(16);
  expect(store.activeRec?.layout).toContain('整图概览档位 1/16');
  expect(store.activeRec?.layout).toContain('实际约 1/16');
});
it('answers a cold preview cache with the coarser JPG instead of a whole-image tile', async () => {
  const W = 61_440, H = 59_360;
  const source = { ...asset(), name: 'PAN.tif', W, H };
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes('/tiles?')) return Response.json({ width: W, height: H, tileSize: 512, maxLevel: 16,
      band: 1, band_count: 1, sourceVersion: 'rev', rasterVersion: 'raster', stretchVersion: 'tone',
      displayProfiles: true, layout: 'strip', overviews: [], cacheOnlyPreview: true });
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', fetcher);
  let release!: () => void;
  const generated = new Promise<void>(resolve => { release = resolve; });
  vi.mocked(fetchPreviewAsset).mockImplementation(async (_asset, div, _signal, _phase, cacheOnly) => {
    if (cacheOnly) throw new ImageOpenError('该档位尚无已生成的预览', 404);
    await generated;
    const width = div === 32 ? 1920 : 3840;
    const height = Math.round(width * H / W);
    const blob = new Blob(['jpeg'], { type: 'image/jpeg' });
    jpegPlans.set(blob, {
      source: { width: W, height: H, identity: 'pan', version: 'rev', serverWindowRead: false, localFile: false },
      requestedDiv: div, width, height, scaleX: width / W, scaleY: height / H,
      pixels: width * height, decodedBytes: width * height * 4, dnBytes: width * height * 4,
      mode: 'whole-jpeg', limits: [],
    });
    return { blob, width, height };
  });
  const store = useViewerStore();
  const opening = store.openPreviewAsset(source);
  // Probe the baked tier first, then its coarser neighbour, both cache-only.
  await vi.waitFor(() => expect(fetchPreviewAsset)
    .toHaveBeenCalledWith(source, 16, expect.any(AbortSignal), undefined, true));
  await vi.waitFor(() => expect(fetchPreviewAsset)
    .toHaveBeenCalledWith(source, 32, expect.any(AbortSignal), undefined, true));
  // Cold cache: generate 1/32 rather than sampling a 1/1024 whole-image tile.
  await vi.waitFor(() => expect(fetchPreviewAsset)
    .toHaveBeenCalledWith(source, 32, expect.any(AbortSignal), undefined));
  expect(fetcher.mock.calls.some(([url]) => /\/tiles\/\d+\//.test(url))).toBe(false);

  release();
  await opening;
  const rec = store.activeRec!;
  expect(rec.previewPlan?.mode).toBe('whole-jpeg');
  expect(rec.tileOverviewKey).toBeUndefined();
  // The 1/32 JPG is only the first frame: it still upgrades to the baked tier.
  await vi.waitFor(() => expect(rec.layout).toContain('概览 1/16'));
  expect(fetchPreviewAsset).toHaveBeenLastCalledWith(source, 16, expect.any(AbortSignal));
  expect(rec.detailDiv).toBe(32);
  expect(rec.layout).not.toContain('1/1024');
});

it('reopening a Tile scene replaces the source revision without replacing its card or view', async () => {
  const store = useViewerStore();
  store.setCanvasSize(800, 600);
  const open = async (version: string) => {
    const next = { ...asset(), id: version.repeat(64), sourceRev: version };
    const source = { asset: next, key: version, info: {
      width: next.W, height: next.H, sourceVersion: version, rasterVersion: version,
      band: 1, band_count: 1, tileSize: 512, maxLevel: 6,
    } } as TileSource;
    const blob = new Blob(['jpeg']);
    await store.openSceneJpg({ sceneId: 'scene', name: next.name, lqPath: '/scene', W: next.W, H: next.H,
      srcRev: version }, blob, undefined, 'user', undefined, { source, blob, div: store.previewDiv });
  };
  await open('a');
  store.onPan(12, 18);
  const rec = store.activeRec, view = { ...store.view };
  await open('b');
  expect(store.recs).toHaveLength(1);
  expect(store.activeRec).toBe(rec);
  expect(rec?.tileSource?.key).toBe('b');
  expect(rec?.srcRev).toBe('b');
  expect(store.view).toEqual(view);
});
it('reuses decoded pixels for collapsed tiers and keeps masks in source coordinates across other tiers', async () => {
  const original = { ...asset(), W: 64, H: 32 };
  vi.mocked(fetchPreviewAsset).mockImplementation(async (_asset, div) => {
    const blob = new Blob(['jpeg']);
    const [width, height] = div <= 2 ? [8, 5] : [4, 2];
    const pixels = width * height;
    jpegPlans.set(blob, {
      source: { width: 64, height: 32, identity: original.id, version: 'rev', serverWindowRead: true, localFile: false },
      artifactId: String(width), mode: 'whole-jpeg', limits: ['area'], requestedDiv: div,
      width, height, scaleX: width / 64, scaleY: height / 32, pixels, decodedBytes: pixels * 4,
    });
    return { blob, width, height };
  });
  vi.mocked(createImageBitmap).mockImplementation(async (blob) => {
    const { width, height } = jpegPlans.get(blob as Blob)!;
    return { width, height, close() {} } as ImageBitmap;
  });
  const store = useViewerStore();
  store.setPreviewDiv(1);
  await store.openPreviewAsset(original);
  const rec = store.recs[0];
  store.addMaskPolygon(rec.id, [[1.25, 1.75], [6.5, 1.75], [6.5, 3.25]]);
  const mask = store.buildMaskJson();
  const thumb = rec.thumb;
  store.setPreviewDiv(2);
  await vi.waitFor(() => expect(rec.detailDiv).toBe(2));
  expect(rec.previewPlan?.requestedDiv).toBe(2);
  expect(rec.thumb).toBe(thumb);
  expect(createImageBitmap).toHaveBeenCalledOnce();
  for (const div of [4, 1, 4, 2]) {
    store.setPreviewDiv(div);
    await vi.waitFor(() => expect(rec.detailDiv).toBe(div));
    expect(store.buildMaskJson()).toEqual(mask);
  }
  store.undoRoi();
  expect(store.getRois()).toHaveLength(0);
  store.redoRoi();
  expect(store.buildMaskJson()).toEqual(mask);
});
it('oversized linked sources still get bounded server JPG and preserve scene authority',async()=>{
  const large={...asset(),W:49474,H:49454,uploaded:false,serverPath:'/DiskArray/scene/a.tif'};
  vi.mocked(createPreviewAsset).mockResolvedValue(large);
  vi.mocked(apiResolveScene).mockResolvedValue({row:{id:'source',W:large.W,H:large.H,srcRev:'rev'},resolved:{dir:'/DiskArray/scene',sr_capable:true,preview_only:false,kind:'input'}} as SceneResolveResult);
  const store=useViewerStore();store.setPreviewDiv(2);store.addFiles(new File(['raw'],'a.tif'));
  await vi.waitFor(()=>expect(store.recs[0]?.route).toBe('jpg'));
  expect(store.recs[0].lqPath).toBe('/DiskArray/scene');expect(store.recs[0].sceneId).toBe('source');
  expect(uploadPreviewFile).not.toHaveBeenCalled();expect(decodeLocalFile).not.toHaveBeenCalled();
});
it('stopping a browser-image upload does not resurrect a local fallback image',async()=>{
  vi.mocked(uploadPreviewFile).mockImplementation((_file,control)=>control.wait(new Promise(()=>{})));
  const store=useViewerStore();store.addFiles(new File(['jpg'],'a.jpg'));
  await vi.waitFor(()=>expect(uploadPreviewFile).toHaveBeenCalled());store.stopImageLoad();
  await vi.waitFor(()=>expect(store.imageLoad.active).toBe(false));
  expect(store.recs).toHaveLength(1);expect(store.recs[0].thumb).toBeNull();expect(createImageBitmap).not.toHaveBeenCalled();
});

it('slow optional association never delays either JPG and grants authority only after source verification',async()=>{
  let complete!:(value:SceneResolveResult)=>void;
  vi.mocked(apiResolveScene).mockImplementationOnce(()=>new Promise(resolve=>{complete=resolve;}))
    .mockImplementationOnce(()=>new Promise(()=>{}));
  const store=useViewerStore();
  const direct={...asset(),uploaded:false,serverPath:'/DiskArray/scene/a.tif'};
  await store.openPreviewAsset(direct);
  expect(store.imageLoad.active).toBe(false);
  const first=store.recs[0];expect(first.route).toBe('jpg');expect(first.lqPath).toBeNull();
  await store.openPreviewAsset({...direct,id:'b'.repeat(64),name:'b.tif',serverPath:'/DiskArray/other/b.tif'});
  expect(store.imageLoad.active).toBe(false);expect(store.recs[1].route).toBe('jpg');
  expect(fetchPreviewAsset).toHaveBeenCalledTimes(2);expect(uploadPreviewFile).not.toHaveBeenCalled();
  complete({row:{id:'source',W:64,H:32,srcRev:'rev'},resolved:{dir:'/DiskArray/scene',sr_capable:true,preview_only:false,kind:'input'}} as SceneResolveResult);
  await vi.waitFor(()=>expect(first.lqPath).toBe('/DiskArray/scene'));
  expect(first.serverSourceVerified).toBe(true);expect(store.recs[1].lqPath).toBeNull();
  expect(store.activeRec?.name).toBe('b.tif');
});

it('removing a displayed asset cancels pending association and ignores its late response',async()=>{
  let complete!:(value:SceneResolveResult)=>void;let signal:AbortSignal|undefined;
  vi.mocked(apiResolveScene).mockImplementation((_cfg,_body,options)=>{
    signal=options?.signal;return new Promise(resolve=>{complete=resolve;});
  });
  const store=useViewerStore();await store.openPreviewAsset({...asset(),uploaded:false,serverPath:'/DiskArray/scene/a.tif'});
  const removed=store.recs[0];store.removeRec(removed.id);expect(signal?.aborted).toBe(true);
  complete({row:{id:'late',W:64,H:32,srcRev:'rev'},resolved:{dir:'/DiskArray/scene',sr_capable:true,preview_only:false,kind:'input'}} as SceneResolveResult);
  await Promise.resolve();expect(removed.lqPath).toBeNull();expect(store.recs).toHaveLength(0);
});

it('a changed source revision cannot grant authority after the JPG is already displayed',async()=>{
  vi.mocked(apiResolveScene).mockResolvedValue({row:{id:'changed',W:64,H:32,srcRev:'different'},resolved:{dir:'/DiskArray/scene',sr_capable:true,preview_only:false,kind:'input'}} as SceneResolveResult);
  const store=useViewerStore();await store.openPreviewAsset({...asset(),uploaded:false,serverPath:'/DiskArray/scene/a.tif'});
  await vi.waitFor(()=>expect(store.recs[0].linkNote).toContain('已变化'));
  expect(store.recs[0].route).toBe('jpg');expect(store.recs[0].lqPath).toBeNull();expect(store.recs[0].previewOnly).toBe(true);
});

it('shows real upload progress then pending server work, never a stuck or inherited percentage',async()=>{
  const store=useViewerStore(),root=document.createElement('div');document.body.append(root);
  const app=createApp(DecodeOverlay);app.use(getActivePinia()!);app.mount(root);
  let releaseUpload!:()=>void;
  vi.mocked(uploadPreviewFile).mockImplementation(async(_file,control,progress)=>{
    await control.checkpoint('上传影像至服务端');progress(.5);
    await control.wait(new Promise<void>(resolve=>{releaseUpload=resolve;}));return asset();
  });
  vi.mocked(fetchPreviewAsset).mockImplementation((_asset,_div,signal)=>new Promise((_resolve,reject)=>{
    signal?.addEventListener('abort',()=>reject(new DOMException('Stopped','AbortError')),{once:true});
  }));
  try {
    store.addFiles(new File(['raw'],'a.tif'));
    await vi.waitFor(()=>expect(root.querySelector('[role=progressbar]')?.getAttribute('aria-valuenow')).toBe('50'));
    releaseUpload();await vi.waitFor(()=>expect(fetchPreviewAsset).toHaveBeenCalled());await nextTick();
    const bar=root.querySelector('[role=progressbar]')!;
    expect(bar.hasAttribute('aria-valuenow')).toBe(false);
    expect(root.querySelector('.progress-pct')?.textContent).toBe('等待服务端处理…');
    expect(root.querySelector('.progress-bar.indeterminate')).not.toBeNull();
    store.pauseImageLoad();await nextTick();expect(root.querySelector('.progress-pct')?.textContent).toContain('暂停');
    store.stopImageLoad();await vi.waitFor(()=>expect(store.imageLoad.active).toBe(false));
    await vi.waitFor(()=>expect(root.querySelector('[role=progressbar]')).toBeNull());
  } finally {app.unmount();root.remove();}
});

it('requests full-tier smaller NOSR through bounded cache when an entire JPG would exceed the display budget',async()=>{
  const store=useViewerStore();store.setPreviewDiv(2);
  const large={...asset(),W:20000,H:20000};vi.mocked(createPreviewAsset).mockResolvedValue(large);
  const id=store.insertSceneCard({name:'NOSR',W:20000,H:20000,sceneId:'nosr-large',lqPath:null,
    sceneDir:'/DiskArray/pan',stageKind:'nosr',previewPanSize:{W:48000,H:48000}},
    {id:'nosr-large',name:'NOSR',W:20000,H:20000,size_bytes:3} as import('../../lib/scene').SceneRow);
  await store.activate(id);
  expect(createPreviewAsset).toHaveBeenCalledWith({sceneId:'nosr-large'},expect.any(AbortSignal));
  expect(fetchPreviewAsset).toHaveBeenLastCalledWith(large,1,expect.any(AbortSignal),expect.any(Function));
  expect(store.recs[0].detailDiv).toBe(1);expect(store.recs[0].layout).toContain('实际约');
  expect(decodeLocalFile).not.toHaveBeenCalled();
});

it('never borrows a PAN from a different scene to sharpen an unverified NOSR size',async()=>{
  const store=useViewerStore();store.setPreviewDiv(4);
  store.insertSceneCard({name:'PAN',W:200,H:100,sceneId:'pan-other',lqPath:null,sceneDir:'/other',stageKind:'input'},
    {id:'pan-other',name:'PAN',W:200,H:100} as import('../../lib/scene').SceneRow);
  await store.openPreviewAsset(asset());const rec=store.activeRec!;
  rec.stageKind='nosr';rec.sceneDir='/target';
  store.setPreviewDiv(2);await vi.waitFor(()=>expect(rec.detailDiv).toBe(2));
  expect(fetchPreviewAsset).toHaveBeenLastCalledWith(expect.anything(),2,expect.any(AbortSignal));
});

it('holds new sidebar reads during detection and resumes the queue afterwards', async () => {
  const store = useViewerStore();
  await store.openPreviewAsset(asset(), true);
  store.setSidebarDetectionBusy(true);
  const job = store.preloadSidebarCard(store.recs[0].id);
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(fetchPreviewAsset).not.toHaveBeenCalled();
  store.setSidebarDetectionBusy(false);
  await job;
  expect(fetchPreviewAsset).toHaveBeenCalledTimes(1);
  expect(store.recs[0].thumb).toBeTruthy();
});

it('preloads later scenes and standalone assets while the first scene is stalled', async () => {
  const store = useViewerStore();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  vi.mocked(createPreviewAsset).mockImplementation(async ({ sceneId }) => {
    if (sceneId === 'a1') await gate;
    return { ...asset(), id: sceneId!, name: sceneId! };
  });
  const jobs = ['a1', 'a2', 'b1', 'b2', 'c1'].map(name => {
    const dir = '/scenes/' + name[0];
    const id = store.insertSceneCard({ name, sceneId: name, W: 64, H: 32, sceneDir: dir, lqPath: dir },
      { id: name, name, W: 64, H: 32, srcRev: 'rev' } as import('../../lib/scene').SceneRow);
    return store.preloadSidebarCard(id);
  });
  await store.openPreviewAsset(asset(), true);
  await store.preloadSidebarCard(store.recs.at(-1)!.id);
  await Promise.all(jobs.slice(2));
  expect(store.recs.map(r => !!r.thumb)).toEqual([false, false, true, true, true, true]);
  release();
  await Promise.all(jobs);
  expect(store.recs.every(r => r.thumb)).toBe(true);
  expect(store.activeId).toBeNull();
  expect(fetchPreviewAsset).toHaveBeenCalledTimes(6);
});

it('diff-style A/B preload shares each large card request without cancellation or legacy full-JPG preparation',async()=>{
  const store=useViewerStore();store.setPreviewDiv(4);
  const images=['pan','product'].map((name,i)=>({...asset(),id:String(i+1).repeat(64),name,W:49474,H:49454,uploaded:false,serverPath:'/DiskArray/scene/'+name+'.tif'}));
  vi.mocked(createPreviewAsset).mockImplementation(async value=>images[value.sceneId==='pan'?0:1]);
  const pending=new Map<string,(value:{blob:Blob;width:number;height:number})=>void>();
  const signals:AbortSignal[]=[];
  vi.mocked(fetchPreviewAsset).mockImplementation((value,_div,signal)=>{
    signals.push(signal!);return new Promise(resolve=>pending.set(value.name,resolve));
  });
  const ids=images.map((image,i)=>store.insertSceneCard({name:image.name,W:image.W,H:image.H,sceneId:image.name,
    lqPath:i===0?'/DiskArray/scene':null,sceneDir:'/DiskArray/scene',srcRev:'rev',stageKind:i===0?'input':'product'},
    {id:image.name,name:image.name,W:image.W,H:image.H,srcRev:'rev'} as import('../../lib/scene').SceneRow));
  const sidebar = ids.map(id => store.preloadSidebarCard(id));
  await vi.waitFor(() => expect([...pending.keys()]).toEqual(['pan']));
  expect(store.activeId).toBeNull();
  const loads=ids.flatMap(id=>[store.ensureCardPixels(id),store.ensureCardPixels(id)]);
  await vi.waitFor(()=>expect(pending.size).toBe(2));
  expect(createPreviewAsset).toHaveBeenCalledTimes(2);expect(fetchPreviewAsset).toHaveBeenCalledTimes(2);
  expect(signals.every(signal=>!signal.aborted)).toBe(true);
  expect(fetchSceneJpg).not.toHaveBeenCalled();expect(ensureScenePreviewReady).not.toHaveBeenCalled();
  pending.get('product')!({blob:new Blob(['jpeg-b']),width:4096,height:4094});
  await vi.waitFor(()=>expect(store.recs[1].src).toBeTruthy());expect(store.recs[0].thumb).toBeNull();
  pending.get('pan')!({blob:new Blob(['jpeg-a']),width:4096,height:4094});
  expect(await Promise.all(loads)).toEqual([true,true,true,true]);
  await Promise.all(sidebar);
  expect(fetchPreviewAsset).toHaveBeenCalledTimes(2);
  expect(store.recs[0].lqPath).toBe('/DiskArray/scene');expect(store.recs[1].lqPath).toBeNull();
  expect(store.recs.every(rec=>rec.detailDiv===4&&rec.layout.includes('实际约'))).toBe(true);
  expect(decodeLocalFile).not.toHaveBeenCalled();
});

it('removing a large candidate aborts its private request without publishing pixels',async()=>{
  const store=useViewerStore();store.setPreviewDiv(4);
  vi.mocked(createPreviewAsset).mockResolvedValue({...asset(),W:49474,H:49454});
  let pendingSignal:AbortSignal|undefined;
  vi.mocked(fetchPreviewAsset).mockImplementation((_asset,_div,signal)=>new Promise((_resolve,reject)=>{
    pendingSignal=signal;signal?.addEventListener('abort',()=>reject(new DOMException('Stopped','AbortError')),{once:true});
  }));
  const id=store.insertSceneCard({name:'PAN',W:49474,H:49454,sceneId:'large',lqPath:null,stageKind:'input'},
    {id:'large',srcRev:'rev'} as import('../../lib/scene').SceneRow);
  const loading=store.ensureCardPixels(id);
  await vi.waitFor(()=>expect(pendingSignal).toBeDefined());store.removeRec(id);
  expect(pendingSignal!.aborted).toBe(true);expect(await loading).toBe(false);
  expect(store.recs).toHaveLength(0);expect(createImageBitmap).not.toHaveBeenCalled();
});

it.each(['ori','old'])('uses bounded cache for %s even below the old whole-JPG threshold, with phase feedback',async name=>{
  const store=useViewerStore();store.setPreviewDiv(4);
  const preview={...asset(),name,W:4000,H:4000,uploaded:false,serverPath:'/DiskArray/scene/'+name+'.tif'};
  vi.mocked(createPreviewAsset).mockResolvedValue(preview);
  let finish!:(value:{blob:Blob;width:number;height:number})=>void;
  vi.mocked(fetchPreviewAsset).mockImplementation((_asset,_div,_signal,phase)=>{
    phase?.('服务端预览正在排队 · 已等待 2 秒');return new Promise(resolve=>{finish=resolve;});
  });
  const id=store.insertSceneCard({name,W:4000,H:4000,sceneId:name,lqPath:null,sceneDir:'/DiskArray/scene',stageKind:'product',stageSuffix:name},
    {id:name,srcRev:'rev'} as import('../../lib/scene').SceneRow);
  const loading=store.ensureCardPixels(id);
  await vi.waitFor(()=>expect(finish).toBeDefined());expect(store.overlay.sub).toContain('排队');
  expect(store.recs[0].status).toContain('排队');
  finish({blob:new Blob(['jpeg']),width:1000,height:1000});expect(await loading).toBe(true);
  expect(fetchSceneJpg).not.toHaveBeenCalled();expect(apiResolveScene).not.toHaveBeenCalled();
  expect(store.recs[0].stageLabel?.toLowerCase()).toContain(name);expect(store.recs[0].lqPath).toBeNull();
});

it('confirms collection associations once per scene using the current preference without opening pixels', async () => {
  const { default: Prompt } = await import('../../components/CollectionAssociation.vue');
  const { useChatStore } = await import('../chat');
  const chat = useChatStore(), viewer = useViewerStore();
  const rows = ['a', 'b'].map((scene_id, i) => ({
    scene_id, name: 'JXGF07B03_PMS_20261206155306_200558014_103_000' + (i+1) + '_001_L1_PAN',
    state: 'matched' as const,
  }));
  const fetcher = vi.fn(async (url: string) => {
    const hit = rows.find(r => url.includes('/' + r.scene_id + '/'))!;
    const id = hit.scene_id, dir = '/' + hit.name;
    if (url.includes('/collection-card')) return Response.json({
      row: { id, name: 'PAN.tif', W: 4, H: 2, srcRev: id, lq_path: dir },
      resolved: { dir, kind: 'input', sr_capable: true }, discovery: 'grant',
    });
    if (url.includes('/tiff-files')) return Response.json({ files: [
      { id: id+'-nosr', name: 'PAN_ori.tif', srcRev: 'n', kind: 'nosr' },
      { id: id+'-cloud', name: 'PAN_cloud.tif', srcRev: 'c' },
    ] });
    return Response.json({ lqPath: dir, items: [] });
  });
  vi.stubGlobal('fetch', fetcher);
  viewer.saveImportPreference({types:['input','nosr'],serials:['nonProduction','production']});
  chat.associationHits = rows;
  const root = document.createElement('div');
  const app = createApp(Prompt).use(getActivePinia()!);
  app.mount(root);
  try {
    expect(root.textContent).toContain('2 景');
    expect(fetcher).not.toHaveBeenCalled();
    root.querySelector<HTMLButtonElement>('.confirm')!.click();
    await vi.waitFor(() => expect(root.textContent).toContain('新增 4 张'));
    expect(viewer.recs.map(r => r.sceneId)).toEqual(['a','a-nosr','b','b-nosr']);
    expect(new Set(viewer.recs.map(r => viewer.imageGroupKey(r.sceneDir))).size).toBe(2);
    expect(fetchSceneJpg).not.toHaveBeenCalled();
    const { associateHits } = await import('../sceneCollection');
    await associateHits(rows, new AbortController().signal, () => {});
    expect(viewer.recs).toHaveLength(4);
    root.querySelector('button')!.click();
    expect(chat.associationHits).toEqual([]);
  } finally { app.unmount(); }
});

it('adds production cards without loading pixels and removes only the requested card', async () => {
  const { applyCollection } = await import('../sceneCollection');
  const viewer = useViewerStore();
  const fetcher = vi.fn(async () => Response.json({
    row:{id:'s',name:'PAN',W:4,H:2,lq_path:'/s',size_bytes:32},
    resolved:{dir:'/s',kind:'input',suffix:''},
  }));
  vi.stubGlobal('fetch',fetcher);
  const item = {scene_id:'s',name:'JXGF07B03_L1_PAN',state:'matched' as const};
  const data = {source:'production' as const,criterion:'大面积农田',results:[item,item],import_cards:true};
  expect(await applyCollection(data,()=>true)).toContain('已追加 1');
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(viewer.recs[0]).toMatchObject({sceneId:'s',collectionLabel:'农田',thumb:null});
  await applyCollection({source:'remove_cards',scene_ids:['s']},()=>true);
  expect(viewer.recs).toHaveLength(0);
  expect(viewer.canUndo).toBe(true);
});
