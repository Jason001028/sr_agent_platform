// @vitest-environment jsdom
import { createApp, nextTick, markRaw } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
vi.mock('../../router/index.js', () => ({ default: {} }));
vi.mock('../../components/MiniNavigator.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/ViewerBackdrop.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/ViewerHistoryNavigation.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/AgentAnnotationOverlay.vue', () => ({ default: { render: () => null } }));
vi.mock('../../components/DiffOverlay.vue', () => ({ default: { render: () => null } }));
import TifCanvas from '../../components/TifCanvas.vue';
import { useViewerStore, type ViewerRec } from '../viewer';
import { useMessageCenterStore } from '../messageCenter';
import { missingMaskMessage } from '../../lib/messageCenter';
import type { OwnedPoly } from '../../lib/maskHistory';
import { fitView, nativePreviewScale, paneRasterTransform, thumbToOrig } from '../../lib/viewMath';
import { rasterMask, rowIntervals } from '../../lib/maskgen';
let store: ReturnType<typeof useViewerStore>, root: HTMLDivElement, canvas: HTMLCanvasElement;
let app: ReturnType<typeof createApp>;
const fills: string[] = [];
const lines: number[][] = [];
const ctx: any = new Proxy({ fillStyle: '', fill() { fills.push(this.fillStyle); },
  lineTo(x: number, y: number) { lines.push([x,y]); },
  getImageData: () => ({ data: new Uint8ClampedArray(4) }),
}, { get(target, key) { return key in target ? Reflect.get(target,key) : (() => {}); } });
function mouse(type: string, x: number, y: number, button=0, detail=1) {
  const target = type === 'mousedown' || type === 'dblclick' || type === 'contextmenu' ? canvas : window;
  target.dispatchEvent(new MouseEvent(type === 'mousemove' ? 'pointermove' : type,
    { clientX:x+20, clientY:y+30, button, detail, bubbles:true, cancelable:true }));
}
function click(x: number,y: number,detail=1) { mouse('mousedown',x,y,0,detail); mouse('mouseup',x,y); }
function key(type: string, key: string, code=key) { window.dispatchEvent(new KeyboardEvent(type,{key,code,bubbles:true,cancelable:true})); }
function triangle() { click(100,100); click(200,100); click(200,200); }
beforeEach(async () => {
  const pinia=createPinia(); setActivePinia(pinia);
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  vi.stubGlobal('requestAnimationFrame', () => 1); vi.stubGlobal('cancelAnimationFrame', () => {});
  vi.spyOn(HTMLCanvasElement.prototype,'getContext').mockReturnValue(ctx);
  vi.spyOn(HTMLElement.prototype,'getBoundingClientRect').mockReturnValue({left:20,top:30,width:800,height:600,right:820,bottom:630,x:20,y:30,toJSON(){}});
  root=document.createElement('div'); document.body.append(root);
  app=createApp(TifCanvas); app.use(pinia); app.mount(root);
  store=useViewerStore();
  store.recs.push({id:1,name:'synthetic',W:1000,H:1000,thumb:markRaw(document.createElement('canvas')),maskRois:[]} as unknown as ViewerRec);
  store.activeId=1; store.setCanvasSize(800,600); store.view={scale:1,ox:0,oy:0};
  store.enterDraw(); await nextTick();
  canvas=root.querySelector('.view-canvas')!; fills.length=0; lines.length=0;
});
afterEach(() => { app.unmount(); root.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it('preserves the zoomed PAN centre when the residual picker changes toolbar height', () => {
  store.view = {scale: 4, ox: -320, oy: -160};
  store.pickingBand = true;
  store.setCanvasSize(800, 560);
  expect(store.view).toMatchObject({scale: 4, ox: -320, oy: -180});
  store.setCanvasSize(800, 600);
  expect(store.view).toMatchObject({scale: 4, ox: -320, oy: -160});
});

it.each([
  ['rect', 1], ['polygon', 1], ['rect', .75], ['polygon', .75],
] as const)('draws %s within one preview cell at %s native scale', (tool, scale) => {
  const rec = store.activeRec!;
  const W = 1031, H = 519, tw = 257, th = 129;
  Object.assign(rec, { W, H });
  Object.assign(rec.thumb!, { width: tw, height: th });
  store.setDrawTool(tool);
  store.view = { scale: nativePreviewScale(tw, th, W, H, 1) * scale, ox: -300.25, oy: -21.5 };
  const t = paneRasterTransform(store.view, tw, th, W, H, store.activePaneRect(), 1);
  const at = (type: string, x: number, y: number, button = 0) => {
    const event = new MouseEvent(type, { clientX: 20 + t.ox + (x + .5) * t.x,
      clientY: 30 + t.oy + (y + .5) * t.y, button, bubbles: true, cancelable: true });
    Object.defineProperty(event, 'pointerType', { value: 'mouse' });
    (type === 'pointerdown' ? canvas : window).dispatchEvent(event);
    if (!event.defaultPrevented) mouse(button === 2 ? 'contextmenu' : type === 'pointerdown' ? 'mousedown' : 'mouseup',
      Math.floor(event.clientX) - 20, Math.floor(event.clientY) - 30, button);
  };
  const points = [[511, 490], [512, 490], [512, 518], [511, 518]];
  if (tool === 'rect') {
    at('pointerdown', 512, 518);
    at('pointerup', 511, 490);
  } else {
    for (const [x, y] of points.slice(0, 3)) { at('pointerdown', x, y); at('pointerup', x, y); }
    at('pointerdown', 511, 518, 2);
  }
  const exported = store.buildMaskJson()!.polygons[0].points;
  expect(exported).toEqual(points);
  expect(rasterMask([exported], W, H).every((v, i) =>
    !!v === (i % W >= 511 && i % W <= 512 && Math.floor(i / W) >= 490))).toBe(true);
  store.undoRoi(); store.redoRoi();
  expect(store.buildMaskJson()!.polygons[0].points).toEqual(points);
});

it.each(['wand','rectBlock'] as const)('uses the fractional pointerdown location for %s', tool => {
  store.setDrawTool(tool);
  const down = vi.spyOn(store, 'onCanvasDownDraw').mockReturnValue(true);
  const event = new MouseEvent('pointerdown', { clientX: 26.75, clientY: 38.25, bubbles: true, cancelable: true });
  Object.defineProperty(event, 'pointerType', { value: 'mouse' });
  canvas.dispatchEvent(event);
  expect(event.defaultPrevented).toBe(true);
  expect(down).toHaveBeenCalledOnce();
  expect(down.mock.calls[0][2]).toEqual([22.5, 55]);
});

it('selects a native rectangle, exports every pixel across split views and undoes one ROI', async () => {
  const W = 1031, H = 519, tw = 257, th = 129;
  const dn = new Uint16Array(W * H).fill(1000);
  const rec = store.activeRec!;
  Object.assign(rec, { W, H, probe: markRaw({ W, H, image: { readRasters: async () => dn } }) });
  rec.thumb!.width = tw;
  rec.thumb!.height = th;
  store.recs.push({ ...rec, id: 2, maskRois: [] });
  store.compareMode = 'split';
  store.paneA = 2;
  store.paneB = 1;
  store.activeSide = 'B';
  store.setDrawTool('rectBlock');
  const messages = useMessageCenterStore();
  await store.genMask();
  await store.wandSelect(0, 0, [512, 250]);
  expect(store.getRois()).toHaveLength(0);
  const card = messages.messages.find(m => m.kind === 'rect-rejected')!;
  expect(JSON.parse(card.detail!.raw!)).toMatchObject({ seed: [512, 250], reason: 'weak' });
  const expected = new Uint8Array(W * H);
  for (let y = 130; y <= 375; y++) {
    expected.fill(1, y * W + 300, y * W + 714);
    dn.fill(42000, y * W + 300, y * W + 714);
  }
  dn[250 * W + 512] = 20;
  const { rect } = store.panes[1];
  for (const dpr of [1, 1.5, 2, 3.5]) {
    vi.stubGlobal('devicePixelRatio', dpr);
    const view = fitView(tw, th, rect.w, rect.h);
    store.setPaneView('B', view);
    const t = paneRasterTransform(view, tw, th, W, H, rect, 1);
    click(rect.x + t.ox + 512.5 * t.x, rect.y + t.oy + 250.5 * t.y);
    await vi.waitFor(() => expect(store.getRois()).toHaveLength(1));
    const polygons = store.buildMaskJson()!.polygons.map(p => p.points);
    expect(polygons).toEqual([[[300, 130], [713, 130], [713, 375], [300, 375]]]);
    expect(rasterMask(polygons, W, H).every((v, i) => v === expected[i])).toBe(true);
    expect(store.recs[1].maskRois).toHaveLength(0);
    expect(messages.pendingCount).toBe(0);
    store.undoRoi();
    expect(store.getRois()).toHaveLength(0);
  }
});

it('maps a stitched raw-window rectangle back to the original PAN grid', async () => {
  const W = 5103, H = 129;
  const tileSource = markRaw({
    asset: { id: 'test', sourceRev: 'v1' },
    info: { width: W, height: H, band: 1, tileSize: 512, sourceVersion: 'v1', rasterVersion: 'v1' }
  });
  Object.assign(store.activeRec!, { W, H, tileSource, srcRev: 'v1' });
  const expected = new Uint8Array(W * H);
  for (let y = 20; y <= 90; y++) expected.fill(1, y * W + 4001, y * W + 4202);
  const windows: number[] = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const query = new URL(url, 'http://localhost').searchParams;
    const [x, y, width, height] = ['x', 'y', 'width', 'height'].map(k => Number(query.get(k)));
    windows.push(x);
    const dn = Uint16Array.from({ length: width * height }, (_, i) =>
      expected[(y + Math.floor(i / width)) * W + x + i % width] ? 40272 : 2000);
    const header = { x, y, width, height, band: 1, sourceVersion: 'v1', rasterVersion: 'v1', dtype: '<u2', dnBytes: dn.byteLength };
    return new Response(dn, { headers: { 'X-SR-Raster-Window': JSON.stringify(header) } });
  });
  store.setDrawTool('rectBlock');
  await store.wandSelect(0, 0, [4096.5, 60.5]);
  expect(windows).toEqual(expect.arrayContaining([1007, 4096]));
  const polygons = store.buildMaskJson()!.polygons.map(p => p.points);
  expect(polygons).toEqual([[[4001, 20], [4201, 20], [4201, 90], [4001, 90]]]);
  expect(rasterMask(polygons, W, H).every((v, i) => v === expected[i])).toBe(true);
});

it('recovers the far end of a long block after an off-center click', async () => {
  const W = 7000, H = 180;
  const readRasters = vi.fn(async ({ window: [x, y, right, bottom] }) => {
    const width = right - x;
    const dn = new Uint16Array(width * (bottom - y)).fill(1100);
    for (let row = 40; row <= 120; row++) {
      const start = (row - y) * width;
      dn.fill(3000, start + 2100 - x, start + Math.min(right, 6701) - x);
    }
    return dn;
  });
  Object.assign(store.activeRec!, { W, H, probe: markRaw({ W, H, image: { readRasters } }) });
  store.setDrawTool('rectBlock');
  await store.wandSelect(0, 0, [3000, 80]);
  expect(store.buildMaskJson()!.polygons.map(p => p.points)).toEqual([
    [[2100, 40], [6700, 40], [6700, 120], [2100, 120]],
  ]);
  expect(readRasters).toHaveBeenCalledTimes(2);
});

it('does not export a truncated ROI at a dark stripe inside the 4096-column window', async () => {
  const W = 4500, H = 321;
  const readRasters = vi.fn(async ({ window: [, , width] }) => {
    const dn = new Uint16Array(width * H).fill(1100);
    for (let y = 40; y <= 280; y++) {
      dn.fill(42000, y * width + 40, (y + 1) * width);
      dn.fill(1200, y * width + 4084, y * width + 4089);
    }
    return dn;
  });
  Object.assign(store.activeRec!, { W, H, probe: markRaw({ W, H, image: { readRasters } }) });
  store.setDrawTool('rectBlock');
  await store.wandSelect(0, 0, [200, 160]);
  expect(readRasters).toHaveBeenCalledWith(expect.objectContaining({ window: [0, 0, 4096, H] }));
  expect(store.getRois()).toHaveLength(0);
  expect(store.buildMaskJson()!.polygons).toEqual([]);
});

it('discards superseded and cancelled rectangle reads', async () => {
  const W = 80, H = 80;
  const pending: ((dn: Uint16Array) => void)[] = [];
  const image = { readRasters: () => new Promise<Uint16Array>(resolve => pending.push(resolve)) };
  Object.assign(store.activeRec!, { W, H, probe: markRaw({ W, H, image }) });
  store.setDrawTool('rectBlock');
  const old = store.wandSelect(0, 0, [30, 30]);
  const next = store.wandSelect(0, 0, [33, 33]);
  const dn = Uint16Array.from({ length: W * H }, (_, i) => i % W >= 10 && i % W < 70 && i >= 800 && i < 5600 ? 700 : 100);
  pending[0](dn);
  await old;
  expect(store.getRois()).toHaveLength(0);
  store.setDrawTool('wand');
  pending[1](dn);
  await next;
  expect(store.getRois()).toHaveLength(0);
});

it('keeps the diagnostic in a single message card after a fragmented wand selection', async () => {
  const W = 149, H = 81;
  const rec = store.activeRec!;
  const dn = Uint16Array.from({ length: W * H }, (_, i) =>
    (i % W) % 2 === 0 || Math.floor(i / W) % 2 === 0 ? 49000 : 1100);
  Object.assign(rec, { W, H, probe: markRaw({ W, H, image: { readRasters: async () => dn } }) });
  store.setDrawTool('wand');
  const messages = useMessageCenterStore();
  await store.wandSelect(0, 0, [2.5, 2.5]);
  expect(messages.prompt?.kind).toBe('wand-too-complex');
  messages.dismissPrompt();
  expect(messages.pendingCount).toBe(1);
  await store.wandSelect(0, 0, [4.5, 4.5]);
  expect(messages.pendingCount).toBe(1);
  expect(messages.prompt?.occurrences).toBe(2);
  expect(store.getRois()).toHaveLength(0);
  expect(JSON.parse(messages.prompt!.detail!.raw)).toMatchObject({
    source: { size: [W, H], reader: 'local-tiff', seed: [4, 4] },
    window: { x: 0, y: 0, width: W, height: H },
    viewport: { devicePixelRatio: 1, scale: 1 },
    geometry: { initial: { components: 1 }, fallback: { limit: 2048 } },
  });
});

it('selects the bright plate and clears the resolved missing-mask card only for this image', async () => {
  const W = 131, H = 129;
  const rec = store.activeRec!;
  const dn = Uint16Array.from({ length: W * H }, (_, i) => {
    const x = i % W, y = Math.floor(i / W);
    return y < 127 ? 42000 + ((x + y) % 3) - 1 : 1250;
  });
  Object.assign(rec, { W, H, probe: markRaw({ W, H, image: { readRasters: async () => dn } }) });
  const messages = useMessageCenterStore();
  messages.report(missingMaskMessage({ groupKey: 'other', groupLabel: '另一张图', trigger: 'generate' }));
  await store.genMask();
  expect(messages.pendingCount).toBe(2);
  store.setDrawTool('wand');
  await store.wandSelect(0, 0, [30.5, 30.5]);
  expect(store.buildMaskJson()?.polygons.map(p => p.points)).toEqual([[[0, 0], [130, 0], [130, 126], [0, 126]]]);
  expect(messages.messages.map(message => message.id)).toEqual(['missing-mask:other']);
});

it('does not commit a pending native read after tolerance changes', async () => {
  const rec = store.activeRec!;
  const { W, H } = rec;
  let finish!: (dn: Uint16Array) => void;
  const image = { readRasters: () => new Promise<Uint16Array>(resolve => { finish = resolve; }) };
  rec.probe = markRaw({ W, H, image }) as unknown as ViewerRec['probe'];
  store.setDrawTool('wand');
  const selection = store.wandSelect(0, 0, [30.5, 30.5]);
  store.wandTol = 0;
  finish(new Uint16Array(W * H).fill(1000));
  await selection;
  expect(store.getRois()).toHaveLength(0);
});

it('keeps a UInt16 rectangle across display levels, split origins and mask history', async () => {
  const W = 1031, H = 519, tw = 257, th = 129;
  const values = new Uint16Array(W * H).fill(1000);
  // A rectangle spans the 512 seam and runs up to the incomplete bottom tile.
  for (let y = 497; y < H; y++) values.fill(50000, y * W + 505, y * W + 529);
  const readRasters = vi.fn(async () => values);
  const rec = store.activeRec!;
  Object.assign(rec, { W, H, probe: markRaw({ W, H, image: {
    getSamplesPerPixel: () => 1, getBitsPerSample: () => [16], readRasters,
  } }) });
  rec.thumb!.width = tw;
  rec.thumb!.height = th;
  store.recs.push({ ...rec, id: 2, maskRois: [] });
  store.compareMode = 'split';
  store.paneA = 2;
  store.paneB = 1;
  store.activeSide = 'B';
  store.setDrawTool('wand');
  const { rect } = store.panes[1];
  const native = nativePreviewScale(tw, th, W, H, 1);
  let saved: ReturnType<typeof store.buildMaskJson>;
  for (const [index, view] of [
    fitView(tw, th, rect.w, rect.h), { scale: native / 4, ox: -10.25, oy: -70.625 },
    { scale: native / 2, ox: -110.25, oy: -230.625 }, { scale: native, ox: -360.25, oy: -300.625 },
  ].entries()) {
    store.stretchMode = (['linear', 'equal', 'sqrt', 'log'] as const)[index];
    store.setPaneView('B', view);
    const t = paneRasterTransform(view, tw, th, W, H, rect, 1);
    // Rounding this outermost foreground centre selects background or leaves the image.
    click(rect.x + t.ox + 528.5 * t.x, rect.y + t.oy + 518.5 * t.y);
    await vi.waitFor(() => expect(store.getRois()).toHaveLength(1));
    const mask = store.buildMaskJson()!;
    saved ??= mask;
    expect(mask).toEqual(saved);
    const points = mask.polygons[0].points;
    expect(rowIntervals([points], 496)).toEqual([]);
    expect(rowIntervals([points], 497)).toEqual([[505, 528]]);
    expect(rowIntervals([points], 518)).toEqual([[505, 528]]);
    expect(rowIntervals([points], 519)).toEqual([]);
    await nextTick();
    expect(lines).toContainEqual([t.ox + 528.5 * t.x, t.oy + 518.5 * t.y]);
    store.undoRoi();
    expect(store.getRois()).toHaveLength(0);
    store.redoRoi();
    expect(store.buildMaskJson()).toEqual(mask);
    store.clearRois();
  }
  expect(readRasters).toHaveBeenCalledTimes(4);
  expect(readRasters).toHaveBeenCalledWith({ samples: [0], window: [0, 0, W, H], interleave: true });
  const legacy: OwnedPoly = [[12.3, 23.4], [34.5, 23.4], [34.5, 56.7]];
  store.addMaskPolygon(rec.id, legacy);
  expect(store.buildMaskJson()!.polygons[0].points).toEqual(legacy.map(([x, y]) => thumbToOrig(x, y, W, H, tw, th)));
});
it('copies original pixel coordinates from the right-click position', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  store.exitDraw();
  mouse('contextmenu', 60, 30, 2);
  await nextTick();
  const item = root.querySelector<HTMLButtonElement>('.copy-coordinate-menu');
  expect(item?.textContent).toBe('复制坐标');
  item?.click();
  await nextTick();
  expect(writeText).toHaveBeenCalledExactlyOnceWith('200,200');
  expect(root.querySelector('.copy-coordinate-menu')).toBeNull();
  mouse('contextmenu', 350, 250, 2);
  await nextTick();
  expect(root.querySelector('.copy-coordinate-menu')).toBeNull();
});

it('copies coordinates for the clicked split pane without switching the active side', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  store.exitDraw();
  store.recs.push({ ...store.recs[0], id: 2, W: 3000, H: 1500 });
  store.compareMode = 'split';
  store.paneA = 1;
  store.paneB = 2;
  store.activeSide = 'A';
  await nextTick();
  store.setPaneView('B', { scale: 2, ox: 10, oy: 20 });
  mouse('contextmenu', store.panes[1].rect.x + 50, 60, 2);
  await nextTick();
  root.querySelector<HTMLButtonElement>('.copy-coordinate-menu')?.click();
  expect(writeText).toHaveBeenCalledExactlyOnceWith('200,200');
  expect(store.activeSide).toBe('A');
});

it('copies coordinates on HTTP when the modern clipboard API is unavailable', async () => {
  vi.stubGlobal('navigator', {});
  const copy = vi.fn(() => (document.activeElement as HTMLTextAreaElement).value === '200,200');
  const original = Object.getOwnPropertyDescriptor(document, 'execCommand');
  Object.defineProperty(document, 'execCommand', { configurable: true, value: copy });
  try {
    store.exitDraw();
    mouse('contextmenu', 60, 30, 2);
    await nextTick();
    root.querySelector<HTMLButtonElement>('.copy-coordinate-menu')?.click();
    expect(copy).toHaveBeenCalledExactlyOnceWith('copy');
    expect(document.querySelector('textarea')).toBeNull();
  } finally {
    if (original) Object.defineProperty(document, 'execCommand', original);
    else Reflect.deleteProperty(document, 'execCommand');
  }
});

it('defaults to polygon; fills only dynamic closed predictions after two anchors without committing', async () => {
  click(100,100); mouse('mousemove',200,200); await nextTick();
  expect(fills).not.toContain('rgba(217,71,82,0.14)');
  click(200,100); mouse('mousemove',200,200); await nextTick();
  expect(fills).toContain('rgba(217,71,82,0.14)');
  expect(lines).toContainEqual([333.5 * .3, 666.5 * .15]);
  expect(store.getRois()).toHaveLength(0); expect(store.drawTool).toBe('polygon');
});

it('prepares the PAN after the first valid committed polygon and reuses that revision', () => {
  const request = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'ready' }) });
  vi.stubGlobal('fetch', request);
  Object.assign(store.recs[0], { sceneId: 'scene', srcRev: 'v1', lqPath: '/array/scene' });
  store.addMaskPolygon(1, [[10, 10], [20, 20], [30, 30]]);
  triangle();
  expect(request).not.toHaveBeenCalled();
  store.closePolygon();
  expect(request).toHaveBeenCalledExactlyOnceWith('/api/scenes/scene/prepare-pan?revision=v1', { method: 'POST' });
  store.clearRois();
  triangle();
  store.closePolygon();
  expect(request).toHaveBeenCalledTimes(1);
});

it('retries busy and failed PAN prebuilds without repeating a ready revision', async () => {
  vi.useFakeTimers();
  try {
    const request = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'busy' }) })
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ok: true, json: async () => ({ status: 'ready' }) });
    vi.stubGlobal('fetch', (url: string, options?: RequestInit) =>
      url === '/api/scenes/scene/prepare-pan?revision=v1'
        ? request(url, options)
        : Promise.resolve(new Response(null, { status: 404 })),
    );
    Object.assign(store.recs[0], { sceneId: 'scene', srcRev: 'v1', lqPath: '/array/scene' });
    triangle();
    store.closePolygon();
    await vi.advanceTimersByTimeAsync(1999);
    expect(request).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(request).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(5000);
    expect(request).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(30000);
    expect(request).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it('commits sixteen disjoint automatic polygons as one history step, retaining manual ROIs and redo', async () => {
  triangle(); store.closePolygon();
  const hand = JSON.stringify(store.getRois());
  const polygons: OwnedPoly[] = Array.from({ length: 16 }, (_, i) => {
    const left = 1 + i * 8;
    const p: OwnedPoly = [[left, 1], [left + 4, 1], [left + 4, 5]];
    p.autoDiff = { source:'auto_diff', analysis_id:'analysis', image_id:1, group_id:'group',
      region_id:'r'+i, parameter_version:'v1', initial_points:JSON.stringify(p), needs_review:false };
    return p;
  });
  expect(await store.addMaskPolygonBatch(1, polygons, 'analysis')).toBe(true);
  expect(store.getRois()).toHaveLength(17);
  expect(await store.addMaskPolygonBatch(1, polygons, 'analysis')).toBe(true);
  expect(store.getRois()).toHaveLength(17);
  store.undoRoi();
  expect(JSON.stringify(store.getRois())).toBe(hand);
  expect(store.canRedoMask).toBe(true);
  store.redoRoi(); expect(store.getRois()).toHaveLength(17);
  store.clearRois(); expect(store.getRois()).toHaveLength(0);
  store.undoRoi(); expect(store.getRois()).toHaveLength(17);
});

it('merges overlapping auto and manual regions in one undo step', async () => {
  store.addMaskPolygon(1, [[10,10],[20,10],[20,20],[10,20]]);
  const hand = store.buildMaskJson();
  const automatic: OwnedPoly = [[15,10],[25,10],[25,20],[15,20]];
  automatic.autoDiff = { source:'auto_diff', analysis_id:'a', image_id:1, group_id:'g',
    region_id:'r', parameter_version:'v1', initial_points:JSON.stringify(automatic), needs_review:false };
  expect(await store.addMaskPolygonBatch(1, [automatic], 'a')).toBe(true);
  expect(store.getRois()).toHaveLength(1);
  store.undoRoi();
  expect(store.buildMaskJson()).toEqual(hand);
  store.redoRoi();
  expect(store.getRois()).toHaveLength(1);
});

it('keeps a hole in the mask when the merged outline would fill it', async () => {
  store.addMaskPolygon(1, [[10,10],[30,10],[30,15],[10,15]]);
  store.addMaskPolygon(1, [[10,10],[15,10],[15,30],[10,30]]);
  store.addMaskPolygon(1, [[25,10],[30,10],[30,30],[25,30]]);
  const automatic: OwnedPoly = [[10,25],[30,25],[30,30],[10,30]];
  automatic.autoDiff = { source:'auto_diff', analysis_id:'a', image_id:1, group_id:'g',
    region_id:'r', parameter_version:'v1', initial_points:JSON.stringify(automatic), needs_review:false };
  expect(await store.addMaskPolygonBatch(1, [automatic], 'a')).toBe(true);
  expect(store.getRois()).toHaveLength(4);
});

it('shows 100 percent after applying a manual merge and before closing the overlay', async () => {
  vi.useFakeTimers();
  try {
    store.addMaskPolygon(1, [[10,10],[20,10],[20,20],[10,20]]);
    store.addMaskPolygon(1, [[15,10],[25,10],[25,20],[15,20]]);
    const merging = store.mergeRois();
    await vi.advanceTimersByTimeAsync(100);
    expect(store.getRois()).toHaveLength(1);
    expect(store.overlay).toMatchObject({ visible: true, progress: 100, sub: '合并完成' });
    await vi.advanceTimersByTimeAsync(240);
    await merging;
    expect(store.overlay.visible).toBe(false);
  } finally {
    vi.useRealTimers();
  }
});

it('refuses a batch while a hand-drawn draft is open or the target is not active', async () => {
  triangle();
  const p: OwnedPoly = [[1,1],[6,1],[6,6]];
  expect(await store.addMaskPolygonBatch(1, [p], 'a')).toBe(false);
  expect(store.getRois()).toHaveLength(0);
  store.pendingPts = null; store.activeId = 99;
  expect(await store.addMaskPolygonBatch(1, [p], 'a')).toBe(false);
});
it.each([0,1])('pans with Space-left or middle without changing anchors (button %s)', async button => {
  Object.assign(store.activeRec!.thumb!, { width: 1000, height: 1000 });
  triangle(); const points=JSON.stringify(store.pendingPts);
  if (button===0) key('keydown',' ','Space');
  mouse('mousedown',300,300,button); mouse('mousemove',350,320,button);
  key('keydown','Enter'); mouse('contextmenu',350,320,2);
  mouse('mouseup',350,320,button); key('keyup',' ','Space'); await nextTick();
  expect(store.view.ox).toBe(50); expect(store.view.oy).toBe(20);
  expect(JSON.stringify(store.pendingPts)).toBe(points); expect(store.getRois()).toHaveLength(0);
  expect(store.hoverPt).toEqual([300,300]);
  click(400,350); expect(store.pendingPts![3]).toEqual([350,330]);
});
it('zooms around the cursor during drawing and recomputes preview without moving vertices', async () => {
  Object.assign(store.activeRec!.thumb!, { width: 1000, height: 1000 });
  triangle(); const points=JSON.stringify(store.pendingPts);
  let frame: FrameRequestCallback | undefined;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { frame = callback; return 1; });
  canvas.dispatchEvent(new WheelEvent('wheel',{clientX:320,clientY:330,deltaY:-100,bubbles:true,cancelable:true}));
  const start = performance.now();
  frame?.(start + 40);
  expect(store.view.scale).toBeGreaterThan(1);
  expect(store.view.scale).toBeLessThan(1.2);
  expect(store.hoverPt![0]*store.view.scale+store.view.ox).toBeCloseTo(300);
  frame?.(start + 130);
  await nextTick(); expect(store.view.scale).toBeCloseTo(1.2);
  expect(store.hoverPt![0]*1.2+store.view.ox).toBeCloseTo(300);
  expect(JSON.stringify(store.pendingPts)).toBe(points); expect(store.getRois()).toHaveLength(0);
});
it('undoes the last vertex and cancels only the draft', () => {
  triangle(); key('keydown','Enter'); triangle(); key('keydown','Backspace');
  expect(store.pendingPts).toHaveLength(2); key('keydown','Escape');
  expect(store.pendingPts).toBeNull(); expect(store.getRois()).toHaveLength(1); expect(store.drawMode).toBe(true);
});
it('snaps within 11 CSS pixels and closes without a duplicate vertex', async () => {
  triangle(); mouse('mousemove',105,102); await nextTick();
  expect(root.querySelector('.polygon-close-hint')).not.toBeNull();
  click(105,102); expect(store.getRois()[0]).toHaveLength(3); expect(store.pendingPts).toBeNull();
});
it('double click adds only the first click and right click adds the closing vertex', () => {
  click(100,100); click(200,100); click(200,200); click(200,200,2); mouse('dblclick',200,200,0,2);
  expect(store.getRois()[0]).toHaveLength(3);
  triangle(); mouse('contextmenu',250,250,2); expect(store.getRois()).toHaveLength(2);
  expect(store.buildMaskJson()!.polygons[1].points).toEqual([[333,666],[666,666],[666,999],[833,999]]);
});
it('closes two left-click vertices with the transformed right-click position', () => {
  store.view={scale:2,ox:20,oy:40};
  click(100,100); click(200,100); mouse('contextmenu',200,200,2);
  expect(store.buildMaskJson()!.polygons[0].points).toEqual([[133,200],[300,200],[300,533]]);
  expect(store.pendingPts).toBeNull();
});
it('uses the right pane origin and preserves the active draft when clicking the opposite pane', async () => {
  store.compareMode='split'; store.paneA=1; store.paneB=1; store.activeSide='B';
  store.view={scale:2,ox:10,oy:20}; await nextTick();
  click(450,100); expect(store.pendingPts![0]).toEqual([66,266]);
  mouse('mousemove',550,150); expect(store.hoverPt).toEqual([233,433]);
  click(100,100); expect(store.activeSide).toBe('B'); expect(store.pendingPts).toHaveLength(1);
  key('keydown',' ','Space'); mouse('mousedown',550,150); mouse('mousemove',570,160); mouse('mouseup',570,160); key('keyup',' ','Space');
  expect(store.pendingPts![0]).toEqual([66,266]); expect(store.hoverPt).toEqual([233,433]);
});
it('keeps rectangle routing and ignores shortcuts typed in inputs', () => {
  store.setDrawTool('rect'); mouse('mousedown',50,50); mouse('mousemove',150,160); mouse('mouseup',150,160);
  expect(store.buildMaskJson()!.polygons[0].points).toEqual([[166,333],[500,333],[500,999],[166,999]]);
  store.setDrawTool('polygon'); triangle(); const input=document.createElement('input'); root.append(input);
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Backspace',bubbles:true})); expect(store.pendingPts).toHaveLength(3);
});

it('keeps an active pan exclusive when another button is pressed and recovers after window blur', () => {
  Object.assign(store.activeRec!.thumb!, { width: 1000, height: 1000 });
  triangle(); const points=JSON.stringify(store.pendingPts);
  mouse('mousedown',300,300,1); click(400,400); mouse('mousemove',320,310,1);
  expect(JSON.stringify(store.pendingPts)).toBe(points); expect(store.view.ox).toBe(20);
  window.dispatchEvent(new Event('blur')); mouse('mousemove',350,350);
  expect(store.view.ox).toBe(20); expect(JSON.stringify(store.pendingPts)).toBe(points);
  click(450,400); expect(store.pendingPts).toHaveLength(4);
});
it('measures start snapping in CSS pixels at different zooms', () => {
  triangle(); store.view={scale:4,ox:0,oy:0};
  expect(store.polygonCanCloseAt([342,666])).toBe(true);
  expect(store.polygonCanCloseAt([343,666])).toBe(false);
});
it('does not route a rejected product-pane click to the input image', async () => {
  store.recs.push({...store.recs[0],id:2,stageKind:'product',maskRois:[]} as ViewerRec);
  store.compareMode='split'; store.paneA=1; store.paneB=2; await nextTick();
  click(500,100); expect(store.activeSide).toBe('A'); expect(store.pendingPts).toBeNull();
  expect(store.getRois()).toHaveLength(0);
});
it('temporary panning never invokes delete or starts a rectangle', () => {
  for (const tool of ['rect','del'] as const) {
    store.setDrawTool(tool); const down=vi.spyOn(store,'onCanvasDownDraw');
    mouse('mousedown',300,300,1); mouse('mousemove',320,310,1); mouse('mouseup',320,310,1);
    expect(down).not.toHaveBeenCalled(); expect(store.pendingRect).toBeNull(); down.mockRestore();
  }
});
