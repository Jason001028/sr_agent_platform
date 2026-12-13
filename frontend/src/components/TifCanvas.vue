<script setup lang="ts">
/**
 * TifCanvas.vue — 查看器双画布 + 全部鼠标/滚轮/拖放交互（tif-viewer.html 直译）
 * ------------------------------------------------------------------
 * viewCanvas：渲染当前缩略图（按 view 仿射）+ 像素定位红叉；drawCanvas：掩码绘制叠加层
 * （pointer-events:none，与 viewCanvas 同几何）。渲染由 store.renderTick 驱动
 * （HTML 各处直接调 render()/renderDraw() → Vue watch renderTick 后重绘，语义等价）。
 *
 * 事件：wheel 缩放、mousedown/move/up（绘制模式分派 rect/polygon/wand/rectBlock/del，否则平移）、
 * dblclick（drawMode→closePolygon，否则 fit）、contextmenu（drawMode→closePolygon）、
 * window keydown（Esc/Enter）、window dragover/drop（文件拖入；.txt 走待修复清单）。
 */
import MiniNavigator from './MiniNavigator.vue';
import ViewerBackdrop from './ViewerBackdrop.vue';
import ViewerHistoryNavigation from './ViewerHistoryNavigation.vue';
import AutoTourControls from './AutoTourControls.vue';
import { useAutoTourStore } from '../stores/autoTour';
const tour=useAutoTourStore();
import AgentAnnotationOverlay from './AgentAnnotationOverlay.vue';
import DiffOverlay from './DiffOverlay.vue';
import AutoMaskOverlay from './AutoMaskOverlay.vue';
import { computed, inject, nextTick, ref, onMounted, onBeforeUnmount, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { useMessageCenterStore } from '../stores/messageCenter';
import { drawDiffSource } from '../lib/diffRender';
import { useDiffStore } from '../stores/diff';
import { useStructuredCorruption } from '../stores/structuredCorruption';
import type { Pane } from '../stores/viewer';
import { useQcListStore } from '../stores/qclist';
import { easeOutCubic, clampSourcePixel, paneRasterTransform, sourcePixelAt, paneAtX, sourceScale, nativePreviewScale } from '../lib/viewMath';
import { copyText } from '../lib/clipboard';
import { useWheelZoomMotion } from '../lib/wheelZoomMotion';
import { TileRenderer } from '../lib/tileRenderer';
import { withTileDisplay } from '../lib/tileSource';
import type { TilePane } from '../lib/tileScheduler';
import { dropSideAt } from '../lib/compare';
import type { Poly, WaterRuns, Pt } from '../lib/maskgen';
import { drawPanWaterRuns } from '../lib/mssWater';
import { sidebarMotionCount } from '../composables/useSidebarMotion';

const store = useViewerStore();
const messages = useMessageCenterStore();
const diff = useDiffStore();
const corruption = useStructuredCorruption();
const qc = useQcListStore();
const stageRef = ref<HTMLDivElement | null>(null);
const viewCanvasRef = ref<HTMLCanvasElement | null>(null);
const drawCanvasRef = ref<HTMLCanvasElement | null>(null);
const copyCoordinateMenu = ref<{ point: Pt; left: number; top: number } | null>(null);
const copyCoordinateButton = ref<HTMLButtonElement | null>(null);
const dragging = ref(false);
const spaceHeld = ref(false);
const polygonCompleted = ref(false);
let completionTimer: ReturnType<typeof setTimeout> | null = null;
let panButton: number | null = null;
let inspectionClick: Pt | null = null;
let suppressDoubleClick = false;
let pointerEvent: MouseEvent | null = null;
let frame = 0;
let presentationPending = true;
let dpr = 1;

function paneTransform(rec: NonNullable<Pane['rec']>, view: Pane['view'], rect: Pane['rect']) {
  const basis = (rec.thumb ?? rec.progressivePreview)!;
  return paneRasterTransform(view, basis.width, basis.height, rec.W || basis.width, rec.H || basis.height, rect, dpr);
}

function previewView(rec: NonNullable<Pane['rec']>, view: Pane['view'], rect: Pane['rect']) {
  const basis = (rec.thumb ?? rec.progressivePreview)!;
  const W = rec.W || basis.width, H = rec.H || basis.height;
  if (Math.abs(view.scale / nativePreviewScale(basis.width, basis.height, W, H, dpr) - 1) > 1e-9) {
    return { ox: view.ox, oy: view.oy, x: view.scale, y: view.scale };
  }
  const t = paneTransform(rec, view, rect);
  return { ox: t.ox, oy: t.oy, x: t.x * W / basis.width, y: t.y * H / basis.height };
}
const tileRenderer = new TileRenderer(() => scheduleRender(), source => {
  const pair = store.fineTuneCompareSources;
  if (pair && (source.key === pair.before.key || source.key === pair.after.key)) {
    store.fineTuneCompareAvailable = false;
    store.closeFineTuneCompare('微调对比版本已失效，已恢复正式成品');
  }
});
const overviewStarts = new WeakMap<object, number>();
const lastReady = new Map<Pane['side'], Pane>();
const TILE_START_LATEST = 0.30;
const PREVIEW_DETAIL_SCALE = 1.25;
const PREVIEW_OVERVIEW_SCALE = 1;
const FULL_IMAGE_EDGE_TOLERANCE = 1; // CSS pixels
let detailSources = new Map<string, string>();
const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)');
const tileDebug = new URLSearchParams(location.search).has('tileDebug');
const nativeCue = ref<{ x: number; y: number; id: number } | null>(null);
let nativeCueId = 0;
watch(() => store.nativeZoomCue, cue => {
  nativeCue.value = cue && !reducedMotion?.matches ? { ...cue, id: ++nativeCueId } : null;
});

function scheduleRender(present = false) {
  presentationPending ||= present;
  if (!frame) frame = requestAnimationFrame(render);
}
const closeHint = computed(() => {
  if (dragging.value || !store.drawMode || store.drawTool !== 'polygon' || !store.hoverPt || !store.polygonCanCloseAt(store.hoverPt)) return null;
  const pane = store.activePaneRect();
  const p = pixelProjector()(store.pendingPts![0]);
  return { left: (p[0] + pane.x + 13) + 'px', top: (p[1] + pane.y - 26) + 'px' };
});
function onKeyDown(e: KeyboardEvent) {
  if (e.key === 'Escape' && copyCoordinateMenu.value) {
    copyCoordinateMenu.value = null;
    e.preventDefault();
    return;
  }
  if (e.target instanceof Element && e.target.closest('input, textarea, select, [contenteditable="true"]')) return;
  if (e.code === 'Space' && store.drawMode) { e.preventDefault(); spaceHeld.value = true; return; }
  if (!dragging.value) store.onKeyDown(e);
}
function onKeyUp(e: KeyboardEvent) {
  if (e.code === 'Space') spaceHeld.value = false;
}
function resetGesture() {
  spaceHeld.value = false; dragging.value = false; panButton = null;
}
function onWindowBlur() {
  resetGesture();
  copyCoordinateMenu.value = null;
}
function pointerInActivePane(e: MouseEvent) {
  const r = viewCanvasRef.value!.getBoundingClientRect(), p = store.activePaneRect();
  const x = e.clientX - r.left, y = e.clientY - r.top;
  return x >= p.x && x < p.x + p.w && y >= p.y && y < p.y + p.h;
}
function updatePrediction(e: MouseEvent) {
  if (store.drawMode && store.drawTool === 'polygon' && store.pendingPts) {
    if (pointerInActivePane(e)) store.onCanvasMove(mousePos(e));
    else { store.hoverPt = null; store.renderTick++; }
  }
}
let lastX = 0;
let lastY = 0;
let resizeObs: ResizeObserver | null = null;

/* ---------------- 设计令牌 → canvas 覆盖层色（阶段6 侧舱选中 ROI 高亮） ----------------
   canvas 不能直接写 var(--x)，这里运行期从根元素读令牌。仅新增覆盖层用令牌取色；
   绘制掩码使用统一红色，删除悬停使用琥珀色以区别普通掩码。 */
function tokenColor(name: string, fallback: string): string {
  try {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  } catch {
    return fallback;
  }
}
function hexToRgba(hex: string, a: number): string {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex.trim());
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + a + ')';
}
let selPalette: { line: string; halo: string; fill: string } | null = null;
function selectedPalette() {
  if (!selPalette) {
    const line = tokenColor('--accent-2', '#3DA9A4');
    selPalette = { line, halo: 'rgba(255,255,255,0.9)', fill: hexToRgba(line, 0.12) };
  }
  return selPalette;
}

/* ---------------- 尺寸同步 ----------------
 *
 * 侧栏折叠/展开时 stage 每帧都会变宽一点。若每帧
 * 重设 `canvas.width/height`（会清空并重建绘制缓冲）再走一遍 `setCanvasSize → fit`，
 * 大图会在**每个中间尺寸**上各付一次重采样 —— 盘阵 8192 显示件实测首次收/开侧栏
 * 整页冻结 0.2–0.5s，第二次尺寸命中缓存才流畅。
 *
 * 所以动画期间只记「待更新」，不动画布；左右侧栏都完成后
 * 只落一次：一次重建 + 一次 fit，与未做宽度动画时的开销相同。测宽/窗口 resize
 * 这类没有过渡的变化仍然立即生效。
 *
 * 过渡期间画布**按原像素尺寸固定住并居中**（不跟着 100% 拉宽）：否则收起 400px 的
 * 侧栏时，画面会被横向拉伸最多 40% 再弹回来。固定住后多出来的空间由 stage 背景补，
 * 指针换算仍用画布自己的 rect，不受居中偏移影响。 */
let resizePending = false;
let canvasPinned = false;
const movingSidebars = inject(sidebarMotionCount, ref(0));

/** 把两块画布按当前绘制缓冲尺寸固定住并居中；结束（applyResize）时撤掉。 */
function pinCanvasSize() {
  const stage = stageRef.value;
  const vc = viewCanvasRef.value;
  const dc = drawCanvasRef.value;
  if (!stage || !vc || !dc || canvasPinned) return;
  const w = dc.width, h = dc.height;
  if (!w || !h) return;
  canvasPinned = true;
  stage.classList.add('sidebar-resizing');
  vc.style.width = w + 'px';
  vc.style.height = h + 'px';
  dc.style.width = w + 'px';
  dc.style.height = h + 'px';
}

function unpinCanvasSize() {
  if (!canvasPinned) return;
  canvasPinned = false;
  const vc = viewCanvasRef.value;
  const dc = drawCanvasRef.value;
  stageRef.value?.classList.remove('sidebar-resizing');
  if (vc) { vc.style.width = ''; vc.style.height = ''; }
  if (dc) { dc.style.width = ''; dc.style.height = ''; }
}

function applyResize() {
  resizePending = false;
  unpinCanvasSize();
  const stage = stageRef.value;
  const vc = viewCanvasRef.value;
  const dc = drawCanvasRef.value;
  if (!stage || !vc || !dc) return;
  const w = stage.clientWidth, h = stage.clientHeight;
  const oldDpr = dpr;
  dpr = Math.min(window.devicePixelRatio || 1, 2);
  const pw = Math.round(w * dpr), ph = Math.round(h * dpr);
  const resized = dc.width !== w || dc.height !== h;
  if (vc.width === pw && vc.height === ph && !resized && oldDpr === dpr) return;
  if (vc.width !== pw || vc.height !== ph) { vc.width = pw; vc.height = ph; }
  if (resized) {
    dc.width = w; dc.height = h;
    store.setCanvasSize(w, h);
  }
  renderDraw();
  scheduleRender(true);
}

function scheduleResize() {
  if (!movingSidebars.value) { applyResize(); return; }
  resizePending = true;
  pinCanvasSize();
}

watch(movingSidebars, count => {
  if (!count && resizePending) {
    applyResize();
    // applyResize() resized the view canvas (which clears it) and only queued
    // a frame. This watcher runs right after the animation's final rAF tick,
    // so the queued frame is for the NEXT frame: the browser would paint the
    // cleared canvas once. Render now, in the same frame, instead.
    if (frame) { cancelAnimationFrame(frame); frame = 0; }
    render(performance.now());
  }
}, { flush: 'post' });

/* ---------------- 渲染 ---------------- */
/** 分屏时把绘制上下文限制在活动格内，并把原点挪到该格左上角。
 *
 *  每格的 `ViewState` 就是**该格自己的局部屏幕坐标**，`store.view` 又是活动侧那一套，
 *  所以 translate 之后原先所有 `store.view.*` 的表达式逐字可用 —— 掩码/ROI/云叠/红叉
 *  一行都不用改，也不必给 `strokePoly` 加 view 参数。
 *
 *  单屏返回 false 且**什么都不做**：那是刻意保留的快速路径（`test-vue-viewer.js`
 *  的 D/E 段直接采样画布中心像素，多一趟 save/clip/translate 会带进亚像素差）。 */
function clipToActivePane(ctx: CanvasRenderingContext2D, ps: Pane[]): boolean {
  if (ps.length === 1) return false;
  const p = ps.find((x) => x.active) ?? ps[0];
  ctx.save();
  ctx.beginPath();
  ctx.rect(p.rect.x, p.rect.y, p.rect.w, p.rect.h);
  ctx.clip();
  ctx.translate(p.rect.x, p.rect.y);
  return true;
}

function tilePane(p: Pane): TilePane | null {
  const r = p.rec;
  if (!r?.tileSource || !r.thumb) return null;
  if (!r.tileSource.info.displayProfiles && (r.stretchPreview || r.displayStretch
    || (r.paintedMode && r.paintedMode !== 'equal'))) return null;
  if (diff.display === 'heat' && diff.layerFor(r)) return null;
  const source = withTileDisplay(r.tileSource, r.tileDisplay ?? 'equal');
  const hasJpegFallback = !r.tileOverviewKey && r.route === 'jpg' && r.previewPlan?.mode !== 'tiles'
    && !r.stretchPreview && !r.progressivePreview && !r.displayStretch && r.paintedMode === 'equal'
    && (r.tileDisplay ?? 'equal') === 'equal';
  return { source, rect: p.rect, view: p.view, tw: r.thumb.width, th: r.thumb.height,
    hasOverview: source.key === r.tileOverviewKey, hasJpegFallback };
}

function render(now: number) {
  frame = 0;
  const vc = viewCanvasRef.value;
  const dc = drawCanvasRef.value;
  if (!vc || !dc) return;
  const ctx = vc.getContext('2d')!;
  const ps = store.panes;
  const pair = store.fineTuneCompareSources;
  const tilePanes = new Map<string, TilePane>();
  const nextDetailSources = new Map<string, string>();
  const paneKey = (p: Pane) => `${p.side}:${p.rec?.id}`;
  const activePane = ps.find(p => p.active);
  const activeRec = activePane?.rec;
  const nativeScale = activeRec?.thumb
    ? nativePreviewScale(activeRec.thumb.width, activeRec.thumb.height, activeRec.W, activeRec.H, dpr) : 0;
  const nativePane = store.nativeZoomCue && activePane && nativeScale > 0
    && Math.abs(activePane.view.scale / nativeScale - 1) <= 1e-9 ? activePane : null;
  for (const p of [...ps, ...store.hiddenFlickerPanes()]) {
    const tiled = tilePane(p);
    if (!tiled) continue;
    const key = paneKey(p);
    const { scale, ox, oy } = tiled.view;
    const tolerance = FULL_IMAGE_EDGE_TOLERANCE;
    if (tiled.hasJpegFallback || tiled.hasOverview) {
      const { source, tw, th } = tiled;
      const originalScale = sourceScale(p.view, tw, th, source.info.width, source.info.height).x;
      // A complete overview is stable at fit. Keep native detail available even
      // for a small raster that fits while showing one source pixel per device pixel.
      if (p !== nativePane && (tiled.hasJpegFallback || originalScale * dpr < 1) && ox >= -tolerance && oy >= -tolerance
        && ox + tw * scale <= tiled.rect.w + tolerance
        && oy + th * scale <= tiled.rect.h + tolerance) continue;
      // view.scale is the size of one preview pixel in CSS pixels.
      const wasDetailed = detailSources.get(key) === source.key;
      const needsDetail = wasDetailed ? p.view.scale > PREVIEW_OVERVIEW_SCALE : p.view.scale >= PREVIEW_DETAIL_SCALE;
      if (originalScale < TILE_START_LATEST && !needsDetail) continue;
      nextDetailSources.set(key, source.key);
    }
    tilePanes.set(key, tiled);
  }
  detailSources = nextDetailSources;
  const sources = store.recs.flatMap(rec => rec.tileSource ? [withTileDisplay(rec.tileSource, rec.tileDisplay ?? 'equal')] : []);
  const comparePane = pair && ps[0]?.rec?.thumb ? ps[0] : null;
  const compareKey = (version: 'before' | 'after') => `fine-tune:${version}`;
  if (comparePane && pair) {
    const { thumb } = comparePane.rec!;
    tilePanes.delete(paneKey(comparePane));
    for (const version of ['before', 'after'] as const) {
      const source = pair[version];
      sources.push(source);
      tilePanes.set(compareKey(version), { source, rect: comparePane.rect, view: comparePane.view,
        tw: thumb!.width, th: thumb!.height, hasOverview: true });
    }
  }
  const immediate = !!comparePane || !!reducedMotion?.matches || store.compareMode === 'flicker' || store.compareMode === 'click';
  tileRenderer.update(tilePanes, sources, now, dpr, immediate);
  const waitingForNative = nativePane && (nativePane === comparePane || tilePanes.has(paneKey(nativePane)));
  if (store.compareMode === 'click' && ps[0]) {
    const pane = ps[0], previous = lastReady.get(pane.side);
    const key = paneKey(pane), target = tilePanes.get(key);
    // 没有匹配的概览时，等到同一显示层的整幅粗瓦片或当前视口瓦片就绪再硬切。
    if (previous?.rec && previous.rec !== pane.rec && previous.rect.w === pane.rect.w && previous.rect.h === pane.rect.h
      && target?.source.info.displayProfiles && !target.hasOverview && !target.hasJpegFallback
      && !tileRenderer.covers(key, true) && tileRenderer.scheduler.hasVisibleWork(target.source.key)) {
      store.nativeDetail = waitingForNative ? 'loading' : null;
      return;
    }
  }
  let compareLayer: string | undefined;
  if (comparePane) {
    const before = tileRenderer.status(compareKey('before'));
    const after = tileRenderer.status(compareKey('after'));
    if (before && after && before.level === after.level
        && tileRenderer.covers(compareKey('before')) && tileRenderer.covers(compareKey('after'))) {
      store.fineTuneCompareVersion = store.fineTuneCompareWanted;
    }
    const key = compareKey(store.fineTuneCompareVersion);
    if (tileRenderer.covers(key)) compareLayer = key;
    else if (store.fineTuneCompareVersion === 'before') {
      store.nativeDetail = waitingForNative ? 'loading' : null;
      return; // Keep the last complete frame during navigation.
    }
  }
  ctx.resetTransform();
  ctx.clearRect(0, 0, vc.width, vc.height);
  const backingX = dc.width ? vc.width / dc.width : dpr;
  const backingY = dc.height ? vc.height / dc.height : dpr;
  ctx.setTransform(backingX, 0, 0, backingY, 0, 0);
  let animate = false;
  let renderedLod = '';
  let nativeDetail: typeof store.nativeDetail = waitingForNative ? 'loading' : null;
  for (const current of ps) {
    const previous = lastReady.get(current.side);
    const ready = current.rec?.thumb || current.rec?.progressivePreview;
    if (ready) lastReady.set(current.side, current);
    else if (!current.rec) lastReady.delete(current.side);
    const p = current.rec && !ready && previous ? { ...previous, rect: current.rect } : current;
    const rec = p.rec;
    const image = rec?.stretchPreview ?? rec?.progressivePreview ?? rec?.thumb;
    if (!rec || !image) continue;
    const key = current === comparePane && compareLayer ? compareLayer : paneKey(p);
    const tileBase = tilePanes.get(key);
    const tiled = tileBase !== undefined;
    const basis = rec.thumb ?? rec.progressivePreview ?? image;
    const displaySource = rec.thumb && image === rec.thumb && !rec.tileSource
      ? store.gestureSourceFor(rec, p.view.scale * dpr) ?? image : image;
    const source = displaySource as unknown as CanvasImageSource;
    const layer = diff.layerFor(rec);
    const hasBase = !tileBase?.source.info.displayProfiles || tileBase.hasOverview || tileBase.hasJpegFallback;
    const t = previewView(rec, p.view, p.rect);
    const showBase = hasBase && !tileRenderer.covers(key);
    if (showBase) {
      ctx.save();
      ctx.beginPath();
      ctx.rect(p.rect.x, p.rect.y, p.rect.w, p.rect.h);
      ctx.clip();
      ctx.translate(p.rect.x + t.ox, p.rect.y + t.oy);
      ctx.scale(t.x, t.y);
      ctx.imageSmoothingEnabled = rec.tileDisplay !== 'binary' && (tileBase?.hasJpegFallback || p.view.scale < 4);
      if (tiled) {
        const start = overviewStarts.get(rec) ?? (previous && previous.rec !== rec ? now - 160 : now);
        overviewStarts.set(rec, start);
        ctx.globalAlpha = immediate || tileBase.hasJpegFallback || rec.tileDisplay === 'binary'
          ? 1 : easeOutCubic((now - start) / 160);
        animate ||= ctx.globalAlpha < 1;
        const x = Math.max(0, -t.ox / t.x);
        const y = Math.max(0, -t.oy / t.y);
        const w = Math.min(basis.width, (p.rect.w - t.ox) / t.x) - x;
        const h = Math.min(basis.height, (p.rect.h - t.oy) / t.y) - y;
        if (w > 0 && h > 0) ctx.drawImage(source, x, y, w, h, x, y, w, h);
      } else if (rec.progressivePreview) ctx.drawImage(source, 0, 0, basis.width, basis.height);
      else drawDiffSource(ctx, source, basis.width, basis.height, layer, diff.display, diff.opacity, diff.feather);
      ctx.restore();
    }
    if (tiled) {
      animate = tileRenderer.draw(ctx, key, now, dpr, immediate) || animate;
      if (p === nativePane && tileRenderer.presentation(key)?.readyLOD === 0) nativeDetail = 'ready';
      if (layer && diff.display !== 'regions') {
        ctx.save();
        ctx.beginPath();
        ctx.rect(p.rect.x, p.rect.y, p.rect.w, p.rect.h);
        ctx.clip();
        ctx.translate(p.rect.x + t.ox, p.rect.y + t.oy);
        ctx.scale(t.x, t.y);
        drawDiffSource(ctx, source, basis.width, basis.height, layer, diff.display, diff.opacity, diff.feather, false);
        ctx.restore();
      }
    } else if (!overviewStarts.has(rec)) overviewStarts.set(rec, now - 160);
    if (p === current && current !== comparePane) drawCorruptionMask(ctx, p);
    if (rec === store.displayRec && (!store.split || current.side === store.activeSide)) {
      const level = tiled ? tileRenderer.paintedLOD(key) : undefined;
      const ratio = Math.max(rec.W / displaySource.width, rec.H / displaySource.height);
      const base = showBase && Number.isFinite(ratio) && ratio > 0
        ? ratio === 1 ? '原尺寸预览' : `概览约 1/${Number(ratio.toFixed(2))}` : '';
      const tiles = level === undefined ? '' : `瓦片 L${level}`;
      renderedLod = [base, tiles].filter(Boolean).join(' + ');
    }
  }
  store.renderedLod = renderedLod;
  store.nativeDetail = nativeDetail;
  if (tileDebug) {
    vc.dataset.tiles = JSON.stringify(ps.map(p => tileRenderer.status(paneKey(p)) ?? null));
    vc.dataset.tilePresentation = JSON.stringify(ps.map(p => tileRenderer.presentation(paneKey(p)) ?? null));
    vc.dataset.tileBytes = String(tileRenderer.scheduler.bytes);
    vc.dataset.tilePeakBytes = String(tileRenderer.scheduler.peakBytes);
    vc.dataset.tileAnimating = String(animate);
    vc.dataset.tileVersions = JSON.stringify([...new Set(
      [...tileRenderer.scheduler.cache.values()].map(entry => entry.tile.rasterVersion),
    )]);
  }
  if (presentationPending) {
    presentationPending = false;
    tour.presented();
  }
  // 像素定位红叉（约 7 秒，随缩放/平移保持在目标像素上）
  const m = store.marker;
  if (m) {
    const clipped = clipToActivePane(ctx, ps);
    const sx = store.view.ox + m.tx * store.view.scale;
    const sy = store.view.oy + m.ty * store.view.scale;
    const L = 14;
    ctx.strokeStyle = '#ff4040';
    ctx.lineWidth = 2;
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(sx - L, sy); ctx.lineTo(sx + L, sy);
    ctx.moveTo(sx, sy - L); ctx.lineTo(sx, sy + L);
    ctx.stroke();
    ctx.fillStyle = '#ff4040';
    ctx.fillRect(sx - 1.5, sy - 1.5, 3, 3);
    if (clipped) ctx.restore();
  }
  if (animate) scheduleRender();
}

function drawWaterSelection(ctx: CanvasRenderingContext2D, water: WaterRuns, color: string) {
  const thumb = store.activeRec?.thumb;
  const pane = store.panes.find(p => p.active);
  const canvas = drawCanvasRef.value;
  if (!thumb || !canvas) return;
  const width = Math.ceil(pane?.rect.w ?? canvas.width);
  const height = Math.ceil(pane?.rect.h ?? canvas.height);
  ctx.fillStyle = color;
  drawPanWaterRuns(ctx, water, store.view, thumb.width, thumb.height, width, height);
}

function pixelProjector() {
  const t = paneTransform(store.activeRec!, store.view, store.activePaneRect());
  return ([x, y]: Pt): Pt => [t.ox + (x + .5) * t.x, t.oy + (y + .5) * t.y];
}

function strokePoly(pts: Poly, fill: string, stroke: string, lw: number, open: boolean, committed = false) {
  if (!pts || pts.length < 2) return;
  const dc = drawCanvasRef.value;
  if (!dc) return;
  const ctx = dc.getContext('2d')!;
  if (pts.water) {
    if (fill && pts.water.sourceRevision === store.activeRec?.srcRev) drawWaterSelection(ctx, pts.water, fill);
    return;
  }
  const rec = store.activeRec!;
  const points = committed ? store.maskExportPoints(rec, pts) : pts;
  const project = pixelProjector();
  const a = project(points[0]);
  ctx.beginPath();
  ctx.moveTo(a[0], a[1]);
  for (let i = 1; i < points.length; i++) {
    const p = project(points[i]);
    ctx.lineTo(p[0], p[1]);
  }
  if (!open && pts.length >= 3) ctx.closePath();
  if (!open && pts.length >= 3 && fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = lw || 2; ctx.stroke(); }
}

/* 侧舱选中 ROI 高亮（非绘制模式也可见）：白 halo 分离影像 → 青绿主线 + 极浅填充 */
function drawSelectedOutline(pts: Poly) {
  if (!pts || pts.length < 3) return;
  const dc = drawCanvasRef.value;
  if (!dc) return;
  const ctx = dc.getContext('2d')!;
  const p = selectedPalette();
  if (pts.water) {
    if (pts.water.sourceRevision !== store.activeRec?.srcRev) return;
    ctx.globalAlpha = .38;
    drawWaterSelection(ctx, pts.water, p.line);
    ctx.globalAlpha = 1;
    return;
  }
  ctx.globalAlpha = 0.9;
  strokePoly(pts, '', p.halo, 5, false, true);
  ctx.globalAlpha = 0.14;
  strokePoly(pts, p.fill, '', 0, false, true);
  ctx.globalAlpha = 1;
  strokePoly(pts, '', p.line, 2, false, true);
  ctx.globalAlpha = 1;
}

function renderDraw() {
  const dc = drawCanvasRef.value;
  if (!dc) return;
  const ctx = dc.getContext('2d')!;
  ctx.clearRect(0, 0, dc.width, dc.height);
  // 交替对比翻到第二张时，叠加层（ROI / 云叠 / 选中高亮）属于活动图（参考图），
  // 不能画在另一张的像素上；翻回参考图时自然恢复。绘制模式进入时已强制切回参考图。
  if (store.flickerShowingAlt) return;
  const active = store.activeRec;
  if (!active || !active.thumb) return;
  // 掩码/ROI/云叠/选中高亮**只画活动侧**：它们本来就读 store.getRois()
  // （= activeRec.maskRois）与 store.cloudOverlay，「跟随活动侧」是自然结果，
  // 不必按侧存两份。分屏时裁到活动格并平移原点，格内表达式逐字不变。
  const clipped = clipToActivePane(ctx, store.panes);
  try {
    renderDrawBody(ctx);
  } finally {
    if (clipped) ctx.restore();
  }
}

function renderDrawBody(ctx: CanvasRenderingContext2D) {
  const rois = store.getRois();
  const project = pixelProjector();
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  // 疑似云区红叠（非绘制模式，图层在图与 ROI 高亮之间；云叠 ≤2048 画布按同仿射放大上屏）。
  // 与 ROI 统计同源阈值：云叠 canvas 里已标红的像元 = 显示层 luma≥200 的高亮区（启发估算）。
  if (!store.drawMode && store.cloudShow && store.cloudOverlay) {
    const ov = store.cloudOverlay;
    const t = previewView(store.activeRec!, store.view, store.activePaneRect());
    ctx.drawImage(
      ov as unknown as CanvasImageSource,
      t.ox, t.oy, ov.width * t.x, ov.height * t.y,
    );
  }
  if (!store.drawMode) {
    // 非绘制模式：只画侧舱选中 ROI 高亮（默认无选择 → 与原行为一致：无叠加层）
    const si = store.roiSelIndex();
    if (store.overlayMasterVisible && store.roiOverlaySelected && si >= 0 && si < rois.length) drawSelectedOutline(rois[si]);
    return;
  }
  const selected = store.roiSelIndex();
  for (let i = 0; i < rois.length; i++) {
    if (rois[i].water && i === selected && store.overlayMasterVisible && store.roiOverlaySelected) {
      drawSelectedOutline(rois[i]);
      continue;
    }
    strokePoly(rois[i], '', 'rgba(255,255,255,0.35)', 2.8, false, true);
    strokePoly(rois[i], 'rgba(217,71,82,0.18)', '#D94752', 1.4, false, true);
  }
  if (store.drawTool === 'del') {
    // 删除工具使用琥珀色，与普通红色掩码明确区分。
    if (store.hoverRoi >= 0 && store.hoverRoi < rois.length) {
      strokePoly(rois[store.hoverRoi], 'rgba(255,176,46,0.22)', '#ffb02e', 1.5, false, true);
    }
    if (store.flashRoi >= 0 && store.flashRoi < rois.length) {
      strokePoly(rois[store.flashRoi], 'rgba(255,176,46,0.5)', '#ffb02e', 2.5, false, true);
    }
  }
  if (store.pendingPts && store.pendingPts.length) {
    const pts = store.pendingPts;
    const hover = store.hoverPt;
    const snap = hover && store.polygonCanCloseAt(hover);
    if (hover && pts.length >= 2) {
      strokePoly([...pts, snap ? pts[0] : hover], 'rgba(217,71,82,0.14)', '', 0, false);
    }
    strokePoly(pts, '', 'rgba(255,255,255,0.35)', 2.8, true);
    strokePoly(pts, '', '#D94752', 1.4, true);
    if (hover) {
      const guide = [pts[pts.length - 1], snap ? pts[0] : hover];
      if (pts.length >= 2) guide.push(pts[0]);
      ctx.setLineDash([4, 4]);
      strokePoly(guide, '', '#D94752', 1.2, true);
      ctx.setLineDash([]);
    }
    pts.forEach((p, i) => {
      const pt = project(p);
      ctx.beginPath();
      ctx.arc(pt[0], pt[1], i === 0 ? (snap ? 5.5 : 4) : 3, 0, Math.PI * 2);
      ctx.fillStyle = '#fff'; ctx.fill();
      ctx.strokeStyle = '#D94752'; ctx.lineWidth = 1.4; ctx.stroke();
    });
  }
  if (store.pendingRect) {
    const ra = project([store.pendingRect.x0, store.pendingRect.y0]);
    const rb = project([store.pendingRect.x1, store.pendingRect.y1]);
    const rx = Math.min(ra[0], rb[0]), ry = Math.min(ra[1], rb[1]);
    const rw = Math.abs(rb[0] - ra[0]), rh = Math.abs(rb[1] - ra[1]);
    ctx.fillStyle = 'rgba(217,71,82,0.14)';
    ctx.strokeStyle = '#D94752';
    ctx.lineWidth = 1.4;
    ctx.fillRect(rx, ry, rw, rh);
    ctx.strokeRect(rx, ry, rw, rh);
  }
}

/* ---------------- 交互事件 ---------------- */
/** 指针 → 活动侧的原图连续坐标。
 *
 *  **必须先减去活动格的左上角**（2026-09-22 修）：分屏下每格的 `ViewState` 用的是
 *  该格**自己的**局部坐标（渲染时 `translate(rect.x, rect.y)`），而 `mouseToThumb`
 *  拿的是画布原点。右格的 `rect.x` 是左格宽 —— 不减的话在右格画掩码，坐标会整体偏
 *  一个左格宽（除以缩放比之后更明显），而框会照常画出来、看着还挺正常。
 *  单屏时 `activePaneRect()` 是 `{x:0,y:0}`，与改前逐字节相同。 */
function pointerSource(e: MouseEvent, rec: NonNullable<Pane['rec']>, view: Pane['view'], pane: Pane['rect']): Pt {
  const rect = viewCanvasRef.value!.getBoundingClientRect();
  const t = paneTransform(rec, view, pane);
  return [(e.clientX - rect.left - pane.x - t.ox) / t.x,
    (e.clientY - rect.top - pane.y - t.oy) / t.y];
}

// Manual tools edit native pixel indices. Other tools still accept a preview
// position alongside the continuous source position used for hit testing.
function mousePos(e: MouseEvent): Pt {
  const rec = store.activeRec;
  if (!rec?.thumb && !rec?.progressivePreview) return [0, 0];
  if (store.drawMode && (store.drawTool === 'polygon' || store.drawTool === 'rect')) {
    const [x, y] = pointerSource(e, rec, store.view, store.activePaneRect());
    return clampSourcePixel([Math.floor(x), Math.floor(y)], rec.W, rec.H);
  }
  const rect = viewCanvasRef.value!.getBoundingClientRect();
  const pane = store.activePaneRect();
  const t = previewView(rec, store.view, pane);
  return [(e.clientX - rect.left - pane.x - t.ox) / t.x,
    (e.clientY - rect.top - pane.y - t.oy) / t.y];
}

/** 指针 → 原图全分辨率像素坐标（底部状态栏右段）。
 *
 *  不在活动格里（分屏时落在另一侧）、或落在画布留白上（缩略图之外）→ null。
 *  分屏时**刻意不跟随指针所在格**：状态栏报的是活动侧那张图，坐标若偷偷换成另一侧，
 *  同一行里的缩放与像素就指了两张图。指针挪过去时先点一下那半（onMouseDown 会切）即可。 */
function cursorAt(e: MouseEvent): Pt | null {
  // 交替对比翻到另一张时，状态栏的像素坐标必须报**画面上那张**的坐标；
  // 单屏/分屏下 displayRec 就是 activeRec，与改前一致。
  const rec = store.displayRec;
  return rec?.thumb ? pixelAt(e, rec, store.view, store.activePaneRect()) : null;
}

function pixelAt(e: MouseEvent, rec: Pane['rec'], view: Pane['view'], pane: Pane['rect']): Pt | null {
  const vc = viewCanvasRef.value;
  const image = rec?.thumb ?? rec?.progressivePreview;
  if (!rec?.W || !rec.H || !image?.width || !image.height || !vc) return null;
  const r = vc.getBoundingClientRect();
  const x = e.clientX - r.left, y = e.clientY - r.top;
  if (x < pane.x || x >= pane.x + pane.w || y < pane.y || y >= pane.y + pane.h) return null;
  return sourcePixelAt(pointerSource(e, rec, view, pane), rec.W, rec.H);
}

function drawCorruptionMask(ctx: CanvasRenderingContext2D, pane: Pane) {
  const rec = pane.rec;
  if (!rec) return;
  const regions = corruption.regionsFor(rec);
  if (!regions.length) return;
  const { rect, view } = pane;
  const t = paneTransform(rec, view, rect);
  const ox = rect.x + t.ox, oy = rect.y + t.oy;
  const { x: sx, y: sy } = t;
  ctx.save();
  ctx.beginPath();
  ctx.rect(rect.x, rect.y, rect.w, rect.h);
  ctx.clip();
  ctx.fillStyle = 'rgba(255, 204, 52, .36)';
  const outline = new Path2D();
  let selected: [number, number, number, number] | undefined;
  ctx.beginPath();
  for (const region of regions) {
    const [x, y, w, h] = region.bbox;
    const left = ox + x*sx, top = oy + y*sy, right = left + w*sx, bottom = top + h*sy;
    if (right <= rect.x || bottom <= rect.y || left >= rect.x + rect.w || top >= rect.y + rect.h) continue;
    const box: [number, number, number, number] = [left, top, right-left, bottom-top];
    ctx.rect(...box);
    if (box[2] > 3 && box[3] > 3) outline.rect(left+.5, top+.5, box[2]-1, box[3]-1);
    if (region.id === corruption.selected) selected = box;
  }
  ctx.fill();
  ctx.strokeStyle = 'rgba(255, 224, 117, .86)';
  ctx.lineWidth = 1;
  ctx.stroke(outline);
  if (selected) {
    ctx.setLineDash([4, 3]);
    ctx.strokeStyle = '#fff0ad';
    ctx.strokeRect(...selected);
  }
  ctx.restore();
}

function askSelected(){
 const r=store.activeRec,poly=store.getRois()[store.roiSelIndex()];if(!r?.thumb||!poly)return;
 const xs=poly.map(p=>p[0]*r.W/r.thumb!.width),ys=poly.map(p=>p[1]*r.H/r.thumb!.height);
 store.bindQuestionRegion([Math.max(0,Math.min(...xs)),Math.max(0,Math.min(...ys)),Math.min(r.W,Math.max(...xs)),Math.min(r.H,Math.max(...ys))]);
}
const wheelZoomMotion = useWheelZoomMotion();
watch(() => store.panes.map(pane => pane.rec?.id).join(','), wheelZoomMotion.cancel, { flush: 'sync' });
watch(() => store.nativeZoomCue, wheelZoomMotion.cancel, { flush: 'sync' });

function onWheel(e: WheelEvent) {
  copyCoordinateMenu.value = null;
  const vc = viewCanvasRef.value;
  // 分屏下只要**任一侧**有图就该响应：活动侧恰好空着时也还能缩放另一侧。
  if (!e.deltaY || !vc || !store.panes.some((p) => p.rec?.thumb || p.rec?.progressivePreview)) return;
  if (store.viewAnimating) store.stopViewAnim();
  const r = vc.getBoundingClientRect();
  const mx = e.clientX - r.left, my = e.clientY - r.top;
  e.preventDefault();
  pointerEvent = e;
  const channel = store.split ? paneAtX(mx, store.splitX) : '';
  wheelZoomMotion.push(e, factor => {
    store.onWheel(mx, my, factor);
    if (pointerEvent) updatePrediction(pointerEvent);
  }, channel);
}

let polygonPointer: PointerEvent | null = null;
function onPointerDown(e: PointerEvent) {
  polygonPointer = null;
  if (e.pointerType !== 'mouse' || spaceHeld.value || !store.drawMode) return;
  // Polygon needs MouseEvent.detail for double-click closure, but its position must stay fractional.
  if (store.drawTool === 'polygon') {
    if (e.button === 0 || e.button === 2) polygonPointer = e;
    return;
  }
  if (e.button !== 0) return;
  // Chromium preserves fractional CSS coordinates on PointerEvent, but
  // quantizes the following compatibility MouseEvent. preventDefault in
  // onMouseDown suppresses that second event for this gesture.
  onMouseDown(e);
}

function onMouseDown(e: MouseEvent) {
  if (e.button !== 0 && e.button !== 1) return;
  const detail = e.detail;
  wheelZoomMotion.cancel();
  e.preventDefault();
  if (polygonPointer?.button === e.button) { e = polygonPointer; polygonPointer = null; }
  if (dragging.value) return;
  pointerEvent = e;
  inspectionClick = e.button === 0 && !spaceHeld.value && !store.drawMode ? [e.clientX, e.clientY] : null;
  // The temporary pan gesture owns movement before drawing or pane selection.
  if (e.button === 1 || (e.button === 0 && spaceHeld.value)) {
    if (!store.panes.some(p => p.rec?.thumb || p.rec?.progressivePreview) || store.pendingRect) return;
    if (store.viewAnimating) store.stopViewAnim();
    if (store.split && !store.pendingPts?.length) {
      const r = viewCanvasRef.value!.getBoundingClientRect();
      store.setActiveSide(paneAtX(e.clientX - r.left, store.splitX));
    }
    dragging.value = true; panButton = e.button; suppressDoubleClick = true;
    lastX = e.clientX; lastY = e.clientY;
    return;
  }
  suppressDoubleClick = false;
  if (store.pendingPts?.length && !pointerInActivePane(e)) return;
  const ps = store.panes;
  if (ps.length > 1) {
    // 分屏：点在另一半上先把活动侧切过去（掩码/云量/任务状态跟着切）。
    // **滚轮刻意不切**：缩放时活动侧跟着闪会让人以为选错了图。
    const vc = viewCanvasRef.value;
    if (vc) {
      const r = vc.getBoundingClientRect();
      store.setActiveSide(paneAtX(e.clientX - r.left, store.splitX));
    }
  }
  if (!store.activeRec?.thumb && !store.activeRec?.progressivePreview) return;
  // 切到不可绘制的产物侧被 store 拒绝时，也不能把那一侧的点击写进活动影像。
  if (store.drawMode && !pointerInActivePane(e)) return;
  const p = mousePos(e);
  if (store.activeRec?.thumb && store.onCanvasDownDraw(p, detail, store.drawTool === 'wand' || store.drawTool === 'rectBlock' || store.drawTool === 'del'
    ? pointerSource(e, store.activeRec, store.view, store.activePaneRect()) : undefined)) return;   // 仅完整 DN 可绘制
  if (store.viewAnimating) store.stopViewAnim();
  dragging.value = true;
  panButton = 0;
  lastX = e.clientX;
  lastY = e.clientY;
}

let cursorFrame=0; let cursorEvent:MouseEvent|null=null;
function queueCursor(e:MouseEvent){cursorEvent=e;if(cursorFrame)return;cursorFrame=requestAnimationFrame(()=>{cursorFrame=0;if(cursorEvent)store.setCursor(cursorAt(cursorEvent));});}
function onWindowMouseMove(e: MouseEvent) {
  // 状态栏坐标与「在不在绘制」无关：平移、看像素、画框都要它
  queueCursor(e);
  pointerEvent = e;
  if (inspectionClick && Math.hypot(e.clientX - inspectionClick[0], e.clientY - inspectionClick[1]) > 2) inspectionClick = null;
  if (dragging.value) {
    store.onPan(e.clientX - lastX, e.clientY - lastY);
    lastX = e.clientX; lastY = e.clientY;
    updatePrediction(e);
    return;
  }
  if (store.drawMode) {
    if (store.drawTool === 'polygon') updatePrediction(e);
    else if (store.pendingRect || pointerInActivePane(e)) {
      const rec = store.activeRec;
      store.onCanvasMove(mousePos(e), store.drawTool === 'del' && rec?.thumb
        ? pointerSource(e, rec, store.view, store.activePaneRect()) : undefined);
    }
  }
}

function onPointerUp(e: PointerEvent) {
  if (e.pointerType === 'mouse' && e.button === 0 && store.pendingRect) store.onCanvasUp(mousePos(e));
}

function onWindowMouseUp(e: MouseEvent) {
  if (e.button === 0 && inspectionClick) {
    inspectionClick = null;
    const rec = store.displayRec;
    const point = pixelAt(e, rec, store.view, store.activePaneRect());
    if (point && rec && e.target === viewCanvasRef.value && !store.drawMode) {
      const region = corruption.regionsFor(rec).find(({ bbox: [x, y, w, h] }) =>
        point[0] >= x && point[0] < x+w && point[1] >= y && point[1] < y+h);
      if (region) {
        corruption.selected = region.id;
        corruption.open = true;
      }
    }
  }
  if (dragging.value) {
    if (e.button !== panButton) return;
    dragging.value = false; panButton = null;
    pointerEvent = e; updatePrediction(e);
    return;
  }
  if (e.button === 0 && store.drawMode && store.pendingRect) store.onCanvasUp(mousePos(e));
}

function onDblClick(e: MouseEvent) {
  if (dragging.value || spaceHeld.value || suppressDoubleClick) return;
  if (store.drawMode && !pointerInActivePane(e)) return;
  store.onDblClick();
}

function onContextMenu(e: MouseEvent) {
  if (store.drawMode) {
    e.preventDefault();
    if (e.button === 2 && polygonPointer?.button === 2) { e = polygonPointer; polygonPointer = null; }
    if (!dragging.value && !spaceHeld.value && pointerInActivePane(e)) {
      store.closePolygon(e.button === 2 ? mousePos(e) : undefined);
    }
    return;
  }
  const canvas = viewCanvasRef.value;
  if (!canvas || e.target !== canvas || dragging.value) return;
  copyCoordinateMenu.value = null;
  const point = store.panes.map(pane => pixelAt(e, pane.rec, pane.view, pane.rect)).find(p => p !== null);
  if (!point) return;
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  copyCoordinateMenu.value = {
    point,
    left: Math.max(0, Math.min(e.clientX - rect.left, rect.width - 116)),
    top: Math.max(0, Math.min(e.clientY - rect.top, rect.height - 38)),
  };
  void nextTick(() => copyCoordinateButton.value?.focus({ preventScroll: true }));
}

function dismissCopyMenu(e: PointerEvent) {
  if (e.target !== copyCoordinateButton.value) copyCoordinateMenu.value = null;
}

async function copyCoordinate() {
  const menu = copyCoordinateMenu.value;
  if (!menu) return;
  const text = menu.point.join(',');
  copyCoordinateMenu.value = null;
  const copied = await copyText(text);
  messages.showReceipt(copied ? `坐标已复制 ${text}` : `复制失败，坐标为 ${text}`, 'copy-coordinate');
}

/** 拖放位置归哪一格。compare 关闭 → null（全窗口都是拖放目标，位置不参与决策）。 */
function dropSide(e: DragEvent): 'A' | 'B' | null {
  if (!store.compareOn) return null;
  const vc = viewCanvasRef.value;
  if (!vc) return null;
  return dropSideAt(e.clientX, e.clientY, vc.getBoundingClientRect(),
                    store.compareMode, store.splitX);
}

/** 这次拖放真能落图吗：系统文件（`Files`）**或**侧栏卡片（`REC_MIME`，值为 rec.id）。
 *
    页面内拖放（拖一段选中的文字、拖个链接）同样会发 dragover，但它两种都不带 ——
    什么都放不进来，onDrop 里也是空的。这种拖放不该亮落位提示：分屏下用户只是在画面里
    拖动/选字，提示一亮就像马上要换格（2026-09-21 用户报）。
    判 `types` 而不是等 drop，是因为提示要在 dragover 阶段就决定亮不亮 —— 浏览器在
    dragover 阶段不让读值，但类型名给读。 */
function dragHasPayload(e: DragEvent): boolean {
  const types = e.dataTransfer?.types;
  if (!types) return false;
  const list = Array.from(types);
  return list.indexOf('Files') >= 0 || list.indexOf(store.REC_MIME) >= 0;
}

function onDragOver(e: DragEvent) {
  // **永远 preventDefault**：不拦的话浏览器会导航到拖进来的文件。
  e.preventDefault();
  // **dropEffect 永远 copy**：设成 'none' 能拿到系统的「禁止」光标，但按规范它同时会
  // 抑制 drop 事件 —— 而 .txt 必须在任何模式、任何位置都能进待修复清单。且 dragover
  // 阶段浏览器不暴露文件名（只在 drop 阶段有），没法按类型区分。所以视觉提示只由
  // CompareOverlay 负责，真正的门在 onDrop 里。
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
  if (!store.compareOn || !dragHasPayload(e)) { store.setDragHint(false, null); return; }
  // 提示在画布外不显示（dropSide 回 null），由 store 的 500ms 定时器收尾
  store.setDragHint(true, dropSide(e));
}

function onDrop(e: DragEvent) {
  e.preventDefault();
  store.setDragHint(false, null);
  // 侧栏卡片（页面内拖放）：载荷是一张「票」（rec.id），没有文件。**先于 files 那道
  // 早退**判它，否则卡片拖放会掉进「没有文件」那条 return 里什么都不发生。
  // 落位仍由 dropSide 决定（分屏下落在哪半就是哪半），落格/适配/重绘全在
  // activate 里，这里不重复实现一套。
  const recId = Number(e.dataTransfer?.getData(store.REC_MIME) || '');
  if (Number.isInteger(recId) && recId > 0) {
    let side: 'A' | 'B' | undefined;
    if (store.compareOn) {
      const hit = dropSide(e);
      if (hit === null) {
        store.showToast('图像对比模式下只能把影像拖到画布上');
        return;
      }
      side = hit;
    }
    void store.activate(recId, side);
    return;
  }
  const files = e.dataTransfer?.files;
  if (!files || !files.length) return;
  // 按扩展名分流：`.txt` = 待修复清单（走 qc store），其余是影像（走解码管线）。
  // 两类可以一起拖进来，各走各的；多个 .txt 只取第一个（清单同时只有一份）。
  // **.txt 先走，且无条件**：任何模式、画布内外都照旧导入。
  const all = Array.from(files);
  const txt = all.filter((f) => /\.txt$/i.test(f.name));
  const rest = all.filter((f) => !/\.txt$/i.test(f.name));
  if (txt.length) void qc.importFile(txt[0]);
  if (!rest.length) return;
  let side: 'A' | 'B' | undefined;
  if (store.compareOn) {
    const hit = dropSide(e);
    if (hit === null) {
      if (e.target instanceof Element && e.target.closest('aside.sidebar') &&
          !store.panes.some(pane => pane.rec)) {
        store.addFiles(rest, undefined, true);
        return;
      }
      store.showToast('图像对比模式下只能把影像拖到画布上');
      return;
    }
    side = hit;
  }
  store.addFiles(rest, side);
}

/** 拖出窗口 / 拖放结束 → 立刻熄掉落位提示（定时器之外的另一道手）。 */
function clearDragHint() { store.setDragHint(false, null); }

/* ---------------- 生命周期：重绘信号 + 尺寸 + window 事件 ---------------- */
watch(
  () => store.renderTick,
  () => { renderDraw(); scheduleRender(true); },
);
// Removing an idle card can leave the camera unchanged. Reconcile its cached
// image resources on the next frame even when the store has no paint tick.
watch(() => store.recs.map(rec => rec.tileSource?.key ?? '').join('\n'), () => scheduleRender());
watch(() => [store.fineTuneCompareSources, store.fineTuneCompareWanted], () => scheduleRender());

// 切图 / 切活动侧 / 进出分屏：上一条图的像素坐标不能留在新图上（鼠标恰好没动时
// 不会有 mousemove 来覆盖它，状态栏就会报一个不属于这张图的点）。
// 交替对比翻面同理：上一帧的像素坐标指的不是现在这张图。
watch(() => [store.activeId, store.activeSide, store.split, store.flickerIndex],
  () => { resetGesture(); store.setCursor(null); }, {flush:'sync'});
watch(() => [store.activeId, store.activeSide, store.compareMode, store.drawMode],
  () => { copyCoordinateMenu.value = null; }, { flush: 'sync' });
watch(() => [store.overlayMasterVisible, store.roiOverlaySelected], renderDraw);
watch(() => [store.overlayMasterVisible, corruption.result, corruption.visible, corruption.selected], () => scheduleRender());
watch(() => [store.view.ox, store.view.oy, store.view.scale], () => {
  if (pointerEvent) updatePrediction(pointerEvent);
});
watch(() => store.getRois().length, (count, previous) => {
  if (!store.drawMode || store.drawTool !== 'polygon' || count <= previous) return;
  polygonCompleted.value = true;
  if (completionTimer !== null) clearTimeout(completionTimer);
  const duration = parseFloat(tokenColor('--motion-hover', '150ms'));
  completionTimer = setTimeout(() => { polygonCompleted.value = false; completionTimer = null; }, duration);
});

onMounted(() => {
  applyResize();
  scheduleRender(true);
  window.addEventListener('resize', scheduleResize);
  reducedMotion?.addEventListener('change', onMotionChange);
  // 画布「挂着」才说明 view/canvasSize 是这一页的真实视口；换页后 store 里
  // 的旧值不能拿去裁聊天截图（见 viewer.captureForChat）。
  store.setCanvasAttached(true);
  if (stageRef.value) {
    resizeObs = new ResizeObserver(() => scheduleResize());
    resizeObs.observe(stageRef.value);
  }
  window.addEventListener('keydown', onKeyDown);
  window.addEventListener('keyup', onKeyUp);
  window.addEventListener('blur', onWindowBlur);
  window.addEventListener('dragover', onDragOver);
  window.addEventListener('drop', onDrop);
  window.addEventListener('dragend', clearDragHint);
  window.addEventListener('blur', clearDragHint);
  window.addEventListener('onpointermove' in window ? 'pointermove' : 'mousemove', onWindowMouseMove);
  window.addEventListener('pointerup', onPointerUp);
  window.addEventListener('mouseup', onWindowMouseUp);
  window.addEventListener('pointerdown', dismissCopyMenu, true);
});

onBeforeUnmount(() => {
  if (frame) cancelAnimationFrame(frame);
  tileRenderer.scheduler.close();
  store.renderedLod = '';
  lastReady.clear();
  window.removeEventListener('resize', scheduleResize);
  reducedMotion?.removeEventListener('change', onMotionChange);
  if (completionTimer !== null) clearTimeout(completionTimer);
  store.setCanvasAttached(false);
  store.setCursor(null);
  if(cursorFrame)cancelAnimationFrame(cursorFrame);
  if (resizeObs) resizeObs.disconnect();
  window.removeEventListener('keydown', onKeyDown);
  window.removeEventListener('keyup', onKeyUp);
  window.removeEventListener('blur', onWindowBlur);
  window.removeEventListener('dragover', onDragOver);
  window.removeEventListener('drop', onDrop);
  window.removeEventListener('dragend', clearDragHint);
  window.removeEventListener('blur', clearDragHint);
  window.removeEventListener('onpointermove' in window ? 'pointermove' : 'mousemove', onWindowMouseMove);
  window.removeEventListener('pointerup', onPointerUp);
  window.removeEventListener('mouseup', onWindowMouseUp);
  window.removeEventListener('pointerdown', dismissCopyMenu, true);
});

function onMotionChange() { scheduleRender(); }
</script>

<template>
  <div
    ref="stageRef"
    class="stage"
    @dblclick="onDblClick"
    @contextmenu="onContextMenu"
    @mouseleave="store.setCursor(null)"
  >
    <ViewerBackdrop />
    <canvas
      ref="viewCanvasRef"
      class="view-canvas tif-canvas"
      :class="{ dragging, crosshair: store.drawMode && !dragging && !spaceHeld, grabbing: spaceHeld && !dragging }"
      @wheel="onWheel"
      @pointerdown="onPointerDown"
      @mousedown="onMouseDown"
    ></canvas>
    <canvas ref="drawCanvasRef" class="draw-canvas"></canvas>
    <span v-if="nativeCue" :key="nativeCue.id" class="native-zoom-cue" aria-hidden="true"
      :style="{ left: nativeCue.x + 'px', top: nativeCue.y + 'px' }"
      @animationend.self="nativeCue = null">
      <i v-for="corner in 4" :key="corner"></i>
    </span>
    <div v-if="store.fineTuneCompareSources" class="fine-tune-switch" role="group" aria-label="对比微调效果"
      :class="{ 'is-after': store.fineTuneCompareVersion === 'after' }"
      :aria-busy="store.fineTuneCompareVersion !== store.fineTuneCompareWanted"
      @pointerdown.stop @mousedown.stop @dblclick.stop @wheel.stop>
      <button type="button" :aria-pressed="store.fineTuneCompareVersion === 'before'"
        @click="store.selectFineTuneCompare('before')">微调前</button>
      <button type="button" :aria-pressed="store.fineTuneCompareVersion === 'after'"
        @click="store.selectFineTuneCompare('after')">微调后</button>
    </div>
    <button v-if="copyCoordinateMenu" ref="copyCoordinateButton" class="copy-coordinate-menu"
      type="button" :style="{ left: copyCoordinateMenu.left + 'px', top: copyCoordinateMenu.top + 'px' }"
      @click="copyCoordinate" @dblclick.stop @contextmenu.stop.prevent>复制坐标</button>
    <Transition name="polygon-hint">
      <span v-if="closeHint" class="polygon-close-hint" :style="closeHint">点击闭合</span>
    </Transition>
    <span v-if="polygonCompleted" class="polygon-completed" :style="{ left: `${store.activePaneRect().x + 14}px` }">已闭合</span>
    <AgentAnnotationOverlay @wheel="onWheel" />
    <DiffOverlay @wheel="onWheel" />
    <AutoMaskOverlay />
    <MiniNavigator v-if="store.panes.some(p => p.rec?.thumb)" />
    <AutoTourControls />
    <ViewerHistoryNavigation />
    <div class="question-tools" @mousedown.stop @dblclick.stop>
      <button v-if="store.roiSelIndex()>=0 && !store.pendingRect" @click="askSelected">询问 Agent · 选中 ROI</button>
    </div>
    <slot></slot>
  </div>
</template>

<style scoped>
.native-zoom-cue {
  position: absolute;
  z-index: 3;
  width: 48px;
  height: 48px;
  color: #fff;
  pointer-events: none;
  filter: drop-shadow(0 1px 2px #142c21);
  animation: native-align 280ms ease-out both;
}
.native-zoom-cue i {
  position: absolute;
  width: 12px;
  height: 12px;
  border: solid currentColor;
}
.native-zoom-cue i:nth-child(1) { top: 0; left: 0; border-width: 2px 0 0 2px; }
.native-zoom-cue i:nth-child(2) { top: 0; right: 0; border-width: 2px 2px 0 0; }
.native-zoom-cue i:nth-child(3) { bottom: 0; left: 0; border-width: 0 0 2px 2px; }
.native-zoom-cue i:nth-child(4) { bottom: 0; right: 0; border-width: 0 2px 2px 0; }
@keyframes native-align {
  0% { transform: translate(-50%, -50%) scale(1.12); opacity: 1; }
  65% { transform: translate(-50%, -50%) scale(.68); opacity: 1; }
  100% { transform: translate(-50%, -50%) scale(.72); opacity: 0; }
}
@media (prefers-reduced-motion: reduce) {
  .native-zoom-cue { visibility: hidden; }
}
.fine-tune-switch {
  position: absolute;
  top: 16px;
  right: 16px;
  z-index: 5;
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  width: 160px;
  height: 36px;
  padding: 3px;
  box-sizing: border-box;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface-1, #f5f8f6);
}
.fine-tune-switch::before {
  content: '';
  position: absolute;
  inset: 3px 50% 3px 3px;
  border-radius: inherit;
  background: #1d5146;
  transition: transform 180ms cubic-bezier(0.22, 1, 0.36, 1);
}
.fine-tune-switch.is-after::before { transform: translateX(100%); }
.fine-tune-switch button {
  position: relative;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--ink-sub);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: color 180ms cubic-bezier(0.22, 1, 0.36, 1);
}
.fine-tune-switch button[aria-pressed='true'] { color: #fff; }
.fine-tune-switch button:focus-visible { outline: 2px solid var(--tb-focus, #67a999); outline-offset: 1px; }
@media (prefers-reduced-motion: reduce) {
  .fine-tune-switch::before, .fine-tune-switch button { transition: none; }
}
.polygon-close-hint { position:absolute; z-index:7; pointer-events:none; padding:4px 7px; border:1px solid #D94752; border-radius:5px; color:#9d2530; background:rgba(255,255,255,.96); font-size:12px; white-space:nowrap; }
.polygon-hint-enter-active { transition:opacity var(--motion-hover) var(--ease-standard); }
.polygon-hint-enter-from { opacity:0; }
.polygon-completed { position:absolute; top:58px; z-index:7; pointer-events:none; color:#D94752; background:rgba(255,255,255,.94); padding:4px 7px; border-radius:5px; font-size:12px; animation:polygon-complete var(--motion-hover) var(--ease-standard); }
@keyframes polygon-complete { from { opacity:.4; } to { opacity:1; } }
.view-canvas.grabbing { cursor:grab; }
.copy-coordinate-menu {
  position:absolute; z-index:12; width:116px; height:38px; padding:0 12px;
  border:1px solid var(--line); border-radius:8px; background:var(--surface);
  color:var(--ink); font:inherit; font-size:13px; text-align:left; cursor:pointer;
  box-shadow:0 4px 12px rgba(24,63,57,.14);
}
.copy-coordinate-menu:hover,.copy-coordinate-menu:focus-visible { background:var(--accent-soft); color:var(--accent-deep); }

.question-tools{position:absolute;top:12px;left:12px;z-index:4}.question-tools button{background:#f5f8f6;color:#244c3b;border:1px solid #b8ccc3;border-radius:8px;padding:7px 12px;cursor:pointer}

.stage {
  position: relative;
  flex: 1;
  overflow: hidden;
  isolation: isolate;
  /* 画布井位：浅中性面（影像区不铺莫兰迪绿，避免干扰调色判读） */
  background: #e9edeb;
}

.view-canvas {
  position:relative;
  z-index:1;
  display: block;
  width: 100%;
  height: 100%;
  cursor: grab;
}
.view-canvas.dragging {
  cursor: grabbing;
}
.view-canvas.crosshair {
  cursor: crosshair;
}

.draw-canvas {
  z-index:2;
  position: absolute;
  left: 0;
  top: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
}
.stage.sidebar-resizing :is(.view-canvas, .draw-canvas) {
  position: absolute;
  top: 0;
  left: 50%;
  transform: translateX(-50%);
}
</style>
