/**
 * stores/diff.ts 行为测试 —— 覆盖复审里已证实的交互缺陷：
 *
 * 1. 分析期间改参数**或换像素（srcRev/token）** → 旧响应必须丢弃；
 * 2. 结果与显示图层在解码完成后一次性发布，解码期间失效则什么都不装；
 * 3. 「加入掩码 / 定位」必须绑定**产生结果**的影像与像素代次，不能跟着后来换掉的配对走；
 * 4. 羽化切换要立即重建显示层。
 *
 * 图形层用最小 Canvas/Image 假实现，只保留数据通路，不测像素观感。
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { nextTick, reactive } from 'vue';
import { createPinia, setActivePinia } from 'pinia';

const mocks = vi.hoisted(() => ({ viewer: null as any, api: vi.fn(), siblings: vi.fn(), clip: vi.fn(), checkWater: vi.fn(),
  clipLand: vi.fn(), checkLand: vi.fn() }));

vi.mock('../viewer', () => ({ useViewerStore: () => mocks.viewer }));
vi.mock('../../lib/api.js', () => ({
  apiDiffAnalyze: (...args: unknown[]) => mocks.api(...args),
  apiSceneSiblings: (...args: unknown[]) => mocks.siblings(...args),
}));
vi.mock('../../lib/scene.js', () => ({ loadSrConfig: () => ({}) }));
vi.mock('../../lib/mssWater', () => ({
  clipToPanWater: (...args: unknown[]) => mocks.clip(...args),
  checkPanWater: (...args: unknown[]) => mocks.checkWater(...args),
  clipToPanLand: (...args: unknown[]) => mocks.clipLand(...args),
  checkPanLand: (...args: unknown[]) => mocks.checkLand(...args),
}));

import { AUTO_DRAW_ANIMATION_MS, useDiffStore } from '../diff';
import { useMessageCenterStore } from '../messageCenter';
import { agentRepairSettings, DEFAULT_AGENT_REPAIR_SETTINGS } from '../../lib/agentRepairSettings';
import type { DiffResult } from '../../lib/diffLocate';
import { thumbToOrig } from '../../lib/viewMath';

class FakeCtx {
  data: Uint8ClampedArray | null = null;
  globalCompositeOperation = 'source-over';
  globalAlpha = 1;
  fillStyle = '';
  imageSmoothingEnabled = true;
  filter = 'none';
  putImageData(img: { data: Uint8ClampedArray }) {
    this.data = new Uint8ClampedArray(img.data);
  }
  getImageData(_x: number, _y: number, w: number, h: number) {
    const size = w * h * 4;
    return {
      data: this.data && this.data.length === size
        ? this.data : new Uint8ClampedArray(size),
      width: w,
      height: h,
    };
  }
  drawImage(src: any) {
    const data = src?.ctx?.data ?? src?.data;
    if (data) this.data = new Uint8ClampedArray(data);
  }
  fillRect() {
    if (this.globalCompositeOperation === 'source-in' && this.data) {
      for (let i = 0; i < this.data.length; i += 4) {
        if (this.data[i + 3] > 0) {
          this.data[i] = 224; this.data[i + 1] = 86; this.data[i + 2] = 50;
        }
      }
    }
  }
}

class FakeCanvas {
  width = 1;
  height = 1;
  ctx = new FakeCtx();
  getContext() { return this.ctx; }
  toDataURL() { return 'data:image/png;base64,AAAA'; }
}

class FakeImage {
  width = 2;
  height = 2;
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  set src(_v: string) {
    if (holdImages) imageQueue.push(this);
    else queueMicrotask(() => this.onload?.());
  }
}

/** 结果图层解码的阶段控制：需要模拟「解码期间改参数」时先挂起。 */
let holdImages = false;
const imageQueue: FakeImage[] = [];
function flushImages(): void {
  holdImages = false;
  for (const img of imageQueue.splice(0)) img.onload?.();
}

function rec(id: number, name: string) {
  const w = 32;
  const h = 32;
  const src = new Float32Array(w * h);
  for (let i = 0; i < src.length; i++) src[i] = ((i + id * 7) % 29) / 29;
  return {
    id, name, src, srcw: w, srch: h, nbands: 1, W: w, H: h,
    thumb: { width: 16, height: 16 }, pending: false, sceneId: 's' + id,
    srcRev: 'v1', tourIdentity: {id,sequence:'fixture',role:id===1?'pan':'nosr',width:w,height:h,sourceRevision:'v1'},
  } as any;
}

/** 场景卡：给 rec 补上场景目录与环节（延续到下一景按这两项分组、按角色配对）。 */
function sceneRec(
  id: number, name: string, sceneDir: string,
  stageKind?: 'input' | 'product' | 'nosr', stageLabel = '',
) {
  const r = rec(id, name);
  r.sceneDir = sceneDir;
  r.stageKind = stageKind;
  r.stageLabel = stageLabel;
  return r;
}

function fakeResult(overrides: Partial<DiffResult> = {}): DiffResult {
  return {
    operation: 'difference-localization',
    method: 'absdiff',
    source: 'preview',
    imageA: {
      id: 1, name: 'PAN', sourceWidth: 32, sourceHeight: 32,
      thumbWidth: 16, thumbHeight: 16, gridWidth: 32, gridHeight: 32,
    },
    imageB: {
      id: 2, name: 'PAN_old', sourceWidth: 32, sourceHeight: 32,
      thumbWidth: 16, thumbHeight: 16, gridWidth: 32, gridHeight: 32,
    },
    analysisGrid: {
      width: 32, height: 32, origin: [0, 0], scaleA: [1, 1], scaleB: [1, 1],
      mode: 'preview',
    },
    differenceMap: 'data:image/png;base64,AAAA',
    binaryMask: 'data:image/png;base64,AAAA',
    regions: [{
      id: 'r001', rank: 1, areaPx: 100, relativeArea: 0.1,
      bbox: [4, 4, 10, 10], centroid: [9, 9], meanDiff: 0.5, maxDiff: 0.8,
      rankScore: 5, contour: [[4, 4], [14, 4], [14, 14], [4, 14]],
      contourKind: 'exact', holes: 0,
    }],
    truncated: false,
    coverage: { validPixels: 1024, gridPixels: 1024, validRatio: 1 },
    parameters: {
      method: 'absdiff', sensitivity: 'standard', threshold: 0.12, minAreaPx: 64,
      blur: true, openKernel: 3, closeKernel: 5, ssimWindow: 7,
      ssimGaussian: false, backend: 'scipy',
    },
    warnings: [],
    elapsedMs: 10,
    ...overrides,
  } as DiffResult;
}

function makeViewer() {
  const a = rec(1, 'PAN');
  const b = rec(2, 'PAN_old');
  const c = rec(3, 'OTHER');
  const state: any = reactive({
    recs: [a, b, c],
    activeRec: a,
    panes: [{ side: 'A', rec: a, rect: { x: 0, y: 0, w: 800, h: 600 }, view: { scale: 1, ox: 0, oy: 0 }, active: true }],
    split: false,
    paneB: null,
    compareMode: 'none',
    compareOn: false,
    drawMode: false,
    renderTick: 0,
    focusPaneRect: vi.fn(() => true),
    addMaskPolygon: vi.fn(() => true),
    openComparePair: vi.fn(() => true),
    ensureSceneImage: vi.fn(() => null),
    ensureCardPixels: vi.fn(async () => true),
    activate: vi.fn(async (id: number) => {
      state.activeRec = state.recs.find((r: any) => r.id === id);
      state.panes = [{ side: 'A', rec: state.activeRec, rect: { x: 0, y: 0, w: 800, h: 600 }, view: { scale: 1, ox: 0, oy: 0 }, active: true }];
    }),
  });
  return state;
}

describe('LTD integration', () => {
  function setup() {
    const a=mocks.viewer.recs[0],b=mocks.viewer.recs[1];
    a.stageKind='input';b.stageKind='nosr';b.name='PAN_NOSR';
    a.sceneDir=b.sceneDir='/fixture';
    const diff=useDiffStore();diff.setPair(1,2);diff.method='smart';
    return diff;
  }
  function answer(req:any) {
    return fakeResult({method:'smart',source:req.precision==='source-roi'?'source-roi':'source-grid',
      imageA:{...fakeResult().imageA,...req.image_a},imageB:{...fakeResult().imageB,...req.image_b},
      analysisGrid:{...fakeResult().analysisGrid,mode:req.precision==='source-roi'?'source':'preview'},
      scoreSemantics:'relative-texture-loss-not-probability',algorithmVersion:'experimental'});
  }
  it('uses real DN source-grid with explicit roles and no PNG upload; display controls do not reanalyze',async()=>{
    const diff=setup();mocks.api.mockImplementation(async(_cfg,req)=>answer(req));
    expect(await diff.analyze()).toBe(true);
    const req=mocks.api.mock.calls[0][1];
    expect(req.precision).toBe('source-grid');expect(req.referenceSide).toBe('B');
    expect(req.image_a.grayPng).toBeUndefined();expect(req.maxEdge).toBe(2048);
    const result=diff.result;
    diff.opacity=.2;diff.displayThreshold=.7;diff.boundariesVisible=false;await nextTick();
    expect(mocks.api).toHaveBeenCalledTimes(1);expect(diff.result).toBe(result);
    expect(diff.opacity).toBe(.2);expect(diff.stale).toBe(false);
  });
  it('refines the bound source ROI and restores the overview',async()=>{
    const diff=setup();mocks.api.mockImplementation(async(_cfg,req)=>answer(req));
    await diff.analyze();const overview=diff.result;
    expect(await diff.refineRegion('r001')).toBe(true);
    expect(mocks.api.mock.calls[1][1].precision).toBe('source-roi');
    expect(mocks.api.mock.calls[1][1].image_a.sourceRevision).toBe('v1');
    expect(diff.result?.source).toBe('source-roi');
    await diff.restorePreview();expect(diff.result).toBe(overview);
  });
  it.each(['GF07B04', 'JXGF07D03'])('treats %s PAN_ori.tif as the LTD reference on either side', async (satellite) => {
    const diff = setup();
    const [pan, original] = mocks.viewer.recs;
    pan.name = 'PAN.tif';
    original.name = 'PAN_ori.tif';
    original.stageKind = undefined;
    pan.tourIdentity = original.tourIdentity = undefined;
    pan.sceneDir = original.sceneDir = `/production/${satellite}_PMS_L1`;
    mocks.api.mockImplementation(async (_cfg, req) => answer(req));
    expect(diff.smartPairReason).toBe('');
    expect(await diff.analyze()).toBe(true);
    expect(mocks.api.mock.calls.at(-1)?.[1].referenceSide).toBe('B');
    diff.setPair(2, 1);
    expect(await diff.analyze()).toBe(true);
    expect(mocks.api.mock.calls.at(-1)?.[1].referenceSide).toBe('A');
  });
  it('keeps PAN_ori.tif outside the LTD reference roles for GF04', () => {
    const diff = setup();
    const [pan, original] = mocks.viewer.recs;
    pan.name = 'PAN.tif';
    original.name = 'PAN_ori.tif';
    original.stageKind = undefined;
    pan.tourIdentity = original.tourIdentity = undefined;
    pan.sceneDir = original.sceneDir = '/production/GF04_PMS_L1';
    expect(diff.smartPairReason).toContain('PAN 本体与 NOSR');
  });
  it('rejects old/other roles and protects unrefined candidates from Mask insertion',async()=>{
    const diff=setup();mocks.viewer.recs[1].tourIdentity.role='pan_old';mocks.viewer.recs[1].stageKind='input';
    expect(await diff.analyze()).toBe(false);expect(mocks.api).not.toHaveBeenCalled();
    mocks.viewer.recs[1].tourIdentity.role='nosr';mocks.viewer.recs[1].stageKind='nosr';
    mocks.api.mockImplementation(async(_cfg,req)=>answer(req));await diff.analyze();
    expect(diff.addRegionToMask('r001')).toBe(false);expect(mocks.viewer.addMaskPolygon).not.toHaveBeenCalled();
  });
  it('aborts a request and ignores its late result after switching image',async()=>{
    const diff=setup();let finish!:(v:any)=>void;
    mocks.api.mockImplementation((_cfg,req)=>new Promise(resolve=>{finish=()=>resolve(answer(req));}));
    const pending=diff.analyze();await Promise.resolve();
    const signal=mocks.api.mock.calls[0][2] as AbortSignal;
    diff.setPair(1,3);expect(signal.aborted).toBe(true);finish(null);await pending;
    expect(diff.result).toBeNull();expect(diff.busy).toBe(false);
  });
  it('passes the same advanced settings to the three-method comparison', async()=>{
    const diff=setup();diff.parallelCompare=true;
    diff.advanced={...diff.advanced,blur:false,ssimWindow:9,ssimGaussian:true};
    mocks.api.mockImplementation(async(_cfg,req)=>answer(req));
    expect(await diff.analyze()).toBe(true);
    expect(mocks.api.mock.calls[0][1]).toMatchObject({compare:true,blur:false,ssimWindow:9,ssimGaussian:true});
  });
  it('cancels native requests when a texture parameter changes and does not stick in analyzing state',async()=>{
    const diff=setup();let finish!:(v:any)=>void;
    mocks.api.mockImplementation((_cfg,req)=>new Promise(resolve=>{finish=()=>resolve(answer(req));}));
    const pending=diff.analyze();await Promise.resolve();
    const signal=mocks.api.mock.calls[0][2] as AbortSignal;
    diff.smartOptions.window=31;
    expect(signal.aborted).toBe(true);expect(diff.analysisState).toBe('已取消');
    finish(null);await pending;
    expect(diff.result).toBeNull();expect(diff.busy).toBe(false);
  });
  it('disables native refinement for reversed pairs before sending a request',async()=>{
    const diff=setup();diff.setPair(2,1);
    expect(diff.nativeRefineReason).toContain('PAN 本体选为 A');
    expect(await diff.scanNativeVisible()).toBe(false);
    expect(diff.error).toContain('PAN 本体选为 A');expect(mocks.api).not.toHaveBeenCalled();
  });
  it('does not accept unrelated scene groups with missing sequence identities',async()=>{
    const diff=setup();
    mocks.viewer.recs[0].tourIdentity={role:'pan'};
    mocks.viewer.recs[1].tourIdentity={role:'nosr'};
    mocks.viewer.recs[1].sceneDir='/different-scene';
    mocks.viewer.recs[1].lqPath='/different-scene';
    expect(diff.smartPairReason).toContain('共同场景');
    expect(await diff.analyze()).toBe(false);expect(mocks.api).not.toHaveBeenCalled();
  });
  it('invalidates old comparison before a new legacy result can revive it on a revised source',async()=>{
    const diff=setup();diff.parallelCompare=true;
    const oldAbs=fakeResult({elapsedMs:111}),oldSmart=answer({image_a:{id:1},image_b:{id:2}});
    mocks.api.mockResolvedValue({...oldSmart,comparison:{summary:[],overlaps:[],smartUniquePixels:0,results:{absdiff:oldAbs,smart:oldSmart}}});
    expect(await diff.analyze()).toBe(true);expect(diff.comparison).toBeDefined();
    diff.parallelCompare=false;diff.method='absdiff';diff.sensitivity='high';
    mocks.viewer.recs[0].srcRev='v2';mocks.viewer.recs[0].token=2;
    const fresh=fakeResult({elapsedMs:999,parameters:{...fakeResult().parameters,sensitivity:'high'}});
    mocks.api.mockResolvedValue(fresh);expect(await diff.analyze()).toBe(true);
    await diff.showComparison('absdiff');
    expect(diff.comparison).toBeUndefined();expect(diff.result?.elapsedMs).toBe(999);
    expect(diff.stale).toBe(false);
  });
  it('keeps valid cached methods switchable but drops them on a source revision change',async()=>{
    const diff=setup();diff.parallelCompare=true;
    const smart=answer({image_a:{id:1},image_b:{id:2}}),abs=fakeResult({source:'source-grid'});
    mocks.api.mockResolvedValue({...smart,comparison:{summary:[],overlaps:[],smartUniquePixels:0,results:{smart,absdiff:abs}}});
    await diff.analyze();await diff.showComparison('absdiff');
    expect(diff.result?.method).toBe('absdiff');expect(diff.stale).toBe(false);
    await diff.showComparison('smart');expect(diff.result?.method).toBe('smart');
    expect(mocks.api).toHaveBeenCalledTimes(1);
    await diff.showComparison('absdiff');diff.comparisonView=true;
    mocks.viewer.recs[0].srcRev='v2';expect(diff.comparison).toBeUndefined();
    expect(diff.comparisonView).toBe(false);expect(diff.stale).toBe(true);
    expect(diff.addRegionToMask('r001')).toBe(false);expect(mocks.viewer.addMaskPolygon).not.toHaveBeenCalled();
  });
  it('publishes a successful fallback and preserves the failed requested method status',async()=>{
    const diff=setup();diff.parallelCompare=true;
    const abs=fakeResult({source:'source-grid'});
    mocks.api.mockResolvedValue({...abs,comparison:{requestedMethod:'smart',status:'partial',summary:[],overlaps:[],smartUniquePixels:null,results:{absdiff:abs}}});
    expect(await diff.analyze()).toBe(true);
    expect(diff.method).toBe('absdiff');expect(diff.stale).toBe(false);
    expect(diff.comparison?.requestedMethod).toBe('smart');expect(diff.notice).toContain('检测失败');
  });
  it('passes the original normalization to native refinement',async()=>{
    const diff=setup();mocks.api.mockImplementation(async(_cfg,req)=>({...answer(req),normalization:{scale:2.5,logRatioBaseline:.4,mode:'scene-q99'}}));
    await diff.analyze();await diff.refineRegion('r001');
    expect(mocks.api.mock.calls[1][1].smartOptions).toMatchObject({calibrationScale:2.5,logRatioBaseline:.4});
  });
});

beforeEach(() => {
  setActivePinia(createPinia());
  vi.stubGlobal('document', { createElement: () => new FakeCanvas() });
  vi.stubGlobal('Image', FakeImage);
  vi.stubGlobal('ImageData', class {
    data: Uint8ClampedArray;
    width: number;
    height: number;
    constructor(data: Uint8ClampedArray, width: number, height: number) {
      this.data = data; this.width = width; this.height = height;
    }
  });
  mocks.viewer = makeViewer();
  agentRepairSettings.value = { ...DEFAULT_AGENT_REPAIR_SETTINGS };
  mocks.api.mockReset();
  mocks.siblings.mockReset();
  mocks.clip.mockReset();
  mocks.checkWater.mockReset();
  mocks.clipLand.mockReset();
  mocks.checkLand.mockReset();
  mocks.siblings.mockResolvedValue({ items: [], tourItems: [] });
  holdImages = false;
  imageQueue.length = 0;
});
afterEach(() => {
  vi.useRealTimers();
  holdImages = false;
  imageQueue.length = 0;
  vi.unstubAllGlobals();
});

function configureAutoViewer() {
  const v = mocks.viewer;
  v.activeId = 1;
  v.recs[0].stageKind = 'input';
  v.recs[1].stageKind = 'nosr';
  v.recs[0].maskRois = [];
  v.enterDraw = vi.fn(() => { v.drawMode = true; });
  v.showToast = vi.fn();
  v.addMaskPolygonBatch = vi.fn(() => true);
  v.setWaterSelection = vi.fn(() => true);
  v.getRois = vi.fn(() => []);
  v.bakeMaskToServer = vi.fn(async () => true);
  mocks.siblings.mockImplementation(async () => ({ items: v.recs.map((r: any) => ({
    id:r.sceneId, exists:true, srcRev:r.srcRev, W:r.W, H:r.H, kind:r.stageKind, tourIdentity:r.tourIdentity,
  })) }));
}

async function readyAuto(kf = false) {
  configureAutoViewer();
  if (kf) {
    const v = mocks.viewer;
    for (const [i, role] of ['ori', 'nosr', 'pan'].entries()) {
      const r = v.recs[i];
      r.sceneDir = '/production/JL1KF02B01_PMS01_001_L1_PAN';
      r.tourIdentity.role = role;
      r.stageKind = ['product', 'nosr', 'input'][i];
      r.name = ['PAN_ori.tif', 'PAN_NOSR.tif', 'PAN.tif'][i];
      r.maskRois = [];
    }
    v.activate = vi.fn(async (id: number) => {
      v.activeId = id;
      v.activeRec = v.recs.find((r: any) => r.id === id);
    });
    mocks.siblings.mockImplementation(async () => ({ items: [], tourItems: v.recs.map((r: any) => ({
      id:r.sceneId, exists:true, srcRev:r.srcRev, W:r.W, H:r.H, kind:r.stageKind, tourIdentity:r.tourIdentity,
    })) }));
  }
  mocks.api.mockImplementation(async (_cfg, req) => {
    const r = fakeResult();
    r.imageA = { ...r.imageA, ...req.image_a };
    r.imageB = { ...r.imageB, ...req.image_b };
    r.autoMask = {
      analysis_id: 'analysis-1', parameter_version: 'v1', margin: 'standard',
      coordinate_space: 'analysis_pixel', analysis_size: [32, 32], truncated: false, elapsed_ms: 5,
      sources: [req.image_a, req.image_b].map((s, i) => ({ side: i ? 'B' : 'A', image_id: s.id,
        scene_id: s.sceneId, source_revision: s.sourceRevision, pixel_key: s.pixelKey,
        source_size: [32, 32], transform: { scale: [1, 1], offset: [0, 0] } })),
      polygons: [{ region_id: 'region1', rank: 1, coordinate_space: 'analysis_pixel', analysis_size: [32, 32],
        source_polygons: [{ image_id: 1, points: [[4, 4], [15, 4], [15, 15], [4, 15]], coordinate_space: 'source_pixel', coverage_ratio: 1, drawable: true }],
        points: [[4, 4], [15, 4], [15, 15], [4, 15]], vertex_count: 4,
        coverage_ratio: 1, supersample_coverage_ratio: 1, area_ratio: 1.2, buffer_px: 1,
        fallback: null, needs_review: false, diagnostics: [], holes: { count: 0, area_px: 0, filled: false, large: false } }],
    };
    return r;
  });
  const d = useDiffStore(); d.aId = 1; d.bId = 2;
  expect(await d.analyze()).toBe(true);
  return d;
}

describe('automatic polygon staging and identity isolation', () => {
  it.each(['fine', 'balanced', 'efficient'] as const)('applies the strong SSIM supplement in %s when eligible', async strategy => {
    const d = await readyAuto();
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    d.setAutoDrawApproval(false);
    agentRepairSettings.value.mask_draw_strategy = strategy;
    const auto = d.result!.autoMask!;
    const primary = auto.polygons[0];
    const points: typeof primary.points = [[22, 22], [28, 22], [28, 28], [22, 28]];
    auto.supplemental = {
      attempted: 1, added: 1, elapsed_ms: 15, stop_reason: 'candidates_exhausted',
      polygons: [{ ...primary, region_id: 'strong-small', points,
        source_polygons: [{ ...primary.source_polygons[0], points }] }],
    };
    expect(await d.autoDraw()).toBe(true);
    const commit = mocks.viewer.addMaskPolygonBatch;
    expect(commit).toHaveBeenCalledTimes(1);
    const ids = commit.mock.calls[0][1].map((p: { autoDiff: { region_id: string } }) => p.autoDiff.region_id);
    expect(ids).toEqual(['region1', 'strong-small']);
    expect(d.notice).toContain('面积优先 1 个 · 高亮补画 1 个');
  });

  it('reuses one analysis for all three independent highlight quotas', async () => {
    const d = await readyAuto();
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    d.setAutoDrawApproval(false);
    const auto = d.result!.autoMask!;
    const base = auto.polygons[0];
    const block = (i: number) => {
      const x = i % 4 * 7, y = Math.floor(i / 4) * 7;
      const points: typeof base.points = [[x, y], [x+3, y], [x+3, y+3], [x, y+3]];
      return { ...base, points, source_polygons: [{ ...base.source_polygons[0], points }] };
    };
    auto.polygons = Array.from({ length: 7 }, (_, i) => ({
      ...block(i === 6 ? 0 : i), rank: i + 1, region_id: 'main' + i,
    }));
    auto.supplemental = {
      attempted: 8, added: 8, elapsed_ms: 15, stop_reason: 'draw_limit',
      polygons: Array.from({ length: 8 }, (_, i) => ({
        ...block(i === 0 ? 0 : i + 6), region_id: 'extra' + i, highlight_score: .8 - i / 20,
      })),
    };
    for (const [strategy, count] of [['efficient', 7], ['balanced', 8], ['fine', 12]] as const) {
      agentRepairSettings.value.mask_draw_strategy = strategy;
      expect(await d.autoDraw()).toBe(true);
      const ids = mocks.viewer.addMaskPolygonBatch.mock.lastCall![1]
        .map((p: { autoDiff: { region_id: string } }) => p.autoDiff.region_id);
      expect(ids).toHaveLength(count);
      expect(new Set(ids).size).toBe(count);
      expect(ids).not.toContain('extra0');
      expect(ids).toContain('extra1');
    }
  });

  it('commits the mask without writing the scene directory automatically', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    v.recs[0].lqPath = '/production/scene';
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });

    expect(await d.autoDraw()).toBe(true);
    expect(v.bakeMaskToServer).not.toHaveBeenCalled();
  });

  it('uses the same weighted rank for the candidate list and efficient drawing, retaining all parts', async () => {
    const d = await readyAuto();
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    agentRepairSettings.value.mask_draw_strategy = 'efficient';
    const result = d.result!;
    const template = result.autoMask!.polygons[0];
    const weights = [2, 3, 4, 1, 1];
    const polygons = weights.map((weighted, index) => ({
      ...template, region_id: `part${index + 1}`, rank: index + 1,
      region_ranks: [{ raw: Math.min(index + 1, 4), weighted }],
    }));
    d.result = { ...result, weightedDifferenceMap: result.differenceMap,
      autoMask: { ...result.autoMask!, polygons },
      regions: weights.slice(0, 4).map((weightedRank, index) => ({
        ...result.regions[0], id: `r${index + 1}`, rank: index + 1, weightedRank,
      })) };
    expect(d.orderedRegions.map(r => r.id)).toEqual(['r4', 'r1', 'r2', 'r3']);
    expect(await d.autoDraw()).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch.mock.calls[0][1].map((p: { autoDiff: { region_id: string } }) => p.autoDiff.region_id))
      .toEqual(['part4', 'part5', 'part1', 'part2', 'part3']);
    d.toneWeight = false;
    expect(d.orderedRegions.map(r => r.id)).toEqual(['r1', 'r2', 'r3', 'r4']);
    expect(await d.autoDraw()).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch.mock.calls[1][1].map((p: { autoDiff: { region_id: string } }) => p.autoDiff.region_id))
      .toEqual(['part1', 'part2', 'part3', 'part4', 'part5']);
    agentRepairSettings.value.mask_draw_strategy = 'fine';
    d.result!.autoMask!.unprocessed_regions = 2;
    expect(await d.autoDraw()).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch.mock.calls[2][1]).toHaveLength(5);
    expect(d.notice).toContain('2 个检测区域超出几何处理预算');
  });

  it.each([
    { entry: 'automatic', ids: undefined },
    { entry: 'quick-add', ids: ['region1'] },
  ])('reviews and commits only land-clipped geometry ($entry)', async ({ ids }) => {
    const d = await readyAuto();
    agentRepairSettings.value.require_mss_land = true;
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const points = [[6, 6], [10, 6], [10, 10], [6, 10]];
    mocks.clipLand.mockResolvedValue({ policy: 'land-intersection-v1', land_revision: 'land-v3',
      polygons: [{ candidate: 0, points }] });

    expect(await d.autoDraw(ids)).toBe(true);
    expect(mocks.clip).not.toHaveBeenCalled();
    expect(mocks.clipLand.mock.calls[0].slice(3, 5)).toEqual([[[[4, 4], [15, 4], [15, 15], [4, 15]]], false]);
    expect(d.autoDrawing?.reviewing).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    await d.reviewAutoRegion(d.autoDrawing!.polygons[0].autoDiff!.region_id, 'approved');
    expect(mocks.checkLand.mock.calls.map(call => call[2])).toEqual(['land-v3', 'land-v3']);
    const polygon = mocks.viewer.addMaskPolygonBatch.mock.calls[0][1][0];
    const { W, H, thumb } = mocks.viewer.recs[0];
    expect(polygon.map(([x, y]: [number, number]) => thumbToOrig(x, y, W, H, thumb.width, thumb.height))).toEqual(points);
  });

  it.each(['empty', 'unavailable', 'revision', 'scope'])('does not commit unverified land (%s)', async reason => {
    const d = await readyAuto();
    agentRepairSettings.value.require_mss_land = true;
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const polygons = [{ candidate: 0, points: [[6, 6], [10, 6], [10, 10], [6, 10]] }];
    mocks.clipLand.mockResolvedValue({ policy: 'land-intersection-v1', land_revision: 'land-v3',
      polygons: reason === 'empty' ? [] : polygons });
    if (reason === 'unavailable') mocks.clipLand.mockRejectedValue(new Error('缺少可信陆地约束'));
    const started = await d.autoDraw();
    if (reason === 'empty' || reason === 'unavailable') {
      expect(started).toBe(false);
      expect(d.autoDrawing).toBeNull();
    } else {
      expect(started).toBe(true);
      const id = d.autoDrawing!.polygons[0].autoDiff!.region_id;
      if (reason === 'revision') mocks.checkLand.mockRejectedValue(new Error('MSS 陆地约束已变更'));
      else agentRepairSettings.value.require_mss_land = false;
      await d.reviewAutoRegion(id, 'approved');
      expect(d.autoDrawing).toBeNull();
    }
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
  });

  it('uses the whole-scene water selection even when a candidate id is supplied', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    agentRepairSettings.value.water_only = true;
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const { W, H } = v.recs[0];
    const selection = { width: W, height: H, bounds: [2, 2, 8, 2], pixels: 7, center: [5, 2],
      rows: Array.from({ length: H }, (_, y) => y === 2 ? [2, 8] : []) };
    mocks.clip.mockResolvedValue({ policy: 'water-intersection-v1', water_revision: 'mask-v1',
      validation_asset: 'water.tif', selection });
    expect(d.addRegionToMask('region1')).toBe(false);
    expect(mocks.clip).not.toHaveBeenCalled();
    expect(await d.autoDraw(['region1'])).toBe(true);
    // 水体已经是逐像素分类，候选 id 不再把水体矢量化裁剪成多边形。
    expect(mocks.clip.mock.calls[0].slice(3, 6)).toEqual([null, 0, false]);
    expect(v.setWaterSelection).toHaveBeenCalledExactlyOnceWith(v.activeId,
      { ...selection, sourceRevision: 'v1', waterRevision: 'mask-v1', radius: 0 });
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
  });

  it('commits one whole-scene MSS water selection even with drawing approval enabled', async () => {
    configureAutoViewer();
    const d = useDiffStore();
    const v = mocks.viewer;
    agentRepairSettings.value.water_only = true;
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const { W, H } = v.recs[0];
    const selection = { width: W, height: H, bounds: [2, 2, 8, 2], pixels: 7, center: [5, 2],
      rows: Array.from({ length: H }, (_, y) => y === 2 ? [2, 8] : []) };
    mocks.clip.mockResolvedValue({ policy: 'water-intersection-v1', water_revision: 'mask-v1',
      validation_asset: 'water.tif', selection });
    expect(d.result).toBeNull();
    expect(d.autoDrawReason).toBe('');
    expect(await d.autoDraw()).toBe(true);
    expect(mocks.api).not.toHaveBeenCalled();
    expect(mocks.clip.mock.calls[0].slice(3, 6)).toEqual([null, 0, false]);
    expect(d.autoDrawing).toBeNull();
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(v.setWaterSelection).toHaveBeenCalledExactlyOnceWith(v.activeId,
      { ...selection, sourceRevision: 'v1', waterRevision: 'mask-v1', radius: 0 });
    expect(mocks.checkWater.mock.calls.at(-1)?.[4]).toBe('water.tif');
  });

  it.each(['unaligned', 'empty', 'changed'])('never commits an unavailable whole-scene water selection (%s)', async reason => {
    const d = await readyAuto();
    const v = mocks.viewer;
    agentRepairSettings.value.water_only = true;
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const { W, H } = v.recs[0];
    const selection = { width: W, height: H, bounds: [2, 2, 8, 2], pixels: 7, center: [5, 2],
      rows: Array.from({ length: H }, (_, y) => y === 2 ? [2, 8] : []) };
    mocks.clip.mockResolvedValue({ policy: 'water-intersection-v1', water_revision: 'mask-v1',
      selection: reason === 'empty' ? null : selection });
    if (reason === 'unaligned') mocks.clip.mockRejectedValue(new Error('PAN 水体掩码未对齐'));
    if (reason === 'changed') mocks.checkWater.mockRejectedValue(new Error('PAN 水体掩码已变更'));
    expect(await d.autoDraw()).toBe(false);
    expect(v.setWaterSelection).not.toHaveBeenCalled();
    if (reason === 'changed') expect(mocks.checkWater).toHaveBeenCalled();
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(v.showToast).toHaveBeenCalled();
  });

  it('registers a missing water profile in the message center without drawing', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    agentRepairSettings.value.water_only = true;
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    mocks.clip.mockRejectedValue(Object.assign(
      new Error('仅修复水面不可用：缺少适用且经验证的 MSS 执行 Profile'),
      { reason: 'execution_profile' },
    ));
    const messages = useMessageCenterStore();
    expect(await d.autoDraw()).toBe(false);
    expect(messages.messages).toHaveLength(1);
    expect(messages.messages[0].title).toBe('缺少水面修复 Profile');
    expect(messages.messages[0].reason).toContain('MSS 执行 Profile');
    expect(messages.pendingCount).toBe(1);
    expect(messages.promptId).toBe(messages.messages[0].id);
    expect(d.autoDrawing).toBeNull();
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(v.setWaterSelection).not.toHaveBeenCalled();
    expect(v.showToast).not.toHaveBeenCalled();
  });

  it.each(['PAN-A', 'PAN-B', 'both-missing'])('draws confirmed input without a tour certificate (%s)', async mode => {
    const d = await readyAuto();
    const v = mocks.viewer;
    const items = v.recs.slice(0, 2).map((r: any) => ({
      id: r.sceneId, exists: true, srcRev: r.srcRev, W: r.W, H: r.H,
      kind: r.stageKind, tourIdentity: { ...r.tourIdentity },
    }));
    v.recs[0].sceneDir = v.recs[1].sceneDir = '/production/scene';
    delete v.recs[0].tourIdentity;
    if (mode === 'both-missing') delete v.recs[1].tourIdentity;
    if (mode === 'PAN-B') { d.aId = 2; d.bId = 1; }
    mocks.siblings.mockResolvedValue({ lqPath: '/production/scene', items });
    expect(await d.analyze()).toBe(true);
    expect(d.autoDrawReason).toBe('');
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    expect(await d.autoDraw()).toBe(true);
    expect(v.addMaskPolygonBatch).toHaveBeenCalledTimes(1);
    expect(mocks.clip).not.toHaveBeenCalled();
    expect(v.addMaskPolygonBatch.mock.calls[0][0]).toBe(1);
    expect(mocks.siblings).toHaveBeenCalledTimes(2); // staging and final commit
  });

  it('rejects a missing-certificate input if the server identifies it as NOSR', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    v.recs[0].sceneDir = v.recs[1].sceneDir = '/production/scene';
    delete v.recs[0].tourIdentity;
    expect(await d.analyze()).toBe(true);
    mocks.siblings.mockResolvedValue({ items: v.recs.slice(0, 2).map((r: any) => ({
      id: r.sceneId, exists: true, srcRev: r.srcRev, W: r.W, H: r.H,
      kind: 'nosr', tourIdentity: { role: 'nosr', sequence: '/production/scene' },
    })) });
    expect(await d.autoDraw()).toBe(false);
    expect(d.error).toContain('源文件');
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
  });

  it('loads a lazy PAN card when KF ori and NOSR finish analysis', async () => {
    const v = mocks.viewer;
    v.recs[2].thumb = undefined;
    v.recs[2].card = {};
    const d = await readyAuto(true);
    expect(v.ensureCardPixels).toHaveBeenCalledWith(3);
    expect(d.smartPairReason).toBe('');
    expect(d.nativeRefineReason).toBe('');
  });

  it('uses the KF ori contour on the verified sibling PAN only', async () => {
    const d = await readyAuto(true);
    const v = mocks.viewer;
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    expect(d.autoDrawReason).toBe('');
    expect(await d.autoDraw()).toBe(true);
    await vi.waitFor(() => expect(v.addMaskPolygonBatch).toHaveBeenCalledOnce());
    const [id, polygons] = v.addMaskPolygonBatch.mock.calls[0];
    expect(id).toBe(3);
    expect(polygons[0].autoDiff.image_id).toBe(3);
    expect(v.recs[0].maskRois).toEqual([]);
    expect(v.recs[1].maskRois).toEqual([]);
  });

  it('refuses a different PAN grid, foreign scene and unverified KF siblings', async () => {
    const d = await readyAuto(true);
    const v = mocks.viewer, pan = v.recs[2], scene = pan.sceneDir;
    pan.W++;
    expect(d.autoDrawReason).toContain('像素尺寸不同');
    pan.W--;
    pan.sceneDir = '/other';
    expect(d.autoDrawReason).toContain('同景');
    pan.sceneDir = scene;
    mocks.siblings.mockResolvedValueOnce({ items: [], tourItems: [] });
    expect(await d.autoDraw()).toBe(false);
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
  });

  it('does not draw onto an open PAN that was not part of the analyzed A/B', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    v.recs.push(sceneRec(4, 'PAN.tif', '/production/scene', 'input', 'PAN'));
    v.activeId = 4;
    expect(d.autoDrawReason).toBe('当前影像与分析结果不匹配');
    expect(await d.autoDraw()).toBe(false);
    v.recs[0].stageKind = 'nosr'; v.recs[1].stageKind = 'product';
    d.resultKey = d.currentKey();
    expect(d.autoDrawReason).toContain('当前分析的 A/B');
    expect(await d.autoDraw()).toBe(false);
    expect(v.addMaskPolygonBatch).not.toHaveBeenCalled();
  });

  it('works outside heat mode, stages SVG vectors, and atomically commits once', async () => {
    const d = await readyAuto(); vi.useFakeTimers();
    expect(d.autoDrawApproval).toBe(false);
    d.display = 'regions'; d.resultVisible = false;
    expect(d.autoDrawReason).toBe('');
    const pending = d.autoDraw();
    await Promise.resolve(); await Promise.resolve();
    expect(d.autoDrawing?.polygons).toHaveLength(1);
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(await d.autoDraw()).toBe(false); // double click
    await vi.advanceTimersByTimeAsync(AUTO_DRAW_ANIMATION_MS);
    expect(await pending).toBe(true);
    expect(d.autoDrawing).toBeNull();
    expect(d.notice).toContain('自动绘制完成');
    expect(mocks.viewer.addMaskPolygonBatch).toHaveBeenCalledTimes(1);
    const p = mocks.viewer.addMaskPolygonBatch.mock.calls[0][1][0];
    expect(thumbToOrig(p[0][0], p[0][1], 32, 32, 16, 16)).toEqual([4, 4]);
    expect(p.autoDiff.source).toBe('auto_diff');
    expect(p.autoDiff).toMatchObject({ reviewed: true, needs_review: false });
  });
  it('applies the mask drawing strategy by rank before committing all modes through the same finalizer', async () => {
    const d = await readyAuto();
    const v = mocks.viewer;
    const base = (d.result as any).autoMask.polygons[0];
    (d.result as any).autoMask.polygons = [7, 5, 3, 1, 6, 4, 2].map(rank => ({
      ...base, region_id: `region${rank}`, rank,
    }));
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    agentRepairSettings.value.mask_draw_strategy = 'balanced';
    expect(await d.autoDraw()).toBe(true);
    expect((v.addMaskPolygonBatch.mock.calls[0][1] as any[]).map(p => p.autoDiff.region_id))
      .toEqual(['region1', 'region2', 'region3', 'region4', 'region5']);

    v.addMaskPolygonBatch.mockClear();
    agentRepairSettings.value.mask_draw_strategy = 'efficient';
    expect(await d.autoDraw()).toBe(true);
    expect((v.addMaskPolygonBatch.mock.calls[0][1] as any[]).map(p => p.autoDiff.region_id))
      .toEqual(['region1', 'region2', 'region3', 'region4', 'region5']);

    v.addMaskPolygonBatch.mockClear();
    agentRepairSettings.value.mask_draw_strategy = 'fine';
    expect(await d.autoDraw()).toBe(true);
    expect((v.addMaskPolygonBatch.mock.calls[0][1] as any[])).toHaveLength(7);
  });
  it('persists the approval preference for a new store instance', () => {
    const storage = new Map<string, string>();
    vi.stubGlobal('localStorage', { getItem: (key: string) => storage.get(key), setItem: storage.set.bind(storage) });
    const d = useDiffStore();
    expect(d.autoDrawApproval).toBe(false);
    d.setAutoDrawApproval(true);
    const reopened = useDiffStore(createPinia());
    expect(reopened.autoDrawApproval).toBe(true);
    reopened.setAutoDrawApproval(false);
    expect(useDiffStore(createPinia()).autoDrawApproval).toBe(false);
  });
  it.each(['switch', 'revision', 'dimensions', 'clear', 'cancel', 'draft', 'reanalyze'])(
    'discards staged polygons on %s', async action => {
      const d = await readyAuto(); vi.useFakeTimers();
      const pending = d.autoDraw();
      await Promise.resolve(); await Promise.resolve();
      if (action === 'switch') mocks.viewer.activeId = 2;
      if (action === 'revision') mocks.viewer.recs[0].srcRev = 'v2';
      if (action === 'dimensions') mocks.viewer.recs[0].W = 100;
      if (action === 'clear') d.clearResults();
      if (action === 'cancel') d.cancelAutoDraw();
      if (action === 'draft') mocks.viewer.pendingPts = [[3, 3]];
      if (action === 'reanalyze') await d.analyze();
      await vi.advanceTimersByTimeAsync(AUTO_DRAW_ANIMATION_MS);
      expect(await pending).toBe(false);
      expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    });
  it('supports reduced motion and reports review flags', async () => {
    const d = await readyAuto();
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    d.result!.autoMask!.polygons[0].needs_review = true;
    expect(await d.autoDraw()).toBe(true);
    expect(d.autoDrawing?.reviewing).toBe(true);
    await d.reviewAutoRegion(d.autoDrawing!.polygons[0].autoDiff!.region_id, 'approved');
    expect(d.notice).toContain('审批完成');
    expect(d.autoDrawing).toBeNull();
  });
  it('waits for all decisions and commits only approved polygons once', async () => {
    const d = await readyAuto();
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    const second = structuredClone(d.result!.autoMask!.polygons[0]);
    second.region_id = 'second';
    d.result!.autoMask!.polygons.push(second);
    expect(await d.autoDraw()).toBe(true);
    const ids = d.autoDrawing!.polygons.map(p => p.autoDiff!.region_id);
    await d.reviewAutoRegion(ids[0], 'approved');
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    await d.reviewAutoRegion(ids[1], 'rejected');
    expect(mocks.viewer.addMaskPolygonBatch).toHaveBeenCalledTimes(1);
    expect(mocks.viewer.addMaskPolygonBatch.mock.calls[0][1]).toHaveLength(1);
    expect(d.autoDrawing).toBeNull();
    expect(d.resultVisible).toBe(false);
  });
  it('all rejected or cancelled candidates never modify existing masks', async () => {
    const d = await readyAuto();
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    await d.autoDraw();
    await d.reviewAutoRegion(d.autoDrawing!.polygons[0].autoDiff!.region_id, 'rejected');
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    await d.autoDraw();
    d.cancelAutoDraw();
    expect(d.autoDrawing).toBeNull();
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
  });
  it('rechecks source identity after approval and refuses a replaced source', async () => {
    const d = await readyAuto();
    d.setAutoDrawApproval(true);
    vi.stubGlobal('window', { matchMedia: () => ({ matches: true }) });
    await d.autoDraw();
    mocks.siblings.mockResolvedValueOnce({ items: [] });
    await d.reviewAutoRegion(d.autoDrawing!.polygons[0].autoDiff!.region_id, 'approved');
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(d.autoDrawing).toBeNull();
    expect(d.error).toContain('源文件');
  });
  it('rejects unavailable or changed server files before drawing, and rechecks before commit', async () => {
    const d = await readyAuto();
    mocks.siblings.mockResolvedValueOnce({ items:[] });
    expect(await d.autoDraw()).toBe(false);
    expect(d.error).toContain('源文件');
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
    expect(d.autoDrawReason).toContain('源文件');
    await d.analyze();
    vi.useFakeTimers();
    const pending=d.autoDraw(); await Promise.resolve(); await Promise.resolve();
    mocks.siblings.mockResolvedValueOnce({ items:[] });
    await vi.advanceTimersByTimeAsync(AUTO_DRAW_ANIMATION_MS);
    expect(await pending).toBe(false);
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
  });
  it('disables for NOSR/SR only, mismatched identity, stale parameters, draft and old API', async () => {
    const d = await readyAuto();
    mocks.viewer.recs[0].stageKind = 'product';
    expect(d.autoDrawReason).toBe('请重新执行差异分析');
    mocks.viewer.recs[0].stageKind = 'input';
    mocks.viewer.pendingPts = [[1, 1]];
    expect(d.autoDrawReason).toContain('草稿');
    mocks.viewer.pendingPts = null;
    d.result!.autoMask!.sources[0].source_size = [33, 32];
    expect(d.autoDrawReason).toContain('尺寸');
    d.result = { ...d.result!, autoMask: undefined };
    expect(d.autoDrawReason).toContain('未提供');
  });
  it('uses source vertex validation for both the toolbar and the action', async () => {
    const d = await readyAuto();
    const auto = d.result!.autoMask!;
    auto.geometry_policy = 'adaptive-4to6-v1';
    const polygon = auto.polygons[0];
    // Preserve server coverage flags while injecting invalid coordinates.
    polygon.source_polygons[0].points[0][0] = -1;
    expect(d.autoDrawReason).toContain('源坐标验证');
    expect(await d.autoDraw()).toBe(false);
    expect(mocks.siblings).not.toHaveBeenCalled();
  });
  it('draws an independently verified source rectangle after fitting five analysis vertices', async () => {
    const d = await readyAuto();
    const auto = d.result!.autoMask!;
    auto.geometry_policy = 'adaptive-4to6-v1';
    const polygon = auto.polygons[0];
    polygon.points = [[4, 4], [12, 4], [15, 7], [15, 15], [4, 15]];
    polygon.vertex_count = 5;
    expect(d.autoDrawReason).toBe('');
    vi.useFakeTimers();
    const drawing = d.autoDraw();
    await vi.advanceTimersByTimeAsync(3500);
    expect(await drawing).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch.mock.calls[0][1][0]).toHaveLength(4);
  });
  it('allows a retry after a temporary source lookup failure', async () => {
    const d = await readyAuto();
    mocks.siblings.mockRejectedValueOnce(new Error('temporary network failure'));
    expect(await d.autoDraw()).toBe(false);
    expect(d.error).toContain('temporary network failure');
    expect(d.autoDrawReason).toBe('');
  });
  it('isolates a late source-check response from a newer drawing transaction', async () => {
    const d = await readyAuto(); vi.useFakeTimers();
    const first=d.autoDraw(); await Promise.resolve(); await Promise.resolve();
    let release!: (value: unknown) => void;
    mocks.siblings.mockImplementationOnce(() => new Promise(r => { release=r; }));
    await vi.advanceTimersByTimeAsync(AUTO_DRAW_ANIMATION_MS); // old commit is waiting for server
    d.cancelAutoDraw(); expect(await first).toBe(false);
    const second=d.autoDraw(); await Promise.resolve(); await Promise.resolve();
    expect(d.autoDrawing).not.toBeNull();
    release({ items:[] }); await Promise.resolve(); await Promise.resolve();
    expect(d.autoDrawing).not.toBeNull();
    await vi.advanceTimersByTimeAsync(AUTO_DRAW_ANIMATION_MS);
    expect(await second).toBe(true);
    expect(mocks.viewer.addMaskPolygonBatch).toHaveBeenCalledTimes(1);
  });
  it('preserves a draft started while the initial source check is in flight', async () => {
    const d = await readyAuto();
    mocks.viewer.activeId = 2;
    let release!: (value: unknown) => void;
    mocks.siblings.mockImplementationOnce(() => new Promise(r => { release=r; }));
    const pending=d.autoDraw();
    mocks.viewer.pendingPts=[[7,7],[8,8]];
    release({items:mocks.viewer.recs.map((r: any)=>({id:r.sceneId,exists:true,srcRev:r.srcRev,W:r.W,H:r.H,kind:r.stageKind,tourIdentity:r.tourIdentity}))});
    expect(await pending).toBe(false);
    expect(mocks.viewer.pendingPts).toEqual([[7,7],[8,8]]);
    expect(mocks.viewer.activate).not.toHaveBeenCalled();
    expect(mocks.viewer.addMaskPolygonBatch).not.toHaveBeenCalled();
  });
});

describe('diff store — 请求与结果身份', () => {
  it('recalls each image’s quick check and distinguishes zero from no result', async () => {
    const viewer = mocks.viewer;
    const diff = useDiffStore();
    diff.method = 'absdiff';
    diff.aId = 1;
    diff.bId = 2;
    mocks.api.mockResolvedValueOnce(fakeResult({
      candidateDistribution: [[8, 8, 120]], truncated: true,
      regionAccounting: { connected: 120, eligible: 120, filtered_min_area: 0 },
    }));
    expect(await diff.analyze()).toBe(true);
    expect(diff.activeQuickCheck).toMatchObject({ total: 120, points: [[0.25, 0.25, 120]] });
    await viewer.activate(2);
    expect(diff.activeQuickCheck?.total).toBe(120);
    await viewer.activate(3);
    expect(diff.activeQuickCheck).toBeUndefined();

    diff.aId = 2;
    diff.bId = 3;
    mocks.api.mockResolvedValueOnce(fakeResult({
      imageA: { ...fakeResult().imageA, id: 2 }, imageB: { ...fakeResult().imageB, id: 3 }, regions: [],
    }));
    expect(await diff.analyze()).toBe(true);
    expect(diff.activeQuickCheck?.total).toBe(0);
    await viewer.activate(1);
    expect(diff.activeQuickCheck?.total).toBe(120);
    viewer.recs[0].srcRev = 'v2';
    expect(diff.activeQuickCheck).toBeUndefined();
    expect(mocks.api).toHaveBeenCalledTimes(2);
  });

  it('analyzes proportional PAN/NOSR at different resolutions without tour certificates', async () => {
    const viewer = mocks.viewer;
    viewer.recs[0].tourIdentity = undefined;
    viewer.recs[1].tourIdentity = undefined;
    viewer.recs[1].W *= 4; viewer.recs[1].H *= 4;
    const diff = useDiffStore();
    diff.aId = viewer.recs[0].id; diff.bId = viewer.recs[1].id;
    mocks.api.mockResolvedValue(fakeResult());
    expect(diff.precisionReason).toBeNull();
    expect(await diff.analyze()).toBe(true);
    expect(mocks.api).toHaveBeenCalledOnce();
    expect(diff.result?.warnings.join(' ')).toContain('分辨率不同');
  });

  it('discards a response for parameters changed while the request was in flight', async () => {
    let resolve!: (value: DiffResult) => void;
    mocks.api.mockReturnValue(new Promise<DiffResult>((r) => { resolve = r; }));
    const diff = useDiffStore();
    diff.method = 'absdiff';
    diff.aId = 1;
    diff.bId = 2;
    const pending = diff.analyze();
    expect(diff.busy).toBe(true);
    diff.method = 'ssim';                 // 请求期间改方法
    resolve(fakeResult());
    expect(await pending).toBe(false);
    expect(diff.result).toBeNull();
    expect(diff.notice).toContain('丢弃');
  });

  it('applies a response when the signature did not change', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    expect(await diff.analyze()).toBe(true);
    expect(diff.result).not.toBeNull();
    expect(diff.stale).toBe(false);
  });

  it('aborts SSIM source ROI and keeps the overview when the response arrives late', async () => {
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    mocks.api.mockResolvedValueOnce(fakeResult({ method: 'ssim' }));
    expect(await diff.analyze()).toBe(true);
    const overview = diff.result!;
    let finish!: (result: DiffResult) => void;
    mocks.api.mockReturnValueOnce(new Promise<DiffResult>(resolve => { finish = resolve; }));
    const pending = diff.refineRegion(overview.regions[0].id);
    const [, request, signal] = mocks.api.mock.calls.at(-1)!;
    expect(request.precision).toBe('source-roi');
    diff.cancelAnalysis();
    expect(signal.aborted).toBe(true);
    finish(fakeResult({ method: 'ssim', source: 'source-roi' }));
    expect(await pending).toBe(false);
    expect(diff.result).toBe(overview);
    expect(diff.busy).toBe(false);
  });

  it('discards a response when the pair pixels were reloaded in flight', async () => {
    let resolve!: (value: DiffResult) => void;
    mocks.api.mockReturnValue(new Promise<DiffResult>((r) => { resolve = r; }));
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    const pending = diff.analyze();
    const a = mocks.viewer.recs[0];
    a.src = new Float32Array(a.src.length);   // 同一记录 ID，换了像素
    a.srcRev = 'rev-2';
    a.token = 7;
    resolve(fakeResult());
    expect(await pending).toBe(false);
    expect(diff.result).toBeNull();
    expect(diff.notice).toContain('丢弃');
  });

  it('publishes result and layers only after decoding, and drops on param change', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    holdImages = true;
    const pending = diff.analyze();
    await Promise.resolve();
    await Promise.resolve();
    expect(imageQueue.length).toBe(2);
    // 解码未完成 → 结果与图层都还没发布。
    expect(diff.result).toBeNull();
    expect(diff.heatLayer).toBeNull();
    diff.advanced = { ...diff.advanced, threshold: 0.2 };
    flushImages();
    expect(await pending).toBe(false);
    expect(diff.result).toBeNull();
    expect(diff.heatLayer).toBeNull();
    expect(diff.notice).toContain('解码');
  });

  it('invalidates a published result when the source pixels change', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    expect(await diff.analyze()).toBe(true);
    expect(diff.stale).toBe(false);
    const a = mocks.viewer.recs[0];
    a.src = new Float32Array(a.src.length);
    a.srcRev = 'rev-2';
    expect(diff.stale).toBe(true);
    expect(diff.addRegionToMask('r001')).toBe(false);
    expect(mocks.viewer.addMaskPolygon).not.toHaveBeenCalled();
  });

  it('rebuilds the display mask when feather changes', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    await diff.analyze();
    const before = diff.maskLayer;
    diff.feather = 'medium';
    await nextTick();
    expect(diff.maskLayer).not.toBe(before);
  });
});

describe('diff store — 候选绑定结果影像', () => {
  it('adds the contour to the result image, not the current pair', () => {
    const diff = useDiffStore();
    diff.result = fakeResult();
    // 模拟结果签名与当前参数一致、但当前配对已被改成 3/4 的错位场景。
    diff.aId = 3;
    diff.resultKey = diff.currentKey();
    expect(diff.addRegionToMask('r001')).toBe(true);
    expect(mocks.viewer.addMaskPolygon).toHaveBeenCalledTimes(1);
    expect(mocks.viewer.addMaskPolygon.mock.calls[0][0]).toBe(1);
  });

  it('refuses stale results, bbox fallbacks and regions with holes', () => {
    const diff = useDiffStore();
    diff.result = fakeResult();
    diff.aId = 3;
    // 未重新签 resultKey → stale
    expect(diff.addRegionToMask('r001')).toBe(false);
    expect(mocks.viewer.addMaskPolygon).not.toHaveBeenCalled();

    diff.resultKey = diff.currentKey();
    diff.result = fakeResult({
      regions: [{
        id: 'r001', rank: 1, areaPx: 100, relativeArea: 0.1,
        bbox: [4, 4, 10, 10], centroid: [9, 9], meanDiff: 0.5, maxDiff: 0.8,
        rankScore: 5, contour: [[4, 4], [14, 4], [14, 14], [4, 14]],
        contourKind: 'bbox', holes: 0,
      }],
    });
    expect(diff.addRegionToMask('r001')).toBe(false);

    diff.result = fakeResult({
      regions: [{
        id: 'r001', rank: 1, areaPx: 100, relativeArea: 0.1,
        bbox: [4, 4, 10, 10], centroid: [9, 9], meanDiff: 0.5, maxDiff: 0.8,
        rankScore: 5, contour: [[4, 4], [14, 4], [14, 14], [4, 14]],
        contourKind: 'outer', holes: 1,
      }],
    });
    expect(diff.addRegionToMask('r001')).toBe(false);

    diff.result = fakeResult({
      regions: [{
        id: 'r001', rank: 1, areaPx: 100, relativeArea: 0.1,
        bbox: [4, 4, 10, 10], centroid: [9, 9], meanDiff: 0.5, maxDiff: 0.8,
        rankScore: 5, contour: [[4, 4], [14, 4], [14, 14], [4, 14]],
        contourKind: 'approx', holes: 0,
      }],
    });
    expect(diff.addRegionToMask('r001')).toBe(false);
    expect(mocks.viewer.addMaskPolygon).not.toHaveBeenCalled();
  });

  it('locates on a pane showing the result image, never on an unrelated one', async () => {
    const diff = useDiffStore();
    diff.result = fakeResult();
    mocks.viewer.activeRec = mocks.viewer.recs[2];     // 当前显示无关影像 C
    expect(await diff.locateRegion('r001')).toBe(true);
    expect(mocks.viewer.focusPaneRect).toHaveBeenCalledWith('A', expect.any(Array));
    // 定位的是结果里的 A，不是当前活动影像 C。
    expect(mocks.viewer.activeRec.id).toBe(3);
  });

  it('activates the result image when no pane shows it', async () => {
    const diff = useDiffStore();
    diff.result = fakeResult();
    mocks.viewer.panes = [{ side: 'A', rec: mocks.viewer.recs[2], rect: { x: 0, y: 0, w: 800, h: 600 }, view: { scale: 1, ox: 0, oy: 0 }, active: true }];
    mocks.viewer.activeRec = mocks.viewer.recs[2];
    expect(await diff.locateRegion('r001')).toBe(true);
    expect(mocks.viewer.activate).toHaveBeenCalledWith(1);
    expect(mocks.viewer.focusPaneRect).toHaveBeenCalledWith('A', expect.any(Array));
  });
});


describe('diff visualization controls', () => {
  it('defaults to SSIM and the standalone heatmap', () => {
    const diff = useDiffStore();
    expect(diff.method).toBe('ssim');
    expect(diff.display).toBe('heat');
  });

  it('hides and restores cached layers and selection without changing camera, parameters or results', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1; diff.bId = 2;
    await diff.analyze();
    expect(diff.resultVisible).toBe(false);
    expect(diff.layerFor(mocks.viewer.recs[0])).toBeNull();
    diff.resultVisible = true;
    diff.display = 'heat';
    diff.selectRegion('r001');
    const result = diff.result, heat = diff.heatLayer, regions = diff.regions;
    const key = diff.currentKey();
    const camera = { ...mocks.viewer.panes[0].view };
    diff.openPanel(); diff.closePanel();
    expect(diff.resultVisible).toBe(true);
    expect(diff.layerFor(mocks.viewer.recs[0])?.heat).toBe(heat);
    mocks.viewer.overlayMasterVisible = false;
    await nextTick();
    expect(diff.resultVisible).toBe(true);
    expect(diff.layerFor(mocks.viewer.recs[0])).toBeNull();
    expect(diff.showHeat).toBe(false);
    expect(diff.showMarkers).toBe(false);
    expect(diff.result).toBe(result);
    mocks.viewer.overlayMasterVisible = true;
    await nextTick();
    expect(diff.layerFor(mocks.viewer.recs[0])?.heat).toBe(heat);
    diff.resultVisible = false;
    await nextTick();
    expect(diff.layerFor(mocks.viewer.recs[0])).toBeNull();
    expect(diff.showHeat).toBe(false);
    expect(diff.showMarkers).toBe(false);
    expect(diff.result).toBe(result);
    expect(diff.regions).toBe(regions);
    expect(diff.selectedId).toBe('r001');
    diff.resultVisible = true;
    await nextTick();
    expect(diff.layerFor(mocks.viewer.recs[0])?.heat).toBe(heat);
    expect(diff.showMarkers).toBe(true);
    expect(mocks.viewer.panes[0].view).toEqual(camera);
    expect(diff.currentKey()).toBe(key);
    expect(mocks.api).toHaveBeenCalledTimes(1);
    diff.clearResults();
    expect(diff.result).toBeNull();
    expect(diff.heatLayer).toBeNull();
    expect(diff.regions).toEqual([]);
  });

  it('all modes, alpha and feather change locally; layers follow result identities and ROI coverage', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1; diff.bId = 2;
    await diff.analyze();
    diff.resultVisible = true;
    const result = diff.result!, heat = diff.heatLayer, key = diff.currentKey();
    result.analysisGrid = { ...result.analysisGrid, width: 8, height: 8, fullWidth: 32, fullHeight: 32, scopeX: 8, scopeY: 16 };
    for (const mode of ['regions', 'heat', 'overlay'] as const) {
      diff.display = mode;
      diff.opacity = 0.7;
      diff.feather = 'medium';
      await nextTick();
      expect(diff.showHeat).toBe(mode !== 'regions');
      expect(diff.showMarkers).toBe(true);
      expect(diff.layerFor(mocks.viewer.recs[0])?.coverage).toEqual([4, 8, 4, 4]);
      expect(diff.layerFor(mocks.viewer.recs[1])?.heat).toBe(heat);
      expect(diff.layerFor(mocks.viewer.recs[2])).toBeNull();
      expect(diff.result).toBe(result);
      expect(diff.currentKey()).toBe(key);
      expect(diff.stale).toBe(false);
    }
    expect(mocks.api).toHaveBeenCalledTimes(1);
  });
});

describe('diff store — 同景收口', () => {
  it('lists only images from the scene selected on the left', () => {
    const v = mocks.viewer;
    v.recs[0].sceneDir = '/scenes/20260101'; v.recs[1].sceneDir = '/scenes/20260101';
    v.recs[2].sceneDir = '/scenes/20260102';
    const diff = useDiffStore();
    expect(diff.pairOptions.map((o) => o.id)).toEqual([1, 2]);
    v.activeRec = v.recs[2];
    expect(diff.pairOptions.map((o) => o.id)).toEqual([3]);
  });

  it('adds unopened same-scene images to the dropdown when the panel opens', async () => {
    const v = mocks.viewer;
    v.recs.forEach((r: any) => { r.sceneDir = '/scenes/20260101'; });
    mocks.siblings.mockResolvedValue({
      lqPath: '/scenes/20260101', tourItems: [],
      items: [{ kind: 'nosr', id: 's9', name: 'PAN_NOSR.tif', exists: true, W: 32, H: 32, srcRev: 'v9' }],
    });
    v.ensureSceneImage.mockImplementation((item: any) => {
      v.recs.push({
        id: 9, name: item.name, W: item.W, H: item.H, sceneId: item.id,
        sceneDir: '/scenes/20260101', srcRev: 'v9', pending: false, card: {},
      });
      return 9;
    });
    const diff = useDiffStore();
    diff.openPanel();
    await vi.waitFor(() => expect(diff.pairOptions.map((o) => o.id)).toContain(9));
    expect(mocks.siblings).toHaveBeenCalledWith({}, 's1', undefined, true, ['s1', 's2', 's3']);
  });

  it.each([false, true])('loads an unopened same-scene image before analyzing (discovered: %s)', async (discoveredTiff) => {
    const v = mocks.viewer;
    v.recs.forEach((r: any) => { r.sceneDir = '/scenes/20260101'; });
    v.recs.push({
      id: 9, name: 'PAN_ori.tif', W: discoveredTiff ? 0 : 32, H: discoveredTiff ? 0 : 32, sceneId: 's9',
      sceneDir: '/scenes/20260101', srcRev: 'v9', pending: false,
      thumb: null, src: null, card: {}, discoveredTiff,
    });
    v.ensureCardPixels.mockImplementation(async (id: number) => {
      const r = v.recs.find((x: any) => x.id === id);
      if (!r) return false;
      if (!r.thumb) {
        r.W = 32; r.H = 32;
        r.thumb = { width: 16, height: 16 };
        r.src = new Float32Array(32 * 32);
        r.srcw = 32; r.srch = 32; r.nbands = 1;
      }
      return true;
    });
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1; diff.bId = 9;
    expect(diff.pairOptions.map(o => o.id)).toContain(9);
    expect(diff.compatible(1, 9)).toBe(true);
    expect(diff.precisionReason).toBeNull();
    expect(await diff.analyze()).toBe(true);
    expect(v.ensureCardPixels).toHaveBeenCalledWith(9);
  });
});

it('开发者模式下整景 SSIM 将阶段计数更新到同一张消息卡片', async () => {
  vi.stubGlobal('localStorage', { getItem: (key: string) => key === 'sr.developerMode.local' ? '1' : null });
  const pan = sceneRec(1, 'PAN.tif', '/scenes/A', 'input', 'PAN');
  const nosr = sceneRec(2, 'PAN_NOSR.tif', '/scenes/A', 'nosr', 'NOSR');
  nosr.W = nosr.H = 16;
  mocks.viewer.recs = [pan, nosr];
  mocks.viewer.activeRec = pan;
  const diff = useDiffStore();
  agentRepairSettings.value.mask_draw_strategy = 'fine';
  diff.aId = pan.id;
  diff.bId = nosr.id;
  const messages = useMessageCenterStore();
  const stages = {
    parameters: { threshold: 0.19, openKernel: 5, closeKernel: 7, minAreaPx: 64 },
    raw: { components: 4, pixels: 160 },
    opened: { components: 3, pixels: 140 },
    closed: { components: 2, pixels: 150 },
    final: { components: 1, pixels: 100 },
  };
  mocks.api.mockResolvedValueOnce(fakeResult({ method: 'ssim', morphologyStages: stages }));
  expect(await diff.analyze()).toBe(true);
  expect(mocks.api.mock.calls[0][1]).toMatchObject({
    precision: 'workbench-ssim', debugMorphology: true, supplementStrongSsim: true,
  });
  expect(messages.topMessage).toMatchObject({ kind: 'morphology-stages', occurrences: 1 });
  expect(messages.prompt).toBeNull();

  mocks.api.mockResolvedValueOnce(fakeResult({
    method: 'ssim',
    morphologyStages: { ...stages, final: { components: 0, pixels: 0 } },
  }));
  expect(await diff.analyze()).toBe(true);
  expect(messages.messages).toHaveLength(1);
  expect(messages.topMessage).toMatchObject({ occurrences: 2, reason: expect.stringContaining('最终 0 块') });
});

describe('diff store — 延续到下一景', () => {
  function twoSceneViewer() {
    const v = mocks.viewer;
    const pan1 = sceneRec(1, 'PAN.tif', '/scenes/A', 'input', 'PAN');
    const nosr1 = sceneRec(2, 'PAN_NOSR.tif', '/scenes/A', 'nosr', 'NOSR');
    const pan2 = sceneRec(11, 'PAN.tif', '/scenes/B', 'input', 'PAN');
    const sr2 = sceneRec(12, 'PAN_SR.tif', '/scenes/B', 'product', 'SR');
    const nosr2 = sceneRec(13, 'PAN_NOSR.tif', '/scenes/B', 'nosr', 'NOSR');
    v.recs = [pan1, nosr1, pan2, sr2, nosr2];
    v.activeRec = pan1;
    v.panes = [{ side: 'A', rec: pan1, rect: { x: 0, y: 0, w: 800, h: 600 }, view: { scale: 1, ox: 0, oy: 0 }, active: true }];
    return { v, pan1, nosr1, pan2, sr2, nosr2 };
  }

  it('显示切换不摘掉按钮，临时对比/绘制/忙碌只禁用，清除或末景才收起', async () => {
    const { v, pan1, nosr1 } = twoSceneViewer();
    const diff = useDiffStore();
    diff.aId = pan1.id; diff.bId = nosr1.id;
    mocks.api.mockResolvedValue(fakeResult());

    expect(diff.canContinueScene).toBe(false);       // 还没有结果
    expect(diff.showContinueScene).toBe(false);
    await diff.analyze();
    for (const mode of ['regions', 'overlay', 'heat'] as const) {
      diff.display = mode;
      diff.resultVisible = false;
      expect(diff.showContinueScene).toBe(true);
      expect(diff.canContinueScene).toBe(true);
    }

    v.compareOn = true;
    expect(diff.canContinueScene).toBe(false);       // 对比上下文不算单景图
    expect(diff.showContinueScene).toBe(true);
    expect(diff.continueSceneReason).toContain('退出对比');
    expect(await diff.continueToNextScene()).toBe(false);
    expect(v.activate).not.toHaveBeenCalled();
    v.compareOn = false;
    v.drawMode = true;
    expect(diff.showContinueScene).toBe(true);
    expect(diff.canContinueScene).toBe(false);
    expect(diff.continueSceneReason).toContain('绘制');
    v.drawMode = false;
    diff.busy = true;
    expect(diff.showContinueScene).toBe(true);
    expect(diff.canContinueScene).toBe(false);
    diff.busy = false;
    expect(diff.canContinueScene).toBe(true);

    v.activeRec = v.recs[4];                         // 末景没有下一景
    expect(diff.canContinueScene).toBe(false);
    expect(diff.showContinueScene).toBe(false);
    v.activeRec = pan1;
    expect(diff.showContinueScene).toBe(true);
    diff.clearResults();
    expect(diff.showContinueScene).toBe(false);
  });

  it('续到末景的激活、请求与解码全程保留按钮并禁止重复导航', async () => {
    const { v, pan1, nosr1, pan2, nosr2 } = twoSceneViewer();
    const diff = useDiffStore();
    diff.aId = pan1.id; diff.bId = nosr1.id;
    mocks.api.mockResolvedValueOnce(fakeResult());
    await diff.analyze();
    let activated!: () => void, respond!: (r: DiffResult) => void;
    v.activate.mockImplementationOnce(async (id: number) => {
      v.activeRec = v.recs.find((r: any) => r.id === id);
      await new Promise<void>(resolve => { activated = resolve; });
    });
    mocks.api.mockImplementationOnce(() => new Promise<DiffResult>(resolve => { respond = resolve; }));
    const task = diff.continueToNextScene();
    expect(diff.continuing).toBe(true);
    expect(diff.showContinueScene).toBe(true);
    expect(diff.canContinueScene).toBe(false);
    expect(await diff.continueToNextScene()).toBe(false);
    expect(v.activate).toHaveBeenCalledTimes(1);
    activated();
    await vi.waitFor(() => expect(mocks.api).toHaveBeenCalledTimes(2));
    expect(diff.showContinueScene).toBe(true);
    expect(diff.busy).toBe(true);
    holdImages = true;
    const result = fakeResult();
    result.imageA.id = pan2.id; result.imageB.id = nosr2.id;
    respond(result);
    await vi.waitFor(() => expect(imageQueue.length).toBeGreaterThan(0));
    expect(diff.showContinueScene).toBe(true);
    expect(diff.continuing).toBe(true);
    flushImages();
    expect(await task).toBe(true);
    expect(diff.continuing).toBe(false);
    expect(diff.showContinueScene).toBe(false);      // 末景完成后才收起
  });

  it('补角色期间保留忙碌按钮，失败后恢复可重试', async () => {
    const { v, pan1, nosr1 } = twoSceneViewer();
    v.recs = v.recs.filter((r: any) => r.id !== 12 && r.id !== 13);
    const diff = useDiffStore();
    diff.aId = pan1.id; diff.bId = nosr1.id;
    mocks.api.mockResolvedValueOnce(fakeResult());
    await diff.analyze();
    let resolve!: (value: any) => void;
    mocks.siblings.mockImplementationOnce(() => new Promise(r => { resolve = r; }));
    const task = diff.continueToNextScene();
    expect(diff.showContinueScene).toBe(true);
    expect(diff.continuing).toBe(true);
    expect(diff.busy).toBe(false);
    expect(diff.canContinueScene).toBe(false);
    expect(await diff.continueToNextScene()).toBe(false);
    resolve({ items: [] });
    expect(await task).toBe(false);
    expect(diff.error).toContain('下一景缺少');
    expect(diff.showContinueScene).toBe(true);
    expect(diff.canContinueScene).toBe(true);
  });

  it('按当前 A/B 角色落到下一景，并直接重新分析', async () => {
    const { v, pan1, nosr1, nosr2, pan2 } = twoSceneViewer();
    pan2.tourIdentity.role = 'pan';
    pan2.W = pan2.H = pan2.tourIdentity.width = pan2.tourIdentity.height = 64;
    const diff = useDiffStore();
    // 当前 A/B 故意反着填：A=NOSR、B=PAN，下一景也必须维持这个角色。
    diff.aId = nosr1.id; diff.bId = pan1.id;
    mocks.api.mockResolvedValue(fakeResult());
    await diff.analyze();
    diff.display = 'overlay';

    expect(diff.canContinueScene).toBe(true);
    expect(await diff.continueToNextScene()).toBe(true);
    // 活动景 watcher 的 ensurePair 会推荐 PAN/NOSR；这里必须保住 NOSR/PAN 的角色顺序。
    expect(v.activate).toHaveBeenCalledWith(nosr2.id);
    expect(diff.aId).toBe(nosr2.id);
    expect(diff.bId).toBe(pan2.id);
    expect(mocks.api).toHaveBeenCalledTimes(2);
    expect(mocks.api.mock.calls[1][1]).toMatchObject({
      precision: 'workbench-ssim',
      image_a: { id: pan2.id, grayPng: undefined },
      image_b: { id: nosr2.id, grayPng: undefined },
    });
  });

  it('下一景只开了本体时，向只读同景候选补齐缺的角色', async () => {
    const v = mocks.viewer;
    const pan1 = sceneRec(1, 'PAN.tif', '/scenes/A', 'input', 'PAN');
    const nosr1 = sceneRec(2, 'PAN_NOSR.tif', '/scenes/A', 'nosr', 'NOSR');
    const pan2 = sceneRec(11, 'PAN.tif', '/scenes/B', 'input', 'PAN');
    v.recs = [pan1, nosr1, pan2];
    v.activeRec = pan1;
    v.panes = [{ side: 'A', rec: pan1, rect: { x: 0, y: 0, w: 800, h: 600 }, view: { scale: 1, ox: 0, oy: 0 }, active: true }];
    mocks.siblings.mockResolvedValue({
      lqPath: '/scenes/B', tourItems: [],
      items: [{ kind: 'nosr', id: 's99', name: 'PAN_NOSR.tif', exists: true, W: 32, H: 32, srcRev: 'v9' }],
    });
    v.ensureSceneImage.mockImplementation((item: any, res: any) => {
      v.recs.push(sceneRec(99, item.name, res.lqPath, item.kind, 'NOSR'));
      return 99;
    });
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = pan1.id; diff.bId = nosr1.id;
    await diff.analyze();
    diff.display = 'heat';

    expect(await diff.continueToNextScene()).toBe(true);
    expect(mocks.siblings).toHaveBeenCalledWith({}, 's11', undefined, true, ['s11']);
    expect(v.activate).toHaveBeenCalledWith(pan2.id);
    expect(diff.aId).toBe(pan2.id);
    expect(diff.bId).toBe(99);
  });

  it('没有下一景或下一景凑不出兼容配对时保持原状并给出原因', async () => {
    const { v, pan1, nosr1 } = twoSceneViewer();
    const diff = useDiffStore();
    diff.aId = pan1.id; diff.bId = nosr1.id;
    mocks.api.mockResolvedValue(fakeResult());
    await diff.analyze();
    diff.display = 'overlay';

    // 下一景只剩一张图：角色补不齐、也构不成一对。
    v.recs = v.recs.filter((r: any) => r.id !== 13 && r.id !== 12);
    const calls = mocks.api.mock.calls.length;
    expect(await diff.continueToNextScene()).toBe(false);
    expect(diff.error).toContain('下一景');
    expect(mocks.api.mock.calls.length).toBe(calls);

    // 末景：没有下一景。
    v.activeRec = v.recs.find((r: any) => r.id === 11);
    expect(diff.canContinueScene).toBe(false);
    expect(await diff.continueToNextScene()).toBe(false);
    expect(diff.error).toContain('没有下一景');
  });
});

describe('diff store — 亮度归因权重', () => {
  const tone = (weight: number) => ({
    meanA: 150, meanB: 155, delta: 5, mid: 1, dark: 0, flat: 1,
    weight, norm: weight >= 1.8 ? 1 : 0, pixels: 100,
  });

  it('默认开启按复核权重排序，关闭后保持后端顺序', () => {
    const res = fakeResult();
    res.regions = [
      { ...res.regions[0], id: 'r001', rank: 1, rankScore: 100, tone: tone(0.3) },
      { ...res.regions[0], id: 'r002', rank: 2, rankScore: 80, tone: tone(1.8) },
    ];
    const diff = useDiffStore();
    diff.result = res;

    expect(diff.toneWeight).toBe(true);
    // 100×0.3 = 30 < 80×1.8 = 144
    expect(diff.orderedRegions.map((r) => r.id)).toEqual(['r002', 'r001']);
    expect(diff.viewerRegions.map((r) => r.id)).toEqual(['r002', 'r001']);

    diff.toneWeight = false;
    expect(diff.orderedRegions.map((r) => r.id)).toEqual(['r001', 'r002']);
    expect(diff.viewerRegions.map((r) => r.id)).toEqual(['r001', 'r002']);
    expect(diff.regions.map((r) => r.id)).toEqual(['r001', 'r002']); // 原始顺序不变
  });

  it('没有 rankScore 时按平均强度 × 面积^0.65 回退排序', () => {
    const res = fakeResult();
    res.regions = [
      { ...res.regions[0], id: 'small', rank: 1, rankScore: undefined as any, meanDiff: 0.9, areaPx: 256 },
      { ...res.regions[0], id: 'large', rank: 2, rankScore: undefined as any, meanDiff: 0.16, areaPx: 4096 },
    ];
    const diff = useDiffStore();
    diff.result = res;
    expect(diff.toneWeight).toBe(true);
    // 0.9×256^0.65 ≈ 33.08 < 0.16×4096^0.65 ≈ 35.68
    expect(diff.orderedRegions.map(r => r.id)).toEqual(['large', 'small']);
  });

  it('默认重建加权热力图层，关闭后重建未加权图层', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1; diff.bId = 2;
    expect(await diff.analyze()).toBe(true);
    expect(diff.toneWeight).toBe(true);
    const weighted = diff.heatLayer;
    expect(weighted).not.toBeNull();

    diff.toneWeight = false;
    await nextTick();
    const unweighted = diff.heatLayer;
    expect(unweighted).not.toBeNull();
    expect(unweighted).not.toBe(weighted);

    diff.toneWeight = true;
    await nextTick();
    expect(diff.heatLayer).not.toBeNull();
    expect(diff.heatLayer).not.toBe(unweighted);
    // 只重建显示层，不重新请求分析。
    expect(mocks.api).toHaveBeenCalledTimes(1);
  });

  it('分析结果会附带连续归因统计', async () => {
    mocks.api.mockResolvedValue(fakeResult());
    const diff = useDiffStore();
    diff.aId = 1;
    diff.bId = 2;
    expect(await diff.analyze()).toBe(true);
    const toneStats = diff.result?.regions[0].tone;
    expect(toneStats).toBeDefined();
    expect(toneStats!.weight).toBeGreaterThanOrEqual(0.3);
    expect(toneStats!.weight).toBeLessThanOrEqual(1.8);
    expect(toneStats!.norm).toBeGreaterThanOrEqual(0);
    expect(toneStats!.norm).toBeLessThanOrEqual(1);
  });
});
