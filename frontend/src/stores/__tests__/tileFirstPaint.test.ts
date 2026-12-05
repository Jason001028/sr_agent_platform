// @vitest-environment jsdom
import { createPinia } from 'pinia';
import { createApp, markRaw, nextTick } from 'vue';
import { afterEach, expect, it, vi } from 'vitest';
import TifCanvas from '../../components/TifCanvas.vue';
import { browserKit } from '../../lib/browserKit';
import { loadTile, type DecodedTile, type TileSource } from '../../lib/tileSource';
import { useViewerStore, type ViewerRec } from '../viewer';

vi.mock('../../router/index.js', () => ({ default: {} }));
vi.mock('../../components/MiniNavigator.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/ViewerBackdrop.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/ViewerHistoryNavigation.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/AgentAnnotationOverlay.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/DiffOverlay.vue', () => ({ default: { render: () => null } }));
vi.mock('../../lib/tileSource', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/tileSource')>(), loadTile: vi.fn(),
}));

let app: ReturnType<typeof createApp> | undefined;
let root: HTMLElement | undefined;

afterEach(() => {
  app?.unmount();
  root?.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.mocked(loadTile).mockReset();
});

function mountCanvas(width = 1024, previewDiv = 1) {
  const frames = new Map<number, FrameRequestCallback>();
  let frameId = 0;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    frames.set(++frameId, callback);
    return frameId;
  });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
  vi.stubGlobal('matchMedia', undefined);
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  const drawImage = vi.fn<(image: CanvasImageSource) => number>();
  const ctx = new Proxy({ drawImage, globalAlpha: 1 }, {
    get: (target, key) => Reflect.get(target, key) ?? (() => {}),
  });
  drawImage.mockImplementation(() => ctx.globalAlpha);
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(ctx as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 1024, 512));
  vi.spyOn(performance, 'now').mockReturnValue(100);
  const source = markRaw<TileSource>({
    key: 'asset/rev',
    asset: { id: 'asset', name: 'scene.tif', W: width, H: 512, size: 1, uploaded: false,
      serverPath: null, sourceRev: 'rev', fingerprint: { name: 'scene.tif', size: 1, samples: ['', '', ''] } },
    info: { width, height: 512, tileSize: 512, maxLevel: 10, displayProfiles: true, overviews: [],
      band: 1, band_count: 1, dtype: 'uint16', nodata: null, layout: 'strip', compression: 'none',
      block_size: [width, 1], sourceVersion: 'rev', rasterVersion: 'raster', stretchVersion: 'tone' },
  });
  const thumb = markRaw(browserKit.createCanvas(width / previewDiv, 512 / previewDiv));
  const pinia = createPinia();
  const store = useViewerStore(pinia);
  const rec: ViewerRec = {
    id: 1, name: 'scene', W: width, H: 512, route: 'jpg', paintedMode: 'equal', thumb, tileSource: source,
    file: markRaw(new File(['x'], 'scene.jpg')), size: 1, probe: null, src: null, srcw: thumb.width, srch: thumb.height,
    nbands: 1, invert: false, stats: null, sceneId: 'scene', lqPath: null, token: 0, layout: '', status: '',
    statusCls: '', maskRois: null,
  };
  store.recs.push(rec);
  store.activeId = 1;
  root = document.createElement('div');
  document.body.append(root);
  app = createApp(TifCanvas);
  app.use(pinia).mount(root);
  store.setCanvasSize(1024, 512);
  store.view = { scale: 1024 / thumb.width, ox: -2, oy: 0 };
  const render = async (now: number) => {
    await nextTick();
    drawImage.mockClear();
    const ready = [...frames.values()];
    frames.clear();
    for (const callback of ready) callback(now);
    return drawImage.mock.calls.flatMap(([image], index) => drawImage.mock.results[index].value > 0 ? [image] : []);
  };
  return { store, thumb, render };
}

function delayedTiles() {
  const requests = new Map<string, { resolve: (result: DecodedTile) => void; reject: (error: Error) => void;
    signal: AbortSignal; width: number }>();
  vi.mocked(loadTile).mockImplementation((source, level, x, _y, signal) => new Promise((resolve, reject) => {
    requests.set(`${level}/${x}`, { resolve, reject, signal, width: source.info.width });
  }));
  const release = async (level: number, x: number) => {
    const request = requests.get(`${level}/${x}`)!;
    const step = 2 ** level;
    const span = 512 * step;
    const sourceWidth = Math.min(request.width - x * span, span);
    const sourceHeight = Math.min(512, span);
    const bitmap = { width: Math.ceil(sourceWidth / step), height: Math.ceil(sourceHeight / step), close: vi.fn() } as ImageBitmap;
    request.resolve({ bitmap, tile: {
      level, x: x * span, y: 0, width: bitmap.width, height: bitmap.height,
      sourceWidth, sourceHeight,
    } as DecodedTile['tile'] });
    await Promise.resolve();
    return bitmap;
  };
  return { requests, release };
}

it('counts deleted previews held by undo and evicts them before live cards', async () => {
  const { store } = mountCanvas();
  const scene = store.recs[0];
  const large = (id: number): ViewerRec => ({
    ...scene, id, thumb: markRaw(browserKit.createCanvas(23_000, 23_000)),
  });
  const deleted = [large(2), large(3), large(4)];
  store.recs.push(...deleted);
  await nextTick();
  expect(deleted.every(rec => rec.thumb?.width === 23_000)).toBe(true);
  expect(store.removeAll()).toBe(4);
  store.recs.push(large(5), large(6));
  await nextTick();
  expect(store.recs.every(rec => rec.thumb?.width === 23_000)).toBe(true);
  expect(deleted.some(rec => rec.thumb === null)).toBe(true);
  expect(store.undo()).toBeTruthy();
  expect(store.recs.map(rec => rec.id)).toEqual([1, 2, 3, 4]);
});

it('fills the JPEG with arriving target tiles and drops it once coverage is opaque', async () => {
  const tiles = delayedTiles();
  const { thumb, render } = mountCanvas();
  expect(await render(100)).toEqual([thumb]);
  expect(tiles.requests.has('1/0')).toBe(false);

  const left = await tiles.release(0, 0);
  expect(await render(150)).toEqual([thumb, left]);
  const right = await tiles.release(0, 1);
  expect(await render(160)).toEqual([thumb, left, right]);
  expect(await render(270)).toEqual([left, right]);
});

it('keeps covered native pixels opaque while panning into a new tile', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(1536);
  store.view = { scale: 1, ox: 0, oy: 0 };
  await render(100);
  const left = await tiles.release(0, 0);
  const middle = await tiles.release(0, 1);
  expect(await render(270)).toEqual([left, middle]);
  store.onPan(-32, 0);
  expect(await render(290)).toEqual([thumb, left, middle]);
  const right = await tiles.release(0, 2);
  expect(await render(300)).toEqual([left, middle, right]);
});

it('fills the JPEG with local detail after zoom without drawing old coarser tiles', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(2048);
  expect(await render(100)).toEqual([thumb]);
  const coarseLeft = await tiles.release(1, 0);
  const coarseRight = await tiles.release(1, 1);
  expect(await render(270)).toEqual([coarseLeft, coarseRight]);

  store.onWheel(0, 0, 2);
  expect(await render(290)).toEqual([thumb]);
  expect(tiles.requests.has('0/1')).toBe(true);
  expect(tiles.requests.has('2/0')).toBe(false);
  const detailLeft = await tiles.release(0, 0);
  expect(await render(310)).toEqual([thumb, detailLeft]);
});

it('returns to the whole JPEG on zoom out while coarser tiles are still pending', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(2048);
  store.view = { scale: 1, ox: 0, oy: 0 };
  expect(await render(100)).toEqual([thumb]);
  const detailLeft = await tiles.release(0, 0);
  const detailRight = await tiles.release(0, 1);
  expect(await render(270)).toEqual([detailLeft, detailRight]);

  store.onWheel(0, 0, 0.51);
  expect(await render(290)).toEqual([thumb]);
  const coarseLeft = await tiles.release(1, 0);
  expect(await render(310)).toEqual([thumb, coarseLeft]);
  const coarseRight = await tiles.release(1, 1);
  expect(await render(330)).toEqual([coarseLeft, coarseRight]);
});

it.each(['wheel', 'double click'])('uses only the JPEG when %s returns the whole image to view', async method => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(2048);
  store.view = { scale: 1, ox: -2, oy: 0 };
  expect(await render(100)).toEqual([thumb]);
  const detail = await tiles.release(0, 0);
  expect(await render(270)).toEqual([thumb, detail]);
  const pending = tiles.requests.get('0/1')!;
  const requestCount = vi.mocked(loadTile).mock.calls.length;

  if (method === 'wheel') {
    store.onWheel(0, 0, 0.5);
    expect(store.view.ox).toBe(-1);
  } else {
    root!.querySelector('.view-canvas')!.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    await render(500); // Complete the fit animation before rendering its final camera.
    expect(store.view.scale).toBe(0.5);
  }
  expect(await render(520)).toEqual([thumb]);
  expect(pending.signal.aborted).toBe(true);
  expect(loadTile).toHaveBeenCalledTimes(requestCount);

  store.view = { ...store.view, ox: -1.1 };
  store.renderTick++;
  await render(540);
  expect(tiles.requests.has('1/0')).toBe(true);
});

it('uses preview pixel density to start tiles early, then cancels them on return to the overview', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(49_152, 16);
  const zoom = (originalScale: number) => {
    store.view = { scale: originalScale * 16, ox: 0, oy: 0 };
    store.renderTick++;
  };
  zoom(0.02);
  expect(await render(100)).toEqual([thumb]);
  zoom(0.07);
  expect(await render(110)).toEqual([thumb]);
  expect(loadTile).not.toHaveBeenCalled();

  zoom(0.08);
  expect(await render(120)).toEqual([thumb]);
  const left = await tiles.release(4, 0);
  const pendingRight = tiles.requests.get('4/1')!;
  expect(await render(150)).toEqual([thumb, left]);
  const detailRequests = vi.mocked(loadTile).mock.calls.length;
  expect(tiles.requests.has('7/0')).toBe(false);

  zoom(0.07);
  expect(await render(160)).toEqual([thumb, left]);
  expect(pendingRight.signal.aborted).toBe(false);
  zoom(0.06);
  expect(await render(170)).toEqual([thumb]);
  expect(pendingRight.signal.aborted).toBe(true);
  const lateDetail = await tiles.release(4, 1);
  expect(lateDetail.close).toHaveBeenCalledOnce();
  zoom(0.07);
  expect(await render(180)).toEqual([thumb]);
  zoom(0.01);
  expect(await render(190)).toEqual([thumb]);
  expect(loadTile).toHaveBeenCalledTimes(detailRequests);
});

it('starts tiles at 30% even if a dense overview has pixels to spare', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(2048);
  store.view = { scale: 0.299, ox: -2, oy: 0 };
  expect(await render(100)).toEqual([thumb]);
  expect(loadTile).not.toHaveBeenCalled();
  store.view = { scale: 0.3, ox: -2, oy: 0 };
  store.renderTick++;
  expect(await render(110)).toEqual([thumb]);
  expect(tiles.requests.has('2/0')).toBe(true);
});

it('uses a matching native overview and falls back to a whole tile when its display profile changes', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(49_152);
  const rec = store.recs[0];
  rec.tileOverviewKey = rec.tileSource!.key;
  store.view = { scale: 0.02, ox: 0, oy: 0 };
  expect(await render(100)).toEqual([thumb]);
  expect(loadTile).not.toHaveBeenCalled();

  rec.tileDisplay = 'window:1:7';
  store.renderTick++;
  expect(await render(120)).toEqual([]);
  const whole = await tiles.release(7, 0);
  expect(await render(150)).toEqual([whole]);
});

it('keeps an enlarged coarse PNG as the sole base at fit and starts tiles after local zoom', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(49_152, 512);
  const rec = store.recs[0];
  rec.tileOverviewKey = rec.tileSource!.key;
  const fitted = { scale: 1024 / thumb.width, ox: 0, oy: 250 };
  store.view = fitted;
  expect(await render(100)).toEqual([thumb]);
  expect(loadTile).not.toHaveBeenCalled();

  store.view = { scale: fitted.scale * 4, ox: -256, oy: 240 };
  store.renderTick++;
  expect(await render(120)).toEqual([thumb]);
  const requests = [...tiles.requests.values()];
  expect(requests.length).toBeGreaterThan(0);

  store.view = fitted;
  store.renderTick++;
  expect(await render(140)).toEqual([thumb]);
  expect(requests.every(request => request.signal.aborted)).toBe(true);
  expect(loadTile).toHaveBeenCalledTimes(requests.length);
});

it('keeps the current click-compare frame until the selected profile has coverage', async () => {
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas(49_152);
  const rec = store.recs[0];
  rec.tileOverviewKey = rec.tileSource!.key;
  store.recs.push({ ...rec, id: 2, tileDisplay: 'window:1:7',
    tileSource: markRaw({ ...rec.tileSource!, key: 'other-scene' }) });
  store.setCompareMode('click');
  store.view = { scale: 0.02, ox: 0, oy: 0 };
  expect(await render(100)).toEqual([thumb]);
  await store.selectClickCompareImage(2);
  expect(await render(120)).toEqual([]);
  const whole = await tiles.release(7, 0);
  expect(await render(140)).toEqual([whole]);
});

it('retains the default JPEG after repeated tile failures and excludes it for custom and binary displays', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const tiles = delayedTiles();
  const { store, thumb, render } = mountCanvas();
  expect(await render(100)).toEqual([thumb]);
  const failTiles = () => {
    for (const request of tiles.requests.values()) request.reject(new Error('tile unavailable'));
  };
  failTiles();
  await vi.advanceTimersByTimeAsync(700);
  expect(loadTile).toHaveBeenCalledTimes(4);
  failTiles();
  await vi.advanceTimersByTimeAsync(700);
  expect(loadTile).toHaveBeenCalledTimes(4);
  store.renderTick++;
  expect(await render(1500)).toEqual([thumb]);

  for (const profile of ['window:1:7', 'binary']) {
    store.recs[0].tileDisplay = profile;
    store.renderTick++;
    expect(await render(1516)).toEqual([]);
  }
});

it('switches a fine-tune pair only when both viewports are complete and never changes the camera', async () => {
  const pending = new Map<string, (result: DecodedTile) => void>();
  vi.mocked(loadTile).mockImplementation((source, _level, x) => new Promise(resolve => {
    pending.set(`${source.asset.id}/${x}`, resolve);
  }));
  const { store, thumb, render } = mountCanvas();
  const rec = store.activeRec!;
  const base = rec.tileSource!;
  const before = { ...base, key: 'before', asset: { ...base.asset, id: 'before', sourceRev: 'old' } };
  const after = { ...base, key: 'after', asset: { ...base.asset, id: 'after' } };
  rec.srcRev = after.asset.sourceRev;
  await nextTick(); // Let the identity watcher retire the previous comparison before installing the pair.
  store.fineTuneCompare = markRaw({ id: rec.id, version: 'version', before, after,
    stats: { rasterVersion: 'raster', state: 'sampled', total: 2, min: 0, max: 255, p2: 0, p98: 255,
      hist: [1, 1], bounds: [0, 255] as [number, number] } });
  const view = { ...store.view };
  async function tile(version: string, x: number) {
    const bitmap = { width: 512, height: 512, close: vi.fn() } as ImageBitmap;
    pending.get(`${version}/${x}`)!({ bitmap, tile: { level: 0, x: 512 * x, y: 0,
      width: 512, height: 512, sourceWidth: 512, sourceHeight: 512 } as DecodedTile['tile'] });
    await Promise.resolve();
    return bitmap;
  }
  expect(await render(100)).toEqual([thumb]);
  const afterTiles = [await tile('after', 0), await tile('after', 1)];
  expect(await render(110)).toEqual(afterTiles);
  root!.querySelector<HTMLButtonElement>('.fine-tune-switch button')!.click();
  const first = await tile('before', 0);
  expect(await render(120)).toEqual(afterTiles);
  expect(store.fineTuneCompareVersion).toBe('after');
  root!.querySelector<HTMLButtonElement>('.fine-tune-switch button:last-child')!.click();
  const second = await tile('before', 1);
  expect(await render(130)).toEqual(afterTiles);
  root!.querySelector<HTMLButtonElement>('.fine-tune-switch button')!.click();
  expect(await render(135)).toEqual([first, second]);
  expect(store.fineTuneCompareVersion).toBe('before');
  root!.querySelector<HTMLButtonElement>('.fine-tune-switch button:last-child')!.click();
  expect(await render(140)).toEqual(afterTiles);
  expect(store.view).toEqual(view);
  expect(store.activeRec?.id).toBe(rec.id);
  store.setCompareMode('click');
  expect(await render(150)).toEqual([thumb]);
  expect(root!.querySelector('.fine-tune-switch')).toBeNull();
  expect(store.compareMode).toBe('click');
});
