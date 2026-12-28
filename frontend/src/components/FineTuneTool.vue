<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { advancedCount, advancedValues, advancedLabel, checkQuality, previewEdges, type EdgeResult, checkFineTuneReference, fineTuneEligible, openFineTune, suggestFineTune, type FineTuneBlock, type FineTuneDraft, type FineTuneMeta, type FineTuneParams } from '../lib/fineTune';
import { paneRasterTransform } from '../lib/viewMath';
import {grayPixels} from '../lib/fineTuneDn';
import LocalRestoreTool from './LocalRestoreTool.vue';
import { restoreNote, type StagedBlock, type RestoreRegion } from '../lib/fineTune';
import ResidualBand from './ResidualBand.vue';
import LiveScore from './LiveScore.vue';
import { compactScore, scoreSummary as summarizeScores } from '../lib/liveScore';
import { completeScore, eligibleScore, shortlist } from '../lib/tuneRanking';
import QualityExport from './QualityExport.vue';
import type { Report } from '../lib/qualityReport';
import QualityCharts from './QualityCharts.vue';
import {labels,unionChanged,summary as qualitySummary,fmt,type Quality,type Line} from '../lib/blockQuality';
import { evidence, cacheEdge, useBlockReview, thumbnail, type ReviewRow } from '../lib/blockReview';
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
let initialBlock: FineTuneBlock | undefined;
const selectedBlockIndices = ref<number[]>([]);
const blockLimit = 16;
const review = useBlockReview();
const { rows, current, selected, session, focused, outlines, summary, estimating, loading, progress } = review;
const analysis=ref(false), border=ref(false),showLine=ref(true),drawing=ref(false);
const point=ref<{x:number;y:number}>();
const quality=shallowRef<Quality>();
const line=ref<Line>();
const scoreExpanded=ref(true);
const previousLine=ref<Line>();
function locateRisk(){
  if(previousLine.value){
    line.value=previousLine.value;
    previousLine.value=undefined;
  }else if(quality.value?.rating.risk){
    previousLine.value=line.value;
    line.value=quality.value.rating.risk.section;
    showLine.value=true;
    drawing.value=false;
  }
}
watch(quality,()=>{
  if(previousLine.value) line.value=previousLine.value;
  previousLine.value=undefined;
});
const metric=ref(0), warningsOnly=ref(false);
const recommendation=shallowRef<FineTuneParams>();
const ranked = ref(false);
const priorParams = shallowRef<FineTuneParams>();
const evaluated=computed(()=>rows.value.flatMap(r=>r.quality&&!r.pending?[r.quality]:[]));
const scoreSummary=computed(()=>summarizeScores(evaluated.value.map(q=>q.rating)));
const unionCount=computed(()=>unionChanged(evaluated.value));
const stretch=ref<[number,number]>();
const shown=computed(()=>{
  const q=quality.value;
  if(!q||!line.value)return;
  const [black,white]=stretch.value??[q.meta.black,q.meta.white];
  return {...q,line:line.value,meta:{...q.meta,black,white}};
});
const displayPair=computed(()=>{
  const q=quality.value;
  if(!analysis.value||!stretch.value||!q)return;
  return [q.raw,q.dn].map(d=>grayPixels(d,q.flags,stretch.value![0],stretch.value![1]));
});
function changeStretch(index:number,e:Event){
  const m=shown.value!.meta;
  const next:[number,number]=[m.black,m.white];
  const input=e.target as HTMLInputElement;
  next[index]=input.valueAsNumber;
  if(next[1]>next[0]&&next[0]>=0&&next[1]<=m.upper)stretch.value=next;
  else input.value=String(index?m.white:m.black);
}
watch(line,v=>{
  if(quality.value&&v) quality.value.line=v;
  if(previousLine.value&&v?.join()!==quality.value?.rating.risk?.section.join()) previousLine.value=undefined;
});
let overviewScroll=0;
function changeBlock(row?:ReviewRow){
  if(rendering.value||opening.value)return;
  if(current.value) back();
  else overviewScroll=dialog.value?.scrollTop??0;
  drawing.value=false;
  if(row) void inspect(row);
  void nextTick(()=>dialog.value?.scrollTo(0,row?0:overviewScroll));
}
const listing = computed(() => rows.value.length && !current.value);
const receipt=shallowRef<Report>();
const timestamp=()=>new Date().toLocaleString('sv-SE');
function snapshot(formal=false):Report {
  const m=meta.value??session.value!;
  const id=current.value?.id??'01';
  const entries=listing.value?rows.value.map(row=>{
    const skip=formal&&!row.selected;
    const coordinates=row.meta?.region.join(', ')??row.block.center.join(', ');
    const note=skip?'未写入':(row.quality?row.status:'未计算 · '+row.status)+(row.selected?' · 已选':' · 未选');
    return {id:row.id,recommended:row.recommended,q:skip?undefined:row.quality,note:(skip||!row.quality?note+' · '+coordinates+' px':note)+restoreNote(row.regions,row.local)};
  }):[{id,recommended:current.value?.recommended??recommendation.value,q:shown.value,note:'当前候选'+restoreNote(regions.value,edge.value?.reports[0]?.local)}];
  return {scope:listing.value?'整批':'单块'+id,time:timestamp(),image:m.image_name??viewer.activeRec?.name??'PAN',
    scene:m.scene_id,revision:m.revision,status:'预评估 · 未写入',entries};
}
const preview=computed(()=>analysis.value&&(meta.value||session.value)?snapshot():undefined);
function validatePreview(){
  const m=meta.value??session.value!;
  const candidates=listing.value?rows.value.flatMap(r=>r.quality&&r.candidate?[r.candidate]:[])
    :edge.value?[edge.value.candidate]:[];
  return checkQuality(m.token,m.revision,candidates);
}
function finishReport(report:Report|undefined,ok:boolean){
  if(!report)return;
  const rev=latest.value?.revision;
  report.time=timestamp();
  if(ok&&rev?.version&&rev.revision!==report.revision){
    report.status='正式 · 写入已核验';
    report.commit='发布版本 '+rev.revision+' · 提交 '+rev.version;
    for(const entry of report.entries) if(!entry.note.startsWith('未写入')) entry.note='已写入 · '+entry.note;
  }else report.status=ok?'无新写入':viewer.fineTunePublication.error.includes('已从独立备份恢复')?'校验失败 · 已回滚':'提交失败 · 未核验';
  receipt.value=report;
}
watch(latest,(value,old)=>{
  const r=receipt.value;
  if(r?.commit&&r.scene===value?.revision.scene_id&&old?.revision.version&&r.commit.endsWith(old.revision.version)){
    receipt.value={...r,status:value.revision.revision===r.revision||!value.revision.version?'已撤销':'版本已变更 · 历史记录'};
  }
});
watch(()=>viewer.activeRec?.id,()=>{receipt.value=undefined});
watch(()=>viewer.activeRec?.srcRev,revision=>{
  const r=receipt.value;
  if(!busy.value&&revision&&r?.status.startsWith('正式')&&!r.commit?.includes(revision))
    receipt.value={...r,status:'版本已变更 · 历史记录'};
});
const confirming = ref(false);
const adding = ref(false);
function prioritizeVisible(event: Event) {
  const list = event.currentTarget as HTMLElement;
  const height = list.querySelector('.review-row')?.clientHeight;
  if (height) review.firstVisible = Math.floor(list.scrollTop / height);
}
function addRectangle() {
  viewer.enterDraw();
  if (!viewer.drawMode) return;
  viewer.setDrawTool('rect');
  adding.value = true;
  dialog.value?.close();
}
function finishAdding() {
  if (!adding.value) return;
  adding.value = false;
  viewer.exitDraw();
  dialog.value?.showModal();
  const key = (block: FineTuneBlock) => block.polygon.map(p => p.join(',')).sort().join(';');
  const known = new Set(availableBlocks.value.map(key));
  const added = compressionSelection.value?.blocks?.filter(b => b.polygon.length === 4 && !known.has(key(b))) ?? [];
  if (added.length) {
    availableBlocks.value = [...availableBlocks.value, ...added];
    review.append(added.slice(0, blockLimit - rows.value.length));
  }
}
watch(() => viewer.drawMode, drawing => { if (!drawing && adding.value) finishAdding(); });
const onCanvas = ref(false);
const overlay = computed(() => {
  if (!onCanvas.value) return;
  const canvas = document.querySelector('.draw-canvas')?.getBoundingClientRect();
  const pane = viewer.panes.find(p => p.active);
  const rec = pane?.rec;
  if (!canvas || !pane || !rec?.thumb) return;
  const { rect } = pane;
  const t = paneRasterTransform(pane.view, rec.thumb.width, rec.thumb.height, rec.W, rec.H, rect, devicePixelRatio);
  return {
    style: { left: canvas.left + rect.x + 'px', top: canvas.top + rect.y + 'px', width: rect.w + 'px', height: rect.h + 'px' },
    patches: rows.value.filter(r => r.meta?.rectangle && r.before).map(row => {
      const [x,y,w,h] = row.meta!.region;
      const [ox,oy,bw,bh] = row.meta!.box;
      return { row, style: { left: t.ox + x*t.x + 'px', top: t.oy + y*t.y + 'px',
        width: w*t.x + 'px', height: h*t.y + 'px' },
        image: { width: 100*bw/w + '%', height: 100*bh/h + '%', left: 100*(ox-x)/w + '%', top: 100*(oy-y)/h + '%' } };
    }),
  };
});
function returnToList(id?: string) {
  onCanvas.value = false;
  if (id) {
    focused.value = id;
    void nextTick(() => dialog.value?.querySelector('.review-row.focused')?.scrollIntoView({ block: 'nearest' }));
  }
}
const conflict = computed(() => selected.value.some((row, i) => {
  const [x, y, w, h] = row.meta!.region;
  return selected.value.slice(i + 1).some(other => {
    const [a, b, width, height] = other.meta!.region;
    return x < a + width && a < x + w && y < b + height && b < y + h;
  });
}));
const canUndo = computed(() => !props.compressionBlock && (eligible.value || latest.value?.revision.revision === viewer.activeRec?.srcRev) && !!viewer.activeRec?.thumb && !viewer.drawMode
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
const smoothing = ref(false);
const comparison = ref<InstanceType<typeof FineTuneComparison>>();
const smoothView = shallowRef<ReturnType<InstanceType<typeof FineTuneComparison>['snapshotView']>>();
const restoring = ref(false);
const regions = shallowRef<RestoreRegion[]>([]);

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
const advancedOpen = ref(false);
const advanced = computed(() => props.compressionBlock && advancedCount(params) > 0);
const needsPatch = computed(() => enabled.value || advanced.value || !!regions.value.length);
const extras = [
  { key: 'gamma', label: 'Gamma', min: .5, max: 2, step: .01, initial: 1,
    hint: '调整暗部、中间调与亮部之间的灰度关系，尽量保持当前亮度中位数。1.00 为默认值。' },
  { key: 'midTexture', label: '中频纹理', min: -100, max: 100, step: 1, initial: 0,
    hint: '调整波纹、轮廓及中等尺度的结构细节。负值减弱纹理，正值增强纹理。' },
  { key: 'denoise', label: '噪声抑制', min: 0, max: 100, step: 1, initial: 0,
    hint: '减少局部颗粒噪声，尽量保留地物边缘和亮点。强度过高可能损失细节。' },
] as const;
type Extra = typeof extras[number];
function exactText(f: Extra) {
  const v = params[f.key] ?? f.initial;
  return f.key === 'gamma' ? v.toFixed(2) : signed(v);
}
function commitExtra(f: Extra, e: Event) {
  const input = e.target as HTMLInputElement;
  const v = Number(input.value);
  if (input.value.trim() && Number.isFinite(v)) {
    params[f.key] = Number(Math.min(f.max, Math.max(f.min, v)).toFixed(f.step === 1 ? 0 : 2));
  }
  input.value = exactText(f);
}
function resetAdvanced() { Object.assign(params, { gamma: 1, midTexture: 0, denoise: 0 }); }
function reset() {
  delete params.sharpScale;
  Object.assign(params, { brightness: 0, sharpness: 0, contrast: 0 });
  if (props.compressionBlock) resetAdvanced();
}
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
  smoothing.value = restoring.value = false;
  regions.value = [];
  overviewScroll=0;
  warningsOnly.value=drawing.value=border.value=false;
  showLine.value=true;
  border.value=true;
  stretch.value=undefined;
  analysis.value=false;
  recommendation.value=undefined;
  priorParams.value=undefined;
  ranked.value=false;
  quality.value=line.value=point.value=undefined;
  generation++;
  review.clear();
  adding.value = false;
  onCanvas.value = false;
  confirming.value = false;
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

let rankSequence = 0;
async function rankOptions(seed: FineTuneParams, alternatives: FineTuneParams[], signal: AbortSignal, localOnly=false) {
  // Realignment opens a new worker. Its first render defines the baseline.
  if (rendering.value) {
    await new Promise<void>(resolve => {
      const stop = watch(rendering, pending => { if (!pending) finish(); });
      function finish() {
        stop();
        signal.removeEventListener('abort', finish);
        resolve();
      }
      signal.addEventListener('abort', finish);
    });
    signal.throwIfAborted();
    if (error.value) throw new Error(error.value);
  }
  const base = quality.value?.rating;
  const engine = worker;
  const session = meta.value;
  if (!base || !completeScore(base) || !engine || !session || rendering.value || invalid.value ||
      advanced.value || fade.value || regions.value.length || confirmMedium.value ||
      (props.compressionBlock && (selectedBlockIndices.value.length !== 1 || selectedBlockIndices.value[0] !== 0))) {
    if (localOnly) {
      tuneStatus.value = '无法完整评分，保留当前参数。';
      return;
    }
    tuneStatus.value += ' · 仅使用原算法建议，未进行完整评分比较';
    return seed;
  }
  const choices = shortlist(seed, alternatives, brightnessLimit.value);
  let rejected = 0, reason = '', evaluated = 0;
  let best: FineTuneParams | undefined;
  let high = base.after!;
  let first: number | undefined;
  for (const [index, candidate] of choices.entries()) {
    signal.throwIfAborted();
    tuneStatus.value = `评分寻优 ${index + 1}/${choices.length} · 当前最高 ${high} 分`;
    const edgePreview = enabled.value
      ? await previewEdges(session.token, candidate, [availableBlocks.value[0]], false, signal, availableBlocks.value)
      : undefined;
    signal.throwIfAborted();
    const report = edgePreview?.result.reports[0];
    if (edgePreview && (!report || report.invalid || report.failed || report.skipped || report.clipped)) continue;
    const sequence = ++rankSequence;
    const rating = await new Promise<Quality['rating'] | undefined>((resolve, reject) => {
      function clean() {
        engine!.removeEventListener('message', receive);
        engine!.removeEventListener('error', fail);
        signal.removeEventListener('abort', fail);
      }
      function fail() { clean(); reject(new Error('候选评分中断')); }
      function receive({ data }: MessageEvent) {
        if (data.type !== 'rank' || data.sequence !== sequence) return;
        clean();
        resolve(data.rating);
      }
      engine.addEventListener('message', receive);
      engine.addEventListener('error', fail);
      signal.addEventListener('abort', fail);
      const patch = edgePreview?.patch;
      engine.postMessage({ type: 'rank', sequence, params: { ...candidate }, patch }, patch ? [patch.buffer] : []);
    });
    if (!rating) continue;
    evaluated++;
    if (candidate === seed && !localOnly) first = rating.after ?? undefined;
    if (eligibleScore(base, rating) && rating.after! > high) {
      high = rating.after!;
      best = candidate;
    } else if (rating.after != null && rating.after > Math.max(high, rejected, base.before!)) {
      rejected = rating.after;
      reason = rating.warnings[0] || (completeScore(rating) ? '纹理或高频细节下降超过 3 分' : '仅部分评分');
    }
    if (high === 100) break;
  }
  tuneStatus.value = best
    ? `调参前 ${base.after} 分 · ${first == null ? '' : '首次建议 '+first+' 分 · '}已评估 ${evaluated} 组，最高合格分 ${high}`
    : `已评估 ${evaluated} 组，未找到合格改善，保留当前参数。`;
  if (rejected > high) tuneStatus.value += ` · ${rejected} 分未采用（${reason}）`;
  ranked.value = !!best;
  return best;
}

async function autoTune() {
  if (!meta.value?.token || !tuneAvailable.value || busy.value || tuning.value) return;
  const request = new AbortController();
  tuneRequest = request;
  tuning.value = true;
  error.value = '';
  tuneStatus.value = '正在分析当前修复区域…';
  try {
    const searchScales = !!meta.value.multiScale && !advanced.value && !regions.value.length &&
      !fade.value && !confirmMedium.value && selectedBlockIndices.value.length <= 1;
    const result = await suggestFineTune(meta.value.token, { ...params }, request.signal,
      props.compressionBlock ? { smart: !!enabled.value, block: initialBlock, neighbors: availableBlocks.value.slice(1) } : undefined,
      searchScales);
    if (request.signal.aborted) return;
    if (props.compressionBlock) {
      tuneStatus.value = result.message ?? '已根据周边影像完成分析';
      if (!result.improved) { tuning.value = false; return; }
      const size = Math.abs(result.recommended.brightness);
      if (size > meta.value.upper) throw new Error('建议亮度超出影像位深范围，请重新调参');
      if (result.aligned) {
        // Single-block writes are bound to the polygon of the open session.
        const sample = await openFineTune({ id: sourceId, scene_id: meta.value.scene_id,
          revision: meta.value.revision, compression_block: true, ...result.aligned }, undefined, request.signal);
        if (request.signal.aborted) return;
        if (sample.meta.revision !== meta.value.revision) throw new Error('影像已变化，请重新打开压缩块');
        stopWorker();
        opening.value = true;
        availableBlocks.value = [result.aligned, ...availableBlocks.value.slice(1)];
        quality.value = line.value = point.value = undefined;
        before.value = after.value = null;
        changed.value = 0;
        confirmMedium.value = fade.value = false;
        await loadDetail(++generation, async () => sample);
        if (request.signal.aborted || error.value) { tuning.value = false; return; }
      }
      const step = size <= 150 ? 50 : 100;
      if (size > sliderLimit.value) sliderLimit.value = Math.ceil(size / step) * step;
    } else if (result.improved) {
      const brightness = Math.max(-brightnessLimit.value, Math.min(brightnessLimit.value, result.recommended.brightness));
      tuneStatus.value = brightness === result.recommended.brightness
        ? `已填入建议 · ${result.windows} 个样窗，可继续调整`
        : `亮度建议超出 ±${brightnessLimit.value} DN，已按边界填入，请核对预览。`;
      if (brightness !== result.recommended.brightness && !(quality.value && completeScore(quality.value.rating))) {
        result.recommended = { ...result.recommended, brightness };
      }
    } else if (!result.alternatives?.length) {
      tuneStatus.value = '未找到稳定改善的参数，保留当前值。';
      tuning.value = false;
      return;
    }
    ranked.value = false;
    recommendation.value = priorParams.value = undefined;
    const alternatives = result.alternatives ?? [];
    const chosen = await rankOptions(result.improved ? result.recommended : alternatives[0],
      result.improved ? alternatives : alternatives.slice(1), request.signal, !result.improved);
    if (request.signal.aborted) return;
    if (!chosen) { tuning.value = false; return; }
    priorParams.value = { sharpScale: 3, ...params };
    if (meta.value.multiScale) {
      chosen.sharpScale ??= 3;
      if (chosen.sharpness) tuneStatus.value += ` · ${chosen.sharpScale}×${chosen.sharpScale}`;
    }
    recommendation.value = props.compressionBlock ? { ...chosen, ...advancedValues(params) } : chosen;
    if (advanced.value) tuneStatus.value += ' 已保留手动高级调整。';
    showSuggestion(recommendation.value);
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
  if (!regions.value.length && !advanced.value && (!enabled.value || !fields.some(f => params[f.key]))) {
    running = true;
    worker.postMessage(message);
    return;
  }
  if (current.value?.edge) {
    const cached = current.value.edge;
    edge.value = cached.result;
    running = true;
    worker.postMessage({ ...message, patch: cached.patch, clipped: cached.result.reports[0]?.clipped, fade: fade.value });
    return;
  }
  clearTimeout(edgeTimer);
  edgeTimer = setTimeout(async () => {
    const request = edgeRequest = new AbortController();
    const blocks = current.value ? [current.value.block] : selectedBlockIndices.value.map(i => availableBlocks.value[i]);
    try {
      const { result, patch } = await previewEdges(meta.value!.token, { ...message.params, ...(regions.value.length?{regions:regions.value}:{}) }, blocks,
        confirmMedium.value, request.signal, current.value ? rows.value.map(r => r.block) : availableBlocks.value, current.value?.block, !!enabled.value);
      if (request.signal.aborted || sequence !== targetSequence) return;
      edge.value = result;
      if (current.value) current.value.edge = cacheEdge({ result, patch });
      running = true;
      worker!.postMessage({ ...message, patch, clipped: result.reports[0]?.clipped, fade: fade.value }, current.value?.edge ? [] : [patch.buffer]);
    } catch (err) {
      if (request.signal.aborted) return;
      error.value = err instanceof Error ? err.message : String(err);
      rendering.value = false;
      changed.value = 0;
      after.value = before.value;
    }
  }, advanced.value ? 42 : 160);
}
watch(fade, () => {
  // Pending requests read the latest switch state when the patch arrives.
  if (!edge.value) return;
  targetSequence++;
  rendering.value = true;
  sendLatest();
});
watch(needsPatch, on => {
  if (on && selectedBlockIndices.value[0] !== 0) {
    selectedBlockIndices.value = [0, ...selectedBlockIndices.value.filter(i => i !== 0)].slice(0, blockLimit);
  }
});
watch([params, selectedBlockIndices, smart], () => { if (!opening.value) confirmMedium.value = false; });
function invalidateRow() {
  const row = current.value;
  if (!row || opening.value) return;
  row.edge = undefined;
  row.quality=undefined;
  row.candidate = undefined;
  row.params = { ...params };
  row.regions = regions.value;
  row.local = undefined;
  row.smart = smart.value;
  row.confirm = confirmMedium.value;
  row.manual = true;
  row.status = '已手动调整';
  row.message = '';
  row.valid = false;
}
watch([params, selectedBlockIndices, smart, confirmMedium, regions], () => {
  // Clear the row cache before sendLatest can reuse its patch, even on the first edit.
  invalidateRow();
  quality.value=undefined;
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

let editing: StagedBlock | undefined;
function stage() {
  const sample = meta.value;
  const block = availableBlocks.value[0];
  if (!sample || !block || !viewer.activeRec?.sceneId || (needsPatch.value && !edge.value)) return;
  const issue = viewer.stageBlock({
    scene_id: viewer.activeRec.sceneId, revision: sample.revision, region: sample.region,
    block, neighbors: availableBlocks.value, params: { ...params },
    regions: regions.value.map(r => ({ ...r })), smart: !!enabled.value, confirm: confirmMedium.value,
  }, editing);
  if (issue) error.value = issue;
  else close();
}

watch(() => viewer.requestedBlock, entry => {
  if (!props.compressionBlock || !entry) return;
  viewer.requestedBlock = undefined;
  if (active.value || busy.value || !viewer.activeBlocks.includes(entry)) return;
  const [x,y,w,h] = entry.region;
  viewer.locatePixel(x + w / 2, y + h / 2);
  void open(undefined, entry);
});

async function open(draft?: FineTuneDraft, saved?: StagedBlock) {
  if (!saved && (draft ? !viewer.canPreviewFineTuneDraft(draft) : !canOpen.value)) return;
  const selection = saved ? {
    id: viewer.activeRec!.id, scene_id: saved.scene_id, revision: saved.revision,
    compression_block: true as const, ...saved.block,
  } : draft ? {
    id: viewer.activeRec!.id, scene_id: draft.scene_id, revision: draft.revision, ...draft.region,
  } : target.value;
  if (!selection) return;
  close();
  editing = saved;
  availableBlocks.value = saved?.neighbors ?? compressionSelection.value?.blocks ?? [];
  initialBlock = availableBlocks.value[0];
  sliderLimit.value = MAX_BRIGHTNESS_DN;
  selectedBlockIndices.value = availableBlocks.value.length ? [0] : [];
  error.value = '';
  sourceId = selection.id;
  scopedToRoi.value = !!selection.polygon;
  advancedOpen.value = false;
  reset();
  if (saved) {
    Object.assign(params, saved.params);
    sliderLimit.value = Math.max(MAX_BRIGHTNESS_DN, Math.abs(params.brightness));
    regions.value = saved.regions.map(r => ({ ...r }));
    smart.value = saved.smart;
    confirmMedium.value = saved.confirm;
    advancedOpen.value = !!advancedCount(params);
  }
  boundaryBefore.value = boundaryAfter.value = null;
  changed.value = 0;
  invalid.value = false;
  outline.value = '';
  const ticket = ++generation;
  active.value = opening.value = true;
  await nextTick();
  if (ticket !== generation) return;
  dialog.value?.showModal();
  if (!saved && availableBlocks.value.length > 1 && availableBlocks.value.every(b => b.polygon.length === 4)) {
    opening.value = false;
    review.start(selection, availableBlocks.value.slice(0, blockLimit));
    return;
  }
  await loadDetail(ticket, () => openFineTune(selection), draft);
}

async function inspect(row: ReviewRow) {
  if (row.pending || busy.value || !row.before) return;
  quality.value=undefined;
  stretch.value=undefined;
  line.value=row.quality?.line;
  point.value=undefined;
  focused.value = row.id;
  const [x, y, w, h] = row.meta!.region;
  viewer.locatePixel(x + w / 2, y + h / 2);
  current.value = row;
  opening.value = true;
  boundaryBefore.value = boundaryAfter.value = null;
  invalid.value = false;
  error.value = '';
  regions.value = row.regions ?? [];
  smart.value = row.smart;
  row.valid = false;
  rendering.value = false;
  confirmMedium.value = row.confirm;
  sliderLimit.value = Math.max(60, Math.ceil(Math.abs(row.params.brightness) / 50) * 50);
  Object.assign(params, { sharpScale: 3 }, row.params, advancedValues(row.params));
  await loadDetail(++generation, () => review.read(row));
}

function back() {
  if (busy.value || rendering.value || opening.value || fade.value) return;
  if (current.value && (invalid.value || error.value)) {
    current.value.quality=undefined;
    current.value.message = error.value || '当前参数会生成 NoData';
    current.value.status = '调参失败';
    current.value.valid = false;
  }
  generation++;
  stopWorker();
  current.value = undefined;
  before.value = after.value = null;
  meta.value = undefined;
  invalid.value = false;
  error.value = '';
}

async function restore() {
  const row = current.value!;
  if (!row.recommended) return;
  smart.value = row.recommendedSmart ?? row.smart;
  Object.assign(params, { sharpScale: 3 }, row.recommended, advancedValues(row.recommended));
  confirmMedium.value = false;
  await nextTick();
  row.manual = false;
  row.status = row.recommendedStatus ?? '建议复核';
}

async function applyReview(undo = false) {
  if (!session.value || busy.value || loading.value || (!undo && (!selected.value.length || conflict.value
    || selected.value.some(r => !r.valid)))) return;
  const blocks = selected.value.map(r => ({
    ...r.block, block_id: r.id, ...r.params, ...(r.regions?.length?{regions:r.regions}:{}), edge_compensation: r.smart, candidate: r.candidate,
  }));
  confirming.value = false;
  error.value = '';
  const report=undo?undefined:snapshot(true);
  const ok = undo ? await viewer.publishFineTune(sourceId, session.value.token)
    : await viewer.publishFineTune(sourceId, session.value.token, undefined, blocks);
  finishReport(report,ok);
  if (ok) {
    if(undo&&receipt.value?.commit?.endsWith(session.value.version??'!')) receipt.value={...receipt.value,status:'已撤销'};
    close();
  }
  else {
    error.value = viewer.fineTunePublication.error;
    // A server-side eviction must be recoverable by reopening the affected row.
    for (const row of selected.value) row.edge = undefined;
  }
}

async function loadDetail(ticket: number, load: () => ReturnType<typeof openFineTune>, draft?: FineTuneDraft) {
  try {
    const sample = await load();
    if (ticket !== generation) return;
    if (draft && sample.meta.revision !== draft.revision) {
      throw new Error('微调草稿与当前 PAN 版本不一致，请重新生成草稿');
    }
    const maxBrightness = Math.min(MAX_BRIGHTNESS_DN, sample.meta.upper);
    if (draft && Math.abs(draft.params.brightness) > maxBrightness) {
      throw new Error(`微调草稿的亮度超出 ±${maxBrightness} DN，请重新生成草稿`);
    }
    meta.value = sample.meta;
    if (!current.value && !tuning.value) void checkReference(sample.meta.token);
    if (draft) {
      Object.assign(params, draft.params);
    }
    rendering.value = true;
    worker = new Worker(new URL('../lib/fineTune.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = ({ data }) => {
      if (data.type === 'rank') return;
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
        if(data.quality){
          const q=evidence(data.quality,edge.value,confirmMedium.value);
          q.line=line.value??q.line;
          line.value=q.line;
          quality.value=q;
          if(current.value) current.value.quality=data.invalid?undefined:q;
        }
        exterior.value = data.exterior;
        boundaryAfter.value = data.boundaryAfter;
        invalid.value = data.invalid || !!edge.value?.reports.some(r => r.invalid);
        changed.value = edge.value?.changed ?? data.changed;
        const row = current.value;
        if (row && !fade.value) {
          row.after = thumbnail(sample.meta, data.after);
          row.valid = !invalid.value && changed.value > 0;
          row.candidate = edge.value?.candidate;
          row.local = edge.value?.reports[0]?.local;
        }
        rendering.value = false;
      } else sendLatest();
    };
    worker.onerror = () => {
      error.value = '无法生成原生 DN 微调预览';
      opening.value = rendering.value = false;
      changed.value = 0;
      stopWorker();
    };
    const neighbors=props.compressionBlock?JSON.parse(JSON.stringify((current.value ? rows.value.map(r => r.block) : availableBlocks.value).filter(b=>
      JSON.stringify(b.polygon)!==JSON.stringify((current.value?.block??availableBlocks.value[0])?.polygon)))):[];
    worker.postMessage({ type: 'open', ...sample, neighbors }, current.value ? [] : [sample.pixels.buffer]);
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
  if (!undo && needsPatch.value && (!edge.value || applySelected !== (selectedBlockIndices.value.length > 1))) return;
  const payload = edge.value ? { ...params, ...(regions.value.length?{regions:regions.value}:{}), edge_compensation: !!enabled.value, candidate: edge.value.candidate } : { ...params };
  const report=props.compressionBlock&&!undo?snapshot(true):undefined;
  if(report&&blocks) {
    report.scope='已选范围';
    report.entries=selectedBlockIndices.value.map(i=>i===0?report.entries[0]:{id:String(i+1),note:'未计算'});
  }
  const applied = blocks
    ? await viewer.publishFineTune(id, revision.token, payload, blocks)
    : await viewer.publishFineTune(id, revision.token, undo ? undefined : payload);
  finishReport(report,applied);
  if(applied&&undo&&receipt.value?.commit?.endsWith(revision.version??'!')) receipt.value={...receipt.value,status:'已撤销'};
  if (ticket !== generation) return;
  if (applied) close();
  else {
    error.value = viewer.fineTunePublication.error;
    if (!active.value) viewer.showErr(error.value);
  }
}
onBeforeUnmount(() => { review.clear(); generation++; stopAutoTune(); stopWorker(); });
</script>

<template>
  <div class="fine-entry">
    <QualityExport v-if="receipt&&!active && receipt.scene===viewer.activeRec?.sceneId" :report="receipt" receipt/>
    <button v-if="canUndo" type="button" class="outbtn" :disabled="busy" @click="publish(true)">撤销微调</button>
    <span v-if="!compressionBlock && !active && viewer.fineTunePublication.error" role="alert">{{ viewer.fineTunePublication.error }}</span>
    <RestoreRepairButton v-if="!compressionBlock" />
    <button type="button" class="outbtn" :class="{ 'compression-ready': compressionBlock && canOpen && !busy }"
      :disabled="!canOpen || busy" :data-e2e="compressionBlock ? 'compression-block-repair' : 'fine-tune'"
      :title="compressionBlock ? (compressionSelection?.reason ?? '微调视野内离中心最近的掩码')
        : viewer.drawMode ? '请先退出掩码绘制' : checking ? '正在核对超分结果' : canOpen ? '打开原超分掩码范围进行微调' : '仅已核验的局部超分产物可微调'"
      @click="adding ? finishAdding() : open()">{{ adding ? '返回批量复核' : title }}</button>
  </div>
  <LocalRestoreTool v-if="restoring && meta" :target="{id:sourceId,scene_id:meta.scene_id,center:[0,0]}"
    :joint="{meta, regions, params:{...params,edge_compensation:!!enabled,confirm:confirmMedium,block:current?.block,neighbors:current?rows.map(r=>r.block):availableBlocks}}"
    @accept="regions=$event" @close="restoring=false"/>
  <ResidualBand v-if="smoothing && meta && quality?.rating.risk"
    :initial-view="smoothView"
    :target="{id: sourceId, scene_id: meta.scene_id, center:[0,0]}"
    :joint="{meta, risk:quality.rating.risk.box, params:{...params, candidate:edge?.candidate, edge_compensation:!!enabled}}"
    @close="smoothing=false" @saved="close"/>
  <Teleport to="body">
    <button v-if="adding" class="review-resume" @click="finishAdding">完成补选 · 返回批量复核</button>
    <dialog v-if="active" ref="dialog" class="fine-dialog" :class="{ mapping: onCanvas, reviewing: current, analysis, block: true }" :aria-labelledby="titleId"
      @cancel.prevent="confirming ? confirming = false : onCanvas ? returnToList() : close()" @keydown.stop>
      <div v-if="onCanvas" class="review-map">
        <div v-if="overlay" class="review-layer" :style="overlay.style">
          <button v-for="p in overlay.patches" :key="p.row.id" :style="p.style"
            :class="{ focused: p.row.id === focused }" @click="returnToList(p.row.id)">
            <span v-if="p.row.selected && p.row.valid"><img :src="p.row.after" :style="p.image" alt=""></span>
            <b>{{ p.row.id }}</b>
          </button>
        </div>
        <div class="review-map-tools">已选 {{ selected.length }} 块 · 局部灰度预览
          <button @click="returnToList()">返回列表</button></div>
      </div>
      <header v-if="analysis" class="qhead">
        <strong :id="titleId">修复质量分析</strong><small>预评估 · 未写入</small>
        <div v-if="rows.length" class="tabs">
          <button :class="{chosen:!listing}" :disabled="!listing||loading" @click="changeBlock(rows.find(r=>r.id===focused&&r.before)??rows.find(r=>r.before))">单块分析</button>
          <button :class="{chosen:listing}" :disabled="!!listing||rendering||opening" @click="changeBlock()">整批概览</button>
        </div>
        <button class="qreturn" @click="analysis=false;drawing=false;dialog?.scrollTo(0,0)">返回调参</button>
        <QualityExport v-if="compressionBlock && preview" :report="preview" :validate="validatePreview" :disabled="loading||opening||rendering||invalid||drawing||(!listing&&(!shown||!!error))"/>
      </header>
      <header v-else v-show="!onCanvas" class="fine-head">
        <h2 :id="titleId">{{ title }}</h2>
        <small class="status-chip">预览 · 未写入</small>
        <button v-if="compressionBlock && meta?.rectangle && !listing" class="outline-toggle local-open"
          :disabled="busy||opening||tuning||rendering||fade||(!current && selectedBlockIndices.length>1)" @click="restoring=true">局部还原 {{regions.length||''}}</button>
        <select v-if="current" aria-label="切换压缩块" :value="current.id" :disabled="rendering||opening||loading||fade" @change="changeBlock(rows.find(r=>r.id===($event.target as HTMLSelectElement).value))">
          <option v-for="r in rows" :key="r.id" :value="r.id" :disabled="!r.before">压缩块 {{r.id}}</option>
        </select>
        <button v-if="meta" class="outline-toggle" :aria-pressed="border" @click="border=!border">⛶ 选区轮廓</button>
        <span v-if="listing" class="review-title">批量复核 · {{ rows.length }} 块</span>
        <button v-if="meta||listing" class="qenter" :disabled="busy||opening||fade||tuning||confirming" @click="analysis=true;dialog?.scrollTo(0,0)">质量分析</button>
        <button type="button" aria-label="关闭" :disabled="busy || confirming" @click="close">×</button>
      </header>
      <section v-if="analysis && listing">
        <div class="qtools">参与 {{evaluated.length}} / {{rows.length}} · 已选 {{selected.length}} · 已写入 0 · 待复核 {{rows.filter(r=>r.quality?.warnings.length||r.status==='建议复核').length}} · {{scoreSummary}}
          <select v-model="metric"><option v-for="(label,i) in labels" :value="i" :key="i">{{label}}</option></select>
          <label><input v-model="warningsOnly" type="checkbox">仅复核项</label>
        </div>
        <p>{{qualitySummary(evaluated,metric)}} · 去重修改 {{unionCount}} px · {{loading?progress:'未计算项请返回调参或逐块查看'}}</p>
        <div v-for="r in rows" v-show="!warningsOnly||r.quality?.warnings.length||r.status!=='推荐应用'" :key="r.id" class="qrow">
          <b>{{r.id}}{{r.selected?' ✓':''}}</b><img :src="r.before"><img :src="r.after">
          <div v-if="r.quality&&!r.pending">{{Number.isFinite(r.quality.metrics[metric].rate)?fmt(r.quality.metrics[metric].rate)+' %':'—'}}
            <progress v-if="Number.isFinite(r.quality.metrics[metric].rate)" :value="Math.abs(r.quality.metrics[metric].rate)" max="100" :style="{accentColor:r.quality.metrics[metric].rate<0?'#c65a2d':'#09644f'}"/>
          </div><span v-else>{{r.pending?'更新中':'未计算'}}</span>
          <div>{{r.status}} · {{r.pending?'更新中':compactScore(r.quality?.rating)}}<div class="fine-error">{{r.quality?.warnings[0]}}</div></div>
          <button :disabled="loading||!r.before" @click="changeBlock(r)">查看</button>
        </div>
      </section>
      <section v-if="rows.length" v-show="listing && !onCanvas && !analysis" class="review">
        <div class="review-tools" :inert="confirming">
          <button :disabled="loading || busy" @click="review.select('all')">全选可应用</button>
          <button :disabled="busy" @click="review.select('none')">取消全选</button>
          <button :disabled="loading || busy" @click="review.select('recommended')">仅选推荐</button>
          <button :disabled="busy || loading" @click="onCanvas = true">画布复核</button>
          <button :disabled="busy || loading || rows.length >= blockLimit" @click="addRectangle">补选矩形</button>
          <label><input v-model="outlines" type="checkbox">选区轮廓</label>
          <span role="status">{{ loading ? (estimating ? '正在智能调参 ' : '正在读取预览 ') + progress : summary }}</span>
        </div>
        <div class="review-scroll" :inert="confirming" @scroll="prioritizeVisible">
          <div class="review-grid review-columns"><span>选择</span><span>编号</span><span>修复前</span><span>修复预览</span>
            <span v-for="f in fields" :key="f.key">{{ f.label }}</span><span>状态</span>
          </div>
          <div v-for="r in rows" :key="r.id" class="review-grid review-row"
            :class="{ focused: focused === r.id, outlined: outlines }" @click="focused = r.id; if (!($event.target as Element).closest('button,input') && !loading) inspect(r)">
            <input v-model="r.selected" type="checkbox" :aria-label="'应用块 ' + r.id" :disabled="busy || r.pending || (!r.valid && !r.selected)">
            <button class="review-id" :disabled="r.pending || !r.before || busy" @click="inspect(r)">{{ r.id }}</button>
            <button v-for="(src,i) in [r.before,r.after]" :key="i" class="review-image" :disabled="r.pending || !r.before || busy"
              :aria-label="'查看块 ' + r.id + (i ? ' 修复预览' : ' 修复前')" @click="inspect(r)">
              <img v-if="src" :key="src" :src="src" alt="">
              <svg v-if="r.contour" :viewBox="r.viewBox"><path :d="r.contour" vector-effect="non-scaling-stroke"/></svg>
            </button>
            <span v-for="f in fields" :key="f.key">{{ r.manual || r.recommended ? signed(r.params[f.key]) : '—' }}</span>
            <div :title="[r.message, advancedCount(r.params) ? advancedLabel(r.params) : ''].filter(Boolean).join(' · ')">
              <span :key="r.status" class="review-status" :class="{ good:r.status === '推荐应用', warn:r.status === '建议复核',
                bad:['参考不足','调参失败'].includes(r.status), pending:r.pending }">{{ r.status }}{{ advancedCount(r.params) ? ' · 高级' : '' }}</span>
              <button class="row-score" :class="{risk:!!r.quality?.rating.warnings.length}" :title="r.quality?.rating.warnings.join(' · ')||r.quality?.rating.reason" :disabled="r.pending||busy||!r.before" @click="inspect(r)">{{r.pending?'更新中':compactScore(r.quality?.rating)}}{{!r.pending&&r.quality?.rating.warnings.length?' ⚠':''}}</button>
              <button v-if="r.status !== '等待调参'" :disabled="loading || busy" @click="review.estimate(r)">重新估参</button>
            </div>
          </div>
        </div>
        <p v-if="availableBlocks.length > blockLimit" class="fine-error">本次仅显示距视野中心最近的 16 块，请移动视野分批处理。</p>
        <p v-if="conflict" class="fine-error">选中块存在重叠，请检查选区并分批应用。</p>
        <footer class="fine-footer" :inert="confirming">
          <strong>已选 {{ selected.length }} / {{ rows.length }} 块</strong>
          <button v-if="session?.undo_available" :disabled="loading || busy" @click="applyReview(true)">撤销微调</button>
          <button v-if="estimating" @click="review.cancel">取消调参</button>
          <button v-else class="fine-auto" data-e2e="fine-auto-tune" :disabled="loading || busy" @click="review.estimate()">一键智能调参</button>
          <button :disabled="busy" @click="close">取消</button>
          <button class="fine-apply" :disabled="busy || loading || conflict || !selected.length || selected.some(r => !r.valid)"
            @click="confirming = true">{{ busy ? '正在写入…' : '应用已选 ' + selected.length + ' 块' }}</button>
        </footer>
        <div v-if="confirming" class="review-shade" @click.self="confirming = false">
          <div role="alertdialog" aria-label="确认写入" class="review-confirm">
            <h3>确认应用 {{ selected.length }} 块修复？</h3>
            <p>块 {{ selected.map(r => r.id).join('、') }} 将按各自参数写入 PAN，可整批撤销。</p>
            <footer class="fine-footer"><button @click="confirming = false">返回复核</button>
              <button class="fine-apply" @click="applyReview()">确认写入</button></footer>
          </div>
        </div>
      </section>
      <div v-if="opening" class="fine-wait" role="status">正在读取原生 DN 和修复掩码…</div>
      <template v-if="meta && !opening">
        <div v-if="analysis" class="qtools">
          <select v-if="current" :value="current.id" :disabled="rendering||loading" @change="changeBlock(rows.find(r=>r.id===($event.target as HTMLSelectElement).value))">
            <option v-for="r in rows" :key="r.id" :value="r.id" :disabled="!r.before">压缩块 {{r.id}}</option>
          </select><b v-else>{{ compressionBlock ? '压缩块 01' : '超分微调区域' }}</b>
          {{meta.region[2]}} × {{meta.region[3]}} px · PAN · {{rendering?'更新中':quality?.reference?'同源参考':'参考不足'}}
          <button style="margin-left:auto" :class="{chosen:border}" @click="border=!border">选区轮廓</button>
          <button :class="{chosen:showLine}" @click="showLine=!showLine;drawing=false">↕ 剖面线</button>
          <button v-if="shown?.peak" title="将剖面移至跳变最强的分段" @click="line=shown.peak.section;showLine=true;drawing=false">定位残余</button>
          <button :class="{chosen:drawing}" @click="showLine=true;drawing=!drawing">{{drawing?'点击两点或拖动':'自由绘制'}}</button>
        </div>
        <p v-else-if="compressionBlock" class="fine-scope block-scope" role="status">
          当前预览整块掩码（{{ meta.region[2] }} × {{ meta.region[3] }} 原图像素），{{ fade ? '框外补偿仅供预览，关闭后才能应用框内修复。' : '仅修复掩码内的有效像素。' }}
        </p>
        <p v-else-if="scopedToRoi" class="fine-scope" role="status">
          本次仅应用于选中 ROI 内的原修复掩码像元。
        </p>
        <p v-else-if="meta.mask_complete === false" class="fine-scope" role="status">
          局部微调 · 原掩码范围过大或存在远处分区。本次仅调整当前窗口（{{meta.region[2]}} × {{meta.region[3]}}）内的 {{meta.count.toLocaleString()}} 个有效掩码像元。
        </p>
        <p v-else-if="meta.mask_complete" class="fine-scope" role="status">
          已覆盖完整超分掩码 · {{meta.region[2]}} × {{meta.region[3]}} 原图像素 · {{meta.count.toLocaleString()}} 个有效掩码像元
        </p>
        <FineTuneComparison ref="comparison" block :focus-box="previousLine?quality?.rating.risk?.box:undefined" v-model:line="line" v-model:drawing="drawing" :analysis="analysis" :point="point" :show-line="showLine" :border="border" :width="meta.box[2]" :height="meta.box[3]" :before="displayPair?.[0]??before" :after="displayPair?.[1]??highlighted" :contour="outline" />
        <LiveScore :key="current?.id??meta.revision" v-model:expanded="scoreExpanded"
          :smooth="!regions.length && !current && meta.rectangle && !invalid && !tuning && selectedBlockIndices.length <= 1"
          @smooth="smoothView=comparison?.snapshotView();smoothing=true"
          :score="quality?.rating" :pending="rendering" :located="!!previousLine" @locate="locateRisk"
          :unavailable="fade?'框外渐弱仅预览，关闭后评分':error?'候选不可用':''"/>
        <div v-if="analysis" class="qsliders">
          <label v-for="f in fields" :key="f.key">{{f.label}} <b>{{signed(params[f.key])}} {{f.unit}}</b>
            <input v-model.number="params[f.key]" type="range" :min="bound(f.key)[0]" :max="bound(f.key)[1]">
          </label>
          <button :disabled="!(current?.recommended??recommendation)" @click="current?restore():Object.assign(params,recommendation)">↺ 恢复推荐</button>
        </div>
        <fieldset v-show="!analysis" class="fine-parameters" :disabled="busy || tuning" aria-label="微调参数">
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
            <label v-if="meta.multiScale" class="scale-control" title="手动调整柔化和锐化的范围。单区域一键调参会自动比较通过验证的尺度。">
              作用尺度
              <select aria-label="柔化与锐化作用尺度" :value="params.sharpScale ?? 3"
                @change="params.sharpScale = Number(($event.target as HTMLSelectElement).value) as 3 | 7 | 15">
                <option value="3">精细 3×3</option>
                <option value="7">标准 7×7</option>
                <option value="15">宽域 15×15</option>
              </select>
            </label>
            <button v-if="meta.undo_available && !current" type="button" @click="publish(true)">撤销微调</button>
            <button v-if="!current && priorParams" type="button" @click="Object.assign(params, priorParams)">恢复调参前</button>
            <button v-if="!current && recommendation" type="button" @click="Object.assign(params, recommendation)">{{ ranked ? '恢复最优' : '恢复推荐' }}</button>
            <button type="button" @click="reset">{{ compressionBlock ? '重置全部' : '重置' }}</button>
          </div>
        </fieldset>
        <fieldset v-if="compressionBlock" class="fine-parameters advanced" :disabled="busy || tuning">
          <div class="advanced-head">
            <button type="button" :aria-expanded="advancedOpen" @click="advancedOpen = !advancedOpen">
              高级调整 <span v-if="advanced && !advancedOpen">· 已调整 {{ advancedCount(params) }} 项</span>
              {{ advancedOpen ? '⌃' : '⌄' }}
            </button>
            <button v-if="advancedOpen" type="button" @click="resetAdvanced">重置高级调整</button>
          </div>
          <div class="advanced-body" :class="{expanded: advancedOpen}" :inert="!advancedOpen">
            <div>
              <div v-for="f in extras" :key="f.key" class="fine-param">
                <label :for="'fine-' + f.key" :title="f.hint">{{ f.label }} ⓘ</label>
                <input :id="'fine-' + f.key" type="range" :min="f.min" :max="f.max" :step="f.step"
                  :value="params[f.key] ?? f.initial"
                  :style="{ '--filled': 100 * ((params[f.key] ?? f.initial) - f.min) / (f.max - f.min) + '%' }"
                  @input="params[f.key] = ($event.target as HTMLInputElement).valueAsNumber">
                <label class="fine-value">
                  <input :aria-label="f.label + '精确值'" inputmode="decimal" :value="exactText(f)"
                    @blur="commitExtra(f, $event)" @keydown.enter.prevent="($event.target as HTMLInputElement).blur()">
                  <span v-if="f.key !== 'gamma'">%</span>
                </label>
                <button type="button" :title="'恢复' + f.label" @click="params[f.key] = f.initial">↺</button>
              </div>
            </div>
          </div>
        </fieldset>
        <QualityCharts v-if="analysis&&shown&&!rendering&&!invalid&&!error" v-model:point="point" :q="shown"/>
        <p v-else-if="analysis && rendering">更新中…</p>
        <p v-else-if="analysis && !error && !invalid" role="status">暂无可用的 DN 剖面数据</p>
        <div v-if="analysis&&shown" class="qtools">
          显示拉伸
          <label v-for="(value,i) in [shown.meta.black,shown.meta.white]" :key="i">{{i?'白场':'黑场'}}
            <input type="number" style="width:80px" :value="value" @change="changeStretch(i,$event)">
          </label>
          <button @click="stretch=undefined">自动拉伸</button>
        </div>
        <div v-if="meta.rectangle" class="fine-edge">
          <label><input v-model="smart" type="checkbox" :disabled="fade || busy || tuning">智能边缘补偿</label>
          <button type="button" v-show="!analysis" class="fine-fade" role="switch" :aria-checked="fade" @click="fade = !fade"
            :disabled="!enabled || selectedBlockIndices.length !== 1 || busy || tuning"
            title="尝试消除矩形外围残留的渐弱亮边，可能影响附近正常亮纹，请确认预览效果。">
            边缘渐弱补偿 <small>实验性</small> <LayerSwitch :selected="fade" />
          </button>
          <span v-if="fade && !rendering && !error" role="status">仅预览 · 框外改动 {{ exterior }} px</span>
          <span v-if="enabled && rendering">正在预览…</span>
          <span v-else-if="edge && enabled" @mouseenter="hoverEdges = true" @mouseleave="hoverEdges = false"
            title="悬停查看当前块。青色为自动恢复，橙色为待确认区域">
            {{ totals.partial ? '部分检测不可用，保留调参结果' : current ? '当前块' : '选中块合计' }} · 参考可用 {{ totals.valid }}%
            · 窄带 {{ totals.bands }} 条 · 建议 {{ totals.high + totals.medium }} px
            · 自动 {{ totals.high }} px · {{ confirmMedium ? '已确认' : '待确认' }} {{ totals.medium }} px
          </span>
          <label v-if="totals.medium"><input v-model="confirmMedium" type="checkbox" :disabled="busy || tuning">恢复选中块中置信度区域</label>
        </div>
        <details v-if="!current && compressionBlock && availableBlocks.length > 1" class="fine-blocks">
          <summary>选择应用范围 · 已选 {{ selectedBlockIndices.length }} 块</summary>
          <p>预览显示当前块。同一组参数会应用到勾选的块，单次最多 {{ blockLimit }} 块。</p>
          <div>
            <label v-for="(block, index) in availableBlocks" :key="index">
              <input v-model="selectedBlockIndices" :value="index" type="checkbox"
                :disabled="!!regions.length || fade || busy || (needsPatch && index === 0) || (!selectedBlockIndices.includes(index) && selectedBlockIndices.length >= blockLimit)">
              {{ index === 0 ? '当前块' : `块 ${index + 1}` }}（原图 {{ block.center.join(', ') }}）
            </label>
          </div>
        </details>
      </template>
      <p v-if="error || invalid" role="alert" class="fine-error">{{ error || '当前参数会生成 NoData，请调整参数' }}</p>
      <small v-if="!listing && !analysis && !current && viewer.activeBlocks?.length">
        已暂存 {{ viewer.activeBlocks.length }} 块。直接应用会使旧版本的暂存失效，建议暂存后在消息中心统一应用。
      </small>
      <footer v-if="!listing && !analysis" class="fine-footer">
        <span v-if="boundaryBefore !== null && boundaryAfter !== null" class="fine-delta">
          {{ fade ? '补偿前边界 DN 差' : '边界 DN 差' }} <strong>{{ signed(Math.round(boundaryBefore)) }} → {{ signed(Math.round(boundaryAfter)) }}</strong>
        </span>
        <template v-if="current">
          <span class="fine-auto-status">{{ current.message }}</span>
          <button :disabled="!current.recommended || busy || opening || fade" @click="restore">恢复推荐</button>
          <button class="fine-apply" :disabled="busy || opening || rendering || fade" @click="back">返回批量复核</button>
        </template>
        <template v-else>
        <span v-if="meta && !opening" class="fine-auto-status" role="status">{{ tuneStatus }}</span>
        <button v-if="meta && !opening" type="button" class="fine-auto" :disabled="busy || tuning || !tuneAvailable" :aria-busy="tuning"
          data-e2e="fine-auto-tune" @click="autoTune">一键智能调参</button>
        <button type="button" :disabled="busy" @click="close">取消</button>
        <button v-if="compressionBlock && meta && !opening" type="button"
          :disabled="fade || busy || tuning || rendering || invalid || !changed || selectedBlockIndices.length < 2"
          @click="publish(false, true)">应用到所有选中块</button>
        <button v-if="compressionBlock && meta && !opening" type="button" data-e2e="stage-block"
          title="仅暂存当前块，刷新页面后清空。在消息中心统一应用。"
          :disabled="fade || busy || tuning || rendering || invalid || !changed || selectedBlockIndices.length !== 1 || selectedBlockIndices[0] !== 0 || (needsPatch && !edge)"
          @click="stage">暂存本次修改</button>
        <button type="button" class="fine-apply" :disabled="fade || !meta || (needsPatch && selectedBlockIndices.length > 1) || busy || tuning || rendering || invalid || !changed" @click="publish()">
          {{ refreshing ? '正在刷新影像…' : busy ? '正在校验并写入…' : '应用本次微调' }}
        </button>
        </template>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.fine-dialog.mapping{position:fixed;inset:0;width:100vw;height:100vh;max-height:none;background:transparent;border:0;box-shadow:none;padding:0;overflow:hidden;animation:none}
.fine-dialog.mapping::backdrop{background:transparent}
.review-layer{position:absolute;overflow:hidden}
.review-layer button{position:absolute;cursor:pointer;padding:0;border:none;background:transparent;outline:1px dashed var(--accent-1)}
.review-layer button.focused,.review-layer button:hover{outline:2px solid var(--repair-outline);z-index:1}
.review-layer button span{position:absolute;inset:0;overflow:hidden}
.review-layer img{position:absolute;max-width:none}
.review-layer b{position:absolute;top:-18px;left:-10px;border-radius:20px;background:var(--tb-primary);color:var(--tb-primary-fg);padding:3px 5px;font-size:11px;border:1px solid var(--tb-primary-fg)}
.review-map-tools{position:absolute;bottom:45px;left:50%;transform:translateX(-50%);padding:10px 16px;background:var(--surface);border-radius:12px;box-shadow:var(--shadow-pop)}
.review-map-tools button{background:var(--tb-primary);color:var(--tb-primary-fg);padding:7px 12px;margin-left:12px;border:none;border-radius:8px;cursor:pointer}
.review-resume{position:fixed;bottom:42px;left:50%;transform:translateX(-50%);z-index:1000;background:var(--tb-primary);color:var(--tb-primary-fg);padding:10px 16px;border-radius:10px;border:0;cursor:pointer;box-shadow:var(--shadow-pop)}
.reviewing :deep(.fine-images){height:clamp(200px,calc(100vh - 452px),460px);animation:fine-open .22s ease-out}
.review-title{color:var(--tb-primary);font-size:15px;font-weight:650}
.review{font-size:14px;font-variant-numeric:tabular-nums;animation:fine-open .22s ease-out}
.review-tools,.review-tools label{display:flex;align-items:center;gap:8px}
.review-tools{margin:0 0 12px;font-size:13px;color:var(--tb-muted)}
.review-tools span{margin-left:auto}
.review input{accent-color:var(--tb-primary);width:16px;height:16px;margin:auto;cursor:pointer}
.review-tools button,.review-row button{background:transparent;border:0;color:var(--tb-primary);font:inherit;cursor:pointer}
.review-tools button{padding:6px 11px;border-radius:7px;background:var(--tb-hover)}
.review button:disabled{cursor:default}
.review-tools button:disabled{opacity:.55}
.review-scroll{max-height:calc(100vh - 255px);overflow:auto;scrollbar-gutter:stable;border-block:1px solid var(--tb-border)}
.review-grid{display:grid;grid-template-columns:4% 4% 28% 28% 8% 10% 8% 10%;text-align:center;align-items:center;min-width:850px}
.review-columns{position:sticky;top:0;z-index:1;background:var(--surface-2);color:var(--tb-muted);font-size:13px;font-weight:600;height:34px}
.review-row{padding:7px 0;border-bottom:1px solid var(--tb-border);transition:background .16s;font-weight:600}
.review-row:hover,.review-row.focused{background:var(--tb-active-bg)}
.review-row.focused{box-shadow:inset 3px 0 var(--tb-primary)}
.review-row .review-image{height:clamp(80px,9.6vh,108px);position:relative;padding:0;margin:0 6px;overflow:hidden;border-radius:8px;background:color-mix(in srgb,var(--tb-muted) 9%,transparent)}
.review-image img,.review-image svg{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
.review-image img,.review-status{animation:review-in .16s ease-out}
.review-image svg{opacity:0;transition:opacity .15s;fill:none;stroke:var(--repair-outline);stroke-width:1.5;stroke-dasharray:5 3}
.review-row:has(.review-image:hover) svg,.outlined svg{opacity:1}
.review-status{display:block;color:var(--tb-muted);font-size:13px;font-weight:500}
.review-status:before{content:'';display:inline-block;width:7px;height:7px;border-radius:50%;background:currentColor;margin-right:6px}
.review-status.good{color:var(--tb-primary)}
.review-status.warn{color:#a26214}
.review-status.bad{color:#ac5149}
.review-status.pending:before{animation:review-in .7s infinite alternate}
.review-status+button{font-size:12px;margin-top:4px;font-weight:400}
.review-status+button:disabled{visibility:hidden}
.review .fine-footer strong{margin-right:auto;color:var(--tb-primary)}
.review-shade{position:absolute;inset:0;background:color-mix(in srgb,var(--nav-bg) 27%,transparent);display:grid;place-items:center;z-index:2}
.review-confirm{background:var(--surface);padding:12px 24px 20px;border-radius:14px;box-shadow:var(--shadow-pop);max-width:420px;line-height:1.65}
@keyframes review-in{from{opacity:0}to{opacity:1}}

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
.fine-dialog{--repair-outline:color-mix(in srgb,var(--accent-1) 80%,white);accent-color:var(--tb-primary);width:min(1168px,calc(100vw - 32px));max-width:none;max-height:calc(100vh - 26px);box-sizing:border-box;padding:21px 24px 19px;border:1px solid var(--tb-border);border-radius:16px;background:var(--surface);color:var(--tb-fg);box-shadow:var(--shadow-pop);overflow:auto;animation:fine-open 215ms cubic-bezier(.22,1,.36,1)}
.fine-dialog::backdrop{background:color-mix(in srgb, var(--nav-bg) 34%, transparent)}
.fine-head{display:flex;align-items:center;gap:16px;margin:0 0 15px}
.fine-head h2{margin:0;font-size:clamp(18px,2vw,26px);letter-spacing:.035em}
.fine-scope{color:var(--tb-muted);font-size:13px;margin:0 0 10px}
.fine-head button{margin-left:auto;background:transparent;border:0;color:var(--tb-fg);cursor:pointer;font-size:25px;line-height:1;padding:3px 7px}
.fine-wait{display:grid;place-items:center;min-height:240px;background:var(--surface-2);border-radius:10px;color:var(--tb-muted)}
.fine-footer .fine-auto{background:var(--tb-primary);border-color:var(--tb-primary);color:var(--tb-primary-fg);box-shadow:0 5px 13px color-mix(in srgb,var(--tb-primary) 16%,transparent),0 2px 0 var(--tb-primary-hover),inset 0 1px 0 #ffffff27;transition:box-shadow var(--motion-hover,160ms) var(--ease-sr,ease-out),transform var(--motion-hover,160ms) var(--ease-sr,ease-out)}
.fine-footer .fine-auto:hover:not(:disabled){background:var(--tb-primary-hover);transform:translateY(-1px);box-shadow:0 7px 15px color-mix(in srgb,var(--tb-primary) 22%,transparent),0 3px 0 var(--tb-primary-hover),inset 0 1px 0 #ffffff35}
.fine-footer .fine-auto:active:not(:disabled){transform:translateY(1px) scale(.975);box-shadow:0 2px 5px color-mix(in srgb,var(--tb-primary) 16%,transparent),0 1px 0 var(--tb-primary-hover),inset 0 2px 4px color-mix(in srgb,var(--nav-bg) 44%,transparent);transition-duration:var(--motion-sr-press,100ms)}
.fine-auto-status{color:var(--tb-muted);font-size:12px}
.scale-control{display:inline-flex;align-items:center;gap:6px;margin-right:auto;font-size:13px}
.scale-control select{font:inherit;color:inherit;border:1px solid var(--tb-border);border-radius:5px;background:var(--surface);padding:4px}
.block:not(.analysis) :deep(.fine-images){height:clamp(200px,calc(100vh - 626px),460px)}
@media(min-width:1050px){
  .advanced-body>div{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:22px}
  .advanced .advanced-body .fine-param{grid-template-columns:84px minmax(0,1fr) 68px 17px;gap:7px;font-size:13px}
}
.fine-parameters.advanced{border-top:1px solid var(--tb-border);margin-top:6px;gap:0}
.advanced-head{display:flex;justify-content:space-between}
.advanced button{background:transparent;border:0;color:var(--tb-primary);font:inherit;font-size:13px;font-weight:650;cursor:pointer;padding:5px 0}
.advanced-body{display:grid;grid-template-rows:0fr;transition:grid-template-rows 230ms cubic-bezier(.22,1,.36,1)}
.advanced-body.expanded{grid-template-rows:1fr}
.advanced-body>div{overflow:hidden}
.advanced .fine-param{grid-template-columns:97px minmax(0,1fr) 80px 20px;min-height:34px}
.advanced .fine-value input{text-align:center}
.advanced label[title]{cursor:help}
.fine-parameters{min-width:0;margin:0;padding:0 8px;border:0;display:grid;gap:6px}
.fine-param{display:grid;grid-template-columns:78px minmax(0,1fr) 91px;gap:13px;align-items:center;min-height:30px;font-size:14px;font-weight:650}
.fine-param input[type=range]{appearance:none;margin:0;width:100%;height:6px;border-radius:9px;border:0;background:linear-gradient(to right,var(--tb-primary) 0 var(--filled),var(--tb-border) var(--filled) 100%);cursor:pointer}
.fine-param input[type=range]::-webkit-slider-thumb{appearance:none;height:17px;width:17px;border:1px solid var(--tb-primary);border-radius:50%;background:var(--surface);transition:transform 120ms ease}
.fine-param input[type=range]::-moz-range-thumb{height:17px;width:17px;border:1px solid var(--tb-primary);border-radius:50%;background:var(--surface)}
.fine-param input[type=range]:active::-webkit-slider-thumb{transform:scale(.88)}
.fine-value{display:flex;justify-content:center;align-items:center;min-height:28px;gap:3px;padding:0 5px;border-radius:8px;background:var(--tb-active-bg);font-size:15px;font-variant-numeric:tabular-nums;text-align:center}
.fine-value input{min-width:0;width:49px;border:0;appearance:textfield;background:transparent;color:inherit;text-align:right;font:inherit}
.fine-value input::-webkit-inner-spin-button{appearance:none}
.fine-reset{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:12px}
.fine-reset button{border:0;background:transparent;color:var(--accent-ink);font:inherit;font-size:12px;cursor:pointer;padding:3px}
.fine-error{color:#982f28;margin:9px 0 0;font-size:13px}
.fine-footer{display:flex;flex-wrap:wrap;align-items:center;justify-content:flex-end;gap:10px;border-top:1px solid var(--tb-border);margin-top:12px;padding-top:12px}
.fine-footer button{min-width:86px}.fine-footer .fine-apply{min-width:145px;background:var(--tb-primary);color:var(--tb-primary-fg);border-color:var(--tb-primary);transition:transform 140ms cubic-bezier(.22,1,.36,1)}
.fine-footer .fine-apply:active:not(:disabled){transform:scale(.965)}
.fine-delta{margin-right:auto;background:var(--tb-active-bg);border-radius:8px;padding:7px 9px;font-size:13px;white-space:nowrap}
.fine-delta strong{color:var(--tb-primary);font-variant-numeric:tabular-nums;margin-left:5px}
@keyframes fine-open{from{opacity:0;transform:scale(.985)}to{opacity:1;transform:scale(1)}}
@media(max-width:600px){.fine-dialog{padding:14px}.fine-param{grid-template-columns:78px minmax(0,1fr) 75px;gap:7px}.fine-footer{flex-wrap:wrap}}
@media(prefers-reduced-motion:reduce){.fine-dialog{animation:none}.fine-footer .fine-auto,.fine-footer .fine-auto:hover:not(:disabled),.fine-footer .fine-auto:active:not(:disabled){transform:none;transition:none}.fine-footer .fine-apply,.fine-param input[type=range]::-webkit-slider-thumb{transition:none}}
.fine-head .qenter,.analysis button,.analysis select{border:1px solid #d5e5df;border-radius:9px;background:white;color:#09644f;cursor:pointer;font-family:inherit;font-weight:600;font-size:14px;padding:7px 12px}
.fine-head .qenter{margin-left:auto;font-size:15px}.fine-head .qenter+button{margin-left:0}
.analysis{--tb-bg:white;--tb-fg:#18332e;--tb-border:#dce8e3;--tb-primary:#09644f;background:white;color:#18332e;color-scheme:light;padding:0 17px 15px;width:min(1040px,97vw);font-size:14px}
.analysis button:disabled{opacity:.5;cursor:default}
.qhead,.qtools,.qsliders,.tabs{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.qhead{position:sticky;top:0;z-index:6;background:white;padding:11px 0;border-bottom:1px solid #dce8e3}
.qhead strong{font-size:20px;border-left:5px solid #09644f;padding-left:10px}
.qhead small,.analysis .chosen{background:#e5f5ef;color:#09644f;border-radius:7px;padding:7px}
.tabs{margin:auto;background:#eff5f2;padding:4px;border-radius:10px}.tabs button{background:none;border:none}.tabs .chosen{background:white;opacity:1}
.qreturn{margin-left:auto}
.qtools{margin:10px 0;color:#55716c}
.analysis :deep(.fine-images){height:clamp(145px,21vh,230px)}
.analysis :deep(.fine-view-tools){margin:5px 0;font-size:12px}
.qsliders{background:#f5f9f7;padding:10px 14px;border-radius:12px;gap:20px}
.qsliders label{flex:1;min-width:110px}.qsliders b{float:right;color:#09644f}.qsliders input{display:block;width:100%}
.qrow{display:grid;grid-template-columns:45px 1fr 1fr 15% 19% 65px;gap:10px;align-items:center;padding:10px 0;border-bottom:1px solid #dce8e3}
.qrow img,.qrow progress{width:100%;border-radius:8px}
.fine-dialog.block:not(.mapping){background:white;color:#18332e;--tb-primary:#09644f;--tb-border:#dde8e2;--tb-fg:#18332e;--tb-muted:#61756f;--tb-active-bg:#eff9f4;--surface:white;color-scheme:light}
.block .fine-head{margin-bottom:10px;padding-bottom:10px;border-bottom:1px solid #dde8e2;gap:10px;flex-wrap:wrap}
.block .fine-head h2{font-size:20px;border-left:4px solid #09644f;padding-left:10px;line-height:22px}
.status-chip{background:#eff9f4;color:#09644f;padding:5px 9px;border-radius:7px;margin-right:auto}
.fine-head .outline-toggle,.fine-head select{background:white;border:1px solid #dde8e2;border-radius:9px;margin:0;color:#09644f;font:inherit;font-size:14px;padding:8px 12px}
.fine-head .outline-toggle[aria-pressed=true]{background:#eff9f4}
.block .fine-head .qenter{margin-left:0}
.block .block-scope{margin:0 0 5px;font-size:12px}
@media(max-height:950px) and (min-width:940px){.block .block-scope{position:absolute;clip-path:inset(50%);pointer-events:none}}
.block :deep(.fine-view-tools){margin:6px 0}
.review-row .row-score.risk{color:#a84612}
.review-row .row-score{display:block;margin:2px auto;color:#09644f;font-size:12px;font-variant-numeric:tabular-nums}
@media(min-width:940px){
  .block .fine-parameters:not(.advanced){grid-template-columns:repeat(3,minmax(0,1fr));column-gap:26px;row-gap:0}
  .block .fine-parameters:not(.advanced) .fine-param{grid-template-columns:1fr 90px;gap:6px;font-size:13px}
  .block .fine-parameters:not(.advanced) input[type=range]{grid-column:1/-1;grid-row:2;margin:4px 0}
  .block .fine-parameters:not(.advanced) .fine-value{font-size:14px;min-height:23px}
  .block .fine-reset{grid-column:1/-1;margin-top:3px}
}
@media(max-height:805px) and (min-width:940px){
  .fine-dialog.block:not(.analysis,.mapping){padding:11px 18px}
  .block .fine-head{padding-bottom:6px;margin-bottom:6px}
  .block .fine-footer{margin-top:6px;padding-top:6px}
  .block .fine-edge{margin-top:4px}
  .block .fine-parameters.advanced{margin-top:0}
  .block .fine-footer button{padding:6px 9px}
}
</style>
