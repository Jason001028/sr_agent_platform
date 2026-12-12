import { expect, it, vi } from 'vitest';
import { TileScheduler, tileRequests } from '../tileScheduler';
import { TileRenderer, tileAxis } from '../tileRenderer';
import { bootstrapTileLevel, decodeTileBitmap, loadTile, openTileSource, overviewDiv, readNativeDnWindow, withTileDisplay } from '../tileSource';
import type { DecodedTile, TileSource } from '../tileSource';
import { fitView, nativePreviewScale, paneRasterTransform, rasterTransform, sourcePixelAt, tileLevel, wheelZoom } from '../viewMath';
import { ImageOpenError } from '../imageOpen';

const source = {
  key: 'source/v1',
  asset: { id: 'one', sourceRev: 'v1', W: 49475, H: 49454 },
  info: { width: 49475, height: 49454, tileSize: 512, maxLevel: 16, rasterVersion: 'v1' },
} as TileSource;

it('round-trips corner, centre and seam pixels through pan and fractional zoom at every backing scale', () => {
  const W = 49475, H = 49455, tw = 1537, th = 1536;
  const rect = { x: 401, y: 13, w: 811, h: 707 };
  for (const deviceDpr of [1, 1.5, 2, 3.5]) {
    const dpr = Math.min(deviceDpr, 2);
    const native = nativePreviewScale(tw, th, W, H, dpr);
    const fit = fitView(tw, th, rect.w, rect.h);
    for (const view of [fit, ...[4, 2, 1].map(div => ({ scale: native / div, ox: -423.625, oy: -87.125 }))]) {
      const zoomed = wheelZoom(view, 191.5, 211.25, 1.2, .001, 1000);
      const restored = wheelZoom(zoomed, 191.5, 211.25, 1 / 1.2, .001, 1000);
      for (const state of [view, restored]) {
        const t = paneRasterTransform(state, tw, th, W, H, rect, dpr);
        for (const [x, y] of [[0, 0], [W - 1, 0], [0, H - 1], [W - 1, H - 1],
          [Math.floor(W / 2), Math.floor(H / 2)], [511, 511], [512, 512], [49152, 49152]]) {
          const sx = rect.x + t.ox + (x + .5) * t.x;
          const sy = rect.y + t.oy + (y + .5) * t.y;
          const recovered: [number, number] = [(sx - rect.x - t.ox) / t.x, (sy - rect.y - t.oy) / t.y];
          expect(recovered[0]).toBeCloseTo(x + .5, 8);
          expect(recovered[1]).toBeCloseTo(y + .5, 8);
          expect(sourcePixelAt(recovered, W, H)).toEqual([x, y]);
        }
      }
    }
    expect(sourcePixelAt([W, H - 1], W, H)).toBeNull();
    expect(sourcePixelAt([W - 1, H], W, H)).toBeNull();
  }
});

it('stitches a UInt16 checkerboard across both seams without changing DN values', async () => {
  const W = 517, H = 515, width = 7, height = 5;
  const edgeSource = { ...source, info: { ...source.info, width: W, height: H, band: 1, sourceVersion: 'v1' } };
  const checker = (x: number, y: number) => ((x + y) % 2 === 0 ? 40272 : 40273);
  const windows: number[][] = [];
  const fetch = vi.fn(async (url: string) => {
    const query = new URL(url, 'http://localhost').searchParams;
    expect(url).toContain('/raw-window?');
    const [x, y, width, height] = ['x', 'y', 'width', 'height'].map(k => Number(query.get(k)));
    windows.push([x, y, width, height]);
    const values = Uint16Array.from({ length: width * height }, (_, i) => checker(x + i % width, y + Math.floor(i / width)));
    const header = { x, y, width, height, band: 1, rasterVersion: 'v1', sourceVersion: 'v1',
      dtype: '<u2', dnBytes: values.byteLength };
    return new Response(values, { headers: { 'X-SR-Raster-Window': JSON.stringify(header) } });
  });
  vi.stubGlobal('fetch', fetch);
  try {
    const dn = await readNativeDnWindow(edgeSource, 510, 510, width, height, new AbortController().signal);
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(windows).toEqual([[510, 510, 2, 2], [512, 510, 5, 2], [510, 512, 2, 3], [512, 512, 5, 3]]);
    expect(Array.from(dn)).toEqual(
      Array.from({ length: width * height }, (_, i) => checker(i % width + 510, Math.floor(i / width) + 510)));
  } finally { vi.unstubAllGlobals(); }
});

function bitmap(width = 512, height = 512) {
  return { width, height, close: vi.fn() } as unknown as ImageBitmap;
}

it('retires a cancelled decode without launching extra native decodes or leaking its bitmap', async () => {
  const pending: Array<(value: ImageBitmap) => void> = [];
  vi.stubGlobal('createImageBitmap', vi.fn(() => new Promise<ImageBitmap>(resolve => pending.push(resolve))));
  try {
    const controllers = Array.from({ length: 5 }, () => new AbortController());
    const images = controllers.map(controller => decodeTileBitmap(new Blob(), controller.signal));
    const firstAborted = expect(images[0]).rejects.toMatchObject({ name: 'AbortError' });
    await vi.waitFor(() => expect(pending).toHaveLength(4));
    controllers[0].abort();
    await firstAborted;
    expect(pending).toHaveLength(4);
    const late = bitmap();
    pending[0](late);
    await vi.waitFor(() => expect(pending).toHaveLength(5));
    expect(late.close).toHaveBeenCalledOnce();
    for (const resolve of pending.slice(1)) resolve(bitmap());
    await Promise.all(images.slice(1));
  } finally {
    vi.unstubAllGlobals();
  }
});

function decoded(level = 0, x = 0, y = 0): DecodedTile {
  const span = 512 * 2 ** level;
  return { bitmap: bitmap(), tile: {
    level, tileX: x, tileY: y, x: x * span, y: y * span, width: 512, height: 512,
    sourceWidth: span, sourceHeight: span,
  } as DecodedTile['tile'] };
}

function pane(ox = 0, oy = 0, scale = 1) {
  return { source, rect: { x: 32, y: 0, w: 510, h: 510 },
    view: { ox, oy, scale }, tw: source.info.width, th: source.info.height };
}

it('uses physical scale, a hysteresis band and finite source-aligned viewport windows', () => {
  expect(tileLevel(.5, 16)).toBe(1);
  expect(tileLevel(.69, 16, 1)).toBe(1);
  expect(tileLevel(.85, 16, 1)).toBe(0);
  expect(overviewDiv(49475, 49454, 2)).toBe(16);
  expect(overviewDiv(49475, 49454, 32)).toBe(32);
  expect(tileRequests(pane(0, 0, .5), 2).level).toBe(0);
  const edge = tileRequests(pane(-49152, -49152), 1);
  expect(edge.requests.filter(req => req.priority < 1).map(req => [req.x, req.y])).toEqual([[96, 96]]);
  expect(tileRequests(pane(600), 1).requests).toEqual([]);
  expect(tileAxis(1024, 7, 4, 2)).toEqual([
    { start: 1024, end: 1030, from: 0, count: 3 },
    { start: 1030, end: 1031, from: 3, count: 1 },
  ]);
});

it('uses the band_count field from the real P1 JSON contract', async () => {
  const info = { ...source.info, sourceVersion: 'v1', band: 1, band_count: 1 };
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify(info)));
  vi.stubGlobal('fetch', fetch);
  try {
    expect(await openTileSource(source.asset)).toMatchObject({ asset: source.asset, info });
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/assets/one/tiles?band=1'), expect.any(Object));
  } finally {
    vi.unstubAllGlobals();
  }
});

it('uses a cheap tiled bootstrap and maps a rounded overview at native scale on both axes', () => {
  const info = { ...source.info, layout:'tiled', overviews:[], block_size:[512,512] } as TileSource['info'];
  expect(bootstrapTileLevel(info)).toBe(10);
  expect(bootstrapTileLevel({ ...info, overviews:[[387,387]] })).toBe(7);
  for (const dpr of [1,2]) {
    const scale = nativePreviewScale(49,49,49475,49454,dpr);
    expect(scale).toBeGreaterThan(64);
    const v = { scale, ox:-1024, oy:-2048 };
    const t = rasterTransform(v,49,49,49475,49454,900,700,dpr);
    expect([t.x*dpr,t.y*dpr]).toEqual([1,1]);
    expect((350-t.oy)/t.y).toBeCloseTo((350-v.oy)/(scale*49/49454),8);
  }
});

it('keeps a large native Strip overview within its source-read budget', () => {
  const info = { ...source.info, layout: 'strip', dtype: 'uint16', band_count: 1, overviews: [] } as TileSource['info'];
  expect(bootstrapTileLevel(info)).toBe(9);
  expect(bootstrapTileLevel({ ...info, overviews: [[387, 387]] })).toBe(7);
  expect(bootstrapTileLevel({ ...info, overviews: [[97, 97]] })).toBe(9);
});

it('deduplicates, cancels queued and stale work, and closes a late Bitmap', async () => {
  const jobs: { signal: AbortSignal; resolve: (value: DecodedTile) => void; x: number }[] = [];
  const read = vi.fn((_src, _level, x, _y, signal) => new Promise<DecodedTile>(resolve => jobs.push({ signal, resolve, x })));
  const scheduler = new TileScheduler(vi.fn(), 4 * 1024 ** 2, 1, read);
  const first = tileRequests(pane(), 1).requests;
  scheduler.update([...first, ...first], [source], new Set());
  expect(jobs).toHaveLength(1);
  expect(jobs[0].x).toBe(0);
  const next = tileRequests(pane(-5120), 1).requests.filter(r => r.priority < 1);
  scheduler.update(next, [source], new Set());
  expect(jobs[0].signal.aborted).toBe(true);
  const obsolete = decoded();
  jobs[0].resolve(obsolete);
  await vi.waitFor(() => expect(jobs).toHaveLength(2));
  expect(jobs[1].x).toBe(10);
  expect(obsolete.bitmap.close).toHaveBeenCalledOnce();
  const accepted = decoded(0, 10);
  jobs[1].resolve(accepted);
  await vi.waitFor(() => expect(scheduler.cache.size).toBe(1));
  scheduler.close();
  expect(accepted.bitmap.close).toHaveBeenCalledOnce();
  expect(scheduler.bytes).toBe(0);
});

it('cancels the previous display configuration at the same L0 position', async () => {
  const viewSource = { ...source, info: { ...source.info, displayProfiles: true } };
  const configured = withTileDisplay(viewSource, 'window:1.00000000000e+0:7.00000000000e+0');
  const calls: { signal: AbortSignal; resolve: (tile: DecodedTile) => void }[] = [];
  const scheduler = new TileScheduler(vi.fn(), 8 * 1024 ** 2, 1, (_src, _l, _x, _y, signal) =>
    new Promise(resolve => calls.push({ signal, resolve })));
  const frame = (tileSource: TileSource) => {
    const requests = tileRequests({ ...pane(), source: tileSource }, 1).requests;
    scheduler.update(requests, [tileSource], new Set());
  };
  frame(viewSource);
  frame(configured);
  expect(calls[0].signal.aborted).toBe(true);
  const obsolete = decoded();
  calls[0].resolve(obsolete);
  await vi.waitFor(() => expect(calls).toHaveLength(2));
  expect(obsolete.bitmap.close).toHaveBeenCalledOnce();
  calls[1].resolve(decoded());
  await vi.waitFor(() => expect(scheduler.cache.has(`${configured.key}/0/0/0`)).toBe(true));
  expect(scheduler.cache.has(`${viewSource.key}/0/0/0`)).toBe(false);
  scheduler.close();
});

it('backs off a visible tile after repeated 503s, honors Retry-After and cancels retry on exit', async () => {
  vi.useFakeTimers();
  const read = vi.fn()
    .mockRejectedValueOnce(new ImageOpenError('busy', 503, 1500))
    .mockRejectedValueOnce(new ImageOpenError('busy', 503, 1000))
    .mockResolvedValueOnce(decoded())
    .mockRejectedValueOnce(new ImageOpenError('busy', 503, 1000));
  const scheduler = new TileScheduler(vi.fn(), 4 * 1024 ** 2, 1, read);
  try {
    const request = tileRequests(pane(), 1).requests.filter(r => r.priority < 1);
    scheduler.update(request, [source], new Set());
    await vi.advanceTimersByTimeAsync(1499);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(read).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1999);
    expect(read).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(scheduler.cache.has(request[0].key)).toBe(true);
    const next = tileRequests(pane(-512), 1).requests.filter(r => r.priority < 1);
    scheduler.update(next, [source], new Set());
    await vi.advanceTimersByTimeAsync(0);
    scheduler.update([], [source], new Set());
    await vi.advanceTimersByTimeAsync(15000);
    expect(read).toHaveBeenCalledTimes(4);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('keeps a useful prefetch after response headers have arrived', async () => {
  vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout'] });
  const completions: Array<(value: DecodedTile) => void> = [];
  const read = vi.fn<typeof loadTile>(() => new Promise(resolve => completions.push(resolve)));
  const scheduler = new TileScheduler(vi.fn(), 4 * 1024 ** 2, 3, read);
  try {
    const demand = tileRequests(pane(), 1).requests;
    const first = demand.find(r => r.priority < 1)!;
    const warm = demand.filter(r => r.priority >= 1).sort((a, b) => a.priority - b.priority)[0];
    scheduler.update(demand, [source], new Set());
    await vi.advanceTimersByTimeAsync(500);
    expect(read.mock.calls.map(args => args[5])).toEqual([false]);
    completions[0](decoded());
    await vi.advanceTimersByTimeAsync(149);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(read.mock.calls.map(args => [args[2], args[3], args[5]])).toEqual([[first.x, first.y, false], [warm.x, warm.y, true]]);
    read.mock.calls[1][6]?.();
    const newVisible = { ...warm, priority: .1 };
    scheduler.update([...demand, newVisible, newVisible], [source], new Set(), true);
    await vi.advanceTimersByTimeAsync(200);
    expect(read).toHaveBeenCalledTimes(2);
    expect(read.mock.calls[1][4].aborted).toBe(false);
    completions[1](decoded(0, warm.x, warm.y));
    await vi.advanceTimersByTimeAsync(0);
    expect(scheduler.cache.get(warm.key)?.fade).toBe(0);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('extends L0 to six tiles along the dominant movement axis and prioritizes the first three', () => {
  const center = pane(-1024, -1024);
  const warm = (direction?: {x: number; y: number}) => tileRequests(center, 1, undefined, direction).requests
    .filter(r => r.priority >= 1).sort((a, b) => a.priority - b.priority).map(r => [r.x, r.y]);
  expect(warm()).toEqual([[1, 2], [3, 2], [2, 1], [2, 3], [1, 1], [3, 1], [1, 3], [3, 3]]);
  expect(warm({x: 0, y: -5})[0]).toEqual([2, 1]);
  expect(warm({x: 5, y: 0})[0]).toEqual([3, 2]);
  expect(warm({x: 2, y: -5})).toHaveLength(9);
  expect(warm({x: 2, y: -5}).slice(0, 2)).toEqual([[2, 1], [2, 0]]);
  expect(warm({x: 5, y: 2})).toHaveLength(13);
  expect(warm({x: 5, y: 2}).slice(0, 3)).toEqual([[3, 2], [4, 2], [5, 2]]);
  expect(warm({x: 5, y: 2}).slice(-3)).toEqual([[6, 2], [7, 2], [8, 2]]);
  expect(warm({x: 2, y: 5}).slice(0, 3)).toEqual([[2, 3], [2, 4], [2, 5]]);
  expect(tileRequests(pane(), 1, undefined, {x: -5, y: 0}).requests.filter(r => r.priority >= 1)).toHaveLength(3);
  expect(tileRequests(pane(), 1).requests.filter(r => r.priority >= 1)).toHaveLength(3);
  expect(tileRequests(pane(0, 0, .5), 1, undefined, {x: 5, y: 0}).requests.every(r => r.priority < 1)).toBe(true);
});

it('prepares three leading tiles after visible decode and waits before dispatching other prefetches', async () => {
  vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout'] });
  const read = vi.fn<typeof loadTile>(async (_src, level, x, y) => decoded(level, x, y));
  const scheduler = new TileScheduler(vi.fn(), undefined, 6, read);
  try {
    const demand = tileRequests(pane(-1024, -1024), 1, undefined, { x: 1, y: 0 }).requests;
    scheduler.update(demand, [source], new Set(), true);
    await vi.advanceTimersByTimeAsync(0);
    expect(read.mock.calls.map(args => [args[2], args[3], args[5]])).toEqual([
      [2, 2, false], [3, 2, true], [4, 2, true], [5, 2, true],
    ]);
    await vi.advanceTimersByTimeAsync(149);
    expect(read).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1);
    expect(scheduler.cache.has(`${source.key}/0/8/2`)).toBe(true);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('reissues a queued prefetch at visible priority once after the camera moves', async () => {
  vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout'] });
  const read = vi.fn<typeof loadTile>().mockImplementation((_source, level, x, y, signal, prefetch) =>
    prefetch ? new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
    }) : Promise.resolve(decoded(level, x, y)));
  const scheduler = new TileScheduler(vi.fn(), undefined, 6, read);
  const first = tileRequests(pane(), 1).requests;
  try {
    scheduler.update(first, [source], new Set());
    await vi.advanceTimersByTimeAsync(100);
    scheduler.update(first, [source], new Set(), true);
    await vi.advanceTimersByTimeAsync(149);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(read).toHaveBeenCalledTimes(2);
    const signal = read.mock.calls[1][4];
    scheduler.update(tileRequests(pane(-128), 1).requests, [source], new Set(), true);
    expect(signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(0);
    const [, , x, y] = read.mock.calls[1];
    expect(read.mock.calls.filter(args => args[2] === x && args[3] === y).map(args => args[5])).toEqual([true, false]);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('reclaims history then corners for warm faces while preserving both visible tiles', async () => {
  vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout'] });
  const read = vi.fn<typeof loadTile>((_source, level, x, y) => Promise.resolve(decoded(level, x, y)));
  const unit = 1024 ** 2;
  const scheduler = new TileScheduler(vi.fn(), 4 * unit, 6, read);
  const visible = (x: number) => tileRequests(pane(-512 * x), 1).requests.find(r => r.priority < 1)!;
  const left = visible(1), right = visible(2), old = visible(3), corner = visible(4), ahead = visible(5), ordinary = visible(6);
  try {
    scheduler.update([left, right, old, corner], [source], new Set());
    await vi.advanceTimersByTimeAsync(0);
    const oldBitmap = scheduler.cache.get(old.key)!.bitmap;
    const cornerBitmap = scheduler.cache.get(corner.key)!.bitmap;
    scheduler.update([left, right, { ...corner, priority: 6 }, { ...ahead, priority: 2 },
      { ...ordinary, priority: 3 }], [source], new Set([left.key, right.key]));
    await vi.advanceTimersByTimeAsync(1000);
    expect([...scheduler.cache.keys()]).toEqual([left.key, right.key, ahead.key, ordinary.key]);
    expect(scheduler.peakBytes).toBe(4 * unit);
    expect(oldBitmap.close).toHaveBeenCalledOnce();
    expect(cornerBitmap.close).toHaveBeenCalledOnce();
    expect(read.mock.calls).toHaveLength(6);
  } finally {
    scheduler.close();
    vi.useRealTimers();
  }
});

it('rejects stale display metadata before allocating a bitmap', async () => {
  const configured = withTileDisplay({ ...source, info: {
    ...source.info, displayProfiles: true, sourceVersion: 'v1', stretchVersion: 'tone-v2', band: 1,
  } }, 'linear2');
  const header = { ...decoded().tile, sourceVersion: 'v1', rasterVersion: 'v1',
    stretchVersion: 'tone-v2', band: 1, requestedSampling: 'nearest', resampling: 'nearest', displayKey: 'equal' };
  const decode = vi.fn();
  vi.stubGlobal('createImageBitmap', decode);
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('png', {
    headers: { 'X-SR-Tile': JSON.stringify(header) },
  })));
  try {
    await expect(loadTile(configured, 0, 0, 0, new AbortController().signal)).rejects.toThrow('geometry changed');
    expect(decode).not.toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals();
  }
});

it('decodes a successful L0 response on Chrome 96 and closes the bitmap if cancelled during decode', async () => {
  const configured = { ...source, info: {
    ...source.info, displayProfiles: true, sourceVersion: 'v1', stretchVersion: 'tone-v2', band: 1,
  } };
  const header = { ...decoded().tile, sourceVersion: 'v1', rasterVersion: 'v1',
    stretchVersion: 'tone-v2', band: 1, requestedSampling: 'nearest', resampling: 'nearest', displayKey: 'equal' };
  const controller = new AbortController();
  Object.defineProperties(controller.signal, {
    throwIfAborted: { value: undefined },
    reason: { value: undefined },
  });
  const accepted = bitmap();
  const obsolete = bitmap();
  const decode = vi.fn().mockResolvedValueOnce(accepted).mockImplementationOnce(async () => {
    controller.abort();
    return obsolete;
  });
  vi.stubGlobal('createImageBitmap', decode);
  vi.stubGlobal('fetch', vi.fn(async () => new Response('png', {
    headers: { 'Content-Type': 'image/png', 'X-SR-Tile': JSON.stringify(header) },
  })));
  try {
    await expect(loadTile(configured, 0, 0, 0, controller.signal)).resolves.toEqual({ tile: header, bitmap: accepted });
    await expect(loadTile(configured, 0, 0, 0, controller.signal)).rejects.toMatchObject({ name: 'AbortError' });
    expect(obsolete.close).toHaveBeenCalledOnce();
  } finally {
    vi.unstubAllGlobals();
  }
});

it('evicts inactive least-recently-used Bitmaps and invalidates an old source version', async () => {
  const results = [decoded(0, 0), decoded(0, 1), decoded(0, 2)];
  const read = vi.fn().mockImplementation((_src, _level, x) => Promise.resolve(results[x]));
  const scheduler = new TileScheduler(vi.fn(), 2 * 1024 ** 2, 1, read);
  for (let x = 0; x <= 2; x++) {
    scheduler.update(tileRequests(pane(-x * 512), 1).requests.filter(r => r.priority < 1), [source], new Set());
    await vi.waitFor(() => expect(scheduler.cache.has(`${source.key}/0/${x}/0`)).toBe(true));
    if (x === 1) scheduler.touch(scheduler.cache.get(`${source.key}/0/0/0`)!);
  }
  expect(results[1].bitmap.close).toHaveBeenCalledOnce();
  expect(results[0].bitmap.close).not.toHaveBeenCalled();
  scheduler.update([], [{ ...source, key: 'source/v2' }], new Set());
  expect(results[0].bitmap.close).toHaveBeenCalledOnce();
  expect(results[2].bitmap.close).toHaveBeenCalledOnce();
  scheduler.close();
});

it('draws the cached parent under a fading child and stops animating after opaque coverage', () => {
  const renderer = new TileRenderer(vi.fn());
  const cache = renderer.scheduler.cache;
  const parent = { ...decoded(1), key: `${source.key}/1/0/0`, sourceKey: source.key, ready: 0, fade: 0 };
  const child = { ...decoded(), key: `${source.key}/0/0/0`, sourceKey: source.key, ready: 200, fade: 160 };
  cache.set(parent.key, parent);
  cache.set(child.key, child);
  const camera = new Map([['A', pane()]]);
  const draws: [unknown, number][] = [];
  const ctx = { globalAlpha: 1, save() {}, restore() {}, beginPath() {}, rect() {}, clip() {},
    drawImage(this: { globalAlpha: number }, image: unknown) { draws.push([image, this.globalAlpha]); },
  } as unknown as CanvasRenderingContext2D;
  renderer.update(camera, [source], 240, 1, false);
  expect(renderer.presentation('A')).toMatchObject({ targetLOD: 0, readyLOD: null, drawn: 0, visible: 1 });
  expect(renderer.draw(ctx, 'A', 240, 1, false)).toBe(true);
  expect(renderer.presentation('A')?.readyLOD).toBeNull();
  expect(draws).toEqual([[parent.bitmap, 1], [child.bitmap, 1 - .75 ** 3]]);
  draws.length = 0;
  renderer.update(camera, [source], 380, 1, false);
  expect(renderer.draw(ctx, 'A', 380, 1, false)).toBe(false);
  expect(renderer.presentation('A')).toMatchObject({ readyLOD: 0, drawn: 1 });
  expect(draws).toEqual([[child.bitmap, 1]]);
  renderer.update(new Map([['A', pane(-512)], ['B', pane(600)]]), [source], 400, 1, true);
  renderer.draw(ctx, 'A', 400, 1, true);
  renderer.draw(ctx, 'B', 400, 1, true);
  expect(renderer.presentation('A')).toMatchObject({ readyLOD: null, drawn: 0, visible: 1 });
  expect(renderer.presentation('B')).toMatchObject({ readyLOD: null, drawn: 0, visible: 0 });
  renderer.scheduler.close();
});

it('counts the short edge tile without requiring coverage beyond the image', () => {
  const renderer = new TileRenderer(vi.fn());
  const edge = decoded(0, 96, 96);
  Object.assign(edge.tile, { sourceWidth: 323, sourceHeight: 302, width: 323, height: 302 });
  const key = `${source.key}/0/96/96`;
  renderer.scheduler.cache.set(key, {
    ...edge, bitmap: bitmap(323, 302), key, sourceKey: source.key, ready: 0, fade: 0,
  });
  const drawImage = vi.fn();
  const ctx = { save() {}, restore() {}, beginPath() {}, rect() {}, clip() {}, drawImage } as unknown as CanvasRenderingContext2D;
  renderer.update(new Map([['A', pane(-49152, -49152)]]), [source], 1, 1, true);
  renderer.draw(ctx, 'A', 1, 1, true);
  expect(drawImage).toHaveBeenCalledWith(expect.anything(), 0, 0, 323, 302, 32, 0, 323, 302);
  expect(renderer.presentation('A')).toMatchObject({ visible: 1, drawn: 1, readyLOD: 0 });
  renderer.scheduler.close();
});

it('paints already decoded L0 at full opacity on the first panned frame across a boundary', () => {
  const renderer = new TileRenderer(vi.fn());
  const seed = (x: number, fade: number) => {
    const key = `${source.key}/0/${x}/0`;
    renderer.scheduler.cache.set(key, { ...decoded(0, x), key, sourceKey: source.key, ready: 100, fade });
  };
  seed(0, 160);
  seed(1, 0);
  renderer.update(new Map([['A', pane()]]), [source], 110, 1, false);
  renderer.update(new Map([['A', pane(-64)]]), [source], 120, 1, false);
  const opacity: number[] = [];
  const ctx = { globalAlpha: 1, save() {}, restore() {}, beginPath() {}, rect() {}, clip() {},
    drawImage(this: { globalAlpha: number }) { opacity.push(this.globalAlpha); },
  } as unknown as CanvasRenderingContext2D;
  expect(renderer.draw(ctx, 'A', 120, 1, false)).toBe(false);
  expect(opacity).toEqual([1, 1]);
  expect(renderer.presentation('A')).toMatchObject({ readyLOD: 0, visible: 2, drawn: 2 });
  renderer.scheduler.close();
});
