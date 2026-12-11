<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue';
import { useDiffStore } from '../stores/diff';
import { useViewerStore } from '../stores/viewer';

const viewer = useViewerStore();
const diff = useDiffStore();
const viewport = ref<HTMLElement | null>(null);
const canvas = ref<HTMLCanvasElement | null>(null);
const boxW = ref(0);
const boxH = ref(0);

const rec = computed(() => viewer.activeRec);
/** 当前显示层：调过拉伸的预览优先，否则用原始缩略图。 */
const source = computed(() => rec.value?.stretchPreview ?? rec.value?.thumb ?? null);
const check = computed(() => diff.activeQuickCheck);

/** 缩略图容器宽高比，与样式里的 4 / 3 保持一致；量不到高度时用它兜底。 */
const BOX_RATIO = 3 / 4;
/** 候选点的聚合网格边长（CSS 像素）：小图上每格落一颗，保留分布又能压住碎点。 */
const CELL = 9;
const DOT_R = 2.4;

/** 等比缩放后的图片显示框：完整影像居中，留白交给容器背景。 */
const view = computed(() => {
  const img = source.value;
  const w = boxW.value;
  const h = boxH.value || w * BOX_RATIO;
  if (!img?.width || !img.height || !w || !h) return null;
  const scale = Math.min(w / img.width, h / img.height);
  const dw = img.width * scale;
  const dh = img.height * scale;
  return { w, h, x: (w - dw) / 2, y: (h - dh) / 2, dw, dh };
});

const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value));

/** 候选点按缩略图实际显示边界的归一化坐标落位；邻近的点并进同一格，点内不写数字。 */
const bubbles = computed(() => {
  const entry = check.value;
  const frame = view.value;
  if (!entry || !frame) return [];
  const cols = Math.max(1, Math.round(frame.dw / CELL));
  const rows = Math.max(1, Math.round(frame.dh / CELL));
  const bins = new Map<number, { x: number; y: number; count: number }>();
  for (const [nx, ny, count] of entry.points) {
    const px = frame.x + clamp(nx, 0, 1) * frame.dw;
    const py = frame.y + clamp(ny, 0, 1) * frame.dh;
    const col = clamp(Math.floor((px - frame.x) / frame.dw * cols), 0, cols - 1);
    const row = clamp(Math.floor((py - frame.y) / frame.dh * rows), 0, rows - 1);
    const key = row * cols + col;
    const bin = bins.get(key);
    if (bin) {
      bin.x += px * count;
      bin.y += py * count;
      bin.count += count;
    } else {
      bins.set(key, { x: px * count, y: py * count, count });
    }
  }
  const inset = Math.min(DOT_R, frame.dw / 2, frame.dh / 2);
  const dots = [...bins.values()].map(bin => {
    const x = bin.x / bin.count;
    const y = bin.y / bin.count;
    return {
      count: bin.count,
      r: DOT_R,
      left: clamp(x, frame.x + inset, frame.x + frame.dw - inset),
      top: clamp(y, frame.y + inset, frame.y + frame.dh - inset),
    };
  });
  // 全局候选超过 30 时，只保留能代表 5 个以上候选的点；≤4 的碎点在缩略图上没有决策价值。
  return entry.total > 30 ? dots.filter(dot => dot.count > 4) : dots;
});

/** 每次新结果到达时换一次 key，让候选点整体淡入一次。 */
const markerEpoch = ref(0);
watch(check, entry => { if (entry) markerEpoch.value++; });

type Reading = {
  kind: 'value' | 'status' | 'unavailable';
  text: string;
  unit?: string;
  title?: string;
};

const candidate = computed<Reading>(() => {
  if (!rec.value) return { kind: 'unavailable', text: '不可用', title: '暂无活动影像' };
  const entry = check.value;
  if (!entry) return { kind: 'status', text: '未分析', title: '当前影像尚未做差异分析' };
  return {
    kind: 'value',
    text: entry.total.toLocaleString(),
    unit: '处',
    title: '当前影像的差异候选总数',
  };
});

const cloud = computed<Reading & { pct: number | null }>(() => {
  if (!rec.value) return { kind: 'unavailable', text: '不可用', pct: null, title: '暂无活动影像' };
  const stats = viewer.cloudScene;
  if (!stats) return { kind: 'status', text: '未估算', pct: null, title: '当前影像尚未估算云量' };
  if (!stats.n) return { kind: 'unavailable', text: '不可用', pct: null, title: '当前影像没有可用于估算的像元' };
  const pct = stats.hiPct;
  const text = pct > 0 && pct < 0.05 ? '<0.1' : String(Math.round(pct * 10) / 10);
  return { kind: 'value', text, unit: '%', pct, title: '估算云量（整景亮像元比例）' };
});

let observer: ResizeObserver | undefined;
onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    boxW.value = entry.contentRect.width;
    boxH.value = entry.contentRect.height || 0;
  });
  if (viewport.value) observer.observe(viewport.value);
});
onBeforeUnmount(() => observer?.disconnect());

watch([canvas, view, source, () => rec.value?.paintedMode,
  () => rec.value?.displayStretch?.version], () => {
  const el = canvas.value;
  const image = source.value as unknown as CanvasImageSource | null;
  const frame = view.value;
  if (!el || !image || !frame) return;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  el.width = Math.max(1, Math.round(frame.w * scale));
  el.height = Math.max(1, Math.round(frame.h * scale));
  const ctx = el.getContext('2d');
  if (!ctx) return;
  ctx.scale(el.width / frame.w, el.height / frame.h);
  ctx.clearRect(0, 0, frame.w, frame.h);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(image, frame.x, frame.y, frame.dw, frame.dh);
}, { flush: 'post' });
</script>

<template>
  <section class="quick-check" aria-label="影像快检">
    <h4>影像快检</h4>
    <div class="quick-check-body">
      <div ref="viewport" class="quick-check-thumb" :class="{ empty: !source }"
        :title="source ? undefined : '暂无缩略图'">
        <canvas v-if="source" ref="canvas" role="img" aria-label="整景缩略图" />
        <div v-if="source && bubbles.length" :key="markerEpoch" class="quick-check-markers" aria-hidden="true">
          <span v-for="(bubble, i) in bubbles" :key="i" class="quick-check-bubble"
            :data-count="bubble.count"
            :style="{ left: bubble.left + 'px', top: bubble.top + 'px', width: bubble.r * 2 + 'px', height: bubble.r * 2 + 'px' }" />
        </div>
      </div>
      <dl class="quick-check-readings">
        <div class="metric">
          <dt>差异候选</dt>
          <dd class="metric-value" :class="{ status: candidate.kind !== 'value' }" :title="candidate.title">
            {{ candidate.text }}<small v-if="candidate.unit">{{ candidate.unit }}</small>
          </dd>
        </div>
        <div class="metric">
          <dt>估算云量</dt>
          <dd class="metric-value" :class="{ status: cloud.kind !== 'value' }" :title="cloud.title">
            {{ cloud.text }}<small v-if="cloud.unit">{{ cloud.unit }}</small>
          </dd>
          <div class="quick-check-track" aria-hidden="true">
            <span :style="{ width: (cloud.pct ?? 0) + '%' }" />
          </div>
        </div>
      </dl>
    </div>
  </section>
</template>

<style scoped>
.quick-check { container-type: inline-size; display: grid; gap: 8px; min-width: 0; }
h4 { margin: 0; color: var(--ink); font-size: var(--text-title, 13px); font-weight: 650; }
.quick-check-body {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  gap: clamp(6px, 3.2cqw, 12px);
  min-width: 0;
}
.quick-check-thumb {
  position: relative;
  width: 60px;
  width: clamp(46px, 17cqw, 64px);
  aspect-ratio: 4 / 3;
  overflow: hidden;
  border-radius: 8px;
  background: var(--surface-3);
  flex: none;
}
canvas { position: absolute; inset: 0; width: 100%; height: 100%; filter: contrast(.9) saturate(.96); }
.quick-check-markers {
  position: absolute; inset: 0; pointer-events: none;
  animation: quick-check-points-in var(--motion-fade) var(--ease-enter);
}
.quick-check-bubble {
  position: absolute; box-sizing: border-box;
  transform: translate(-50%, -50%); border-radius: 50%;
  background: var(--quick-check-marker);
  box-shadow: 0 0 0 1px rgb(255 255 255 / .7);
}
@keyframes quick-check-points-in { from { opacity: 0; } }
.quick-check-readings {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  gap: clamp(4px, 2cqw, 10px);
  margin: 0;
  min-width: 0;
}
.metric { min-width: 0; }
dt {
  color: var(--ink-sub);
  font-size: var(--text-meta, 11px);
  font-size: clamp(10px, 3.2cqw, 11px);
  line-height: 1.3;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.metric-value {
  display: block;
  min-height: 20px;
  margin: 2px 0 0;
  color: var(--ink);
  font-size: 17px;
  font-size: clamp(11px, 4.6cqw, 17px);
  font-weight: 650;
  line-height: 1.15;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.metric-value.status { color: var(--ink-sub); font-weight: 500; }
.metric-value small { margin-left: 1px; font-size: .62em; font-weight: 500; color: var(--ink-sub); }
.quick-check-track { height: 4px; margin-top: 5px; overflow: hidden; border-radius: 2px; background: var(--surface-3); }
.quick-check-track span {
  display: block; height: 100%; border-radius: inherit;
  background: var(--repair-blue);
  transition: width var(--motion-live) var(--ease-enter);
}
</style>
