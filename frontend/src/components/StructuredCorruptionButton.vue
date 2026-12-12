<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useStructuredCorruption } from '../stores/structuredCorruption';
import { useViewerStore } from '../stores/viewer';
import { CORRUPTION_LABELS, type CorruptionCandidate } from '../lib/structuredCorruption';

const detector = useStructuredCorruption();
const viewer = useViewerStore();
const entry = ref<HTMLElement | null>(null);
const selection = computed(() => detector.result?.regions.find(region => region.id === detector.selected));
const partialResult = computed(() => {
  const result = detector.result;
  return result && result.scannedBounds.some((edge, index) => edge !== [0, 0, result.source.width, result.source.height][index]);
});
const number = (value: number) => Number(value.toPrecision(4)).toLocaleString();

function locate(region: CorruptionCandidate) {
  detector.selected = region.id;
  const pane = viewer.panes.find(p => p.rec?.id === viewer.activeRec?.id);
  const rec = pane?.rec;
  if (!pane || !rec?.thumb || !rec.W || !rec.H) return;
  const [x, y, w, h] = region.bbox;
  const sx = rec.thumb.width / rec.W, sy = rec.thumb.height / rec.H;
  viewer.focusPaneRect(pane.side, [x*sx, y*sy, w*sx, h*sy]);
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
        <label class="corruption-toggle"><input v-model="detector.visible" type="checkbox" /> 显示检测 Mask</label>
        <p v-if="partialResult">已扫描原图范围 {{ detector.result.scannedBounds.join(', ') }}（左、上、右、下）</p>
        <p v-if="!detector.result.regions.length" role="status">未发现疑似缺损</p>
        <ul v-else class="corruption-list" aria-label="检测候选">
          <li v-for="region in detector.result.regions" :key="region.id">
            <button type="button" :aria-pressed="region.id === detector.selected" @click="locate(region)">
              {{ CORRUPTION_LABELS[region.type] }} · {{ region.areaPx.toLocaleString() }} px²
            </button>
          </li>
        </ul>
        <dl v-if="selection" class="corruption-details" aria-label="候选详情">
          <dt>类型</dt><dd>{{ CORRUPTION_LABELS[selection.type] }}</dd>
          <dt>面积</dt><dd>{{ selection.areaPx.toLocaleString() }} px²</dd>
          <dt>原图位置与尺寸</dt><dd>{{ selection.bbox.join(', ') }}</dd>
          <dt>置信程度</dt><dd>{{ Math.round(100*selection.diagnostics.score) }}%（规则评分）</dd>
          <dt>边界支持率</dt><dd>{{ selection.diagnostics.edgeSupport.map(x => `${Math.round(100*x)}%`).join(' / ') }}</dd>
          <dt>长短边比</dt><dd>{{ number(selection.diagnostics.aspectRatio) }}</dd>
          <dt>DN P10/P50/P90（内 / 外）</dt><dd>{{ selection.diagnostics.quantilesIn.map(number).join(' / ') }} · {{ selection.diagnostics.quantilesOut.map(number).join(' / ') }}</dd>
          <dt>DN 方差（内 / 外）</dt><dd>{{ number(selection.diagnostics.varianceIn) }} / {{ number(selection.diagnostics.varianceOut) }}</dd>
          <dt>梯度能量（内 / 外）</dt><dd>{{ number(selection.diagnostics.gradientEnergyIn) }} / {{ number(selection.diagnostics.gradientEnergyOut) }}</dd>
          <dt>DN 极值占比（内 / 外）</dt><dd>{{ number(100*selection.diagnostics.fillFractionIn) }}% / {{ number(100*selection.diagnostics.fillFractionOut) }}%</dd>
          <dt>相对对比度</dt><dd>{{ number(selection.diagnostics.relativeContrast) }}</dd>
        </dl>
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
.corruption-toggle { display: block; margin-top: 10px; }
.corruption-list { max-height: 120px; overflow: auto; list-style: none; padding: 0; margin: 8px 0; }
.corruption-list button { width: 100%; text-align: left; margin-bottom: 3px; }
.corruption-list button[aria-pressed="true"] { background: var(--tb-active-bg); color: var(--tb-primary); }
.corruption-details { display: grid; grid-template-columns: 1fr 1fr; gap: 5px 8px; }
.corruption-details dd { margin: 0; overflow-wrap: anywhere; }
</style>
