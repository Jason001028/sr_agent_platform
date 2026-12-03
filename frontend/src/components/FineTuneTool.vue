<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { fineTuneEligible, openFineTune, writeFineTune, type FineTuneMeta, type FineTuneParams, type FineTuneRevision } from '../lib/fineTune';
import FineTuneComparison from './FineTuneComparison.vue';

const viewer = useViewerStore();
const dialog = ref<HTMLDialogElement>();
const meta = shallowRef<FineTuneMeta>();
const active = ref(false);
const busy = ref(false);
const opening = ref(false);
const refreshing = ref(false);
const error = ref('');
const before = shallowRef<Uint8ClampedArray | null>(null);
const after = shallowRef<Uint8ClampedArray | null>(null);
const outline = ref('');
const boundaryBefore = ref<number | null>(null);
const boundaryAfter = ref<number | null>(null);
const invalid = ref(false);
const changed = ref(0);
const rendering = ref(false);
const params = reactive<FineTuneParams>({ brightness: 0, sharpness: 0, contrast: 0 });
const brightnessRange = ref(128);
const latest = shallowRef<{ id: number; revision: FineTuneRevision }>();
const eligible = ref(false);
const checking = ref(false);
const canOpen = computed(() => eligible.value && !!viewer.activeRec?.thumb && !viewer.drawMode);
const canUndo = computed(() => canOpen.value && latest.value?.id === viewer.activeRec?.id && latest.value?.revision.undo_available);
watch([
  () => viewer.activeRec?.id, () => viewer.activeRec?.sceneId, () => viewer.activeRec?.srcRev,
  () => viewer.activeRec?.lqPath, () => viewer.activeRec?.previewOnly, () => viewer.activeRec?.stageKind,
], (_, __, cleanup) => {
  eligible.value = false;
  checking.value = false;
  const rec = viewer.activeRec;
  if (!rec?.sceneId || !rec.lqPath || rec.previewOnly || rec.stageKind === 'nosr' || rec.stageKind === 'mask') return;
  const request = new AbortController();
  cleanup(() => request.abort());
  checking.value = true;
  void fineTuneEligible(rec.sceneId, rec.srcRev, request.signal)
    .then(result => { if (!request.signal.aborted) eligible.value = result; })
    .catch(() => { /* Keep the entry disabled while the product cannot be verified. */ })
    .finally(() => { if (!request.signal.aborted) checking.value = false; });
}, { immediate: true });
const roiLabel = ref('');
let sourceId = 0;
let generation = 0;
let worker: Worker | undefined;
let targetSequence = 0;
let running = false;
let ready = false;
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
function close() {
  if (busy.value) return;
  generation++;
  stopWorker();
  before.value = after.value = null;
  meta.value = undefined;
  active.value = false;
  opening.value = false;
  dialog.value?.close();
}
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

async function open() {
  if (!canOpen.value) return;
  const target = viewer.fineTuneTarget();
  if (!target) return;
  close();
  error.value = '';
  sourceId = target.id;
  const roi = viewer.roiSelIndex();
  const total = viewer.activeRec?.maskRois?.length ?? 0;
  roiLabel.value = roi >= 0 ? `局部修复 · ${String(roi + 1).padStart(2, '0')}/${String(total).padStart(2, '0')}` : '局部修复';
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
    const sample = await openFineTune(target);
    if (ticket !== generation) return;
    meta.value = sample.meta;
    brightnessRange.value = Math.min(sample.meta.upper, sample.meta.brightness_step);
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

async function publish(undo = false) {
  const revision = active.value ? meta.value : latest.value?.revision;
  if (!revision?.token || busy.value || (!undo && (invalid.value || rendering.value || !changed.value))) return;
  const id = active.value ? sourceId : latest.value!.id;
  busy.value = true;
  error.value = '';
  try {
    const result = await writeFineTune(revision.token, undo ? undefined : { ...params });
    latest.value = { id, revision: result };
    refreshing.value = true;
    let displayed = false;
    try { displayed = await viewer.refreshFineTunedPan(id, result); }
    catch { /* The committed revision can be refreshed from the Viewer later. */ }
    viewer.showToast(displayed ? (undo ? '已撤销微调' : '微调已应用')
      : (undo ? '已撤销微调，请刷新 Viewer 影像' : '微调已应用，请刷新 Viewer 影像'));
    busy.value = false;
    close();
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err);
    if (!active.value) viewer.showErr(error.value);
  } finally {
    busy.value = refreshing.value = false;
  }
}
onBeforeUnmount(() => { generation++; stopWorker(); });
</script>

<template>
  <div class="fine-entry">
    <button v-if="canUndo" type="button" class="outbtn" :disabled="busy" @click="publish(true)">撤销微调</button>
    <button type="button" class="outbtn" :disabled="!canOpen || busy" data-e2e="fine-tune"
      :title="canOpen ? '选中局部 ROI，或将修复区域置于视野中央' : checking ? '正在核对超分结果' : viewer.drawMode ? '请先退出掩码绘制' : '仅已核验的局部超分产物可微调'"
      @click="open">超分结果微调</button>
  </div>
  <Teleport to="body">
    <dialog v-if="active" ref="dialog" class="fine-dialog" aria-labelledby="fine-title"
      @cancel.prevent="close" @keydown.stop>
      <header class="fine-head">
        <h2 id="fine-title">超分结果微调</h2><span>{{ roiLabel }}</span>
        <button type="button" aria-label="关闭" :disabled="busy" @click="close">×</button>
      </header>
      <div v-if="opening" class="fine-wait" role="status">正在读取原生 DN 和修复掩码…</div>
      <template v-if="meta && !opening">
        <FineTuneComparison :width="meta.box[2]" :height="meta.box[3]" :before="before" :after="after" :contour="outline" />
        <fieldset class="fine-parameters" :disabled="busy" aria-label="微调参数">
          <div v-for="field in fields" :key="field.key" class="fine-param">
            <label :for="'fine-' + field.key">{{ field.label }}</label>
            <input :id="'fine-' + field.key" v-model.number="params[field.key]" type="range"
              :min="bound(field.key)[0]" :max="bound(field.key)[1]"
              :style="{ '--filled': 100 * (params[field.key] - bound(field.key)[0]) / (bound(field.key)[1] - bound(field.key)[0]) + '%' }">
            <label v-if="field.key === 'brightness'" class="fine-value">
              <input type="number" aria-label="亮度精确 DN" step="1" :min="-meta.upper" :max="meta.upper"
                :value="params.brightness" @change="setExact"><span>DN</span>
            </label>
            <output v-else class="fine-value" :for="'fine-' + field.key">{{ field.key === 'contrast' ? signed(params[field.key]) : params[field.key] }} %</output>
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
        <button type="button" :disabled="busy" @click="close">取消</button>
        <button type="button" class="fine-apply" :disabled="!meta || busy || rendering || invalid || !changed" @click="publish()">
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
.fine-head>span{color:#576c63;font-size:13px}
.fine-head button{margin-left:auto;background:transparent;border:0;color:#183f39;cursor:pointer;font-size:25px;line-height:1;padding:3px 7px}
.fine-wait{display:grid;place-items:center;min-height:240px;background:#edf3ef;border-radius:10px;color:#526961}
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
@media(prefers-reduced-motion:reduce){.fine-dialog{animation:none}.fine-footer .fine-apply,.fine-param input[type=range]::-webkit-slider-thumb{transition:none}}
</style>
