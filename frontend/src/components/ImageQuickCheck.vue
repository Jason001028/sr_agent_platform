<script setup lang="ts">
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue';
import { useDiffStore } from '../stores/diff';
import { useViewerStore } from '../stores/viewer';

const viewer = useViewerStore();
const diff = useDiffStore();
const viewport = ref<HTMLElement | null>(null);
const canvas = ref<HTMLCanvasElement | null>(null);
const width = ref(0);
const rec = computed(() => viewer.activeRec);
const thumb = computed(() => rec.value?.thumb);
const check = computed(() => diff.activeQuickCheck);
const cloud = computed(() => viewer.cloudScene?.n ? viewer.cloudScene.hiPct : null);
const cloudText = computed(() => {
  const pct = cloud.value;
  if (pct === null) return '未估算';
  if (pct > 0 && pct < 0.05) return '<0.1%';
  return `${Math.round(pct * 10) / 10}%`;
});

const frame = computed(() => {
  const image = thumb.value;
  if (!image?.width || !image.height || !width.value) return null;
  const fullHeight = width.value * image.height / image.width;
  const targetHeight = 176;
  const inset = (fullHeight - targetHeight) / 2;
  const crop = fullHeight > targetHeight && targetHeight >= fullHeight * 0.82
    && (check.value?.points ?? []).every(([, y]) => {
      const centre = y * fullHeight - inset;
      return centre >= 14 && centre <= targetHeight - 14;
    });
  return { height: crop ? targetHeight : fullHeight, fullHeight, offset: crop ? inset : 0 };
});

function radius(count: number) {
  return count === 1 ? 4 : count < 10 ? 10 : count < 100 ? 13 : count < 1000 ? 16 : 19;
}

const bubbles = computed(() => {
  const entry = check.value;
  if (!frame.value || !entry) return [];
  const { height, fullHeight, offset } = frame.value;
  const w = width.value;
  const clamp = (value: number, size: number, r: number) => {
    const inset = Math.min(size / 2, r + 3);
    return Math.max(inset, Math.min(size - inset, value));
  };
  const marker = (x: number, y: number, count: number) => {
    const r = radius(count);
    return { x, y, count, r, left: clamp(x, w, r), top: clamp(y, height, r) };
  };
  const placed: ReturnType<typeof marker>[] = [];
  for (const [x, y, count] of entry.points) {
    let next = marker(x * w, y * fullHeight - offset, count);
    // A merge can enlarge or shift the bubble into another one, so check it again.
    let overlap: number;
    while ((overlap = placed.findIndex(other => Math.hypot(next.left - other.left, next.top - other.top)
      < next.r + other.r + 4)) >= 0) {
      const [other] = placed.splice(overlap, 1);
      const total = next.count + other.count;
      next = marker((next.x * next.count + other.x * other.count) / total,
        (next.y * next.count + other.y * other.count) / total, total);
    }
    placed.push(next);
  }
  // 全局候选超过 30 时，只保留能代表 5 个以上候选的点；≤4 的碎点在缩略图上没有决策价值。
  return entry.total > 30 ? placed.filter(bubble => bubble.count > 4) : placed;
});

let observer: ResizeObserver | undefined;
onMounted(() => {
  observer = new ResizeObserver(([entry]) => { width.value = entry.contentRect.width; });
  if (viewport.value) observer.observe(viewport.value);
});
onBeforeUnmount(() => observer?.disconnect());

watch([canvas, width, frame, thumb, () => rec.value?.stretchPreview,
  () => rec.value?.paintedMode, () => rec.value?.displayStretch?.version], () => {
  const el = canvas.value;
  const image = (rec.value?.stretchPreview ?? thumb.value) as CanvasImageSource | null | undefined;
  const geometry = frame.value;
  if (!el || !image || !geometry) return;
  const height = el.clientHeight;
  if (!height) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  // Bound the backing canvas even when preserving a very tall scene.
  const scale = Math.min(dpr, 2048 / height);
  el.width = Math.max(1, Math.round(width.value * scale));
  el.height = Math.max(1, Math.round(height * scale));
  const ctx = el.getContext('2d');
  if (!ctx) return;
  ctx.scale(el.width / width.value, el.height / geometry.height);
  ctx.drawImage(image, 0, -geometry.offset, width.value, geometry.fullHeight);
}, { flush: 'post' });
</script>

<template>
  <section class="quick-check" aria-label="影像快检">
    <h4>影像快检</h4>
    <div ref="viewport" class="quick-check-map" :style="{ height: frame ? frame.height + 'px' : undefined }">
      <canvas v-if="frame" ref="canvas" role="img" aria-label="整景缩略图" />
      <div v-if="frame" class="quick-check-markers" aria-hidden="true">
        <span v-for="(bubble, i) in bubbles" :key="i" class="quick-check-bubble"
          :data-count="bubble.count"
          :style="{ left: bubble.left + 'px', top: bubble.top + 'px', width: bubble.r * 2 + 'px', height: bubble.r * 2 + 'px' }">
          {{ bubble.count > 1 ? bubble.count : '' }}
        </span>
      </div>
    </div>
    <dl>
      <div>
        <dt>差异候选</dt>
        <dd v-if="check">{{ check.total.toLocaleString() }} <small>处</small></dd>
        <dd v-else class="unmeasured">未分析</dd>
      </div>
      <div>
        <dt>估算云量</dt>
        <dd :class="{ unmeasured: cloud === null }">{{ cloudText }}</dd>
        <div class="quick-check-track" aria-hidden="true"><span :style="{ width: (cloud ?? 0) + '%' }" /></div>
      </div>
    </dl>
  </section>
</template>

<style scoped>
.quick-check { display: grid; gap: 8px; min-width: 0; }
h4 { margin: 0; color: var(--ink); font-size: 13px; font-weight: 650; }
.quick-check-map { position: relative; width: 100%; overflow: hidden; border-radius: 7px; background: var(--surface-3); }
.quick-check-map:empty { aspect-ratio: 3 / 1; }
canvas, .quick-check-markers { position: absolute; inset: 0; width: 100%; height: 100%; }
.quick-check-markers { pointer-events: none; }
.quick-check-bubble {
  position: absolute; display: grid; place-items: center; box-sizing: border-box;
  transform: translate(-50%, -50%); border-radius: 50%; color: #fff;
  background: var(--quick-check-marker);
  box-shadow: 0 0 0 1px rgb(255 255 255 / .85);
  font-size: 11px; font-weight: 700; line-height: 1;
  font-variant-numeric: tabular-nums;
}
dl { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); margin: 0; }
dl > div + div { border-inline-start: 1px solid var(--line); padding-inline-start: 10px; }
dt { color: var(--ink-sub); font-size: 12px; }
dd { margin: 2px 0 0; color: var(--ink); font-size: 24px; font-weight: 650; line-height: 1.15; font-variant-numeric: tabular-nums; }
dd.unmeasured { color: var(--ink-sub); font-size: 14px; line-height: 27.6px; }
small { font-size: 12px; font-weight: 500; color: var(--ink-sub); }
.quick-check-track { height: 4px; margin-top: 5px; overflow: hidden; border-radius: 2px; background: var(--surface-3); }
.quick-check-track span { display: block; height: 100%; border-radius: inherit; background: var(--repair-blue); }
</style>
