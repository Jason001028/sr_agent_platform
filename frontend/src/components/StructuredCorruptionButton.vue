<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useStructuredCorruption } from '../stores/structuredCorruption';
import { useViewerStore } from '../stores/viewer';
import { CORRUPTION_LABELS, type CorruptionCandidate } from '../lib/structuredCorruption';

const detector = useStructuredCorruption();
const viewer = useViewerStore();
const entry = ref<HTMLElement | null>(null);
const candidate = computed(() => detector.result?.first_candidate);
const reasons = {
  timeout: '检测超时', cancelled: '已取消', read_failed: '影像读取失败',
  insufficient_evidence: '候选证据不足，请人工复核', failed: '检测失败，请重试',
};
const partialResult = computed(() => {
  const result = detector.result;
  return result && result.scannedBounds.some((edge, index) => edge !== [0, 0, result.source.width, result.source.height][index]);
});
function locate(region: CorruptionCandidate) {
  detector.selected = detector.result?.id ?? null;
  detector.visible = true;
  const pane = viewer.panes.find(p => p.rec?.id === viewer.activeRec?.id);
  const rec = pane?.rec;
  if (!pane || !rec?.thumb || !rec.W || !rec.H) return;
  const [x, y, right, bottom] = region.bbox;
  const sx = rec.thumb.width / rec.W, sy = rec.thumb.height / rec.H;
  viewer.focusPaneRect(pane.side, [x*sx, y*sy, (right-x)*sx, (bottom-y)*sy]);
}

function closeOutside(event: Event) {
  if (event.target instanceof Node && !entry.value?.contains(event.target)) detector.open = false;
}
function closeOnEscape(event: KeyboardEvent) {
  if (event.key === 'Escape') detector.open = false;
}
onMounted(() => {
  document.addEventListener('pointerdown', closeOutside);
  document.addEventListener('keydown', closeOnEscape);
});
onUnmounted(() => {
  document.removeEventListener('pointerdown', closeOutside);
  document.removeEventListener('keydown', closeOnEscape);
  detector.cancel();
});
</script>

<template>
  <span ref="entry" class="corruption-entry">
    <button type="button" class="outbtn corruption-trigger" :class="{ on: detector.open || detector.busy }"
      :title="detector.disabledReason || '检测当前 PAN 上的矩形缺损和异常亮线'"
      :aria-expanded="detector.open" :aria-disabled="!!detector.disabledReason"
      @click="!detector.disabledReason && (detector.open = !detector.open)">压缩块检测</button>
    <section v-if="detector.open" class="corruption-panel" role="dialog" aria-label="压缩块检测">
      <header class="corruption-heading"><strong>压缩块检测</strong>
        <button type="button" aria-label="关闭压缩块检测面板" @click="detector.open = false">关闭</button>
      </header>
      <form class="corruption-fields" @submit.prevent="detector.start()">
        <label>检测范围<select v-model="detector.scope" :disabled="detector.busy">
          <option value="full">整个 PAN</option><option value="visible">当前视野</option>
        </select></label>
        <label>检测敏感度<select v-model="detector.options.sensitivity" :disabled="detector.busy">
          <option value="low">低</option><option value="standard">标准</option><option value="high">高</option>
        </select></label>
        <label>最小线段长度 (px)<input v-model.number="detector.options.minLineLength" :disabled="detector.busy"
          type="number" min="4" max="8192" required /></label>
        <label>最小矩形面积 (px²)<input v-model.number="detector.options.minRectangleArea" :disabled="detector.busy"
          type="number" min="16" max="1000000000" required /></label>
        <label>内外统计差异阈值<input v-model.number="detector.options.statisticsThreshold" :disabled="detector.busy"
          type="number" min="0.5" max="20" step="0.1" required /></label>
        <button v-if="detector.busy" type="button" @click="detector.cancel()">取消检测</button>
        <button v-else class="corruption-start" type="submit">开始检测</button>
      </form>
      <p v-if="detector.busy" role="status">正在扫描原始 PAN</p>
      <p v-if="detector.error" role="alert">{{ detector.error }}</p>
      <template v-if="detector.result">
        <p v-if="partialResult">检测范围（原图左、上、右、下）{{ detector.result.scannedBounds.join(', ') }}</p>
        <p>耗时 {{ detector.result.elapsedMs }} ms · 已扫描 {{ Number((100*detector.result.scan_coverage).toPrecision(5)) }}%</p>
        <template v-if="detector.result.status === 'FOUND' && candidate">
          <p role="status">发现疑似压缩块 · {{ CORRUPTION_LABELS[candidate.type] }} · 高置信度</p>
          <p>原图左、上、右、下（右下不含）{{ candidate.bbox.join(', ') }}</p>
          <button type="button" @click="locate(candidate)">定位并放大，人工复核</button>
          <label v-if="detector.selected"><input v-model="detector.visible" type="checkbox" /> 显示候选位置</label>
        </template>
        <p v-else-if="detector.result.status === 'NOT_FOUND' && detector.result.scan_coverage === 1" role="status">
          本次完整扫描未发现符合当前检测条件的疑似压缩块。
        </p>
        <p v-else role="alert">检测未完成，{{ reasons[detector.result.reason ?? 'failed'] }}</p>
      </template>
    </section>
  </span>
</template>

<style scoped>
.corruption-entry { position: relative; display: inline-flex; flex: none; }
.corruption-trigger[aria-disabled="true"] { opacity: .48; cursor: not-allowed; }
.corruption-panel {
  position: absolute; top: calc(100% + 8px); right: 0; z-index: 40;
  width: 328px; max-width: calc(100vw - 24px); max-height: calc(100dvh - 116px);
  overflow: auto; box-sizing: border-box; padding: 12px; border: 1px solid var(--tb-border);
  border-radius: 12px; background: var(--surface); color: var(--ink); font-size: 12px;
  box-shadow: 0 4px 16px #173e3120;
}
.corruption-heading { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
.corruption-heading strong { font-size: 14px; }
.corruption-fields { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.corruption-fields label { display: grid; gap: 4px; }
.corruption-fields input, .corruption-fields select, .corruption-panel button {
  min-width: 0; box-sizing: border-box; border: 1px solid var(--tb-border); border-radius: 6px;
  background: var(--tb-surface); color: inherit; font: inherit; padding: 5px 8px;
}
.corruption-fields input, .corruption-fields select { width: 100%; }
.corruption-panel button { cursor: pointer; }
.corruption-panel button:focus-visible, .corruption-panel input:focus-visible, .corruption-panel select:focus-visible {
  outline: 2px solid var(--tb-focus);
}
.corruption-fields button { grid-column: 1 / -1; }
.corruption-panel .corruption-start { background: var(--tb-active-bg); color: var(--tb-primary); font-weight: 600; }
</style>
