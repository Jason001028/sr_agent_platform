<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';
import { useBatchGoalStore } from '../stores/batchGoal';
import { formatDuration, isActiveState, taskElapsed, useQueueStore } from '../stores/queue';
import { goalStatusLabel } from '../lib/batchUi';
import type { QueueTask } from '../lib/api';
import { batchDisplayProgress, displayPercent } from '../lib/batchDisplayProgress';
import { missionTrackText } from '../lib/batchMission';
import { fetchGpuTelemetry, memoryGB, type GpuNode, type GpuSample, type GpuTelemetrySnapshot } from '../lib/gpuTelemetry';

const props = defineProps<{ visible: boolean }>();
const batch = useBatchGoalStore();
const queue = useQueueStore();
const open = ref(false);
const hidden = ref(document.hidden);
const trigger = ref<HTMLButtonElement>();
const snapshot = shallowRef<GpuTelemetrySnapshot>();
const failed = ref(false);
const now = ref(performance.now());
const STALE_SAMPLE_MS = 20000;
const RECENT_UNKNOWN_SECONDS = 15 * 60;
const COMPLETION_SECONDS = 30;

const job = computed(() => queue.tasks.find(row => row.state === 'RUNNING')
  ?? queue.tasks.find(row => isActiveState(row.state)));
const completedBatch = computed(() => {
  const current = batch.snapshot;
  return current && current.goal.status !== 'BLOCKED'
    && (current.goal.status === 'COMPLETED' || batch.isDone) ? current : null;
});
const activeBatch = computed(() => {
  const current = batch.snapshot;
  if (!current || completedBatch.value || current.goal.status === 'BLOCKED') return null;
  return job.value && current.goal.status === 'PAUSED' ? null : current;
});
const batchJobs = computed(() => activeBatch.value?.active_jobs?.filter(row =>
  ['SUBMITTING', 'WAITING_SR', 'VERIFYING'].includes(row.status)) ?? []);
const unknownJob = computed(() => queue.tasks.find(row => row.state === 'UNKNOWN' && row.finished_at == null
    && (batchJobs.value.some(item => item.job_id !== null && item.job_id === row.job_id)
      || (row.updated_at > 0 && queue.serverNowSeconds(now.value) - row.updated_at <= RECENT_UNKNOWN_SECONDS)))
  ?? batchJobs.value.find(row => row.unknown || row.sr_status === 'UNKNOWN' || row.task_status === 'UNKNOWN'));
const lastCompletedJob = computed(() => queue.tasks.reduce<QueueTask | undefined>((latest, row) => {
  const endedAt = row.finished_at ?? 0;
  if ((row.state === 'COMPLETED' || row.state === 'FAILED') && endedAt > (latest?.finished_at ?? 0)) return row;
  return latest;
}, undefined));
const completion = computed(() => {
  const snapshot = completedBatch.value;
  const batchTime = snapshot?.goal.finished_at ?? snapshot?.goal.updated_at ?? 0;
  const task = lastCompletedJob.value;
  const taskTime = task?.finished_at ?? 0;
  if (snapshot && batchTime > 0 && batchTime >= taskTime) {
    return { timestamp: batchTime, batch: snapshot, task: null };
  }
  return task ? { timestamp: taskTime, batch: null, task } : null;
});
const completionVisible = ref(false);
watch([completion, hidden, () => queue.serverNowSeconds(performance.now())], ([latest, , serverNow], _, cleanup) => {
  const remaining = latest ? (latest.timestamp + COMPLETION_SECONDS - serverNow) * 1000 : 0;
  completionVisible.value = remaining > 0;
  if (remaining <= 0) return;
  const timer = window.setTimeout(() => { completionVisible.value = false; }, Math.ceil(remaining));
  cleanup(() => window.clearTimeout(timer));
}, { immediate: true });
const recentCompletion = computed(() => completionVisible.value && !job.value && !activeBatch.value && !unknownJob.value
  ? completion.value : null);
const displayBatch = computed(() => activeBatch.value ?? recentCompletion.value?.batch);
const jobLabel = computed(() => {
  const selected = job.value ?? unknownJob.value ?? recentCompletion.value?.task;
  if (!selected) return '暂无活动作业';
  return selected.job_id == null ? '单景作业' : `Job #${selected.job_id}`;
});
const status = computed(() => {
  if (job.value) return { RUNNING: '运行中', PENDING: '排队中', SUBMITTING: '提交中' }[job.value.state];
  if (unknownJob.value) return '状态待确认';
  if (activeBatch.value) {
    const goal = activeBatch.value.goal;
    return goal.phase === 'waiting_quality_review' ? '等待人工验收'
      : goal.phase === 'waiting_review' ? '等待掩码复核' : goalStatusLabel(goal.status);
  }
  const recent = recentCompletion.value;
  if (recent) return goalStatusLabel(recent.batch?.goal.status ?? recent.task?.state ?? '');
  return queue.error ? '状态待确认' : undefined;
});
const running = computed(() => {
  if (job.value) return job.value.state === 'RUNNING';
  const goal = activeBatch.value?.goal;
  return !unknownJob.value && !!goal && !goal.phase?.startsWith('waiting_')
    && (goal.status === 'RUNNING' || goal.status === 'VERIFYING'
      || (goal.status === 'WAITING_EXTERNAL'
        && batchJobs.value.some(row => row.sr_status === 'RUNNING' || row.task_status === 'RUNNING')));
});
const attention = computed(() => !job.value && (!!unknownJob.value
  || (displayBatch.value ? displayBatch.value.goal.status === 'FAILED'
    : recentCompletion.value?.task ? recentCompletion.value.task.state === 'FAILED' : !!queue.error)));
const breathing = computed(() => props.visible && !hidden.value && running.value);
const tracks = computed(() => {
  const progress = batchDisplayProgress(displayBatch.value?.counts);
  return [
    { label: '检测', track: progress.detection, percent: displayPercent(progress.detection) },
    { label: '提交', track: progress.submission, percent: displayPercent(progress.submission) },
    { label: '验收', track: progress.verification, percent: displayPercent(progress.verification) },
  ];
});
const hasTracks = computed(() => !!displayBatch.value && tracks.value.some(row => row.track.applicable && row.track.known));
const jobDuration = computed(() => {
  if (job.value?.state !== 'RUNNING') return null;
  const elapsed = taskElapsed(job.value, queue.serverNowSeconds(now.value));
  return elapsed ? formatDuration(elapsed.seconds) : null;
});

const nodes = computed(() => snapshot.value?.nodes ?? []);
const devices = computed(() => nodes.value.flatMap(node => node.gpus.map(gpu => ({ ...gpu, node: node.node }))));
const agent = computed(() => nodes.value.find(node => node.node === snapshot.value?.agent_node));
const partial = computed(() => nodes.value.some(node => node.state === 'partial' || node.state === 'unavailable'));
const absent = computed(() => !devices.value.length && (!!snapshot.value || failed.value));
const pending = computed(() => !snapshot.value && !failed.value);
const stale = computed(() => failed.value && devices.value.length > 0);
const nodeLabel = computed(() => nodes.value.length > 1 ? `${nodes.value.length} 个节点` : nodes.value[0]?.node);
const sampleTime = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
function sampledAt(timestamp: number | null | undefined): string {
  return timestamp != null && Number.isFinite(timestamp) ? `采样时间 ${sampleTime.format(timestamp * 1000)}` : '';
}
const sampleLabel = computed(() => sampledAt(nodes.value.length === 1 ? nodes.value[0].sampled_at : snapshot.value?.sampled_at));
const memoryStatus = computed(() => pending.value ? '正在采样'
  : stale.value ? `上次采样${sampleLabel.value ? ' · ' + sampleLabel.value.replace('采样时间 ', '') : ''}`
  : nodes.value.length > 0 && nodes.value.every(node => node.state === 'no_gpu') ? '无可用 GPU'
  : absent.value ? '数据不可用' : partial.value ? '部分节点可用' : '');
const processPartial = computed(() => devices.value.some(gpu => !gpu.process_complete));
const srComplete = computed(() => !!snapshot.value?.sr_attribution_known && !partial.value && !processPartial.value);
const agentComplete = computed(() => !!agent.value?.agent_configured && agent.value.state === 'ok'
  && agent.value.gpus.length > 0 && agent.value.gpus.every(gpu => gpu.process_complete));
const srDevices = computed(() => devices.value.filter(gpu => gpu.sr_bytes > 0));
const agentDevices = computed(() => devices.value.filter(gpu => gpu.agent_bytes > 0));
const categories = [
  { key: 'sr_bytes', label: 'SR', color: 'sr' },
  { key: 'agent_bytes', label: 'Agent', color: 'agent' },
  { key: 'other_bytes', label: '其他', color: 'other' },
  { key: 'free_bytes', label: '空闲', color: 'free' },
] as const;
const sum = (list: GpuSample[], key: typeof categories[number]['key'] | 'used_bytes' | 'total_bytes') =>
  list.reduce((total, gpu) => total + gpu[key], 0);
const totalCapacity = computed(() => devices.value.length ? sum(devices.value, 'total_bytes') : undefined);
const gpuValueKey = (gpu: GpuSample, category: string) => `gpu:${gpu.uuid}:${category}`;
const target = computed<Record<string, number>>(() => {
  const values: Record<string, number> = {};
  if (!devices.value.length) return values;
  values.used = sum(devices.value, 'used_bytes');
  if (srDevices.value.length || srComplete.value) {
    values.sr = sum(srDevices.value, 'sr_bytes');
  }
  if (agentDevices.value.length || agentComplete.value) values.agent = sum(agentDevices.value, 'agent_bytes');
  for (const category of categories) values[category.key] = sum(devices.value, category.key);
  for (const gpu of devices.value) {
    values[gpuValueKey(gpu, 'used')] = gpu.used_bytes;
    for (const category of categories) values[gpuValueKey(gpu, category.key)] = gpu[category.key];
  }
  return values;
});
const display = shallowRef<Record<string, number>>({});
const topology = computed(() => JSON.stringify(devices.value.map(gpu => [gpu.uuid, gpu.total_bytes]).sort()));
watch([target, topology, srComplete, agentComplete, () => props.visible, open, hidden],
  ([next, deviceSet, srKnown, agentKnown, visible, expanded, background],
    [, lastSet, srWasKnown, agentWasKnown], cleanup) => {
  const start = display.value;
  const keys = Object.keys(next);
  const changes = keys.filter(key => key in start && start[key] !== next[key]);
  if (!changes.length && keys.length === Object.keys(start).length && keys.every(key => key in start)) return;
  if (deviceSet !== lastSet || srKnown !== srWasKnown || agentKnown !== agentWasKnown
      || !visible || !expanded || background
      || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches || !changes.length) {
    display.value = next;
    return;
  }
  const since = performance.now();
  let frame = 0;
  function advance(at: number) {
    const time = Math.min(1, (at - since) / 340);
    const weight = 1 - (1 - time) ** 3;
    const values = { ...next };
    for (const key of changes) values[key] = start[key] + (next[key] - start[key]) * weight;
    display.value = values;
    if (time < 1) frame = requestAnimationFrame(advance);
  }
  frame = requestAnimationFrame(advance);
  cleanup(() => cancelAnimationFrame(frame));
});

function segmentWidth(value: number | undefined, capacity: number | undefined): string {
  return `${capacity ? 100 * (value ?? 0) / capacity : 0}%`;
}
function allocationValue(bytes: number, complete: boolean, details = false): string {
  if (!complete && bytes === 0) return '待归属';
  return `${complete ? '' : '≥ '}${memoryGB(bytes)} GB${details ? ` · ${Math.round(bytes / 1024**2).toLocaleString()} MiB` : ''}`;
}
const aggregateCategories = computed(() => categories.map(category => {
  const complete = category.color === 'sr' ? srComplete.value : category.color === 'agent' ? agentComplete.value : true;
  const label = category.color === 'other' && (!srComplete.value || !agentComplete.value) ? '其他 / 未归属' : category.label;
  return { ...category, label, complete };
}));
const legend = computed(() => aggregateCategories.value.map(category => ({
  ...category, value: allocationValue(display.value[category.key] ?? 0, category.complete),
})));
const aggregateDetails = computed(() => aggregateCategories.value.map(category =>
  `${category.label}：${allocationValue(target.value[category.key] ?? 0, category.complete, true)}`).join('\n'));
function nodeDetail(node: GpuNode): string {
  if (node.state === 'no_gpu') return '无可用 GPU';
  if (node.reason === 'nvidia_smi_missing') return '未找到 nvidia-smi';
  if (node.reason === 'gpu_query_failed') return 'GPU 查询失败';
  if (node.state === 'unavailable') return '数据不可用';
  if (node.state === 'partial') return '部分设备不可用';
  return node.source === 'nvidia-smi' ? '仅采集显存用量' : '';
}
function gpuDetails(gpu: GpuSample, node: GpuNode): string {
  const srKnown = gpu.process_complete && !!snapshot.value?.sr_attribution_known;
  const agentNode = snapshot.value?.agent_node;
  const agentKnown = !!agentNode && (node.node !== agentNode || (node.agent_configured && gpu.process_complete));
  return [gpu.name, `${node.node} · ${gpu.uuid}`, sampledAt(node.sampled_at),
    `已用 / 总量：${memoryGB(gpu.used_bytes)} / ${memoryGB(gpu.total_bytes)} GB`,
    ...categories.map(category => {
      const complete = category.color === 'sr' ? srKnown : category.color === 'agent' ? agentKnown : true;
      const label = category.color === 'other' && (!srKnown || !agentKnown) ? '其他 / 未归属' : category.label;
      return `${label}：${allocationValue(gpu[category.key], complete, true)}`;
    }),
  ].filter(Boolean).join('\n');
}
const nodeRows = computed(() => nodes.value.map(node => ({ ...node, detail: nodeDetail(node),
  timeLabel: sampledAt(node.sampled_at), gpuRows: node.gpus.map(gpu => ({ gpu, details: gpuDetails(gpu, node) })),
})));
function gpuList(rows: { node: string; index: number }[], includeNode = false): string {
  if (!rows.length) return '';
  const groups = new Map<string, number[]>();
  for (const gpu of rows) groups.set(gpu.node, [...(groups.get(gpu.node) ?? []), gpu.index]);
  return Array.from(groups, ([node, ids]) => `GPU ${ids.join('、')}${includeNode || nodes.value.length > 1 ? ` · ${node}` : ''}`).join(' / ');
}

let lastRead = -Infinity;
let lastGoodAt = -Infinity;
let failedSample: GpuTelemetrySnapshot | undefined;
watch([() => props.visible, hidden], ([visible, background], _, cleanup) => {
  if (!visible || background) return;
  let timer = 0;
  let staleTimer = 0;
  let requestTimeout = 0;
  let request: AbortController | undefined;
  let stopped = false;
  function expireStaleSample() {
    clearTimeout(staleTimer);
    if (!failed.value) return;
    const delay = lastGoodAt + STALE_SAMPLE_MS - performance.now();
    if (delay <= 0 || !devices.value.length) snapshot.value = failedSample;
    else staleTimer = window.setTimeout(() => { snapshot.value = failedSample; }, delay);
  }
  function loseSample(sample?: GpuTelemetrySnapshot) {
    failedSample = sample;
    failed.value = true;
    expireStaleSample();
  }
  expireStaleSample();
  async function poll() {
    const started = performance.now();
    now.value = started;
    const controller = new AbortController();
    request = controller;
    requestTimeout = window.setTimeout(() => controller.abort(), 8000);
    try {
      const sample = await fetchGpuTelemetry(controller.signal);
      if (!stopped) {
        const hasDevices = sample.nodes.some(node => node.gpus.length > 0);
        if (!hasDevices && !(sample.nodes.length && sample.nodes.every(node => node.state === 'no_gpu'))) loseSample(sample);
        else {
          clearTimeout(staleTimer);
          snapshot.value = sample;
          failed.value = false;
          lastGoodAt = hasDevices ? performance.now() : -Infinity;
        }
      }
    } catch {
      if (!stopped) loseSample();
    } finally {
      clearTimeout(requestTimeout);
      request = undefined;
      if (!stopped) {
        lastRead = performance.now();
        const interval = open.value ? 2000 : 12000;
        timer = window.setTimeout(poll, Math.max(0, interval - (lastRead - started)));
      }
    }
  }
  const stopOpen = watch(open, (expanded, _, dispose) => {
    // 调整下次读取的节奏，当前请求继续使用同一份采样。
    if (!request) {
      clearTimeout(timer);
      const delay = Math.max(0, (expanded ? 500 : 12000) - (performance.now() - lastRead));
      timer = window.setTimeout(poll, delay);
    }
    now.value = performance.now();
    if (expanded) {
      const clock = window.setInterval(() => { now.value = performance.now(); }, 1000);
      dispose(() => clearInterval(clock));
    }
  }, { immediate: true });
  cleanup(() => {
    stopped = true;
    stopOpen();
    clearTimeout(timer);
    clearTimeout(staleTimer);
    clearTimeout(requestTimeout);
    request?.abort();
  });
}, { immediate: true });

watch(() => props.visible, visible => { if (!visible) open.value = false; });
function visibility() { hidden.value = document.hidden; }
function closeFromKeyboard() {
  if (!open.value) return;
  open.value = false;
  trigger.value?.focus();
}
onMounted(() => {
  document.addEventListener('visibilitychange', visibility);
});
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', visibility);
});
</script>

<template>
  <div class="pulse" data-e2e="compute-pulse" @keydown.esc="closeFromKeyboard">
    <button ref="trigger" class="pulse-toggle" type="button" :disabled="!visible" :aria-expanded="open"
      aria-controls="compute-pulse-panel" @click="open = !open">
      <i class="pulse-dot" :class="{ live: breathing, attention }" aria-hidden="true" />
      <strong>服务器计算监控</strong>
      <span class="pulse-toggle-status" :class="{ live: running, attention }">{{ status ?? '空闲' }}</span>
      <span class="pulse-chevron" aria-hidden="true" />
    </button>
    <div class="pulse-fold" :class="{ open }" :inert="!open">
      <section id="compute-pulse-panel" class="pulse-panel" aria-label="服务器计算监控详情">
        <section class="pulse-section">
          <h3>SR 任务</h3>
          <div v-if="hasTracks" class="pulse-tracks">
            <div v-for="row in tracks" :key="row.label" class="pulse-track">
              <span>{{ row.label }}</span>
              <span class="pulse-rail" role="progressbar" :aria-label="row.label"
                :aria-valuemin="0" :aria-valuemax="row.percent === null ? undefined : row.track.total"
                :aria-valuenow="row.percent === null ? undefined : Math.min(row.track.total, row.track.done)"
                :aria-valuetext="missionTrackText(row.track)">
                <i :class="{ complete: row.percent === 100 }" :style="{ width: `${row.percent ?? 0}%` }" />
              </span>
              <span class="pulse-count">{{ missionTrackText(row.track) }}</span>
            </div>
          </div>
          <div v-else class="pulse-job">
            <span>{{ displayBatch ? (displayBatch.counts?.eligible === 0 ? '暂无待处理目标' : '批次进度待确认') : jobLabel }}</span>
            <span v-if="jobDuration">已运行 {{ jobDuration }}</span>
          </div>
        </section>

        <section class="pulse-section pulse-memory">
          <header class="pulse-section-heading">
            <h3>服务器显存</h3>
            <small v-if="nodeLabel" class="pulse-node-label" :title="[nodeLabel, sampleLabel].filter(Boolean).join(' · ')">{{ nodeLabel }}</small>
          </header>
          <template v-if="totalCapacity && display.used !== undefined">
            <div class="pulse-headline" aria-label="已用显存 / 总显存">
              <strong>{{ memoryGB(display.used) }}</strong><span>GB</span>
              <span class="pulse-total">/ {{ memoryGB(totalCapacity) }} <small>GB</small></span>
            </div>
            <div class="pulse-allocation" role="img" tabindex="0" :aria-label="aggregateDetails">
              <div class="pulse-bar pulse-bar-total" aria-hidden="true">
                <i v-for="category in categories" :key="category.key" :class="category.color"
                  :style="{ width: segmentWidth(display[category.key], totalCapacity) }" />
              </div>
              <span class="pulse-tooltip" aria-hidden="true">{{ aggregateDetails }}</span>
            </div>
            <div class="pulse-legend">
              <span v-for="category in legend" :key="category.key" :title="category.label">
                <i :class="category.color" aria-hidden="true" />
                {{ category.label }} <b>{{ category.value }}</b>
              </span>
            </div>
            <p v-if="memoryStatus" class="pulse-memory-note">{{ memoryStatus }}</p>
          </template>
          <div v-else class="pulse-empty">
            <p>{{ memoryStatus }}</p>
            <div class="pulse-bar" aria-hidden="true" />
          </div>
          <div v-if="devices.length > 1 || nodes.length > 1 || nodeRows.some(node => node.detail && node.detail !== memoryStatus)" class="pulse-matrix">
            <template v-for="node in nodeRows" :key="node.node">
              <div v-if="nodes.length > 1 || (node.detail && node.detail !== memoryStatus)" class="pulse-node" :title="node.timeLabel">
                <span v-if="nodes.length > 1">{{ node.node }}</span>
                <span v-if="node.detail">{{ node.detail }}</span>
              </div>
              <div v-for="{ gpu, details } in node.gpuRows" :key="gpu.uuid" class="pulse-gpu" role="img" tabindex="0"
                :aria-label="details">
                <span class="pulse-gpu-label">GPU {{ gpu.index }}</span>
                <span class="pulse-bar" aria-hidden="true">
                  <i v-for="category in categories" :key="category.key" :class="category.color"
                    :style="{ width: segmentWidth(display[gpuValueKey(gpu, category.key)], gpu.total_bytes) }" />
                </span>
                <span class="pulse-capacity">{{ memoryGB(display[gpuValueKey(gpu, 'used')]) }} / {{ memoryGB(gpu.total_bytes) }} GB</span>
                <span class="pulse-tooltip" aria-hidden="true">{{ details }}</span>
              </div>
            </template>
          </div>
        </section>

        <div class="pulse-metrics">
          <section class="pulse-metric" :title="gpuList(srDevices, true) || undefined">
            <h3>SR 推理</h3>
            <template v-if="display.sr !== undefined">
              <p class="pulse-metric-value"><span v-if="!srComplete">≥ </span><strong>{{ memoryGB(display.sr) }}</strong> GB</p>
              <small>{{ srComplete ? '进程显存占用' : '已知进程占用' }}</small>
            </template>
            <small v-else class="pulse-metric-empty">{{ absent || pending ? '待采集' : '进程显存待归属' }}</small>
          </section>
          <section class="pulse-metric" :title="gpuList(agentDevices, true) || snapshot?.agent_node || undefined">
            <h3>Agent 模型</h3>
            <template v-if="display.agent !== undefined">
              <p class="pulse-metric-value"><span v-if="!agentComplete">≥ </span><strong>{{ memoryGB(display.agent) }}</strong> GB</p>
              <small>{{ agentComplete ? '服务进程占用' : '已知服务进程占用' }}</small>
            </template>
            <small v-else class="pulse-metric-empty">{{ absent || pending ? '待采集' : agent?.state === 'no_gpu' ? '无可用 GPU'
              : agent?.state === 'unavailable' ? '节点数据不可用' : agent?.source === 'nvidia-smi' ? '进程显存待归属'
              : agent && !agent.agent_configured ? '未配置进程归属' : snapshot?.agent_node ? '进程显存待归属' : '服务节点待确认' }}</small>
          </section>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.pulse {
  --pulse-ink: #183e33;
  --pulse-muted: #52665d;
  --pulse-line: #dfe8e2;
  --bar-sr: #168273;
  --bar-agent: #6d88c6;
  --bar-other: #91a5a0;
  --bar-free: #dfe7e1;
  flex: none;
  min-width: 0;
  background: var(--tb-bg);
  color: var(--pulse-ink);
  font-variant-numeric: tabular-nums;
  line-height: 1.4;
}
.pulse-toggle {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  height: 38px;
  padding: 0 14px;
  border: 0;
  background: var(--tb-bg);
  color: inherit;
  text-align: left;
  font: inherit;
  cursor: pointer;
  transition: background var(--motion-hover) var(--ease-standard);
}
.pulse-toggle:hover { background: var(--tb-hover); }
.pulse-toggle strong { font-size: 13px; font-weight: 500; white-space: nowrap; }
.pulse-toggle:focus-visible, .pulse-gpu:focus-visible, .pulse-allocation:focus-visible {
  outline: 2px solid var(--tb-focus);
  outline-offset: 2px;
}
.pulse-toggle:focus-visible { outline-offset: -2px; }
.pulse-dot {
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: #86a197;
}
.pulse-dot.live {
  background: #36b58a;
  box-shadow: 0 0 0 3px #36b58a16;
  animation: pulse-breathe var(--motion-breathe) var(--ease-loop) infinite;
}
.pulse-dot.attention { background: var(--warn); animation: none; box-shadow: none; }
@keyframes pulse-breathe { 0%, 100% { opacity: .65; } 50% { opacity: 1; } }
.pulse-toggle-status {
  margin-left: auto;
  color: var(--pulse-muted);
  white-space: nowrap;
  font-size: 11px;
  line-height: 1.4;
  font-weight: 500;
}
.pulse-toggle-status.live { color: #235c46; }
.pulse-toggle-status.attention { color: #77551f; }
.pulse-chevron {
  width: 6px;
  height: 6px;
  flex: none;
  margin: 0 1px 3px 2px;
  border: solid #657b70;
  border-width: 0 1px 1px 0;
  transform: rotate(45deg);
  transition: transform var(--motion-history-reveal) var(--ease-gear-snap);
}
.pulse-toggle[aria-expanded="true"] .pulse-chevron { transform: translateY(3px) rotate(225deg); }
.pulse-fold {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  grid-template-rows: 0fr;
  opacity: 0;
  visibility: hidden;
  transition: grid-template-rows var(--motion-live) var(--ease-gear-snap),
    opacity var(--motion-live) var(--ease-gear-snap), visibility 0s var(--motion-live);
}
.pulse-fold.open {
  grid-template-rows: 1fr;
  opacity: 1;
  visibility: visible;
  transition-delay: 0s;
}
.pulse-panel {
  min-height: 0;
  max-height: min(340px, 38vh);
  overflow: hidden auto;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  scrollbar-gutter: stable;
  padding-inline: 14px;
}
.pulse-section { padding: 7px 0; border-bottom: 1px solid var(--pulse-line); }
.pulse-section-heading, .pulse-job {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.pulse h3, .pulse p { margin: 0; }
.pulse h3 { font-size: 13px; line-height: 1.4; font-weight: 500; }
.pulse small { color: var(--pulse-muted); font-size: 11px; }
.pulse-node-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.pulse-tracks { display: grid; gap: 5px; margin-top: 5px; }
.pulse-track {
  display: grid;
  grid-template-columns: 30px minmax(0, 1fr) minmax(52px, 9ch);
  align-items: center;
  gap: 9px;
  font-size: 12px;
  line-height: 1.25;
}
.pulse-count { text-align: right; white-space: nowrap; }
.pulse-rail, .pulse-bar {
  display: flex;
  overflow: hidden;
  border-radius: 999px;
  background: var(--bar-free);
}
.pulse-rail { height: 5px; }
.pulse-rail i {
  height: 100%;
  border-radius: inherit;
  background: #43a78c;
  transition: width var(--motion-batch-progress) var(--ease-spotlight);
}
.pulse-rail i.complete { background: #176355; }
.pulse-job { margin-top: 7px; color: var(--pulse-muted); font-size: 12px; }
.pulse-headline {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px;
  margin: 3px 0 5px;
  color: var(--pulse-ink);
  font-size: 14px;
  line-height: 1.1;
}
.pulse-headline strong { font-size: 24px; font-weight: 600; }
.pulse-total { margin-left: 2px; color: var(--pulse-muted); font-size: 15px; }
.pulse-allocation { position: relative; border-radius: 999px; }
.pulse-bar { height: 7px; }
.pulse-bar-total { height: 10px; }
.pulse-bar i { display: block; flex: none; }
.sr { background: var(--bar-sr); }
.agent { background: var(--bar-agent); }
.other { background: var(--bar-other); }
.free { background: var(--bar-free); }
.pulse-legend {
  display: flex;
  flex-wrap: wrap;
  column-gap: 11px;
  row-gap: 5px;
  margin-top: 6px;
  color: var(--pulse-muted);
  font-size: 11px;
}
.pulse-legend span { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
.pulse-legend i { width: 7px; height: 7px; border-radius: 2px; }
.pulse-legend b { color: var(--pulse-ink); font-weight: 500; }
.pulse-empty { display: grid; gap: 8px; margin-top: 8px; color: var(--pulse-muted); font-size: 12px; }
.pulse-empty .pulse-bar { height: 5px; background: #ebf0ed; }
.pulse-memory .pulse-memory-note { margin-top: 8px; color: var(--pulse-muted); font-size: 11px; }
.pulse-matrix { display: grid; gap: 3px; margin-top: 6px; }
.pulse-node {
  display: flex;
  justify-content: space-between;
  gap: 6px;
  overflow-wrap: anywhere;
  color: var(--pulse-muted);
  font-size: 11px;
}
.pulse-gpu {
  position: relative;
  display: grid;
  grid-template-columns: 43px minmax(0, 1fr) minmax(88px, max-content);
  align-items: center;
  gap: 8px;
  min-height: 16px;
  border-radius: 4px;
  font-size: 11px;
}
.pulse-gpu-label { font-weight: 500; white-space: nowrap; }
.pulse-capacity { text-align: right; white-space: nowrap; color: var(--pulse-muted); }
.pulse-tooltip {
  position: absolute;
  z-index: 2;
  right: 0;
  bottom: calc(100% + 5px);
  max-width: 100%;
  padding: 7px 9px;
  border: 1px solid var(--pulse-line);
  border-radius: 8px;
  background: #f5f9f6;
  color: var(--pulse-ink);
  white-space: pre-line;
  overflow-wrap: anywhere;
  font-size: 11px;
  line-height: 1.5;
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transition: opacity var(--motion-hover) var(--ease-standard), visibility var(--motion-hover) var(--ease-standard);
}
.pulse-gpu:is(:hover, :focus-visible) .pulse-tooltip,
.pulse-allocation:is(:hover, :focus-visible) .pulse-tooltip { opacity: 1; visibility: visible; }
.pulse-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); padding: 7px 0; }
.pulse-metric {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  align-items: baseline;
  gap: 3px 8px;
  min-width: 0;
}
.pulse-metric + .pulse-metric { border-left: 1px solid var(--pulse-line); padding-left: 12px; }
.pulse-metric .pulse-metric-value { font-size: 14px; white-space: nowrap; }
.pulse-metric strong { font-size: 20px; line-height: 1.15; font-weight: 600; }
.pulse-metric small { grid-column: 1 / -1; line-height: 1.4; }
.pulse-metric-empty { margin-top: 5px; }
@media (prefers-reduced-motion: reduce) {
  .pulse-dot, .pulse-dot.live { animation: none; }
  .pulse-fold,
  .pulse-toggle, .pulse-chevron, .pulse-rail i, .pulse-tooltip { transition: none; }
}
</style>
