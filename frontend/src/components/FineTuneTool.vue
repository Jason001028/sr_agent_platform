<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { previewEdges, type EdgeResult, checkFineTuneReference, fineTuneEligible, openFineTune, suggestFineTune, type FineTuneBlock, type FineTuneDraft, type FineTuneMeta, type FineTuneParams } from '../lib/fineTune';
import FineTuneComparison from './FineTuneComparison.vue';
import LayerSwitch from './LayerSwitch.vue';
import RestoreRepairButton from './RestoreRepairButton.vue';

const props = defineProps<{ compressionBlock?: boolean; compressionCandidates?: [number, number, number, number][] }>();
const title = computed(() => props.compressionBlock ? '压缩块修复' : '超分结果微调');
const titleId = computed(() => props.compressionBlock ? 'compression-block-repair-title' : 'fine-title');
const viewer = useViewerStore();
const dialog = ref<HTMLDialogElement>();
const meta = shallowRef<FineTuneMeta>();
const active = ref(false);
const busy = computed(() => viewer.fineTunePublication.busy);
const opening = ref(false);
const refreshing = computed(() => viewer.fineTunePublication.refreshing);
const error = ref('');
const before = shallowRef<Uint8ClampedArray | null>(null);
const after = shallowRef<Uint8ClampedArray | null>(null);
const outline = ref('');
const boundaryBefore = ref<number | null>(null);
const boundaryAfter = ref<number | null>(null);
const invalid = ref(false);
const changed = ref(0);
const rendering = ref(false);
const tuning = ref(false);
const tuneAvailable = ref(false);
const tuneStatus = ref('');
const params = reactive<FineTuneParams>({ brightness: 0, sharpness: 0, contrast: 0 });
const sliderMotion = shallowRef<FineTuneParams>();
const MAX_BRIGHTNESS_DN = 60;
const sliderLimit = ref(MAX_BRIGHTNESS_DN);
const brightnessLimit = computed(() => Math.min(sliderLimit.value, meta.value?.upper ?? MAX_BRIGHTNESS_DN));
const latest = computed(() => viewer.lastFineTunePublication);
const eligible = ref(false);
const checking = ref(false);
const compressionSelection = computed(() => props.compressionBlock ? viewer.compressionBlockSelection(props.compressionCandidates) : undefined);
const target = computed(() => props.compressionBlock ? compressionSelection.value?.target
  : eligible.value ? viewer.fineTuneMaskTarget() : null);
const canOpen = computed(() => !!target.value);
const availableBlocks = shallowRef<FineTuneBlock[]>([]);
const selectedBlockIndices = ref<number[]>([]);
const blockLimit = 16;
const canUndo = computed(() => !props.compressionBlock && eligible.value && !!viewer.activeRec?.thumb && !viewer.drawMode
  && latest.value?.id === viewer.activeRec?.id && latest.value?.revision.undo_available);
watch([
  () => viewer.activeRec?.id, () => viewer.activeRec?.sceneId, () => viewer.activeRec?.srcRev,
  () => viewer.activeRec?.previewOnly, () => viewer.activeRec?.stageKind,
], (_, __, cleanup) => {
  eligible.value = false;
  checking.value = false;
  if (props.compressionBlock) return;
  const rec = viewer.activeRec;
  if (!rec?.sceneId || !rec.srcRev || rec.previewOnly || rec.stageKind === 'nosr' || rec.stageKind === 'mask') return;
  const request = new AbortController();
  cleanup(() => request.abort());
  checking.value = true;
  void fineTuneEligible(rec.sceneId, rec.srcRev, request.signal)
    .then(result => { if (!request.signal.aborted) eligible.value = result; })
    .catch(() => { /* Keep the entry disabled while the product cannot be verified. */ })
    .finally(() => { if (!request.signal.aborted) checking.value = false; });
}, { immediate: true });
const scopedToRoi = ref(false);
let sourceId = 0;
let generation = 0;
let worker: Worker | undefined;
let targetSequence = 0;
let running = false;
let ready = false;
let tuneRequest: AbortController | undefined;
let referenceRequest: AbortController | undefined;
let sliderFrame = 0;
const fields = [
  { key: 'brightness', label: '亮度', unit: 'DN' },
  { key: 'sharpness', label: '柔化 / 锐化', unit: '%' },
  { key: 'contrast', label: '对比度', unit: '%' },
] as const;

const smart = ref(true);
const fade = ref(false);
const exterior = ref(0);
const confirmMedium = ref(false);
const hoverEdges = ref(false);
const edge = shallowRef<EdgeResult>();
const enabled = computed(() => smart.value && meta.value?.rectangle);
const totals = computed(() => {
  const reports = edge.value?.reports ?? [];
  const rates = reports.flatMap(r => Object.values(r.references));
  return {
    high: reports.reduce((n, r) => n + r.high.length, 0),
    medium: reports.reduce((n, r) => n + r.medium.length, 0),
    bands: reports.reduce((n, r) => n + r.bands.length, 0),
    valid: rates.length ? Math.round(100 * rates.reduce((a, b) => a + b, 0) / rates.length) : 0,
    partial: reports.some(r => r.failed || r.skipped),
  };
});
const highlighted = computed(() => {
  const report = edge.value?.reports[0];
  if (!hoverEdges.value || !report || !after.value) return after.value;
  const rgba = after.value.slice();
  for (const i of report.high) rgba.set([0, 222, 255], i * 4);
  for (const i of report.medium) rgba.set([255, 175, 32], i * 4);
  return rgba;
});
let edgeRequest: AbortController | undefined;
let edgeTimer: ReturnType<typeof setTimeout> | undefined;
function stopWorker() {
  clearTimeout(edgeTimer);
  edgeRequest?.abort();
  edge.value = undefined;
  hoverEdges.value = false;
  worker?.terminate(); worker = undefined;
  running = false; ready = false;
}
function reset() { Object.assign(params, { brightness: 0, sharpness: 0, contrast: 0 }); }
function stopAutoTune() {
  referenceRequest?.abort();
  referenceRequest = undefined;
  tuneRequest?.abort();
  tuneRequest = undefined;
  if (sliderFrame) cancelAnimationFrame(sliderFrame);
  sliderFrame = 0;
  sliderMotion.value = undefined;
  tuning.value = false;
  tuneAvailable.value = false;
  tuneStatus.value = '';
}
function close() {
  if (busy.value) return;
  generation++;
  stopAutoTune();
  stopWorker();
  fade.value = false;
  before.value = after.value = null;
  meta.value = undefined;
  active.value = false;
  opening.value = false;
  dialog.value?.close();
}
watch([() => viewer.activeRec?.id, () => viewer.activeRec?.sceneId, () => viewer.activeRec?.srcRev], () => {
  if (active.value && !busy.value) close();
});
function signed(value: number) { return value > 0 ? '+' + value : String(value); }
function bound(key: keyof FineTuneParams): [number, number] {
  if (key === 'brightness') return [-brightnessLimit.value, brightnessLimit.value];
  return [-100, 100];
}
function setExact(event: Event) {
  if (!meta.value) return;
  const input = event.target as HTMLInputElement;
  const raw = input.value === '' ? 0 : input.valueAsNumber;
  const value = Number.isFinite(raw)
    ? Math.max(-brightnessLimit.value, Math.min(brightnessLimit.value, Math.round(raw)))
    : params.brightness;
  params.brightness = value;
  input.value = String(value);
}
function showSuggestion(next: FineTuneParams) {
  if (!meta.value) return;
  if (typeof matchMedia === 'function' && matchMedia('(prefers-reduced-motion: reduce)').matches) {
    Object.assign(params, next);
    tuning.value = false;
    return;
  }
  const start = { ...params };
  const began = performance.now();
  const frame = (now: number) => {
    const elapsed = Math.min(1, Math.max(0, (now - began) / 180));
    if (elapsed === 1) {
      Object.assign(params, next);
      sliderMotion.value = undefined;
      sliderFrame = 0;
      tuning.value = false;
      return;
    }
    const progress = 1 - (1 - elapsed) ** 3;
    sliderMotion.value = {
      brightness: Math.round(start.brightness + (next.brightness - start.brightness) * progress),
      sharpness: Math.round(start.sharpness + (next.sharpness - start.sharpness) * progress),
      contrast: Math.round(start.contrast + (next.contrast - start.contrast) * progress),
    };
    sliderFrame = requestAnimationFrame(frame);
  };
  sliderFrame = requestAnimationFrame(frame);
}

async function checkReference(token: string) {
  if (!token) return;
  const request = new AbortController();
  referenceRequest = request;
  tuneStatus.value = props.compressionBlock ? '正在检查当前影像…' : '正在核对 NOSR 参考影像…';
  try {
    await checkFineTuneReference(token, request.signal);
    if (request.signal.aborted) return;
    tuneAvailable.value = true;
    tuneStatus.value = '';
  } catch (err) {
    if (request.signal.aborted) return;
    tuneStatus.value = err instanceof Error ? err.message : (props.compressionBlock ? '无法核对当前影像' : '无法核对 NOSR 参考影像');
  } finally {
    if (referenceRequest === request) referenceRequest = undefined;
  }
}

async function autoTune() {
  if (!meta.value?.token || !tuneAvailable.value || busy.value || tuning.value) return;
  const request = new AbortController();
  tuneRequest = request;
  tuning.value = true;
  error.value = '';
  tuneStatus.value = '正在分析当前修复区域…';
  try {
    const result = await suggestFineTune(meta.value.token, { ...params }, request.signal,
      props.compressionBlock ? { smart: !!enabled.value, neighbors: availableBlocks.value.slice(1) } : undefined);
    if (request.signal.aborted) return;
    if (props.compressionBlock) {
      tuneStatus.value = result.message ?? '已根据周边影像完成分析';
      if (!result.improved) { tuning.value = false; return; }
      const size = Math.abs(result.recommended.brightness);
      if (size > meta.value.upper) throw new Error('建议亮度超出影像位深范围，请重新调参');
      const step = size <= 150 ? 50 : 100;
      if (size > sliderLimit.value) sliderLimit.value = Math.ceil(size / step) * step;
      showSuggestion(result.recommended);
    } else if (result.improved) {
      const brightness = Math.max(-brightnessLimit.value, Math.min(brightnessLimit.value, result.recommended.brightness));
      tuneStatus.value = brightness === result.recommended.brightness
        ? `已填入建议 · ${result.windows} 个样窗，可继续调整`
        : `亮度建议超出 ±${brightnessLimit.value} DN，已按边界填入，请核对预览。`;
      showSuggestion({ ...result.recommended, brightness });
    } else {
      tuneStatus.value = '未找到稳定改善的参数，保留当前值。';
      tuning.value = false;
    }
  } catch (err) {
    if (request.signal.aborted) return;
    error.value = err instanceof Error ? err.message : String(err);
    tuning.value = false;
    tuneStatus.value = '';
  } finally {
    if (tuneRequest === request) tuneRequest = undefined;
  }
}
function sendLatest() {
  if (!worker || !ready || running) return;
  const sequence = targetSequence;
  const message = { type: 'render', sequence, params: { ...params } };
  if (edge.value) {
    running = true;
    worker.postMessage({ ...message, reuse: true, fade: fade.value });
    return;
  }
  if (!enabled.value || !Object.values(params).some(Boolean)) {
    running = true;
    worker.postMessage(message);
    return;
  }
  clearTimeout(edgeTimer);
  edgeTimer = setTimeout(async () => {
    const request = edgeRequest = new AbortController();
    const blocks = selectedBlockIndices.value.map(i => availableBlocks.value[i]);
    try {
      const { result, patch } = await previewEdges(meta.value!.token, message.params, blocks,
        confirmMedium.value, request.signal, availableBlocks.value);
      if (request.signal.aborted || sequence !== targetSequence) return;
      edge.value = result;
      running = true;
      worker!.postMessage({ ...message, patch, fade: fade.value }, [patch.buffer]);
    } catch (err) {
      if (request.signal.aborted) return;
      error.value = err instanceof Error ? err.message : String(err);
      rendering.value = false;
      changed.value = 0;
      after.value = before.value;
    }
  }, 160);
}
watch(fade, () => {
  // Pending requests read the latest switch state when the patch arrives.
  if (!edge.value) return;
  targetSequence++;
  rendering.value = true;
  sendLatest();
});
watch(enabled, on => {
  if (on && !selectedBlockIndices.value.includes(0)) selectedBlockIndices.value = [0];
});
watch([params, selectedBlockIndices, smart], () => { confirmMedium.value = false; });
watch([params, selectedBlockIndices, smart, confirmMedium], () => {
  edgeRequest?.abort();
  clearTimeout(edgeTimer);
  edge.value = undefined;
  hoverEdges.value = false;
  targetSequence++;
  if (meta.value) {
    rendering.value = true;
    error.value = '';
    sendLatest();
  }
});

async function open(draft?: FineTuneDraft) {
  if (draft ? !viewer.canPreviewFineTuneDraft(draft) : !canOpen.value) return;
  const selection = draft ? {
    id: viewer.activeRec!.id, scene_id: draft.scene_id, revision: draft.revision, ...draft.region,
  } : target.value;
  if (!selection) return;
  close();
  availableBlocks.value = compressionSelection.value?.blocks ?? [];
  sliderLimit.value = MAX_BRIGHTNESS_DN;
  selectedBlockIndices.value = availableBlocks.value.length ? [0] : [];
  error.value = '';
  sourceId = selection.id;
  scopedToRoi.value = !!selection.polygon;
  reset();
  boundaryBefore.value = boundaryAfter.value = null;
  changed.value = 0;
  invalid.value = false;
  outline.value = '';
  const ticket = ++generation;
  active.value = opening.value = true;
  await nextTick();
  if (ticket !== generation) return;
  dialog.value?.showModal();
  try {
    const sample = await openFineTune(selection);
    if (ticket !== generation) return;
    if (draft && sample.meta.revision !== draft.revision) {
      throw new Error('微调草稿与当前 PAN 版本不一致，请重新生成草稿');
    }
    const maxBrightness = Math.min(MAX_BRIGHTNESS_DN, sample.meta.upper);
    if (draft && Math.abs(draft.params.brightness) > maxBrightness) {
      throw new Error(`微调草稿的亮度超出 ±${maxBrightness} DN，请重新生成草稿`);
    }
    meta.value = sample.meta;
    void checkReference(sample.meta.token);
    if (draft) {
      Object.assign(params, draft.params);
    }
    rendering.value = true;
    worker = new Worker(new URL('../lib/fineTune.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = ({ data }) => {
      if (ticket !== generation) return;
      if (data.type === 'open') {
        before.value = after.value = data.before;
        boundaryBefore.value = data.boundaryBefore;
        outline.value = data.contour;
        ready = true;
        opening.value = false;
        sendLatest();
        return;
      }
      running = false;
      if (data.sequence === targetSequence) {
        after.value = data.after;
        exterior.value = data.exterior;
        boundaryAfter.value = data.boundaryAfter;
        invalid.value = data.invalid || !!edge.value?.reports.some(r => r.invalid);
        changed.value = edge.value?.changed ?? data.changed;
        rendering.value = false;
      } else sendLatest();
    };
    worker.onerror = () => {
      error.value = '无法生成原生 DN 微调预览';
      opening.value = rendering.value = false;
      changed.value = 0;
      stopWorker();
    };
    worker.postMessage({ type: 'open', ...sample }, [sample.pixels.buffer]);
  } catch (err) {
    if (ticket === generation) {
      error.value = err instanceof Error ? err.message : String(err);
      opening.value = false;
    }
  }
}

watch(() => viewer.requestedFineTuneDraft, draft => {
  if (props.compressionBlock || !draft) return;
  viewer.requestedFineTuneDraft = undefined;
  if (!active.value) void open(draft);
}, { flush: 'post', immediate: true });

async function publish(undo = false, applySelected = false) {
  if (fade.value) return;
  const revision = active.value ? meta.value : latest.value?.revision;
  if (!revision?.token || busy.value || tuning.value || (!undo && (invalid.value || rendering.value || !changed.value))) return;
  const id = active.value ? sourceId : latest.value!.id;
  const ticket = generation;
  error.value = '';
  const blocks = applySelected ? selectedBlockIndices.value.map(index => availableBlocks.value[index]) : undefined;
  if (blocks && (blocks.length < 2 || blocks.length > blockLimit)) return;
  if (!undo && enabled.value && (!edge.value || applySelected !== (selectedBlockIndices.value.length > 1))) return;
  const payload = edge.value ? { ...params, candidate: edge.value.candidate } : { ...params };
  const applied = blocks
    ? await viewer.publishFineTune(id, revision.token, payload, blocks)
    : await viewer.publishFineTune(id, revision.token, undo ? undefined : payload);
  if (ticket !== generation) return;
  if (applied) close();
  else {
    error.value = viewer.fineTunePublication.error;
    if (!active.value) viewer.showErr(error.value);
  }
}
onBeforeUnmount(() => { generation++; stopAutoTune(); stopWorker(); });
</script>

<template>
  <div class="fine-entry">
    <button v-if="canUndo" type="button" class="outbtn" :disabled="busy" @click="publish(true)">撤销微调</button>
    <span v-if="!compressionBlock && !active && viewer.fineTunePublication.error" role="alert">{{ viewer.fineTunePublication.error }}</span>
    <RestoreRepairButton v-if="!compressionBlock" />
    <button type="button" class="outbtn" :class="{ 'compression-ready': compressionBlock && canOpen && !busy }"
      :disabled="!canOpen || busy" :data-e2e="compressionBlock ? 'compression-block-repair' : 'fine-tune'"
      :title="compressionBlock ? (compressionSelection?.reason ?? '微调视野内离中心最近的掩码')
        : viewer.drawMode ? '请先退出掩码绘制' : checking ? '正在核对超分结果' : canOpen ? '打开原超分掩码范围进行微调' : '仅已核验的局部超分产物可微调'"
      @click="open()">{{ title }}</button>
  </div>
  <Teleport to="body">
    <dialog v-if="active" ref="dialog" class="fine-dialog" :aria-labelledby="titleId"
      @cancel.prevent="close" @keydown.stop>
      <header class="fine-head">
        <h2 :id="titleId">{{ title }}</h2>
        <button type="button" aria-label="关闭" :disabled="busy" @click="close">×</button>
      </header>
      <div v-if="opening" class="fine-wait" role="status">正在读取原生 DN 和修复掩码…</div>
      <template v-if="meta && !opening">
        <p v-if="compressionBlock" class="fine-scope" role="status">
          当前预览整块掩码（{{ meta.region[2] }} × {{ meta.region[3] }} 原图像素），{{ fade ? '框外补偿仅供预览，关闭后才能应用框内修复。' : '仅修复掩码内的有效像素。' }}
        </p>
        <p v-else-if="scopedToRoi" class="fine-scope" role="status">
          本次仅应用于选中 ROI 内的原修复掩码像元。
        </p>
        <p v-else-if="meta.mask_complete === false" class="fine-scope" role="status">
          原超分掩码超出单次微调范围，本次仅应用于轮廓内的掩码区域。
        </p>
        <FineTuneComparison :width="meta.box[2]" :height="meta.box[3]" :before="before" :after="highlighted" :contour="outline" />
        <fieldset class="fine-parameters" :disabled="busy || tuning" aria-label="微调参数">
          <div v-for="field in fields" :key="field.key" class="fine-param">
            <label :for="'fine-' + field.key">{{ field.label }}</label>
            <input :id="'fine-' + field.key" :value="(sliderMotion ?? params)[field.key]" type="range"
              :min="bound(field.key)[0]" :max="bound(field.key)[1]"
              :style="{ '--filled': 100 * ((sliderMotion ?? params)[field.key] - bound(field.key)[0]) / (bound(field.key)[1] - bound(field.key)[0]) + '%' }"
              @input="params[field.key] = ($event.target as HTMLInputElement).valueAsNumber">
            <label v-if="field.key === 'brightness'" class="fine-value">
              <input type="number" aria-label="亮度精确 DN" step="1" :min="-brightnessLimit" :max="brightnessLimit"
                :value="(sliderMotion ?? params).brightness" @change="setExact"><span>DN</span>
            </label>
            <output v-else class="fine-value" :for="'fine-' + field.key">{{ signed((sliderMotion ?? params)[field.key]) }} %</output>
          </div>
          <div class="fine-reset">
            <button v-if="meta.undo_available" type="button" @click="publish(true)">撤销微调</button>
            <button type="button" @click="reset">重置</button>
          </div>
        </fieldset>
        <div v-if="meta.rectangle" class="fine-edge">
          <label><input v-model="smart" type="checkbox" :disabled="fade || busy || tuning">智能边缘补偿</label>
          <button type="button" class="fine-fade" role="switch" :aria-checked="fade" @click="fade = !fade"
            :disabled="!enabled || selectedBlockIndices.length !== 1 || busy || tuning"
            title="尝试消除矩形外围残留的渐弱亮边，可能影响附近正常亮纹，请确认预览效果。">
            边缘渐弱补偿 <small>实验性</small> <LayerSwitch :selected="fade" />
          </button>
          <span v-if="fade && !rendering && !error" role="status">仅预览 · 框外改动 {{ exterior }} px</span>
          <span v-if="enabled && rendering">正在预览…</span>
          <span v-else-if="edge" @mouseenter="hoverEdges = true" @mouseleave="hoverEdges = false"
            title="悬停查看当前块。青色为自动恢复，橙色为待确认区域">
            {{ totals.partial ? '部分检测不可用，保留调参结果' : '选中块合计' }} · 参考可用 {{ totals.valid }}%
            · 窄带 {{ totals.bands }} 条 · 建议 {{ totals.high + totals.medium }} px
            · 自动 {{ totals.high }} px · {{ confirmMedium ? '已确认' : '待确认' }} {{ totals.medium }} px
          </span>
          <label v-if="totals.medium"><input v-model="confirmMedium" type="checkbox" :disabled="busy || tuning">恢复选中块中置信度区域</label>
        </div>
        <details v-if="compressionBlock && availableBlocks.length > 1" class="fine-blocks">
          <summary>选择应用范围 · 已选 {{ selectedBlockIndices.length }} 块</summary>
          <p>预览显示当前块。同一组参数会应用到勾选的块，单次最多 {{ blockLimit }} 块。</p>
          <div>
            <label v-for="(block, index) in availableBlocks" :key="index">
              <input v-model="selectedBlockIndices" :value="index" type="checkbox"
                :disabled="fade || busy || (enabled && index === 0) || (!selectedBlockIndices.includes(index) && selectedBlockIndices.length >= blockLimit)">
              {{ index === 0 ? '当前块' : `块 ${index + 1}` }}（原图 {{ block.center.join(', ') }}）
            </label>
          </div>
        </details>
      </template>
      <p v-if="error || invalid" role="alert" class="fine-error">{{ error || '当前参数会生成 NoData，请调整参数' }}</p>
      <footer class="fine-footer">
        <span v-if="boundaryBefore !== null && boundaryAfter !== null" class="fine-delta">
          {{ fade ? '补偿前边界 DN 差' : '边界 DN 差' }} <strong>{{ signed(Math.round(boundaryBefore)) }} → {{ signed(Math.round(boundaryAfter)) }}</strong>
        </span>
        <span v-if="meta && !opening" class="fine-auto-status" role="status">{{ tuneStatus }}</span>
        <button v-if="meta && !opening" type="button" class="fine-auto" :disabled="busy || tuning || !tuneAvailable" :aria-busy="tuning"
          data-e2e="fine-auto-tune" @click="autoTune">一键智能调参</button>
        <button type="button" :disabled="busy" @click="close">取消</button>
        <button v-if="compressionBlock && meta && !opening" type="button"
          :disabled="fade || busy || tuning || rendering || invalid || !changed || selectedBlockIndices.length < 2"
          @click="publish(false, true)">应用到所有选中块</button>
        <button type="button" class="fine-apply" :disabled="fade || !meta || (enabled && selectedBlockIndices.length > 1) || busy || tuning || rendering || invalid || !changed" @click="publish()">
          {{ refreshing ? '正在刷新影像…' : busy ? '正在校验并写入…' : '应用本次微调' }}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.fine-entry{display:flex;align-items:center;gap:6px;flex:none}
.fine-edge{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:8px;font-size:12px}
.fine-edge > span[title]{cursor:help}
.fine-fade{display:inline-flex;align-items:center;gap:6px;cursor:pointer;border:0;padding:0;background:none;color:inherit;font:inherit}
.fine-fade:disabled{opacity:.55;cursor:not-allowed}
.fine-fade small{padding:2px 5px;background:var(--tb-active-bg);color:var(--tb-primary);border-radius:5px}
.fine-blocks{margin-top:12px}
.fine-blocks p{margin:6px 0}
.fine-blocks div{display:grid;gap:4px;max-height:130px;overflow:auto}
.fine-entry .compression-ready{background:var(--tb-active-bg);color:var(--tb-primary)}
.fine-footer button{border:1px solid var(--tb-border);border-radius:9px;padding:8px 12px;background:var(--tb-hover);color:var(--tb-fg);font:inherit;font-weight:650;cursor:pointer}
.fine-footer button:disabled{opacity:.45;cursor:default}
.fine-dialog{width:min(1168px,calc(100vw - 32px));max-width:none;max-height:calc(100vh - 26px);box-sizing:border-box;padding:21px 24px 19px;border:1px solid var(--tb-border);border-radius:16px;background:var(--surface);color:var(--tb-fg);box-shadow:var(--shadow-pop);overflow:auto;animation:fine-open 215ms cubic-bezier(.22,1,.36,1)}
.fine-dialog::backdrop{background:color-mix(in srgb, var(--nav-bg) 34%, transparent)}
.fine-head{display:flex;align-items:center;gap:16px;margin:0 0 15px}
.fine-head h2{margin:0;font-size:clamp(18px,2vw,26px);letter-spacing:.035em}
.fine-scope{color:var(--tb-muted);font-size:13px;margin:0 0 10px}
.fine-head button{margin-left:auto;background:transparent;border:0;color:var(--tb-fg);cursor:pointer;font-size:25px;line-height:1;padding:3px 7px}
.fine-wait{display:grid;place-items:center;min-height:240px;background:var(--surface-2);border-radius:10px;color:var(--tb-muted)}
.fine-footer .fine-auto{background:var(--repair-blue);border-color:var(--repair-blue);color:var(--tb-primary-fg);box-shadow:0 5px 13px #58758f29,0 2px 0 #3c536a,inset 0 1px 0 #ffffff27;transition:box-shadow var(--motion-hover,160ms) var(--ease-sr,ease-out),transform var(--motion-hover,160ms) var(--ease-sr,ease-out)}
.fine-footer .fine-auto:hover:not(:disabled){transform:translateY(-1px);box-shadow:0 7px 15px #58758f39,0 3px 0 #3c536a,inset 0 1px 0 #ffffff35}
.fine-footer .fine-auto:active:not(:disabled){transform:translateY(1px) scale(.975);box-shadow:0 2px 5px #58758f29,0 1px 0 #3c536a,inset 0 2px 4px #2f455a70;transition-duration:var(--motion-sr-press,100ms)}
.fine-auto-status{color:var(--tb-muted);font-size:12px}
.fine-parameters{min-width:0;margin:0;padding:0 8px;border:0;display:grid;gap:6px}
.fine-param{display:grid;grid-template-columns:78px minmax(0,1fr) 91px;gap:13px;align-items:center;min-height:30px;font-size:14px;font-weight:650}
.fine-param input[type=range]{appearance:none;margin:0;width:100%;height:6px;border-radius:9px;border:0;background:linear-gradient(to right,var(--tb-primary) 0 var(--filled),var(--tb-border) var(--filled) 100%);cursor:pointer}
.fine-param input[type=range]::-webkit-slider-thumb{appearance:none;height:17px;width:17px;border:1px solid var(--tb-primary);border-radius:50%;background:var(--surface);transition:transform 120ms ease}
.fine-param input[type=range]::-moz-range-thumb{height:17px;width:17px;border:1px solid var(--tb-primary);border-radius:50%;background:var(--surface)}
.fine-param input[type=range]:active::-webkit-slider-thumb{transform:scale(.88)}
.fine-value{display:flex;justify-content:center;align-items:center;min-height:28px;gap:3px;padding:0 5px;border-radius:8px;background:var(--tb-active-bg);font-size:15px;font-variant-numeric:tabular-nums;text-align:center}
.fine-value input{min-width:0;width:49px;border:0;appearance:textfield;background:transparent;color:inherit;text-align:right;font:inherit}
.fine-value input::-webkit-inner-spin-button{appearance:none}
.fine-reset{display:flex;justify-content:flex-end;gap:12px}
.fine-reset button{border:0;background:transparent;color:var(--accent-ink);font:inherit;font-size:12px;cursor:pointer;padding:3px}
.fine-error{color:#982f28;margin:9px 0 0;font-size:13px}
.fine-footer{display:flex;align-items:center;justify-content:flex-end;gap:10px;border-top:1px solid var(--tb-border);margin-top:12px;padding-top:12px}
.fine-footer button{min-width:86px}.fine-footer .fine-apply{min-width:145px;background:var(--tb-primary);color:var(--tb-primary-fg);border-color:var(--tb-primary);transition:transform 140ms cubic-bezier(.22,1,.36,1)}
.fine-footer .fine-apply:active:not(:disabled){transform:scale(.965)}
.fine-delta{margin-right:auto;background:var(--tb-active-bg);border-radius:8px;padding:7px 9px;font-size:13px;white-space:nowrap}
.fine-delta strong{color:var(--tb-primary);font-variant-numeric:tabular-nums;margin-left:5px}
@keyframes fine-open{from{opacity:0;transform:scale(.985)}to{opacity:1;transform:scale(1)}}
@media(max-width:600px){.fine-dialog{padding:14px}.fine-param{grid-template-columns:78px minmax(0,1fr) 75px;gap:7px}.fine-footer{flex-wrap:wrap}}
@media(prefers-reduced-motion:reduce){.fine-dialog{animation:none}.fine-footer .fine-auto,.fine-footer .fine-auto:hover:not(:disabled),.fine-footer .fine-auto:active:not(:disabled){transform:none;transition:none}.fine-footer .fine-apply,.fine-param input[type=range]::-webkit-slider-thumb{transition:none}}
</style>
