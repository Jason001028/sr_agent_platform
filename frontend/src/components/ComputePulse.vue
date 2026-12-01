<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useBatchGoalStore } from '../stores/batchGoal';
import { formatDuration, isActiveState, taskElapsed, useQueueStore } from '../stores/queue';
import { goalStatusLabel } from '../lib/batchUi';
import { batchDisplayProgress, displayPercent } from '../lib/batchDisplayProgress';
import { missionTrackText } from '../lib/batchMission';
import { fetchGpuTelemetry, memoryGB, type GpuSample, type GpuTelemetrySnapshot } from '../lib/gpuTelemetry';

const props = defineProps<{ visible: boolean }>();
const batch = useBatchGoalStore();
const queue = useQueueStore();
const open = ref(false);
const hidden = ref(document.hidden);
const anchor = ref<HTMLElement>();
const trigger = ref<HTMLButtonElement>();
const availableHeight = ref<number>();
const snapshot = shallowRef<GpuTelemetrySnapshot>();
const failed = ref(false);
const now = ref(performance.now());

const job = computed(() => queue.tasks.find(row => row.state === 'RUNNING')
  ?? queue.tasks.find(row => isActiveState(row.state)));
const activeBatch = computed(() => batch.snapshot && (!batch.isDone || !job.value) ? batch.snapshot : null);
const status = computed(() => {
  if (activeBatch.value) {
    const goal = activeBatch.value.goal;
    return goal.phase === 'waiting_quality_review' ? '等待人工验收'
      : goal.phase === 'waiting_review' ? '等待掩码复核' : goalStatusLabel(goal.status);
  }
  return job.value ? { RUNNING: '运行中', PENDING: '排队中', SUBMITTING: '提交中' }[job.value.state]
    : queue.error ? '状态待确认' : undefined;
});
const running = computed(() => activeBatch.value
  ? !activeBatch.value.goal.phase?.startsWith('waiting_')
    && ['RUNNING', 'WAITING_EXTERNAL', 'VERIFYING'].includes(activeBatch.value.goal.status)
  : job.value?.state === 'RUNNING');
const tracks = computed(() => {
  const progress = batchDisplayProgress(activeBatch.value?.counts);
  return [
    { label: '检测', track: progress.detection },
    { label: '提交', track: progress.submission },
    { label: '验收', track: progress.verification },
  ];
});
const jobDuration = computed(() => {
  if (job.value?.state !== 'RUNNING') return null;
  const elapsed = taskElapsed(job.value, queue.serverNowSeconds(now.value));
  return elapsed ? formatDuration(elapsed.seconds) : null;
});

const nodes = computed(() => snapshot.value?.nodes ?? []);
const devices = computed(() => nodes.value.flatMap(node => node.gpus.map(gpu => ({ ...gpu, node: node.node }))));
const maxCapacity = computed(() => Math.max(1, ...devices.value.map(gpu => gpu.total_bytes)));
const agent = computed(() => nodes.value.find(node => node.node === snapshot.value?.agent_node));
const partial = computed(() => nodes.value.some(node => node.state === 'partial' || node.state === 'unavailable'));
const unreadable = computed(() => !!snapshot.value && !devices.value.length);
const absent = computed(() => failed.value || unreadable.value);
const pending = computed(() => !snapshot.value && !failed.value);
const processPartial = computed(() => devices.value.some(gpu => !gpu.process_complete));
const srDevices = computed(() => devices.value.filter(gpu => gpu.sr_bytes > 0));
const agentDevices = computed(() => devices.value.filter(gpu => gpu.agent_bytes > 0));
const sum = (list: GpuSample[], key: 'sr_bytes' | 'agent_bytes' | 'used_bytes' | 'total_bytes') =>
  list.reduce((total, gpu) => total + gpu[key], 0);
const totalCapacity = computed(() => devices.value.length ? sum(devices.value, 'total_bytes') : undefined);
const target = computed<Record<string, number>>(() => {
  const values: Record<string, number> = {};
  if (!devices.value.length) return values;
  values.used = sum(devices.value, 'used_bytes');
  if (srDevices.value.length || (!partial.value && !processPartial.value && snapshot.value?.sr_attribution_known)) {
    values.sr = sum(srDevices.value, 'sr_bytes');
  }
  if (agentDevices.value.length || (agent.value?.agent_configured && agent.value.state === 'ok'
      && agent.value.gpus.every(gpu => gpu.process_complete))) values.agent = sum(agentDevices.value, 'agent_bytes');
  for (const gpu of devices.value) values[gpu.uuid] = gpu.used_bytes;
  return values;
});
const display = shallowRef<Record<string, number>>({});
watch(target, (next, _, cleanup) => {
  const start = display.value;
  const keys = Object.keys(next);
  if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
      || !keys.some(key => key in start && start[key] !== next[key])) {
    display.value = next;
    return;
  }
  const since = performance.now();
  let frame = 0;
  function advance(at: number) {
    const time = Math.min(1, (at - since) / 340);
    const weight = 1 - (1 - time) ** 3;
    display.value = Object.fromEntries(keys.map(key => {
      const from = start[key] ?? next[key];
      return [key, from + (next[key] - from) * weight];
    }));
    if (time < 1) frame = requestAnimationFrame(advance);
  }
  frame = requestAnimationFrame(advance);
  cleanup(() => cancelAnimationFrame(frame));
});

const categories = [
  { key: 'sr_bytes', label: 'SR', color: 'sr' },
  { key: 'agent_bytes', label: 'Agent', color: 'agent' },
  { key: 'other_bytes', label: '其他', color: 'other' },
  { key: 'free_bytes', label: '空闲', color: 'free' },
] as const;
function gpuDetails(gpu: GpuSample, node: string): string {
  return [gpu.name, `${node} · ${gpu.uuid}`,
    ...categories.map(category => `${category.label} ${memoryGB(gpu[category.key])} GB`),
    ...(gpu.process_complete ? [] : ['部分进程显存无法归属']),
  ].join('\n');
}
function gpuList(rows: { node: string; index: number }[], includeNode = false): string {
  if (!rows.length) return '';
  const groups = new Map<string, number[]>();
  for (const gpu of rows) groups.set(gpu.node, [...(groups.get(gpu.node) ?? []), gpu.index]);
  return Array.from(groups, ([node, ids]) => `GPU ${ids.join('、')}${includeNode || nodes.value.length > 1 ? ` · ${node}` : ''}`).join(' / ');
}

let lastRead = -Infinity;
watch([() => props.visible, open, hidden], ([visible, expanded, background], _, cleanup) => {
  if (!visible || background) return;
  const interval = expanded ? 2000 : 12000;
  let timer = 0;
  let request: AbortController | undefined;
  let stopped = false;
  async function poll() {
    const started = performance.now();
    const controller = new AbortController();
    request = controller;
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    try {
      const sample = await fetchGpuTelemetry(controller.signal);
      if (!stopped) {
        snapshot.value = sample;
        failed.value = false;
      }
    } catch {
      if (!stopped) {
        snapshot.value = undefined;
        failed.value = true;
      }
    } finally {
      clearTimeout(timeout);
      if (!stopped) {
        lastRead = performance.now();
        timer = window.setTimeout(poll, Math.max(0, interval - (lastRead - started)));
      }
    }
  }
  const delay = Math.max(0, (expanded ? 500 : interval) - (performance.now() - lastRead));
  timer = window.setTimeout(poll, delay);
  const clock = expanded ? window.setInterval(() => { now.value = performance.now(); }, 1000) : undefined;
  now.value = performance.now();
  cleanup(() => {
    stopped = true;
    clearTimeout(timer);
    clearInterval(clock);
    request?.abort();
  });
}, { immediate: true });

watch(() => props.visible, visible => { if (!visible) open.value = false; });
function visibility() { hidden.value = document.hidden; }
function outside(event: PointerEvent) {
  if (open.value && !anchor.value?.contains(event.target as Node)) open.value = false;
}
function escape(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) {
    open.value = false;
    if (anchor.value?.contains(document.activeElement)) trigger.value?.focus();
  }
}
let resize: ResizeObserver | undefined;
onMounted(() => {
  const rail = anchor.value?.parentElement;
  if (rail && typeof ResizeObserver !== 'undefined') {
    resize = new ResizeObserver(() => {
      availableHeight.value = Math.max(0, rail.getBoundingClientRect().bottom
        - (anchor.value?.getBoundingClientRect().bottom ?? 0) - 10);
    });
    resize.observe(rail);
  }
  document.addEventListener('visibilitychange', visibility);
  document.addEventListener('pointerdown', outside);
  document.addEventListener('keydown', escape);
});
onBeforeUnmount(() => {
  resize?.disconnect();
  document.removeEventListener('visibilitychange', visibility);
  document.removeEventListener('pointerdown', outside);
  document.removeEventListener('keydown', escape);
});
</script>

<template>
  <div ref="anchor" class="pulse" data-e2e="compute-pulse">
    <button ref="trigger" class="pulse-toggle" type="button" :aria-expanded="open"
      aria-controls="compute-pulse-panel" @click="open = !open">
      <i class="pulse-dot" :class="{ live: running, degraded: absent || partial }" aria-hidden="true" />
      <strong>服务器算力面板</strong>
      <span class="pulse-toggle-status">SR {{ status ?? '空闲' }}</span>
      <span class="pulse-toggle-total">{{ pending || absent ? '— GB' : `${memoryGB(display.used)} GB` }}</span>
    </button>
    <Transition name="pulse-fold">
      <section v-if="open" id="compute-pulse-panel" class="pulse-panel" aria-label="服务器算力面板"
        :style="availableHeight === undefined ? undefined : { maxHeight: `${availableHeight}px` }">
        <section class="pulse-section">
          <header class="pulse-section-heading">
            <h3>SR 任务</h3>
            <span class="pulse-state" :class="{ live: running }">{{ status ?? '空闲' }}</span>
          </header>
          <div v-if="activeBatch" class="pulse-tracks">
            <div v-for="row in tracks" :key="row.label" class="pulse-track">
              <span>{{ row.label }}</span>
              <span class="pulse-rail" role="progressbar" :aria-label="row.label"
                :aria-valuemin="0" :aria-valuemax="row.track.applicable ? row.track.total : undefined"
                :aria-valuenow="displayPercent(row.track) == null ? undefined : row.track.done"
                :aria-valuetext="missionTrackText(row.track)">
                <i :style="{ width: `${displayPercent(row.track) ?? 0}%` }" />
              </span>
              <span class="pulse-count">{{ missionTrackText(row.track) }}</span>
            </div>
          </div>
          <div v-else class="pulse-job">
            <span>{{ job ? (job.job_id == null ? '单景作业' : `Job #${job.job_id}`) : '暂无活动作业' }}</span>
            <span v-if="jobDuration">已运行 {{ jobDuration }}</span>
          </div>
        </section>

        <section class="pulse-section pulse-memory">
          <header class="pulse-section-heading">
            <h3>服务器显存</h3>
            <small>{{ pending ? '正在采样' : absent ? (nodes.length > 0 && nodes.every(node => node.state === 'no_gpu') ? '无可用 GPU' : '数据不可用') : partial ? '部分节点可用' : '已用 / 总量' }}</small>
          </header>
          <div class="pulse-headline" :class="{ placeholder: pending }">
            <strong>{{ memoryGB(display.used) }}</strong>
            <span>/ {{ memoryGB(totalCapacity, false) }} GB</span>
            <small v-if="totalCapacity && display.used !== undefined">{{ (100 * display.used / totalCapacity).toFixed(1) }}%</small>
          </div>
          <div class="pulse-legend">
            <span v-for="category in categories" :key="category.key"><i :class="category.color" />{{ category.label }}</span>
          </div>
          <div class="pulse-matrix">
            <template v-if="pending || !nodes.length">
              <div v-for="index in 3" :key="index" class="pulse-gpu placeholder" aria-hidden="true">
                <span>—</span><span class="pulse-bar" /><span class="pulse-capacity">— / — GB</span>
              </div>
            </template>
            <template v-for="node in nodes" :key="node.node">
              <div v-if="nodes.length > 1 || node.state !== 'ok'" class="pulse-node">
                <span>{{ node.node }}</span>
                <span v-if="node.state !== 'ok'">{{ node.state === 'no_gpu' ? '无可用 GPU' : node.state === 'partial' ? '部分设备不可用' : '数据不可用' }}</span>
              </div>
              <div v-for="gpu in node.gpus" :key="gpu.uuid" class="pulse-gpu" tabindex="0"
                :aria-label="gpuDetails(gpu, node.node)">
                <span class="pulse-gpu-label">GPU {{ gpu.index }}</span>
                <span class="pulse-bar" aria-hidden="true">
                  <i v-for="category in categories" :key="category.key" :class="category.color"
                    :style="{ width: `${gpu[category.key] / maxCapacity * 100}%` }" />
                </span>
                <span class="pulse-capacity">{{ memoryGB(display[gpu.uuid]) }} / {{ memoryGB(gpu.total_bytes, false) }} GB</span>
                <span class="pulse-tooltip" role="tooltip">{{ gpuDetails(gpu, node.node) }}</span>
              </div>
            </template>
          </div>
        </section>

        <div class="pulse-metrics">
          <section class="pulse-metric sr">
            <h3>SR 推理</h3>
            <p><strong>{{ memoryGB(display.sr) }}</strong> GB</p>
            <small>{{ gpuList(srDevices) || (display.sr === undefined ? '进程显存待归属' : '当前无显存占用') }}</small>
          </section>
          <section class="pulse-metric agent">
            <h3>Agent 模型</h3>
            <p><strong>{{ memoryGB(display.agent) }}</strong> GB</p>
            <small :title="snapshot?.agent_node ?? undefined">{{ gpuList(agentDevices, true) || snapshot?.agent_node || '服务节点待确认' }}</small>
            <small>服务进程占用（含常驻）</small>
          </section>
        </div>
      </section>
    </Transition>
  </div>
</template>

<style scoped>
.pulse{--pine:#183f39;--mist:#f8faf8;--pulse-line:#e0e9e2;--muted:#4e635d;--bar-sr:#168273;--bar-agent:#6d88c6;--bar-other:#a4b3ab;--bar-free:#dfe7e1;position:relative;z-index:12;flex:none;margin:0 9px;padding:2px 0;min-width:0;color:var(--pine);font-variant-numeric:tabular-nums}
.pulse-toggle{width:100%;height:38px;display:flex;align-items:center;gap:9px;white-space:nowrap;padding:0 11px;border:0;border-radius:11px;background:var(--pine);color:#f5fbf7;cursor:pointer;text-align:left;font:inherit;font-size:12px}
.pulse-toggle strong{font-size:13px;letter-spacing:.025em}.pulse-toggle:hover{background:#205047}
.pulse-toggle:focus-visible,.pulse-gpu:focus-visible{outline:2px solid var(--bar-agent);outline-offset:2px}
.pulse-dot{width:6px;height:6px;flex:none;border-radius:50%;background:#a4b8ae}
.pulse-dot.live{background:#70e2b6}.pulse-dot.degraded{background:#f0b39f}
.pulse-toggle-status{color:#d0e2d9;overflow:hidden;text-overflow:ellipsis}.pulse-toggle-total{margin-left:auto;font-weight:650}
.pulse-panel{position:absolute;inset:calc(100% + 5px) 0 auto;box-sizing:border-box;height:472px;max-height:calc(100vh - 145px);overflow:auto;overscroll-behavior:contain;scrollbar-width:thin;padding:2px 13px 12px;border:1px solid #ccdcd2;border-radius:12px;background:var(--mist);box-shadow:0 4px 13px #163b3412;transform-origin:top}
.pulse-section{padding:12px 0;border-bottom:1px solid var(--pulse-line)}
.pulse-section-heading{display:flex;align-items:center;justify-content:space-between;gap:8px}
.pulse h3,.pulse p{margin:0}.pulse h3{font-size:13px;font-weight:700;letter-spacing:.035em}
.pulse small{color:var(--muted);font-size:11px}
.pulse-state{font-size:11px;color:var(--muted);white-space:nowrap}.pulse-state.live{color:#056e5d;font-weight:700}
.pulse-tracks{margin-top:9px;display:grid;gap:8px}.pulse-track{display:grid;grid-template-columns:32px minmax(0,1fr) 56px;gap:9px;align-items:center;font-size:12px}
.pulse-count{text-align:right;white-space:nowrap}.pulse-rail,.pulse-bar{display:flex;overflow:hidden;border-radius:6px;background:var(--bar-free)}
.pulse-rail{height:6px}.pulse-rail i{background:var(--bar-sr);height:100%;border-radius:inherit;transition:width 350ms cubic-bezier(.22,1,.36,1)}
.pulse-track:nth-child(2) i{background:#459881}.pulse-track:nth-child(3) i{background:#76bca4}
.pulse-job{margin-top:9px;min-height:22px;display:flex;justify-content:space-between;gap:8px;color:var(--muted);font-size:12px}
.pulse-headline{display:flex;align-items:baseline;gap:7px;white-space:nowrap;margin:7px 0 9px}
.pulse-headline strong{font-size:43px;line-height:1.07;font-weight:750;letter-spacing:-.06em;font-variant-numeric:tabular-nums}
.pulse-headline>span{font-size:19px;color:var(--muted);font-weight:500}.pulse-headline small{margin-left:auto;align-self:center;border-radius:10px;background:#deefe7;color:#195746;padding:3px 7px;font-weight:650}
.pulse-legend{display:flex;gap:12px;margin-bottom:11px;font-size:11px;color:var(--muted)}
.pulse-legend span{display:flex;align-items:center;gap:4px;white-space:nowrap}
.pulse-legend i{width:8px;height:8px;border-radius:2px}
.pulse-legend i.sr,.pulse-bar i.sr{background:var(--bar-sr)}.pulse-legend i.agent,.pulse-bar i.agent{background:var(--bar-agent)}
.pulse-legend i.other,.pulse-bar i.other{background:var(--bar-other)}.pulse-legend i.free,.pulse-bar i.free{background:var(--bar-free)}
.pulse-matrix{display:grid;gap:8px}.pulse-node{display:flex;justify-content:space-between;gap:6px;color:var(--muted);font-size:11px;overflow-wrap:anywhere}
.pulse-gpu{position:relative;display:grid;grid-template-columns:47px minmax(0,1fr) 94px;gap:7px;align-items:center;min-height:17px;font-size:11px}
.pulse-gpu-label{font-weight:650;white-space:nowrap}.pulse-bar{height:10px;background:#edf2ee}
.pulse-bar i{display:block;flex:none;transition:width 350ms cubic-bezier(.22,1,.36,1)}.pulse-capacity{text-align:right;white-space:nowrap;color:var(--muted)}
.pulse-tooltip{display:none;position:absolute;z-index:2;right:0;bottom:calc(100% + 4px);max-width:100%;padding:7px 9px;border-radius:7px;white-space:pre-line;overflow-wrap:anywhere;background:var(--pine);color:#f5fbf7;pointer-events:none;line-height:1.45}
.pulse-gpu:is(:hover,:focus-visible) .pulse-tooltip{display:block}.placeholder{opacity:.65}
.pulse-metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-top:10px}
.pulse-metric{padding:8px 9px;border-radius:10px;min-width:0;background:#e1f0e8}
.pulse-metric.agent{background:#e8eef8;color:#293e69}
.pulse-metric p{margin:2px 0;font-size:14px}.pulse-metric strong{font-size:25px;font-weight:750;letter-spacing:-.035em}
.pulse-metric small{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.4}
.pulse-fold-enter-active,.pulse-fold-leave-active{transition:opacity 200ms ease,transform 220ms cubic-bezier(.22,1,.36,1)}
.pulse-fold-enter-from,.pulse-fold-leave-to{opacity:0;transform:translateY(-5px) scaleY(.975);pointer-events:none}
@media(prefers-reduced-motion:reduce){.pulse-fold-enter-active,.pulse-fold-leave-active,.pulse-bar i,.pulse-rail i{transition:none}}
</style>
