import { computed, markRaw, ref, shallowRef } from 'vue';
import { advancedCount, advancedValues, openFineTune, previewEdges, suggestFineTune, type FineTuneBlock, type FineTuneMeta,
  type FineTuneOpenTarget, type FineTuneParams } from './fineTune';

import type { Quality } from './blockQuality';

export function evidence(q:Quality,edge?:EdgePreview['result'],confirm=false) {
  const report=edge?.reports[0];
  q.edge=report && !report.disabled?(report.failed||report.skipped?'部分不可用':confirm?'含中置信度':'自动'):'关闭';
  q.protected=report?.restored??0;
  if(!report?.disabled && (report?.failed||report?.skipped)) q.warnings.push('补偿不可用');
  if(report?.medium.length&&!confirm) q.warnings.push('中置信度待确认');
  return markRaw(q);
}
const zero = { brightness: 0, sharpness: 0, contrast: 0 };
type EdgePreview = Awaited<ReturnType<typeof previewEdges>>;
export function cacheEdge(preview: EdgePreview) {
  const report = preview.result.reports[0];
  if (preview.patch.byteLength <= 512 * 1024 && report.high.length + report.medium.length <= 8192)
    return markRaw(preview);
}
type Sample = Awaited<ReturnType<typeof openFineTune>>;
export interface ReviewRow {
  regions?: import('./fineTune').RestoreRegion[];
  local?: import('./fineTune').RestoreStats;
  original: FineTuneBlock;
  quality?:Quality;
  id: string; block: FineTuneBlock; params: FineTuneParams; recommended?: FineTuneParams; recommendedStatus?: string; recommendedSmart?: boolean;
  edge?: EdgePreview; smart: boolean; confirm: boolean; candidate?: string; selected: boolean; manual: boolean;
  status: string; message: string; pending: boolean; valid: boolean;
  meta?: FineTuneMeta; before: string; after: string; contour: string; viewBox: string;
}

export function thumbnail(meta: FineTuneMeta, rgba: Uint8ClampedArray) {
  const [, , w, h] = meta.box;
  const scale = Math.min(1, 600 / w, 220 / h);
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(w * scale));
  canvas.height = Math.max(1, Math.round(h * scale));
  const context = canvas.getContext('2d')!;
  const image = context.createImageData(canvas.width, canvas.height);
  // Sample at pixel centres without allocating another full-size canvas.
  for (let y = 0; y < canvas.height; y++) {
    const line = Math.floor((y + .5) * h / canvas.height) * w;
    for (let x = 0; x < canvas.width; x++) {
      const offset = (line + Math.floor((x + .5) * w / canvas.width)) * 4;
      const i = (y * canvas.width + x) * 4;
      image.data[i] = image.data[i + 1] = image.data[i + 2] = rgba[offset];
      image.data[i + 3] = 255;
    }
  }
  context.putImageData(image, 0, 0);
  return canvas.toDataURL();
}

export function useBlockReview() {
  const rows = ref<ReviewRow[]>([]);
  let firstVisible = 0;
  const session = shallowRef<FineTuneMeta>();
  const current = ref<ReviewRow>();
  const focused = ref('01');
  const outlines = ref(false);
  const selected = computed(() => rows.value.filter(r => r.selected));
  const progress = ref('');
  const estimating = ref(false);
  const loading = ref(false);
  const summary = computed(() => {
    const counts = new Map<string, number>();
    for (const row of rows.value) counts.set(row.status, (counts.get(row.status) ?? 0) + 1);
    return [...counts].map(([name, n]) => name + ' ' + n).join('  ·  ');
  });
  let target: FineTuneOpenTarget;
  let controller = new AbortController();
  const samples = new Map<string, Sample>();
  function clear() {
    controller.abort();
    samples.clear();
    rows.value = [];
    session.value = current.value = undefined;
    estimating.value = loading.value = outlines.value = false;
    focused.value = '01';
    firstVisible = 0;
  }
  async function read(row: ReviewRow, signal = controller.signal) {
    const cached = samples.get(row.id);
    if (cached) return cached;
    const sample = await openFineTune({ ...target, ...row.block }, session.value?.token, signal);
    signal.throwIfAborted();
    session.value ??= sample.meta;
    row.meta = sample.meta;
    const bytes = (s: Sample) => s.pixels.byteLength + s.flags.byteLength;
    if (bytes(sample) <= 32 * 1024 ** 2) {
      while (samples.size && [...samples.values()].reduce((n, s) => n + bytes(s), bytes(sample)) > 32 * 1024 ** 2)
        samples.delete(samples.keys().next().value!);
      samples.set(row.id, sample);
    }
    return sample;
  }
  function render(row: ReviewRow, sample: Sample, patch: Uint16Array | undefined, signal: AbortSignal, clipped?: number) {
    return new Promise<void>((resolve, reject) => {
      const worker = new Worker(new URL('./fineTune.worker.ts', import.meta.url), { type: 'module' });
      const stop = () => { worker.terminate(); signal.removeEventListener('abort', cancel); };
      const cancel = () => { stop(); reject(signal.reason); };
      signal.addEventListener('abort', cancel);
      worker.onerror = () => { stop(); reject(new Error('预览失败')); };
      worker.onmessage = ({ data }) => {
        try {
          if (data.type === 'open') {
            row.before ||= thumbnail(sample.meta, data.before);
            row.contour = data.contour;
            row.viewBox = '0 0 ' + sample.meta.box.slice(2).join(' ');
            worker.postMessage({ type: 'render', params: { ...row.params }, patch, clipped });
            return;
          } else {
            row.quality = data.quality && evidence(data.quality,row.edge?.result,row.confirm);
            row.after = thumbnail(sample.meta, data.after);
            if (data.invalid) throw new Error('当前参数会生成 NoData');
            row.valid = data.changed > 0;
          }
          stop();
          resolve();
        } catch (e) { stop(); reject(e); }
      };
      worker.postMessage({ type: 'open', ...sample, neighbors:rows.value.filter(r=>r.id!==row.id).map(r=>JSON.parse(JSON.stringify(r.block))) });
    });
  }
  async function run(queue: ReviewRow[], tune: boolean) {
    const signal = controller.signal;
    const total = queue.length;
    let done = 0;
    estimating.value = tune;
    loading.value = true;
    progress.value = '0 / ' + total;
    async function process() {
      while (queue.length && !signal.aborted) {
        let index = queue.findIndex(r => r.id === focused.value);
        if (index < 0 && firstVisible) index = queue.findIndex(r => Number(r.id) > firstVisible);
        const row = queue.splice(Math.max(0, index), 1)[0];
        if (row === current.value || (row.manual && total > 1)) {
          progress.value = ++done + ' / ' + total;
          continue;
        }
        row.pending = true;
        const previous = row.status;
        if (tune) {
          row.status = '正在调参';
          row.selected = false;
        }
        try {
          let sample = await read(row, signal);
          row.smart &&= !!sample.meta.rectangle;
          if (tune) {
            const neighbors = rows.value.filter(r => r !== row).map(r => r.block);
            const result = await suggestFineTune(sample.meta.token, zero, signal,
              { smart: row.smart, block: row.original, neighbors });
            signal.throwIfAborted();
            const advanced = advancedCount(row.params);
            if ((advanced || row.regions?.length) && !result.improved) {
              row.status = previous;
              row.message = '无更优基础建议，已保留手动调整';
              continue;
            }
            const params = result.improved ? { ...result.recommended, ...advancedValues(row.params) } : zero;
            const next:ReviewRow = { ...row, quality:undefined };
            if (result.improved && result.aligned) {
              next.block = result.aligned;
              next.before = '';
              sample = await openFineTune({ ...target, ...next.block }, sample.meta.token, signal);
              signal.throwIfAborted();
              next.meta = sample.meta;
            }
            let edge: EdgePreview | undefined;
            let review = result.message?.includes('截断');
            if ((row.smart || advanced || row.regions?.length) && result.improved) {
              edge = await previewEdges(sample.meta.token, { ...params, ...(row.regions?.length?{regions:row.regions}:{}) }, [next.block], false, signal, neighbors, next.block, row.smart);
              signal.throwIfAborted();
              review ||= edge.result.reports.some(r => r.failed || r.skipped || r.medium.length);
            }
            next.message = (result.message ?? '') + (advanced ? ' 已保留手动高级调整，请复核组合效果' : '');
            review ||= !!advanced;
            next.params = { ...params };
            next.recommended = result.improved ? { ...params } : undefined;
            next.local = edge?.result.reports[0]?.local;
            next.candidate = edge?.result.candidate;
            next.edge = edge && cacheEdge(edge);
            next.confirm = next.manual = next.selected = next.valid = false;
            next.status = result.improved ? (review ? '建议复核' : '推荐应用')
              : next.message.includes('不足') ? '参考不足' : next.message.includes('无需') ? '无需调整' : '建议复核';
            next.recommendedStatus = next.status;
            next.recommendedSmart = row.smart;
            await render(next, sample, edge?.patch, signal, edge?.result.reports[0]?.clipped);
            if(next.quality && edge && !next.edge) evidence(next.quality,edge.result);
            if(!result.improved) next.after = next.before;
            next.selected = next.valid && next.status === '推荐应用';
            signal.throwIfAborted();
            if (result.aligned) samples.delete(row.id);
            Object.assign(row, next);
          } else await render(row, sample, undefined, signal);
        } catch (e) {
          row.edge = undefined;
          row.quality = undefined;
          if (signal.aborted) {
            row.status = previous;
            if (row.candidate) {
              row.valid = false;
              row.status = '建议复核';
              row.message = '预览已中断，请展开复核';
            }
            return;
          }
          row.message = String(e);
          row.status = '调参失败';
          row.valid = row.selected = false;
        } finally {
          row.pending = false;
          if (!signal.aborted) progress.value = ++done + ' / ' + total;
        }
      }
    }
    // The first successful open binds all subsequent windows to one PAN revision.
    if (!session.value) {
      while (queue.length && !session.value && !signal.aborted) {
        const first = queue[0];
        try { await read(first, signal); }
        catch (e) { first.message = String(e); first.status = '调参失败'; queue.shift(); }
      }
    }
    await Promise.all([process(), process()]);
    if (!signal.aborted) loading.value = estimating.value = false;
  }
  function append(blocks: FineTuneBlock[], tune = true) {
    const start = rows.value.length;
    for (const row of rows.value) { row.edge = undefined; row.quality=undefined; }
    rows.value.push(...blocks.map((block, i) => ({
      block, original: block, id: String(start + i + 1).padStart(2, '0'), params: { ...zero }, smart: true,
      selected: false, manual: false, pending: false, valid: false, confirm: false,
      status: '等待调参', message: '', before: '', after: '', contour: '', viewBox: '',
    })));
    void run(rows.value.slice(start), tune);
  }
  function start(source: FineTuneOpenTarget, blocks: FineTuneBlock[]) {
    target = source;
    controller = new AbortController();
    append(blocks, false);
  }
  function estimate(row?: ReviewRow) {
    if (loading.value) return;
    void run(row ? [row] : rows.value.filter(r => !r.manual), true);
  }
  function cancel() {
    controller.abort();
    controller = new AbortController();
    estimating.value = loading.value = false;
  }
  function select(mode: 'all' | 'none' | 'recommended') {
    for (const row of rows.value) row.selected = row.valid && !row.pending &&
      (mode === 'all' || (mode === 'recommended' && row.status === '推荐应用'));
  }
  return { rows, current, session, focused, outlines, selected, summary, estimating, loading, progress,
    set firstVisible(index: number) { firstVisible = index; },
    start, append, read, clear, estimate, cancel, select };
}
