// @vitest-environment jsdom
import { createApp, nextTick, reactive, type App } from 'vue';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import Overlay from '../MssWaterOverlay.vue';

const record = { id: 1, token: 1, sceneId: 'pan', sceneDir: '/pan', stageKind: 'input',
  route: 'jpg', srcRev: 'pan-r1', W: 8, H: 4, thumb: { width: 4, height: 2 } };
const viewer = reactive({ activeRec: { ...record }, overlayMasterVisible: true, drawMode: false,
  panes: [{ rec: { ...record }, rect: { x: 12, y: 0, w: 50, h: 40 }, view: { ox: 3, oy: 4, scale: 2 }, side: 'left' }] });
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => viewer }));

const doc = { status: 'ready', version: 'mss-ndwi.v3', usage: 'viewer_preview_only', id: 'revision', profile: { threshold: 0.3 },
  sources: { pan: { preview_revision: 'pan-r1' } },
  alignment: { status: 'aligned', method: 'exact_embedded_geotiff_footprint', width: 8, height: 4 } };
let element: HTMLElement;
let app: App;

beforeEach(() => {
  viewer.activeRec = { ...record };
  viewer.overlayMasterVisible = true;
  element = document.createElement('div');
  app = createApp(Overlay);
  app.mount(element);
});

afterEach(() => {
  app.unmount();
  vi.unstubAllGlobals();
});

async function analyze(result: object) {
  const fetchMock = vi.fn(async () => ({ ok: true, json: async () => result }));
  vi.stubGlobal('fetch', fetchMock);
  element.querySelector('button')!.click();
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(fetchMock).toHaveBeenCalledWith('/api/scenes/pan/mss-water', expect.objectContaining({ method: 'POST' }));
}

it('projects the overlay within its pane and honors both visibility controls', async () => {
  await analyze(doc);
  expect(element.querySelector<HTMLImageElement>('img')?.style.left).toBe('3px');
  expect(element.querySelector<HTMLImageElement>('img')?.style.width).toBe('8px');
  expect(element.querySelector('img')?.getAttribute('src')).toBe('/api/scenes/pan/mss-water/revision/overlay.png');
  element.querySelector('button')!.click();
  await nextTick();
  expect(element.querySelector('img')).toBeNull();
  element.querySelector('button')!.click();
  await nextTick();
  expect(element.querySelector('img')).not.toBeNull();
  viewer.overlayMasterVisible = false;
  await nextTick();
  expect(element.querySelector('img')).toBeNull();
});

it('offers native-grid downloads without requesting an unaligned overlay', async () => {
  await analyze({ ...doc, alignment: { status: 'unaligned', detail: '未完成空间对齐' } });
  expect(element.textContent).toContain('未完成空间对齐');
  expect(element.querySelector('.water-pane img')).toBeNull();
  expect(element.querySelector('.water-native img')?.getAttribute('src')).toMatch(/\/mss-preview\.png$/);
  expect(element.querySelector('a[href$="/valid.tif"]')).not.toBeNull();
  viewer.activeRec.token += 1;
  await nextTick();
  expect(element.querySelector('a')).toBeNull();
});

it.each(['rpc_preview', 'rpc_ready'])('labels an %s overview and shows the native PAN window after loading', async status => {
  await analyze({ ...doc, alignment: { status, method: 'paired_rpc_nearest',
    width: 8, height: 4, assumed_height_m: 198.5 } });
  expect(element.textContent).toContain('假设高程 198.5 m');
  expect(element.textContent).toContain(status === 'rpc_ready' ? '可用于水面绘制' : '岸线待核验');
  expect(element.textContent).toContain('概览叠加');
  expect(element.querySelector('a[href$="/pan-water.tif"]')).toBeNull();
  await vi.waitFor(() => expect(element.querySelector('img[src*="rpc-window.png"]')).not.toBeNull());
  const native = element.querySelector<HTMLImageElement>('img[src*="rpc-window.png"]')!;
  expect(native.getAttribute('src')).toContain('?x=0&y=0&w=8&h=4');
  expect(native.style.display).toBe('none');
  native.dispatchEvent(new Event('load'));
  await nextTick();
  expect(element.textContent).toContain('原像素叠加');
  expect(element.querySelector<HTMLImageElement>('img[src$="/overlay.png"]')?.style.display).toBe('none');
  native.dispatchEvent(new Event('error'));
  await nextTick();
  expect(element.textContent).toContain('概览叠加');
});

it('requests a sampled PAN window when a zoomed overview is coarser than the display', async () => {
  const originalPane = viewer.panes[0];
  const large = { ...record, W: 8000, H: 4000, thumb: { width: 2000, height: 1000 } };
  viewer.activeRec = large;
  viewer.panes[0] = { ...originalPane, rec: large, rect: { ...originalPane.rect, w: 800, h: 400 },
    view: { ox: -300, oy: -180, scale: 1 } };
  try {
    await nextTick();
    await analyze({ ...doc, alignment: { status: 'rpc_ready', method: 'paired_rpc_nearest',
      width: large.W, height: large.H, assumed_height_m: 198.5 } });
    await vi.waitFor(() => expect(element.querySelector('img[src*="rpc-window.png"]')).not.toBeNull());
    const detail = element.querySelector<HTMLImageElement>('img[src*="rpc-window.png"]')!;
    expect(detail.getAttribute('src')).toContain('?x=1024&y=512&w=3584&h=2048&step=4');
    expect([detail.style.left, detail.style.top, detail.style.width, detail.style.height])
      .toEqual(['-44px', '-52px', '896px', '512px']);
    detail.dispatchEvent(new Event('load'));
    await nextTick();
    expect(element.textContent).toContain('视口叠加');
  } finally {
    viewer.panes[0] = originalPane;
  }
});

it('offers a retry when the native-grid asset expires after analysis', async () => {
  const result = { ...doc, alignment: { status: 'unaligned', detail: '未完成空间对齐' } };
  await analyze(result);
  element.querySelector('.water-native img')!.dispatchEvent(new Event('error'));
  await nextTick();
  expect(element.querySelector('.water-native')).toBeNull();
  expect(element.querySelector('[role="status"]')?.textContent).toContain('请重试');
  await analyze(result);
  expect(element.querySelector('.water-native img')).not.toBeNull();
});
