// @vitest-environment jsdom
import { beforeEach, afterEach, expect, it, vi } from 'vitest';
import { createApp, h, nextTick } from 'vue';
import type { App } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
vi.mock('../../router/index.js', () => ({ default: {} }));
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('../../components/CoordinateInput.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/AutoTourButton.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/DiffLocateButton.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/DiffContinueButton.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/SRSubmitFeedback.vue', () => ({ default: { render: () => null } }));
vi.mock('../../lib/api.js', async original => ({ ...await original<typeof import('../../lib/api.js')>(),
  apiResolveScene: vi.fn(), apiSceneTiffFiles: vi.fn(), fetchDropSceneJpg: vi.fn(), fetchSceneJpg: vi.fn(), apiSceneSiblings: vi.fn() }));
vi.mock('../../lib/local_preview.js', async original => ({ ...await original<typeof import('../../lib/local_preview.js')>(),
  sourceFingerprint: vi.fn() }));
vi.mock('../../lib/localDecodeWorker', () => ({ decodeLocalFile: vi.fn() }));
import Toolbar from '../../components/Toolbar.vue';
import CompareBar from '../../components/CompareBar.vue';
import FileList from '../../components/FileList.vue';
import SettingsPanel from '../../components/SettingsPanel.vue';
import { IMPORT_TYPES_KEY } from '../../lib/importTypes';
import { apiResolveScene, apiSceneTiffFiles, fetchDropSceneJpg, fetchSceneJpg, apiSceneSiblings } from '../../lib/api';
import type { SceneResolveResult, SceneSiblings } from '../../lib/api';
import { sourceFingerprint } from '../../lib/local_preview';
import { decodeLocalFile } from '../../lib/localDecodeWorker';
import { browserKit } from '../../lib/browserKit';
import { useViewerStore } from '../viewer';
import { useMessageCenterStore } from '../messageCenter';

let app: App, root: HTMLDivElement;
const dir = '/DiskArray/selected-scene';
beforeEach(() => {
  localStorage.clear(); vi.clearAllMocks();
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 404 })));
  const pinia = createPinia(); setActivePinia(pinia);
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 2, height: 2, close() {} }));
  vi.stubGlobal('ImageData', class { constructor(public data: unknown, public width: number, public height: number) {} });
  vi.spyOn(browserKit, 'createCanvas').mockImplementation((width, height) => ({ width, height,
    getContext: () => ({ putImageData() {}, drawImage() {}, getImageData: () => ({ data: new Uint8ClampedArray(width * height * 4).fill(100) }) }) } as never));
  vi.mocked(sourceFingerprint).mockResolvedValue({ name: 'selected.tif', size: 3, samples: ['a','b','c'] });
  vi.mocked(apiResolveScene).mockResolvedValue({ row: { id: 'selected', name: 'selected', W: 100, H: 100 },
    resolved: { dir, sr_capable: true, preview_only: false, kind: 'input', mask_path: dir + '/mask.tif' } } as SceneResolveResult);
  vi.mocked(fetchDropSceneJpg).mockResolvedValue(new Blob(['jpg']));
  vi.mocked(fetchSceneJpg).mockResolvedValue(new Blob(['sibling-jpg']));
  vi.mocked(apiSceneSiblings).mockImplementation(async (_cfg, sid, suffix) => ({ sceneId: sid, lqPath: dir,
    suffix: suffix ?? 'ori', suffixFrom: 'query', div: 4, productCandidates: [], nosrCandidates: [],
    items: [ { kind: 'input' as const, id: 'selected', name: 'selected.tif' },
      { kind: 'product' as const, id: suffix === 'old' ? 'old' : 'ori', name: suffix === 'old' ? 'selected_old.tif' : 'selected_ori.tif' },
      { kind: 'nosr' as const, id: 'nosr', name: 'selected_NOSR.tif' } ].map(it => ({ ...it, exists: true, W: 100, H: 100,
        hasPreview: false, previewDiv: null, jpgUrl: null, rel: null, sizeBytes: 3, mtime: null })) } satisfies SceneSiblings));
  root = document.createElement('div'); document.body.append(root);
  app = createApp({ render: () => h('div', [h(Toolbar), h(CompareBar), h(FileList), h(SettingsPanel)]) }); app.use(pinia); app.mount(root);
});
afterEach(() => { useViewerStore().stopImageLoad(); app.unmount(); root.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function selectTiff() {
  const input = root.querySelector<HTMLInputElement>('input[type=file]')!;
  const file = new File(['raw'], 'selected.tif');
  Object.defineProperty(input, 'files', { configurable: true, value: [file] });
  input.dispatchEvent(new Event('change', { bubbles: true }));
  await vi.waitFor(() => expect(useViewerStore().imageLoad.active).toBe(false));
  await vi.waitFor(() => expect(useViewerStore().recs[0]?.route).toBe('jpg'));
  expect(input.value).toBe('');
  return useViewerStore();
}

it('selects a TIFF through the real toolbar, verifies it, and uses server downsampled JPG without local decoding', async () => {
  const store = await selectTiff();
  expect(apiResolveScene).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ name: 'selected.tif', size_bytes: 3,
    source_fingerprint: expect.objectContaining({ samples: ['a','b','c'] }) }), expect.anything());
  expect(fetchDropSceneJpg).toHaveBeenCalledWith(expect.anything(), 'selected', store.previewDiv, expect.any(Function), expect.any(AbortSignal));
  expect(decodeLocalFile).not.toHaveBeenCalled();
  expect(store.activeRec).toMatchObject({ sceneId: 'selected', sceneDir: dir, lqPath: dir, serverSourceVerified: true });
  await vi.waitFor(() => expect(fetchSceneJpg).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ id: 'nosr' }), store.previewDiv));
});

it.each(['nosr', 'product', 'old'] as const)('opens the selected TIFF companion %s using the verified scene and server JPG', async kind => {
  const store = await selectTiff();
  expect(await store.openSceneSibling(kind)).toBe(true);
  expect(apiSceneSiblings).toHaveBeenLastCalledWith(expect.anything(), 'selected', kind === 'old' ? 'old' : undefined);
  expect(store.activeRec?.sceneId).toBe(kind === 'product' ? 'ori' : kind);
  expect(store.activeRec?.route).toBe('jpg');
  expect(store.activeRec?.sceneDir).toBe(dir);
  expect(decodeLocalFile).not.toHaveBeenCalled();
});

it('offers native tiles for a small TIFF opened through the same-scene shortcut', async () => {
  const store = await selectTiff();
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/assets')) {
      return Response.json({ id: 'asset-nosr', name: 'selected_NOSR.tif', W: 100, H: 100,
        sourceRev: 'nosr-rev', uploaded: false });
    }
    if (url.includes('/assets/asset-nosr/tiles?')) {
      return Response.json({ width: 100, height: 100, tileSize: 512, band_count: 1,
        sourceVersion: 'nosr-rev', rasterVersion: 'raster-nosr', displayProfiles: true });
    }
    if (url.includes('/assets/asset-nosr/preview?')) {
      return new Response('jpg', { headers: { 'X-Preview-Width': '2', 'X-Preview-Height': '2' } });
    }
    return new Response(null, { status: 404 });
  }));
  expect(await store.openSceneSibling('nosr')).toBe(true);
  expect(store.activeRec?.tileSource?.asset.id).toBe('asset-nosr');
  await vi.waitFor(() => expect(root.querySelector('[data-e2e="native-zoom"]')).toBeTruthy());
});

it('answers a cold large-image cache with the coarser JPEG instead of a whole-image tile', async () => {
  const store = await selectTiff();
  const scenes = await apiSceneSiblings({ apiBase: '', staticBase: '' }, 'selected');
  const width = 49475, height = 49454;
  vi.mocked(apiSceneSiblings).mockResolvedValue({ ...scenes, items: scenes.items.map(item =>
    item.kind === 'nosr' ? { ...item, W: width, H: height } : item) });
  const fetcher = vi.fn(async (url: string) => {
    if (url.endsWith('/assets')) {
      return Response.json({ id: 'large', name: 'selected_NOSR.tif', W: width, H: height, sourceRev: 'rev' });
    }
    if (url.includes('/tiles?')) {
      return Response.json({ width, height, tileSize: 512, band_count: 1, band: 1, layout: 'strip',
        dtype: 'uint16', overviews: [], maxLevel: 16, sourceVersion: 'rev', rasterVersion: 'raster',
        stretchVersion: 'tone', displayProfiles: true, cacheOnlyPreview: true });
    }
    if (url.includes('cache_only=true')) return new Response(null, { status: 404 });
    if (url.includes('/preview?div=32')) {
      return new Response('jpg', { headers: { 'Content-Type': 'image/jpeg',
        'X-SR-Preview-W': '1546', 'X-SR-Preview-H': '1545' } });
    }
    if (url.includes('/tiles/stats?')) return new Response(null, { status: 404 });
    throw new Error('Unexpected image request: ' + url);
  });
  vi.stubGlobal('fetch', fetcher);
  vi.mocked(fetchSceneJpg).mockClear();
  expect(await store.openSceneSibling('nosr')).toBe(true);
  const urls = () => fetcher.mock.calls.map(([url]) => url)
    .filter(url => /\/tiles\/\d+\//.test(url) || url.includes('/preview?'));
  // Both cached tiers miss; the server generates 1/32 instead of a raw tile.
  expect(urls()).toEqual([expect.stringContaining('/preview?div=16&cache_only=true'),
    expect.stringContaining('/preview?div=32&cache_only=true'),
    '/api/image-open/assets/large/preview?div=32']);
  expect(urls().some(url => /\/tiles\/\d+\//.test(url))).toBe(false);
  expect(fetchSceneJpg).not.toHaveBeenCalled();
});

it('keeps the PAN tier while smaller NOSR opens at half size and follows fine PAN tiers at full size',async()=>{
  const store=await selectTiff();store.setPreviewDiv(4);
  await vi.waitFor(()=>expect(store.imageLoad.active).toBe(false));
  const pan=store.activeRec!;
  const response=await apiSceneSiblings({apiBase:'',staticBase:''},'selected') as SceneSiblings;
  vi.mocked(apiSceneSiblings).mockResolvedValue({...response,items:response.items.map(item=>item.kind==='nosr'?{...item,W:50,H:50}:item)});
  expect(await store.openSceneSibling('nosr')).toBe(true);
  const nosr=store.activeRec!;
  expect(fetchSceneJpg).toHaveBeenLastCalledWith(expect.anything(),expect.objectContaining({id:'nosr'}),2,expect.any(Function));
  expect(store.previewDiv).toBe(4);expect(nosr.detailDiv).toBe(2);
  store.setPreviewDiv(2);await vi.waitFor(()=>expect(nosr.detailDiv).toBe(1));
  expect(fetchDropSceneJpg).toHaveBeenLastCalledWith(expect.anything(),'nosr',1,undefined,expect.any(AbortSignal));
  await store.activate(pan.id);expect(pan.detailDiv).toBe(2);
  await store.activate(nosr.id);expect(nosr.detailDiv).toBe(1);
  const count=vi.mocked(fetchDropSceneJpg).mock.calls.filter(call=>call[1]==='nosr').length;
  store.setPreviewDiv(1);await vi.waitFor(()=>expect(store.imageLoad.active).toBe(false));
  expect(nosr.detailDiv).toBe(1);
  expect(vi.mocked(fetchDropSceneJpg).mock.calls.filter(call=>call[1]==='nosr')).toHaveLength(count);
  store.setPreviewDiv(8);await vi.waitFor(()=>expect(nosr.detailDiv).toBe(2));
  expect(store.previewDiv).toBe(8);
});

it('during detection keeps companions queued but still loads a clicked companion once', async () => {
  useViewerStore().setSidebarDetectionBusy(true);
  const verified = await apiResolveScene({ apiBase: '', staticBase: '' }, { name: 'selected.tif' });
  vi.mocked(apiResolveScene).mockResolvedValue({ ...verified, discovery: 'grant' });
  vi.mocked(apiSceneTiffFiles).mockResolvedValue([
    { id: 'selected', name: 'selected.tif', size_bytes: 3, srcRev: 'main-rev',
      kind: 'input', suffix: '', mtime_ms: 1, readOnly: true, viewerRole: 'stage' },
    ...['PAN_ori.tif', 'other.TIFF', 'third.tiff', 'fourth.tif', 'fifth.tif'].map((name, index) => ({
      id: 'companion-' + index, name, size_bytes: 3, srcRev: 'rev-' + index,
      kind: null, suffix: '', mtime_ms: 1, readOnly: true as const,
      viewerRole: index === 0 ? 'reference' as const : 'other' as const,
    })),
  ]);
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/assets') && JSON.parse(String(init?.body)).sceneId === 'companion-0') {
      return Response.json({ id: 'asset-ref', name: 'PAN_ori.tif', W: 100, H: 100,
        sourceRev: 'rev-0', uploaded: false });
    }
    if (url.includes('/assets/asset-ref/preview?')) {
      return new Response('jpg', { headers: { 'X-Preview-Width': '2', 'X-Preview-Height': '2' } });
    }
    if (url.endsWith('/assets') && JSON.parse(String(init?.body)).sceneId === 'companion-1') {
      return Response.json({ id: 'asset-tiff', name: 'other.TIFF', W: 100, H: 100,
        sourceRev: 'rev-1', uploaded: false });
    }
    if (url.includes('/assets/asset-tiff/tiles?')) {
      return Response.json({ width: 100, height: 100, tileSize: 512, band_count: 1,
        sourceVersion: 'rev-1', rasterVersion: 'raster-tiff', displayProfiles: true });
    }
    if (url.includes('/assets/asset-tiff/preview?')) {
      return new Response('jpg', { headers: { 'X-Preview-Width': '2', 'X-Preview-Height': '2' } });
    }
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', fetcher);
  const store = await selectTiff();
  await vi.waitFor(() => expect(store.recs).toHaveLength(6));
  const cards = store.recs.filter(rec => rec.discoveredTiff);
  const cardElement = (id: number) => root.querySelector(`[data-rec-id="${id}"]`);
  expect(cards).toHaveLength(5);
  expect(cardElement(cards[0].id)?.getAttribute('title')).toContain('打开后检查高清图块');
  expect(cards.every(rec => !rec.thumb && !rec.W && !rec.lqPath)).toBe(true);
  expect(fetchSceneJpg).not.toHaveBeenCalled();
  expect(fetcher.mock.calls).toHaveLength(1);
  await Promise.all([store.activate(cards[0].id), store.activate(cards[0].id)]);
  expect(store.activeRec).toMatchObject({ sceneId: 'companion-0', W: 100, H: 100,
    previewOnly: true, lqPath: null, viewerRole: 'reference' });
  expect(cards[0].thumb).toBeTruthy();
  expect(cards.slice(1).every(rec => !rec.thumb)).toBe(true);
  expect(fetcher.mock.calls.filter(([url]) => url.includes('/assets/asset-ref/preview?'))).toHaveLength(1);
  expect(cards[0].tileSource).toBeNull();
  expect(cardElement(cards[0].id)?.getAttribute('title')).toContain('仅整图预览');
  expect(cardElement(cards[0].id)?.querySelector('[data-e2e="file-preview-status"]')?.textContent).toBe('仅整图预览');
  await store.activate(cards[1].id);
  expect(store.activeRec?.tileSource?.asset.id).toBe('asset-tiff');
  await vi.waitFor(() => expect(root.querySelector('[data-e2e="native-zoom"]')).toBeTruthy());
  expect(cardElement(cards[1].id)?.getAttribute('title')).toContain('支持按需高清');
  expect(cardElement(cards[1].id)?.querySelector('[data-e2e="file-preview-status"]')?.textContent).toBe('支持按需高清');
  store.addFiles(new File(['raw'], 'selected.tif'));
  await vi.waitFor(() => expect(store.imageLoad.active).toBe(false));
  expect(store.recs).toHaveLength(6);
  expect(store.recs.map(rec => rec.sceneId).filter(id => id === 'selected')).toHaveLength(1);
});

it.each([
  ['JXGF07B04', 'PAN', 'PAN_ori.tif', 'picker'],
  ['JL1KF01A', 'PAN', 'PAN_NOSR.tif', 'picker'],
  ['KF02B04', 'PAN', 'PAN_NOSR.tif', 'drop'],
  ['JL1KF02B01', 'MSS', 'MSS_NOSR.tif', 'drop'],
])('verifies %s %s short names with the production anchor before offering %s (%s)', async (satellite, product, nosr, entrance) => {
  const serial = `${satellite}_PMS_20261120110901_200554604_102_0039_001_L1_${product}`;
  const scene = '/DiskArray/' + serial;
  const names = [`${product}.tif`, nosr, serial + '.tif'];
  const ids = ['pan', 'nosr', 'sc'];
  const isGf07 = satellite.includes('GF07');
  const bodyIndex = isGf07 ? 0 : 2;
  if (isGf07) {
    vi.mocked(apiSceneTiffFiles).mockResolvedValue([
      { id: 'cloud', name: serial + '_Cloud.TIF', kind: null, suffix: '', viewerRole: 'other',
        size_bytes: 3, srcRev: 'cloud', mtime_ms: 1, readOnly: true },
      { id: 'serial-ori', name: serial + '_ori.tif', kind: 'product', suffix: 'ori', viewerRole: 'stage',
        size_bytes: 3, srcRev: 'serial-ori', mtime_ms: 1, readOnly: true },
      { id: 'short-mask', name: 'PAN_mask.tif', kind: null, suffix: '', viewerRole: 'other',
        size_bytes: 3, srcRev: 'short-mask', mtime_ms: 1, readOnly: true },
      { id: 'serial-mask', name: serial + '_mask.tif', kind: 'mask', suffix: '', viewerRole: 'stage',
        size_bytes: 3, srcRev: 'serial-mask', mtime_ms: 1, readOnly: true },
    ]);
  }
  vi.mocked(sourceFingerprint).mockImplementation(async file => ({ name: file.name, size: file.size, samples: ['a','b','c'] }));
  vi.mocked(apiResolveScene).mockImplementation(async (_cfg, query) => {
    if (!('name' in query)) throw new Error('Expected the browser file selection request');
    const index = names.indexOf(query.name);
    if (index !== 2) expect(query.anchor).toEqual([scene]);
    return { row: { id: ids[index], name: names[index], W: 100, H: 100, srcRev: ids[index] },
      ...(isGf07 ? { discovery: 'gf07-grant' } : {}),
      resolved: { dir: scene, input_name: names[index], sr_capable: index === bodyIndex, read_only: index !== bodyIndex,
        kind: index === 1 ? 'nosr' : isGf07 && index === 2 ? 'product' : 'input',
        suffix: isGf07 && index === 2 ? 'SC' : '',
        viewer_role: index === 1 && isGf07 ? 'reference' : index === 0 && !isGf07 ? 'other' : 'stage' } } as SceneResolveResult;
  });
  vi.mocked(apiSceneSiblings).mockImplementation(async (_cfg, sid, suffix) => ({
    sceneId: sid, lqPath: scene, suffix: suffix ?? 'SC', suffixFrom: 'query', div: 4,
    productCandidates: [], nosrCandidates: [],
    items: [
      { kind: 'input' as const, id: ids[bodyIndex], name: names[bodyIndex] },
      { kind: 'nosr' as const, id: 'nosr', name: names[1] },
      ...(suffix === 'old' ? [] : [{ kind: 'product' as const, id: isGf07 ? 'sc' : 'sr',
        name: isGf07 ? names[2] : serial + '_sr.tif' }]),
    ].map(item => ({ ...item, exists: true, W: 100, H: 100, srcRev: item.id,
      hasPreview: false, previewDiv: null, jpgUrl: null, rel: null, sizeBytes: 3, mtime: null })),
  }));
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith('/assets')) {
      const id = JSON.parse(String(init?.body)).sceneId;
      return Response.json({ id, name: id === 'cloud' ? serial + '_Cloud.TIF' : names[ids.indexOf(id)],
        W: 100, H: 100, sourceRev: id, uploaded: false });
    }
    return url.includes('/preview?') ? new Response('jpg') : new Response(null, { status: 404 });
  }));
  const store = useViewerStore();
  const files = names.map(name => new File(['raw'], name));
  if (entrance === 'picker') {
    const input = root.querySelector<HTMLInputElement>('input[type=file]')!;
    Object.defineProperty(input, 'files', { configurable: true, value: files });
    input.dispatchEvent(new Event('change', { bubbles: true }));
  } else {
    store.addFiles(files, 'A');
  }
  await vi.waitFor(() => expect(root.querySelector('[data-e2e=import-type-panel]')?.textContent)
    .toContain(isGf07 ? '7 张 · 6 类' : '3 张 · 3 类'));
  expect(store.recs).toHaveLength(0);
  expect(vi.mocked(apiResolveScene).mock.calls.map(([, query]) => 'name' in query ? query.name : query.path))
    .toEqual([names[2], names[0], names[1]]);
  const panel = root.querySelector('[data-e2e=import-type-panel]')!;
  if (isGf07) {
    expect(panel.querySelector('label:has(input[value=production])')?.textContent).toContain('· 4');
    expect(panel.querySelector('label:has(input[value=nonProduction])')?.textContent).toContain('· 3');
    expect(panel.querySelector('label:has(input[value=mask])')?.textContent).toContain('· 2');
    expect(panel.querySelector('label:has(input[value=ori])')?.textContent).toContain('· 1');
    expect(panel.querySelector('label:has(input[value=nosr])')?.textContent).toContain('· 1');
    expect(panel.querySelector('label:has(input[value=cloud])')?.textContent).toContain('· 1');
    panel.querySelector<HTMLInputElement>('input[value=production]')!.click();
    await vi.waitFor(() => {
      expect(panel.querySelector('label:has(input[value=cloud])')?.textContent).toContain('· 0');
      expect(panel.querySelector('label:has(input[value=ori])')?.textContent).toContain('· 0');
      expect(panel.querySelector('label:has(input[value=nosr])')?.textContent).toContain('· 1');
      expect(panel.querySelector('label:has(input[value=mask])')?.textContent).toContain('· 1');
    });
    panel.querySelector<HTMLInputElement>('input[value=mask]')!.click();
  } else {
    panel.querySelector<HTMLInputElement>('input[value=product]')!.click();
  }
  await vi.waitFor(() => expect(panel.querySelector('button[type=submit]')?.textContent).toContain('导入 2 张'));
  panel.querySelector<HTMLButtonElement>('button[type=submit]')!.click();
  await vi.waitFor(() => expect(store.recs).toHaveLength(!isGf07 && product === 'PAN' ? 3 : 2));
  expect(store.recs.find(rec => rec.sceneId === ids[bodyIndex])).toMatchObject({ lqPath: scene, stageKind: 'input' });
  expect(store.recs.find(rec => rec.sceneId === 'nosr')).toMatchObject({ lqPath: null, stageKind: 'nosr', stageLabel: 'NOSR' });
  expect(store.recs.every(rec => !!rec.card)).toBe(true);
  await vi.waitFor(() => expect(store.recs.every(rec => !!rec.thumb)).toBe(true));
  expect(store.activeRec).toBeNull();
  expect(JSON.parse(localStorage.getItem(IMPORT_TYPES_KEY)!)).toEqual(isGf07
    ? { types: ['input', 'product', 'nosr', 'ori', 'cloud'], serials: ['nonProduction'] }
    : { types: ['input', 'nosr'], serials: ['production', 'nonProduction'] });
  if (isGf07) {
    store.openImportPreferences();
    await store.confirmImportPanel(['cloud', 'mask'], true, ['production']);
    const input = root.querySelector<HTMLInputElement>('input[type=file]')!;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await vi.waitFor(() => expect(store.importPanel?.preferenceMismatch).toBe(true));
    expect(store.importPanel?.selection.types).toEqual(['product', 'cloud', 'mask']);
    expect(root.textContent).toContain('右上角「设置 → 导入偏好」');
    await store.confirmImportPanel(['cloud', 'mask'], false, ['production']);
    await vi.waitFor(() => expect(store.recs.find(rec => rec.sceneId === 'cloud')).toMatchObject({
      lqPath: null, stageKind: 'product', stageLabel: 'cloud', discoveredTiff: true, previewOnly: true,
    }));
    await store.activate(store.recs.find(rec => rec.sceneId === 'cloud')!.id);
    expect(store.activeRec).toMatchObject({ sceneId: 'cloud', stageLabel: 'cloud', lqPath: null });
    expect(store.recs.find(rec => rec.sceneId === 'serial-mask')).toMatchObject({
      lqPath: null, stageKind: 'mask', stageLabel: '掩码', tileDisplay: 'binary', previewOnly: true,
    });
    expect(store.recs.some(rec => rec.sceneId === 'short-mask')).toBe(false);
  } else if (product === 'PAN') {
    const pan = store.recs.find(rec => rec.sceneId === 'pan')!;
    expect(pan).toMatchObject({ name: 'PAN.tif', viewerRole: 'other', previewOnly: true, lqPath: null });
    await store.activate(pan.id);
    expect(store.activeRec).toMatchObject({ sceneId: 'pan', route: 'jpg', previewOnly: true, lqPath: null });
    expect(decodeLocalFile).not.toHaveBeenCalled();
  }
  expect(vi.mocked(fetchSceneJpg)).not.toHaveBeenCalled();
});

it('reopens a queued drop for an explicitly selected type outside the preferences', async () => {
  const store = useViewerStore();
  const first = 'GF07A03_A_L1_PAN', second = 'KF02B04_B_L1_PAN', third = 'GF07A03_C_L1_PAN';
  vi.mocked(apiResolveScene).mockImplementation(async (_cfg, query) => {
    const prefix = 'name' in query ? query.name.replace(/\.tif$/, '') : query.path.split('/').at(-1)!;
    return { row: { id: prefix, name: prefix + '.tif', W: 100, H: 100, srcRev: prefix },
      resolved: { dir: '/DiskArray/' + prefix, sr_capable: true, kind: 'input' } } as SceneResolveResult;
  });
  vi.mocked(apiSceneSiblings).mockImplementation(async (_cfg, sid, suffix) => ({
    sceneId: sid, lqPath: '/DiskArray/' + sid, suffix: suffix ?? 'sr', suffixFrom: 'query',
    div: 4, productCandidates: [], nosrCandidates: [],
    items: [{ kind: 'input' as const, id: sid }, ...(sid === second ? [] : [
      { kind: 'product' as const, id: sid + (suffix === 'old' ? '_old' : '_sr') },
    ])].map(item => ({ ...item, name: item.id + '.tif', exists: true, W: 100, H: 100,
      srcRev: item.id, sizeBytes: 3, hasPreview: false, previewDiv: null, jpgUrl: null, rel: null, mtime: null })),
  }));
  store.addFiles(new File(['raw'], first + '.tif'));
  store.addFiles(new File(['raw'], second + '.tif'));
  await vi.waitFor(() => expect(store.importPanel?.subtitle).toBe('GF 系列 · 3 张 · 3 类'));
  store.confirmImportPanel([], true);
  expect(store.recs).toHaveLength(0);
  store.confirmImportPanel(['input', 'old'], true);
  await vi.waitFor(() => expect(store.recs.map(rec => rec.sceneId)).toEqual([first, first + '_old', second]));
  expect(store.importPanel).toBeNull();
  expect(useMessageCenterStore().receipt?.text).toBe('已导入 1 张');
  expect(JSON.parse(localStorage.getItem(IMPORT_TYPES_KEY)!)).toEqual({ types: ['input', 'old'], serials: ['production', 'nonProduction'] });
  store.setSettingsOpen(true);
  await vi.waitFor(() => expect(root.textContent).toContain('导入偏好'));
  [...root.querySelectorAll('button')].find(button => button.textContent?.trim() === '导入偏好')!.click();
  await vi.waitFor(() => expect(store.importPanel?.mode).toBe('settings'));
  expect(store.importPanel?.selection.types).toEqual(['input', 'old']);
  store.confirmImportPanel(['product', 'cloud'], true);
  expect(store.recs).toHaveLength(3);
  store.addFiles([new File(['raw'], third + '.tif'), new File(['raw'], third + '.tif')]);
  await vi.waitFor(() => expect(store.importPanel?.preferenceMismatch).toBe(true));
  expect(store.importPanel?.selection.types).toEqual(['input', 'product']);
  expect(store.recs).toHaveLength(3);
  await store.confirmImportPanel(['product'], true);
  await vi.waitFor(() => expect(store.recs.map(rec => rec.sceneId)).toEqual([first, first + '_old', second, third + '_sr']));
  expect(JSON.parse(localStorage.getItem(IMPORT_TYPES_KEY)!)).toEqual({ types: ['product', 'cloud'], serials: ['production', 'nonProduction'] });
  expect(store.activeRec).toBeNull();
});

it('cancels a batch and refuses companions returned for the wrong verified directory', async () => {
  const store = useViewerStore();
  vi.mocked(apiResolveScene).mockResolvedValue({ row: { id: 'body', name: 'PAN.tif', W: 20, H: 20, srcRev: 'body-rev' },
    resolved: { dir: '/DiskArray/JXGF07A01_A_L1_PAN', sr_capable: true, kind: 'input' } } as SceneResolveResult);
  store.addFiles(new File(['raw'], 'JXGF07A01_A_L1_PAN.tif'));
  await vi.waitFor(() => expect(store.importPanel?.options.map(o => o.key)).toEqual(['input']));
  store.cancelImportPanel();
  expect(store.recs).toHaveLength(0);
  expect(localStorage.getItem(IMPORT_TYPES_KEY)).toBeNull();
  store.addFiles(new File(['raw'], 'JXGF07A01_A_L1_PAN.tif'));
  await vi.waitFor(() => expect(store.importPanel?.mode).toBe('batch'));
  store.confirmImportPanel(['input'], false);
  await vi.waitFor(() => expect(store.recs.map(rec => rec.sceneId)).toEqual(['body']));
  expect(localStorage.getItem(IMPORT_TYPES_KEY)).toBeNull();
});

it('does not reopen a stale import after clearing the workspace during verification', async () => {
  const store = useViewerStore();
  let finish!: (result: SceneResolveResult) => void;
  vi.mocked(apiResolveScene).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  store.addFiles(new File(['raw'], 'GF07A03_stale_L1_PAN.tif'));
  await vi.waitFor(() => expect(finish).toBeTypeOf('function'));
  store.clearRecs();
  finish({ row: { id: 'stale', name: 'PAN.tif', W: 40, H: 40, srcRev: 'stale' },
    resolved: { dir: '/DiskArray/GF07A03_stale_L1_PAN', sr_capable: true, kind: 'input' } } as SceneResolveResult);
  await Promise.resolve();
  expect(apiSceneSiblings).not.toHaveBeenCalled();
  expect(store.importPanel).toBeNull();
  expect(store.recs).toHaveLength(0);
});

it('verifies an absolute path from the picker component before applying the saved preference', async () => {
  const store = useViewerStore();
  const scene = '/DiskArray/KF02B04_native_L1_PAN';
  const fingerprint = { name: 'PAN.tif', size: 3, samples: ['a', 'b', 'c'] };
  localStorage.setItem(IMPORT_TYPES_KEY, '["input"]');
  vi.mocked(apiResolveScene).mockResolvedValue({ row: { id: 'native', name: 'PAN.tif', W: 40, H: 40, srcRev: 'rev' },
    resolved: { dir: scene, sr_capable: true, kind: 'input' } } as SceneResolveResult);
  await store.importPickerAssets([{ id: 'asset', uploaded: false, name: 'PAN.tif', size: 3,
    W: 40, H: 40, sourceRev: 'rev', serverPath: scene + '/PAN.tif', fingerprint }]);
  expect(apiResolveScene).toHaveBeenCalledWith(expect.anything(),
    { path: scene + '/PAN.tif', source_fingerprint: fingerprint }, expect.anything());
  expect(store.recs.map(rec => rec.sceneId)).toEqual(['native']);
  expect(store.importPanel).toBeNull();
  expect(store.activeRec).toBeNull();
});

it('discards a discovery response after the workspace is cleared', async () => {
  const verified = await apiResolveScene({ apiBase: '', staticBase: '' }, { name: 'selected.tif' });
  vi.mocked(apiResolveScene).mockResolvedValue({ ...verified, discovery: 'grant' });
  let respond!: (files: Awaited<ReturnType<typeof apiSceneTiffFiles>>) => void;
  vi.mocked(apiSceneTiffFiles).mockImplementationOnce(() => new Promise(resolve => { respond = resolve; }));
  const store = await selectTiff();
  await vi.waitFor(() => expect(respond).toBeTypeOf('function'));
  store.clearRecs();
  respond([{ id: 'stale', name: 'PAN_ori.tif', size_bytes: 3, srcRev: 'rev-0',
    kind: null, suffix: '', mtime_ms: 1, readOnly: true, viewerRole: 'reference' }]);
  await Promise.resolve();
  expect(store.recs).toHaveLength(0);
});

it('removes a collapsed active group, activates its neighbor and renumbers on undo', async () => {
  const store = await selectTiff();
  const first = store.recs[0];
  store.recs = [first, { ...first, id: 101 }, { ...first, id: 102, sceneDir: '/next' }];
  await nextTick();
  expect(store.sceneOrdinalOf(store.recs[2])).toBe(2);
  root.querySelector<HTMLButtonElement>('.refresh-group')!.click();
  await nextTick();
  root.querySelector<HTMLButtonElement>('.group-remove')!.click();
  await vi.waitFor(() => expect(store.activeId).toBe(102));
  expect(store.recs).toHaveLength(1);
  expect(store.sceneOrdinalOf(store.recs[0])).toBe(1);
  store.undo();
  expect(store.sceneOrdinalOf(store.recs[2])).toBe(2);
  expect(store.activeId).toBe(first.id);
});

it('selects a whole group and protects favorites on quick removal', async () => {
  const store = await selectTiff();
  const first = store.recs[0];
  store.recs = [first, { ...first, id: 101, fav: true }];
  store.toggleSelectMode();
  await nextTick();
  root.querySelector<HTMLInputElement>('.group-heading input')!.click();
  expect(store.selectedIds).toHaveLength(2);
  store.toggleSelectMode();
  await nextTick();
  root.querySelector<HTMLButtonElement>('.group-remove')!.click();
  expect(store.recs.map(r => r.id)).toEqual([101]);
});


it('opens a dropped experiment round with a downsampled overview and native tiles only', async () => {
  const store = useViewerStore();
  const name = 'JXGF07B03_PMS_20261207235210_200558215_111_0003_001_L1_PAN_sr_round1.tif';
  const fingerprint = { name, size: 3, samples: ['a','b','c'] };
  vi.mocked(sourceFingerprint).mockResolvedValue(fingerprint);
  const requests: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    requests.push(url);
    if (url.endsWith('/assets')) {
      expect(JSON.parse(String(init?.body))).toEqual({ experimentOutput: true, fingerprint });
      return Response.json({ id: 'round', name, size: 3, W: 49475, H: 49454, sourceRev: 'rev',
        serverPath: '/DiskArray/GF/sr_experiments/109/iterative/' + name, fingerprint });
    }
    if (url.includes('/tiles?')) return Response.json({ width: 49475, height: 49454, tileSize: 512,
      band_count: 1, band: 1, layout: 'strip', dtype: 'uint16', overviews: [], maxLevel: 16,
      sourceVersion: 'rev', rasterVersion: 'raster', stretchVersion: 'tone', displayProfiles: true, cacheOnlyPreview: true });
    if (url.includes('/preview?div=32') && !url.includes('cache_only=true')) {
      return new Response('jpg', { headers: { 'Content-Type': 'image/jpeg',
        'X-SR-Preview-W': '1546', 'X-SR-Preview-H': '1545' } });
    }
    return new Response(null, {status: 404});
  }));
  store.addFiles(new File(['raw'], name));
  await vi.waitFor(() => expect(store.activeRec?.tileSource?.asset.id).toBe('round'));
  expect(store.activeRec?.previewOnly).toBe(true);
  expect(store.activeRec?.sceneId).toBeFalsy();
  expect(apiResolveScene).not.toHaveBeenCalled();
  expect(decodeLocalFile).not.toHaveBeenCalled();
  expect(requests.some(u => u.includes('/preview?div=32'))).toBe(true);
  expect(requests.some(u => u.includes('/tickets'))).toBe(false);
});
