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
import type { OwnedPoly } from '../../lib/maskHistory';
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
  target.dispatchEvent(new MouseEvent(type, { clientX:x+20, clientY:y+30, button, detail, bubbles:true, cancelable:true }));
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
  expect(lines).toContainEqual([100,100]);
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
  expect(store.getRois()[1]).toEqual([[100,100],[200,100],[200,200],[250,250]]);
});
it('closes two left-click vertices with the transformed right-click position', () => {
  store.view={scale:2,ox:20,oy:40};
  click(100,100); click(200,100); mouse('contextmenu',200,200,2);
  expect(store.getRois()[0]).toEqual([[40,30],[90,30],[90,80]]);
  expect(store.pendingPts).toBeNull();
});
it('uses the right pane origin and preserves the active draft when clicking the opposite pane', async () => {
  store.compareMode='split'; store.paneA=1; store.paneB=1; store.activeSide='B';
  store.view={scale:2,ox:10,oy:20}; await nextTick();
  click(450,100); expect(store.pendingPts![0]).toEqual([20,40]);
  mouse('mousemove',550,150); expect(store.hoverPt).toEqual([70,65]);
  click(100,100); expect(store.activeSide).toBe('B'); expect(store.pendingPts).toHaveLength(1);
  key('keydown',' ','Space'); mouse('mousedown',550,150); mouse('mousemove',570,160); mouse('mouseup',570,160); key('keyup',' ','Space');
  expect(store.pendingPts![0]).toEqual([20,40]); expect(store.hoverPt).toEqual([70,65]);
});
it('keeps rectangle routing and ignores shortcuts typed in inputs', () => {
  store.setDrawTool('rect'); mouse('mousedown',50,50); mouse('mousemove',150,160); mouse('mouseup',150,160);
  expect(store.getRois()[0]).toEqual([[50,50],[150,50],[150,160],[50,160]]);
  store.setDrawTool('polygon'); triangle(); const input=document.createElement('input'); root.append(input);
  input.dispatchEvent(new KeyboardEvent('keydown',{key:'Backspace',bubbles:true})); expect(store.pendingPts).toHaveLength(3);
});

it('keeps an active pan exclusive when another button is pressed and recovers after window blur', () => {
  triangle(); const points=JSON.stringify(store.pendingPts);
  mouse('mousedown',300,300,1); click(400,400); mouse('mousemove',320,310,1);
  expect(JSON.stringify(store.pendingPts)).toBe(points); expect(store.view.ox).toBe(20);
  window.dispatchEvent(new Event('blur')); mouse('mousemove',350,350);
  expect(store.view.ox).toBe(20); expect(JSON.stringify(store.pendingPts)).toBe(points);
  click(450,400); expect(store.pendingPts).toHaveLength(4);
});
it('measures start snapping in CSS pixels at different zooms', () => {
  triangle(); store.view={scale:4,ox:0,oy:0};
  expect(store.polygonCanCloseAt([102.5,100])).toBe(true);
  expect(store.polygonCanCloseAt([103,100])).toBe(false);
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
