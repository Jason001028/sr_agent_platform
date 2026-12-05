<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { checkFineTuneReference, fineTuneEligible, fineTuneRegionEligible, openFineTune, suggestFineTune, type FineTuneDraft, type FineTuneMeta, type FineTuneParams } from '../lib/fineTune';
import FineTuneComparison from './FineTuneComparison.vue';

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
const brightnessRange = ref(128);
const latest = computed(() => viewer.lastFineTunePublication);
const eligible = ref(false);
const checking = ref(false);
const checkingRegion = ref(false);
const verifiedRegion = ref('');
const target = computed(() => eligible.value && !viewer.drawMode ? viewer.fineTuneTarget() : null);
const regionKey = computed(() => target.value?.polygon ? JSON.stringify(target.value) : '');
const canOpen = computed(() => !!target.value && (!regionKey.value || verifiedRegion.value === regionKey.value));
const canUndo = computed(() => eligible.value && !!viewer.activeRec?.thumb && !viewer.drawMode
  && latest.value?.id === viewer.activeRec?.id && latest.value?.revision.undo_available);
watch([
  () => viewer.activeRec?.id, () => viewer.activeRec?.sceneId, () => viewer.activeRec?.srcRev,
  () => viewer.activeRec?.previewOnly, () => viewer.activeRec?.stageKind,
], (_, __, cleanup) => {
  eligible.value = false;
  checking.value = false;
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
watch(regionKey, (key, _, cleanup) => {
  verifiedRegion.value = '';
  const current = target.value;
  checkingRegion.value = !!key;
  if (!key || !current) return;
  const request = new AbortController();
  const timer = setTimeout(() => {
    void fineTuneRegionEligible(current, request.signal).then(result => {
      if (!request.signal.aborted && regionKey.value === key && result) verifiedRegion.value = key;
    }).catch(() => { /* Keep the entry disabled until the region is verified. */ })
      .finally(() => { if (!request.signal.aborted) checkingRegion.value = false; });
  }, 200);
  cleanup(() => { clearTimeout(timer); request.abort(); });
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
  { key: 'sharpness', label: '锐化', unit: '%' },
  { key: 'contrast', label: '对比度', unit: '%' },
] as const;

function stopWorker() {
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
  if (key === 'brightness') return [-brightnessRange.value, brightnessRange.value];
  return [key === 'sharpness' ? 0 : -100, 100];
}
function setExact(event: Event) {
  if (!meta.value) return;
  const input = event.target as HTMLInputElement;
  const raw = input.value === '' ? 0 : input.valueAsNumber;
  const value = Number.isFinite(raw) ? Math.max(-meta.value.upper, Math.min(meta.value.upper, Math.round(raw))) : params.brightness;
  brightnessRange.value = Math.min(meta.value.upper, Math.max(meta.value.brightness_step, Math.abs(value)));
  params.brightness = value;
  input.value = String(value);
}
function showSuggestion(next: FineTuneParams) {
  if (!meta.value) return;
  brightnessRange.value = Math.min(meta.value.upper, Math.max(brightnessRange.value, Math.abs(next.brightness)));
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
  tuneStatus.value = '正在核对 NOSR 参考影像…';
  try {
    await checkFineTuneReference(token, request.signal);
    if (request.signal.aborted) return;
    tuneAvailable.value = true;
    tuneStatus.value = '';
  } catch (err) {
    if (request.signal.aborted) return;
    tuneStatus.value = err instanceof Error ? err.message : '无法核对 NOSR 参考影像';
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
    const result = await suggestFineTune(meta.value.token, { ...params }, request.signal);
    if (request.signal.aborted) return;
    if (result.improved) {
      tuneStatus.value = `已填入建议 · ${result.windows} 个样窗，可继续调整`;
      showSuggestion(result.recommended);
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
  running = true;
  worker.postMessage({ type: 'render', sequence: targetSequence, params: { ...params } });
}
watch(params, () => {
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
    if (draft && (sample.meta.revision !== draft.revision
        || Math.abs(draft.params.brightness) > sample.meta.upper)) {
      throw new Error('微调草稿与当前 PAN 版本或 DN 范围不一致，请重新生成草稿');
    }
    meta.value = sample.meta;
    void checkReference(sample.meta.token);
    brightnessRange.value = Math.min(sample.meta.upper, sample.meta.brightness_step);
    if (draft) {
      brightnessRange.value = Math.max(brightnessRange.value, Math.abs(draft.params.brightness));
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
        boundaryAfter.value = data.boundaryAfter;
        invalid.value = data.invalid;
        changed.value = data.changed;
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
  if (!draft) return;
  viewer.requestedFineTuneDraft = undefined;
  if (!active.value) void open(draft);
}, { flush: 'post', immediate: true });

async function publish(undo = false) {
  const revision = active.value ? meta.value : latest.value?.revision;
  if (!revision?.token || busy.value || tuning.value || (!undo && (invalid.value || rendering.value || !changed.value))) return;
  const id = active.value ? sourceId : latest.value!.id;
  const ticket = generation;
  error.value = '';
  const applied = await viewer.publishFineTune(id, revision.token, undo ? undefined : { ...params });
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
    <span v-if="!active && viewer.fineTunePublication.error" role="alert">{{ viewer.fineTunePublication.error }}</span>
    <button type="button" class="outbtn" :disabled="!canOpen || busy" data-e2e="fine-tune"
      :title="viewer.drawMode ? '请先退出掩码绘制' : checking || checkingRegion ? '正在核对修复区域' : canOpen ? (regionKey ? '打开选中的修复 ROI' : '打开原超分掩码范围进行微调') : eligible ? '请选择视野内的有效修复 ROI，或取消选区' : '仅已核验的局部超分产物可微调'"
      @click="open()">超分结果微调</button>
  </div>
  <Teleport to="body">
    <dialog v-if="active" ref="dialog" class="fine-dialog" aria-labelledby="fine-title"
      @cancel.prevent="close" @keydown.stop>
      <header class="fine-head">
        <h2 id="fine-title">超分结果微调</h2>
        <button type="button" aria-label="关闭" :disabled="busy" @click="close">×</button>
      </header>
      <div v-if="opening" class="fine-wait" role="status">正在读取原生 DN 和修复掩码…</div>
      <template v-if="meta && !opening">
        <p v-if="scopedToRoi" class="fine-scope" role="status">
          本次仅应用于选中 ROI 内的原修复掩码像元。
        </p>
        <p v-else-if="meta.mask_complete === false" class="fine-scope" role="status">
          原超分掩码超出单次微调范围，本次仅应用于轮廓内的掩码区域。
        </p>
        <FineTuneComparison :width="meta.box[2]" :height="meta.box[3]" :before="before" :after="after" :contour="outline" />
        <fieldset class="fine-parameters" :disabled="busy || tuning" aria-label="微调参数">
          <div v-for="field in fields" :key="field.key" class="fine-param">
            <label :for="'fine-' + field.key">{{ field.label }}</label>
            <input :id="'fine-' + field.key" :value="(sliderMotion ?? params)[field.key]" type="range"
              :min="bound(field.key)[0]" :max="bound(field.key)[1]"
              :style="{ '--filled': 100 * ((sliderMotion ?? params)[field.key] - bound(field.key)[0]) / (bound(field.key)[1] - bound(field.key)[0]) + '%' }"
              @input="params[field.key] = ($event.target as HTMLInputElement).valueAsNumber">
            <label v-if="field.key === 'brightness'" class="fine-value">
              <input type="number" aria-label="亮度精确 DN" step="1" :min="-meta.upper" :max="meta.upper"
                :value="(sliderMotion ?? params).brightness" @change="setExact"><span>DN</span>
            </label>
            <output v-else class="fine-value" :for="'fine-' + field.key">{{ field.key === 'contrast' ? signed((sliderMotion ?? params)[field.key]) : (sliderMotion ?? params)[field.key] }} %</output>
          </div>
          <div class="fine-reset">
            <button v-if="meta.undo_available" type="button" @click="publish(true)">撤销微调</button>
            <button type="button" @click="reset">重置</button>
          </div>
        </fieldset>
      </template>
      <p v-if="error || invalid" role="alert" class="fine-error">{{ error || '当前参数会生成 NoData，请调整参数' }}</p>
      <footer class="fine-footer">
        <span v-if="boundaryBefore !== null && boundaryAfter !== null" class="fine-delta">
          边界 DN 差 <strong>{{ signed(Math.round(boundaryBefore)) }} → {{ signed(Math.round(boundaryAfter)) }}</strong>
        </span>
        <span v-if="meta && !opening" class="fine-auto-status" role="status">{{ tuneStatus }}</span>
        <button v-if="meta && !opening" type="button" class="fine-auto" :disabled="busy || tuning || !tuneAvailable" :aria-busy="tuning"
          data-e2e="fine-auto-tune" @click="autoTune">一键智能调参</button>
        <button type="button" :disabled="busy" @click="close">取消</button>
        <button type="button" class="fine-apply" :disabled="!meta || busy || tuning || rendering || invalid || !changed" @click="publish()">
          {{ refreshing ? '正在刷新影像…' : busy ? '正在校验并写入…' : '应用本次微调' }}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.fine-entry{display:flex;align-items:center;gap:6px;flex:none}
.fine-footer button{border:1px solid #bfd3c9;border-radius:9px;padding:8px 12px;background:#edf5ef;color:#183f39;font:inherit;font-weight:650;cursor:pointer}
.fine-footer button:disabled{opacity:.45;cursor:default}
.fine-dialog{width:min(1168px,calc(100vw - 32px));max-width:none;max-height:calc(100vh - 26px);box-sizing:border-box;padding:21px 24px 19px;border:1px solid #e0e9e2;border-radius:16px;background:#f8faf8;color:#183f39;box-shadow:0 8px 28px #183f3918;overflow:auto;animation:fine-open 215ms cubic-bezier(.22,1,.36,1)}
.fine-dialog::backdrop{background:#102a2357}
.fine-head{display:flex;align-items:center;gap:16px;margin:0 0 15px}
.fine-head h2{margin:0;font-size:clamp(18px,2vw,26px);letter-spacing:.035em}
.fine-scope{color:#576c63;font-size:13px;margin:0 0 10px}
.fine-head button{margin-left:auto;background:transparent;border:0;color:#183f39;cursor:pointer;font-size:25px;line-height:1;padding:3px 7px}
.fine-wait{display:grid;place-items:center;min-height:240px;background:#edf3ef;border-radius:10px;color:#526961}
.fine-footer .fine-auto{background:var(--repair-blue);border-color:var(--repair-blue);color:#fff;box-shadow:0 5px 13px #58758f29,0 2px 0 #3c536a,inset 0 1px 0 #ffffff27;transition:box-shadow var(--motion-hover,160ms) var(--ease-sr,ease-out),transform var(--motion-hover,160ms) var(--ease-sr,ease-out)}
.fine-footer .fine-auto:hover:not(:disabled){transform:translateY(-1px);box-shadow:0 7px 15px #58758f39,0 3px 0 #3c536a,inset 0 1px 0 #ffffff35}
.fine-footer .fine-auto:active:not(:disabled){transform:translateY(1px) scale(.975);box-shadow:0 2px 5px #58758f29,0 1px 0 #3c536a,inset 0 2px 4px #2f455a70;transition-duration:var(--motion-sr-press,100ms)}
.fine-auto-status{color:#526961;font-size:12px}
.fine-parameters{min-width:0;margin:0;padding:0 8px;border:0;display:grid;gap:6px}
.fine-param{display:grid;grid-template-columns:78px minmax(0,1fr) 91px;gap:13px;align-items:center;min-height:30px;font-size:14px;font-weight:650}
.fine-param input[type=range]{appearance:none;margin:0;width:100%;height:6px;border-radius:9px;border:0;background:linear-gradient(to right,#168273 0 var(--filled),#dce7e1 var(--filled) 100%);cursor:pointer}
.fine-param input[type=range]::-webkit-slider-thumb{appearance:none;height:17px;width:17px;border:1px solid #168273;border-radius:50%;background:#fff;transition:transform 120ms ease}
.fine-param input[type=range]::-moz-range-thumb{height:17px;width:17px;border:1px solid #168273;border-radius:50%;background:#fff}
.fine-param input[type=range]:active::-webkit-slider-thumb{transform:scale(.88)}
.fine-value{display:flex;justify-content:center;align-items:center;min-height:28px;gap:3px;padding:0 5px;border-radius:8px;background:#e0f0e8;font-size:15px;font-variant-numeric:tabular-nums;text-align:center}
.fine-value input{min-width:0;width:49px;border:0;appearance:textfield;background:transparent;color:inherit;text-align:right;font:inherit}
.fine-value input::-webkit-inner-spin-button{appearance:none}
.fine-reset{display:flex;justify-content:flex-end;gap:12px}
.fine-reset button{border:0;background:transparent;color:#42695e;font:inherit;font-size:12px;cursor:pointer;padding:3px}
.fine-error{color:#982f28;margin:9px 0 0;font-size:13px}
.fine-footer{display:flex;align-items:center;justify-content:flex-end;gap:10px;border-top:1px solid #e0e9e2;margin-top:12px;padding-top:12px}
.fine-footer button{min-width:86px}.fine-footer .fine-apply{min-width:145px;background:#168273;color:white;border-color:#168273;transition:transform 140ms cubic-bezier(.22,1,.36,1)}
.fine-footer .fine-apply:active:not(:disabled){transform:scale(.965)}
.fine-delta{margin-right:auto;background:#e0f0e8;border-radius:8px;padding:7px 9px;font-size:13px;white-space:nowrap}
.fine-delta strong{color:#168273;font-variant-numeric:tabular-nums;margin-left:5px}
@keyframes fine-open{from{opacity:0;transform:scale(.985)}to{opacity:1;transform:scale(1)}}
@media(max-width:600px){.fine-dialog{padding:14px}.fine-param{grid-template-columns:45px minmax(0,1fr) 75px;gap:7px}.fine-footer{flex-wrap:wrap}}
@media(prefers-reduced-motion:reduce){.fine-dialog{animation:none}.fine-footer .fine-auto,.fine-footer .fine-auto:hover:not(:disabled),.fine-footer .fine-auto:active:not(:disabled){transform:none;transition:none}.fine-footer .fine-apply,.fine-param input[type=range]::-webkit-slider-thumb{transition:none}}
</style>
