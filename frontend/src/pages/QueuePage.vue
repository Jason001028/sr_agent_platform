<script setup lang="ts">
/**
 * QueuePage.vue — 共享 SR 任务队列（阶段5，api-contract.md §3.3）
 * 顶部 = 提交 SR 作业表单：lq_path 由查看器场景带入，也可以从历史任务里选；掩码由
 * 后端按 `<lq_path>/<输入影像 stem>_mask.tif` 推导（只读，前端不提交），其余为
 * run_sr 参数。
 * 用户确认才提交（运行 SR 是真副作用，不自动提交）。
 * 下方 = 任务表：SSE job_update 实时刷 state 徽标（SUBMITTING→PENDING→RUNNING→
 * COMPLETED/FAILED）；每行可「以这行参数再提交」——同参数同目录会命中幂等复用旧作业，
 * 改一个参数才是新建任务，所以这是唯一能"再来一次并改点什么"的入口。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch, nextTick } from 'vue';
import { useRoute } from 'vue-router';
import {
  useQueueStore, defaultForm, draftToForm, formToSubmit, derivedMaskPath, stateTone,
  normDir, isActiveState, taskElapsed, formatDuration,
} from '../stores/queue.js';
import type { QueueDraft, QueueForm } from '../stores/queue.js';
import SRSubmitFeedback from '../components/SRSubmitFeedback.vue';
import type { QueueSubmitResult } from '../lib/api.js';
import type { QueueTask } from '../lib/api.js';
import { apiQueueTimingReport, loadSrConfig } from '../lib/api.js';
import { downloadBlob } from '../lib/saver.js';
import { useViewerStore } from '../stores/viewer';
import { SR_WEIGHTS } from '../lib/srWeights';
import { armNames, useExperiments, type DN } from '../stores/srExperiments';

const viewer = useViewerStore();
const experiments = useExperiments();
const sweep = ref(false);
const outputDir = ref('');
const testing = ref(false);
const experimentModel = ref('Espan3.pth');
const experimentUInt16 = ref(false);
const recursive = ref(2);
const iterative = ref(5);
const localTest = computed(() => !viewer.autoSubmission && testing.value);
const roundState = { CANCELLED: '已停止', RUNNING: '运行中', FAILED: '失败', COMPLETED: '已完成' };
function dnText(s: DN) {
  return `${s.width} × ${s.height} · DN ${s.minimum}–${s.maximum} · 均值 ${s.mean.toFixed(3)} · 标准差 ${s.std.toFixed(3)}`;
}

const queue = useQueueStore();
const route = useRoute();
watch([() => route.hash, () => queue.tasks], async () => {
  const match = /^#queue-(task|job)-(\d+)$/.exec(route.hash);
  if (!match) return;
  const taskId = match[1] === 'task' ? Number(match[2])
    : queue.tasks.find(task => String(task.job_id) === match[2])?.task_id;
  if (taskId == null) return;
  await nextTick();
  if (mounted) viewTask(taskId);
}, { immediate: true });
const highlighted = ref<number | null>(null);
const expandedFailure = ref<string | null>(null);
const attemptKey = (task: QueueTask) => `${task.task_id}:${task.job_id}`;
const timingDownloads = reactive(new Set<string>());
const timingError = ref('');
async function onDownload(t: QueueTask) {
  const { task_id: taskId, job_id: jobId } = t;
  if (jobId == null) return;
  const key = attemptKey(t);
  timingDownloads.add(key);
  timingError.value = '';
  try {
    const blob = await apiQueueTimingReport(loadSrConfig(), taskId, jobId);
    downloadBlob(blob, `sr-timing-${taskId}-${jobId}.txt`);
  } catch (error) {
    timingError.value = `作业 ${jobId} · ${error instanceof Error ? error.message : String(error)}`;
  } finally {
    timingDownloads.delete(key);
  }
}

function parameterTitle(t: QueueTask): string {
  const { lq_path, mask_path, sr_scale, suffix } = t.params;
  return [lq_path, t.params.model, mask_path && `掩码 ${mask_path}`, `倍率 ×${sr_scale} · ${suffix || '无后缀'}`]
    .filter(Boolean).join('\n');
}
function toggleFailure(task: QueueTask) {
  const key = attemptKey(task);
  expandedFailure.value = expandedFailure.value === key ? null : key;
}
let highlightTimer: ReturnType<typeof setTimeout> | undefined;
let mounted = true;
let pendingHighlight: number | null = null;
async function onAccepted(id: number, fresh: boolean) {
  if (!fresh) return;
  highlightTimer = setTimeout(() => {
    if (!mounted) return;
    pendingHighlight = id;
    highlightIfPresent();
  }, 180);
}
function highlightIfPresent() {
  if (pendingHighlight !== null && queue.tasks.some(t => t.task_id === pendingHighlight)) {
    highlighted.value = pendingHighlight;
    pendingHighlight = null;
  }
}
watch(() => queue.tasks, highlightIfPresent);
function viewTask(id: number) {
  document.getElementById(`queue-task-${id}`)?.scrollIntoView({ block: 'nearest', behavior: 'auto' });
}
const showForm = ref(false);
const cancelling = ref<number | null>(null);
const formErr = ref('');
/** 提交成功后后端回的人话提示（就地写入 / 同名旧输出的 _NOSR 改名）；不自动消失。 */
const formNote = ref('');
let lastSyncDraft: QueueDraft | null = null;
/** 运行中任务的耗时每秒现算；只有存在未终结任务时才推进（见 onMounted）。 */
const clockTick = ref(performance.now());
const nowSec = computed(() => queue.serverNowSeconds(clockTick.value));
let ticker: number | undefined;

const f = reactive<QueueForm>({ ...defaultForm(), normalize_uint16: !!viewer.singleSrUInt16, model: viewer.singleSrModel || '' });

const STATE_TEXT: Record<string, string> = {
  SUBMITTING: '提交中', PENDING: '排队', RUNNING: '运行中',
  COMPLETED: '完成', FAILED: '失败', UNKNOWN: '未知',
};

function stateText(t: QueueTask): string {
  return STATE_TEXT[t.state] ?? t.state;
}
function stateCls(t: QueueTask): string {
  return 'st-' + stateTone(String(t.state));
}
function isActive(t: QueueTask): boolean {
  return isActiveState(String(t.state));
}
function shortFp(s: string): string {
  return s.length > 12 ? s.slice(0, 12) + '…' : s;
}
function pathLeaf(p: string | null): string {
  if (!p) return '';
  const parts = p.split(/[/\\]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : p;
}
function fmtTime(ts: number): string {
  return ts ? new Date(ts * 1000).toLocaleString() : '—';
}

function elapsedText(t: QueueTask): string {
  const e = taskElapsed(t, nowSec.value);
  if (!e) return '—';
  return (e.running ? '已运行 ' : '') + formatDuration(e.seconds);
}
const ELAPSED_TITLE =
  '本次运行时长 = finished_at − started_at：'
  + '后端首次看到「运行中」到落终态之间的时间，纯算力、不含排队；运行中的行每秒刷新。'
  + '「—」= 这次运行没被观测到（整段期间后端不在），或这一行建于加这两列之前。';
const QUALITY_ELAPSED_TITLE = '运行中按作业启动时间每秒计时。取得 SR 实测耗时后，显示从推理开始到微调前结果生成的时长，不含排队、自动质检、微调和复检。'
  + '「—」表示暂无可核验的 SR 耗时。';

/** 将读的掩码（后端 §4.3 推导；仅展示，不随 body 提交 —— formToSubmit 恒发
    mask_path: null，让后端按同一规则重推一遍）。

    优先用**后端给过的权威值**（查看器带入 / 该任务行自己的 params），只有在拿不到
    或用户已经手改了 lq_path 时才退回 derivedMaskPath 那份无 stat 的镜像：镜像拿
    目录名顶输入影像 stem，`<目录名>.tif`（SC）场景两者相同，`PAN.tif`（RC）场景
    会指错文件。手改目录后用镜像只是即时反馈，提交时仍以后端推导为准。 */
const maskHint = computed(() => {
  const d = queue.draft;
  if (d?.mask_path && normDir(d.lq_path) === normDir(f.lq_path)) return d.mask_path;
  return derivedMaskPath(f.lq_path);
});

/** 表单的目录候选：队列里出现过的 lq_path（即服务端接受过的目录）。
    原型期 SR_LOCKED_DIR 没有走 API 暴露，前端无从得知"唯一合法值"，所以这里只能
    用历史值兜住最常见的重复提交场景 —— 没提交过的目录仍须从查看器带入。 */
const lqCandidates = computed(() => {
  const seen = new Set<string>();
  for (const t of queue.tasks) {
    const p = normDir(t.params.lq_path || '');
    if (p) seen.add(p);
  }
  return Array.from(seen).sort();
});

function syncFormFromDraft(d: QueueDraft): void {
  testing.value = false;
  sweep.value = false;
  const fromTask = d.from === 'task';
  Object.assign(f, {
    model: fromTask ? '' : viewer.singleSrModel || '',
    normalize_uint16: !fromTask && !!viewer.singleSrUInt16,
  }, draftToForm(d));
  lastSyncDraft = d;
  formErr.value = '';
  showForm.value = true;
}

async function openSubmit(): Promise<QueueSubmitResult | undefined> {
  formErr.value = '';
  if (!f.lq_path) {
    formErr.value = '请先填 lq_path：在「查看器 → 盘阵场景」打开一张图后点「提交 SR」带入，'
      + '或从输入框的下拉候选里选一个历史目录';
    return;
  }
  if (!f.lq_path.startsWith('/') && !/^[A-Za-z]:[\\/]/.test(f.lq_path)) {
    formErr.value = 'lq_path 须为绝对路径（盘阵挂载点，如 /DiskArray/…）';
    return;
  }
  if (!maskHint.value) { formErr.value = '无法从该目录推出掩码路径'; return; }
  try {
    const body = formToSubmit(f);
    const res = await queue.submit(body);
    formErr.value = '';
    formNote.value = res.notice ?? '';
    return res;
  } catch (e) {
    throw e;
  }
}

async function onCancel(t: QueueTask): Promise<void> {
  cancelling.value = t.task_id;
  try { await queue.cancel(t.task_id); } finally { cancelling.value = null; }
}

/** 「以这行参数再提交」：只填表单，不提交（提交仍是真副作用）。 */
function onRerun(t: QueueTask): void {
  formNote.value = '';
  queue.setDraftFromTask(t);
}

watch(() => queue.draft, (d) => {
  if (d && d !== lastSyncDraft) syncFormFromDraft(d);
});

onMounted(() => {
  if (queue.draft) syncFormFromDraft(queue.draft);
  void queue.list();
  queue.connect();
  // 只在有未终结任务时推进「已运行」计时，空闲时不做无谓的每秒重渲染
  ticker = window.setInterval(() => {
    if (queue.tasks.some(isActive)) clockTick.value = performance.now();
  }, 1000);
});
onUnmounted(() => {
  if (ticker !== undefined) window.clearInterval(ticker);
  mounted = false;
  clearTimeout(highlightTimer);
  queue.disconnect();
});
</script>

<template>
  <div class="queue-page">
    <div class="qp-head">
      <h2>任务管理</h2>
      <div class="qp-actions">
        <span class="qp-dot" :class="{ on: queue.connected }"></span>
        <span class="qp-conn">{{ queue.connected ? 'SSE 已连接' : 'SSE 断开' }}</span>
        <button type="button" class="btn ghost" :disabled="queue.loading" @click="queue.list(); experiments.poll()">
          {{ queue.loading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="btn" @click="showForm = !showForm">
          {{ showForm ? '收起提交面板' : '提交 SR 作业' }}
        </button>
      </div>
    </div>

    <p v-if="queue.error || formErr" class="qp-err">
      <template v-if="queue.error">{{ queue.error }}</template>
      <template v-else>{{ formErr }}</template>
    </p>

    <p v-if="formNote" class="qp-note">{{ formNote }}</p>

    <!-- 提交表单（目录由场景带入或从历史目录选；确认才提交） -->
    <section v-if="showForm" class="qp-form">
      <label v-if="!viewer.autoSubmission" class="qp-cell check">
        <input v-model="testing" type="checkbox" />本地测试 · 全局超分或 DN 回填试验
      </label>
      <label v-if="localTest" class="qp-cell check">
        <input type="checkbox" v-model="sweep" />五档 DN 回填试验（保留原图）
      </label>
      <p v-if="localTest && sweep" class="qp-draft-tip">使用相同的当前 PAN、NOSR 和场景掩码，关闭补偿，按 DataBits 上下各两级独立测试。GF07（12 位）为 1023、2047、4095、8191、16383，KF02（14 位）为 4095、8191、16383、32767、65535。保存 5 张全景 TIF、地块总览及逐地块 DN 剖面图。按八邻域分区，忽略不足 16 个掩码像素的区域。</p>
      <p v-else-if="localTest" class="qp-draft-tip">
        <template v-if="recursive === 0">仅运行迭代组（GPU 2），跳过 GPU 1。</template>
        <template v-else>递归组使用 GPU 1，与迭代组（GPU 2）并行。递归每轮宽高翻倍，像素量最高为原图的 {{ 4 ** recursive }} 倍。</template>
        从当前 PAN 开始，不使用掩码，不覆盖原图。迭代每轮超分后用双三次插值还原尺寸。
      </p>
      <p v-else class="qp-draft-tip">使用同景 NOSR 修复：掩码内模型超分，其余区域插值；结果保持当前 PAN 尺寸。旧 PAN 保存为 PAN_old_latest.tif，新结果命名为 PAN.tif。</p>
      <div v-if="queue.draft && !localTest" class="qp-draft-tip">
        <template v-if="queue.draft.from === 'task'">
          已带入任务 #{{ queue.draft.taskId }} 的参数 —— 同目录同参数会命中幂等、复用旧作业，
          <b>改一个参数</b>才是新建任务。
        </template>
        <template v-else>
          已带入查看器场景目录（<code>{{ f.lq_path }}</code>）——检查参数后点提交。
        </template>
      </div>
      <div class="qp-grid">
        <label class="qp-cell wide">
          <span>lq_path（原图目录 · 绝对路径；下拉为历史目录）</span>
          <input v-model="f.lq_path" type="text" spellcheck="false" list="qp-lq-cands"
                 placeholder="从查看器带入，或从下拉的历史目录里选" />
          <datalist id="qp-lq-cands">
            <option v-for="p in lqCandidates" :key="p" :value="p" />
          </datalist>
        </label>
        <template v-if="localTest">
          <label class="qp-cell wide">预训练权重
            <select v-model="experimentModel" data-e2e="experiment-model">
              <option v-for="weight in SR_WEIGHTS" :key="weight">{{ weight }}</option>
            </select>
          </label>
          <label v-if="sweep" class="qp-cell wide">已有结果目录（服务器）
            <input v-model.trim="outputDir" placeholder="/DiskArray/…" />
          </label>
          <template v-else>
          <label class="qp-cell check wide">
            <input type="checkbox" v-model="experimentUInt16" data-e2e="experiment-uint16" />
            方案 C · 按 16 位归一化（65535），关闭时按 DataBits
          </label>
          <label class="qp-cell">递归超分轮数（0–3，0 跳过）
            <input v-model.number="recursive" type="number" min="0" max="3" />
          </label>
          <label class="qp-cell">迭代超分轮数 · DN（1–20）
            <input v-model.number="iterative" type="number" min="1" max="20" />
          </label>
          </template>
        </template>
        <template v-else>
        <label class="qp-cell wide">
          <span>mask_path（掩码 · 以服务端推导为准）</span>
          <input :value="maskHint" type="text" spellcheck="false" readonly
                 placeholder="…_mask.tif（须与影像同目录，命名为 &lt;输入影像名&gt;_mask.tif）" />
        </label>
        <label class="qp-cell">
          <span>NOSR 到 PAN 倍率</span>
          <input v-model.number="f.sr_scale" type="number" min="1" max="8" step="1" />
        </label>
        <label class="qp-cell">
          <span>计算中间结果后缀</span>
          <input v-model="f.suffix" type="text" spellcheck="false"
                 placeholder="空=用 SR 配置里的 &lt;Suffix&gt;（如 260318）" />
        </label>
        <label class="qp-cell">
          <span>GPU 数</span>
          <input v-model.number="f.gpu" type="number" min="0" max="16" step="1" />
        </label>
        <label class="qp-cell">
          <span>云量上限 %</span>
          <input v-model.number="f.cloud_limit" type="number" min="0" max="100" step="1" />
        </label>
        <label class="qp-cell wide">单次 SR 预训练权重
          <select v-model="f.model" data-e2e="single-sr-model">
            <option value="">跟随服务端默认配置</option>
            <option v-for="weight in SR_WEIGHTS" :key="weight">{{ weight }}</option>
          </select>
        </label>
        <label class="qp-cell check">
          <input v-model="f.grid_align" type="checkbox" />
          <span>网格对齐（grid_align）</span>
        </label>
        <label class="qp-cell check wide">
          <input type="checkbox" v-model="f.normalize_uint16" data-e2e="single-sr-uint16" />
          方案 C · 按 16 位归一化（65535），关闭时按 DataBits
        </label>
        </template>
      </div>
      <div class="qp-submit-row">
        <template v-if="localTest">
          <button v-if="sweep" class="btn" :disabled="experiments.busy || !outputDir || !f.lq_path" @click="experiments.submitSweep(f.lq_path, experimentModel, outputDir)">提交五档 DN 试验</button>
          <button v-else class="btn" :disabled="experiments.busy" @click="experiments.submit(f.lq_path, recursive, iterative, experimentModel, experimentUInt16)">{{ recursive === 0 ? "提交迭代测试" : "提交两组本地测试" }}</button>
          <span v-if="experiments.error" class="qp-err" role="alert">{{ experiments.error }}</span>
        </template>
        <SRSubmitFeedback v-else :submit="openSubmit" @accepted="onAccepted" @query="queue.list()" />
      </div>
    </section>

    <button v-if="experiments.jobs.some(j => j.finished)" class="btn ghost mini" type="button"
      @click="experiments.dismiss()">关闭所有已结束的测试卡片</button>
    <section v-for="job in experiments.jobs" :key="job.job" class="qp-form experiment">
      <div class="experiment-head">
        <b>本地测试 #{{ job.job }} · {{ job.cancelled ? '已停止' : job.finished
          ? (job.error || job.rows.some(r => r.error) ? '异常结束' : '已完成')
          : job.executor === 'PENDING' ? '排队中' : job.phase || (job.rows.length ? '执行中' : '等待首轮') }}</b>
        <button v-if="job.finished && job.rows.some(r => r.mode === 'iterative' && r.state === 'COMPLETED')"
          type="button" class="btn ghost mini" :disabled="experiments.busy || experiments.jobs.some(j => j.report_for === job.job && !j.finished)"
          title="读取原图快照和已完成轮次，使用当前场景掩码，无掩码时取中心区域，不重新推理"
          @click="experiments.replot(job)">补绘迭代对照图</button>
        <button v-if="job.finished" type="button" class="btn ghost mini" @click="experiments.dismiss(job.job)">关闭</button>
        <button v-else type="button" class="btn ghost mini" :disabled="experiments.stopping.has(job.job)"
          @click="experiments.cancel(job.job)">{{ experiments.stopping.has(job.job) ? '正在停止…' : '停止试验' }}</button>
      </div>
      <p v-if="experiments.issues[job.job]" class="qp-err">{{ experiments.issues[job.job] }}</p>
      <p v-if="job.report_for">迭代补图 · 来源 #{{ job.report_for }} · 第 {{ job.rounds?.join('、') }} 轮 {{ job.region_source }}</p>
      <p v-if="job.levels">归一化分母 {{ job.levels.join('、') }}</p>
      <p v-if="job.normalize_uint16">方案 C · 16 位归一化（65535）</p>
      <p v-if="job.model">预训练权重 {{ job.model }}</p>
      <p>原图 {{ job.source }} <span v-if="job.baseline">{{ dnText(job.baseline) }}</span></p>
      <p>结果目录 {{ job.directory }}</p>
      <template v-if="job.overview">
        <p>地块总览（{{ job.roi_count }} 处） {{ job.overview }}</p>
        <p>逐地块剖面图 {{ job.directory }}/profiles/</p>
        <p>地块 DN 统计 {{ job.directory }}/summary.json</p>
      </template>
      <p v-else-if="job.report">剖面图 {{ job.report }}</p>
      <p v-if="job.error" class="qp-err">{{ job.error }}</p>
      <div v-for="row in job.rows" :key="row.mode + row.index" class="round">
        <b>{{ armNames[row.mode] }}{{ row.gpu != null ? " · GPU " + row.gpu : "" }} {{ row.index }}/{{ job.counts[row.mode] }} · {{ roundState[row.state] }}</b>
        <span v-if="row.level">分母 {{ row.level }} {{ row.delta != null ? ' · 剖面均值变化 ' + row.delta.toFixed(3) + ' DN' : '' }}</span>
        <span v-if="row.stats">{{ dnText(row.stats) }} · 均值变化 {{ (row.stats.mean - job.baseline!.mean).toFixed(3) }} DN</span>
        <span v-if="row.error" class="qp-err">{{ row.error }}</span>
        <code v-if="row.stats || row.state === 'COMPLETED'">{{ row.output }}</code>
      </div>
    </section>
    <!-- 任务表 -->
    <p v-if="timingError" class="qp-err" role="alert">{{ timingError }}</p>
    <div class="qp-tbl-wrap">
      <table class="qp-tbl">
        <thead>
          <tr>
            <th>状态</th><th>task_id</th><th>job_id</th><th class="left">指纹</th>
            <th class="left">参数（lq_path / scale）</th>
            <th class="created">创建时间</th><th class="elapsed">耗时</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <template v-for="t in queue.tasks" :key="t.task_id">
          <tr :id="`queue-task-${t.task_id}`" class="qp-row" :class="{ 'sr-new-task': highlighted === t.task_id }">
            <td>
              <button v-if="t.state === 'FAILED'" type="button" class="tag st-fail failure-tag"
                      :aria-expanded="expandedFailure === attemptKey(t)"
                      :aria-controls="expandedFailure === attemptKey(t) ? `queue-failure-${t.task_id}` : undefined"
                      @click="toggleFailure(t)">{{ stateText(t) }}</button>
              <span v-else class="tag" :class="stateCls(t)">{{ stateText(t) }}</span>
            </td>
            <td>{{ t.task_id }}</td>
            <td>{{ t.job_id ?? '—' }}</td>
            <td class="left mono" :title="t.fingerprint">{{ shortFp(t.fingerprint) }}</td>
            <td class="left params" :title="parameterTitle(t)">
              <div class="qp-param-text">
                {{ pathLeaf(t.params.lq_path) }}
                <span v-if="t.params.mask_path" class="qp-mask">掩码 {{ pathLeaf(t.params.mask_path) }}</span>
                <span v-if="t.params.normalize_uint16" class="qp-sub2">方案 C · 65535</span>
                <span v-if="t.params.model" class="qp-sub2">{{ t.params.model }}</span>
                <span class="qp-sub2">×{{ t.params.sr_scale }} · {{ t.params.suffix || '无后缀' }}</span>
              </div>
            </td>
            <td class="created">{{ fmtTime(t.created_at) }}</td>
            <td class="elapsed" :title="t.sr_elapsed_seconds !== undefined ? QUALITY_ELAPSED_TITLE : ELAPSED_TITLE">{{ elapsedText(t) }}</td>
            <td class="qp-ops">
              <button v-if="isActive(t) && t.job_id" type="button" class="btn mini ghost"
                      :disabled="cancelling === t.task_id" @click="onCancel(t)">
                {{ cancelling === t.task_id ? '取消中…' : '取消' }}
              </button>
              <button type="button" class="btn mini ghost" @click="onRerun(t)"
                      title="把这行的参数填回上方表单（只填，不自动提交）">再提交</button>
              <button v-if="t.job_id != null" type="button" class="btn mini ghost"
                      :disabled="timingDownloads.has(attemptKey(t))"
                      title="下载 SR 耗时报告（TXT）" @click="onDownload(t)">下载</button>
            </td>
          </tr>
          <tr v-if="t.state === 'FAILED' && expandedFailure === attemptKey(t)" class="failure-row">
            <td colspan="8">
              <section :id="`queue-failure-${t.task_id}`" class="failure-panel" aria-label="失败原因">
                <strong>失败原因</strong>
                <p>{{ t.failure_reason || '该作业没有可读的失败详情。' }}</p>
                <small v-if="!t.failure_reason && t.log_dir">日志目录 {{ t.log_dir }}</small>
              </section>
            </td>
          </tr>
          </template>
          <tr v-if="!queue.loading && !queue.tasks.length && !experiments.jobs.length">
            <td colspan="8" class="empty">暂无 SR 任务。在查看器画完掩码「提交 SR」，或在上方选目录提交。</td>
          </tr>
        </tbody>
      </table>
      <p v-if="queue.loading" class="qp-loading">加载中…</p>
    </div>
  </div>
</template>

<style scoped>
.queue-page { max-width: var(--page-w); margin: 0 auto; padding: 10px 20px 44px; }
.qp-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; margin-bottom: 14px; }
.qp-head h2 { margin: 0; font-size: 24px; font-weight: 700; color: var(--ink); display: flex; align-items: baseline; gap: 10px; }
.qp-actions { display: flex; align-items: center; gap: 10px; }
.qp-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--ink-faint); display: inline-block; transition: background var(--motion-live) var(--ease-standard); }
.qp-dot.on { background: var(--ok); box-shadow: 0 0 0 3px var(--ok-bg); }
.qp-conn { font-size: 12px; color: var(--ink-sub); }
.qp-err { color: var(--err); font-size: 13px; margin: 0 0 12px; }
/* 提交后的就地写入提示（就地写入 / _NOSR 改名）：警示色，不自动消失 */
.qp-note {
  color: var(--warn); background: var(--warn-bg); border: 1px solid var(--warn-line);
  font-size: 12.5px; line-height: 1.6; padding: 8px 12px;
  border-radius: var(--r-ctrl); margin: 0 0 12px;
}

.btn {
  height: 32px; padding: 0 14px;
  border: none; border-radius: var(--r-ctrl);
  background: var(--accent-grad); color: #fff; cursor: pointer; font-size: 13px;
  font-weight: 500; font-family: inherit;
  box-shadow: 0 2px 6px color-mix(in srgb, var(--accent-deep) 22%, transparent);
  transition: filter var(--motion-hover) var(--ease-standard);
}
.btn:hover { filter: brightness(1.05); }
.btn:disabled { opacity: .55; cursor: not-allowed; box-shadow: none; }
.btn.ghost { background: var(--surface); color: var(--ink-body); border: 1px solid var(--line); box-shadow: none; }
.btn.ghost:hover { color: var(--accent-deep); border-color: var(--accent-2); }
.btn.mini { height: 24px; padding: 0 10px; font-size: 12px; }

/* 提交表单：白色卡片 */
.experiment-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.experiment { font-size: 13px; overflow-wrap: anywhere; }
.round { display: flex; flex-wrap: wrap; gap: 6px 16px; padding: 9px 0; border-top: 1px solid var(--ink-faint); }
.round code { width: 100%; color: var(--ink-sub); }
.qp-form {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-panel);
  box-shadow: var(--shadow-card);
  padding: 18px 20px;
  margin: 0 0 16px;
}
.qp-draft-tip {
  background: var(--ok-bg); border: 1px solid var(--ok-line); color: var(--ok);
  font-size: 12.5px; padding: 8px 12px; border-radius: var(--r-ctrl); margin-bottom: 14px;
}
.qp-draft-tip code { font-family: var(--font-mono); }
.qp-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px 14px; }
.qp-cell { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--ink-sub); }
.qp-cell.wide { grid-column: span 2; }
.qp-cell.check { flex-direction: row; align-items: center; gap: 7px; font-size: 13px; color: var(--ink-body); }
.qp-cell select, .qp-cell input[type="text"], .qp-cell input[type="number"] {
  height: 34px; padding: 0 10px;
  border: 1px solid var(--line); border-radius: var(--r-ctrl);
  background: var(--surface-2); color: var(--ink); font-size: 13px; font-family: inherit;
  outline: none;
  transition: border-color var(--motion-hover) var(--ease-standard), box-shadow var(--motion-hover) var(--ease-standard), background var(--motion-hover) var(--ease-standard);
}
.qp-cell input::placeholder { color: var(--ink-faint); }
.qp-cell select:focus, .qp-cell input:focus { border-color: var(--accent-3); background: var(--surface); box-shadow: 0 0 0 3px color-mix(in srgb, var(--tb-focus) 14%, transparent); }
.qp-cell input[type="checkbox"] { accent-color: var(--accent-3); width: 15px; height: 15px; }
.qp-submit-row { display: flex; align-items: center; gap: 10px; margin-top: 16px; }
.qp-submit-row .btn { height: 36px; padding: 0 22px; }

/* 任务表：白色卡片 */
.qp-tbl-wrap {
  position: relative;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--r-panel);
  box-shadow: var(--shadow-card);
  overflow-x: auto;
}
.qp-tbl {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 13px;
  background: var(--surface);
  color: var(--ink-body);
}
.qp-tbl th, .qp-tbl td {
  padding: 9px 12px;
  text-align: center;
  border-bottom: 1px solid var(--line);
}
.qp-tbl th { background: var(--surface-2); color: var(--ink); font-weight: 600; white-space: nowrap; }
.qp-tbl td.left { text-align: left; }
/* 耗时 / 创建时间：定长格式，一律不换行 —— 「已运行 3 分 20 秒」断成两行会被读成
   两个数。tabular-nums 让秒数跳动时列宽不抖（同 §场景库 的数值列）。 */
.qp-tbl th.elapsed, .qp-tbl td.elapsed,
.qp-tbl th.created, .qp-tbl td.created {
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.qp-tbl td.params { width: 30%; max-width: 0; }
.qp-param-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.qp-tbl td.empty { color: var(--ink-sub); padding: 22px; text-align: center; }
.qp-tbl tbody tr:hover td { background: var(--surface-2); }
/* 新插入的行淡入；移除立即生效（不改行的生命周期，按行读取的回归不会被残行干扰）。 */
.qp-row { animation: qp-row-in var(--motion-fade) var(--ease-enter); }
@keyframes qp-row-in {
  from { opacity: 0; }
  to { opacity: 1; }
}
.qp-tbl tbody tr:last-child td { border-bottom: none; }
.qp-tbl .mono { font-family: var(--font-mono); font-size: 12px; }
.tag {
  display: inline-block; font-size: 11px; padding: 2px 10px;
  border-radius: var(--r-pill); white-space: nowrap;
  border: 1px solid transparent;
}
.st-pending { background: var(--warn-bg); color: var(--warn); border-color: var(--warn-line); }
.st-run { background: var(--accent-soft); color: var(--accent-deep); border-color: var(--tb-active-border); }
.st-ok { background: var(--ok-bg); color: var(--ok); border-color: var(--ok-line); }
.st-fail { background: var(--err-bg); color: var(--err); border-color: var(--err-line); }
.failure-tag { cursor: pointer; font-family: inherit; }
.failure-tag[aria-expanded="true"] { font-weight: 650; }
.failure-row td { text-align: left; }
.failure-panel { max-width: 540px; padding: 10px 12px; border: 1px solid var(--err-line); border-radius: var(--r-ctrl); background: var(--err-bg); overflow-wrap: anywhere; }
.failure-panel p { margin: 5px 0 0; white-space: pre-wrap; }
.failure-panel small { color: var(--ink-sub); }
.st-muted { background: var(--surface-2); color: var(--ink-sub); border-color: var(--line); }
.qp-mask { color: var(--accent-deep); background: var(--accent-soft); padding: 0 6px; border-radius: 6px; margin-left: 6px; }
.qp-sub2 { color: var(--ink-sub); margin-left: 8px; font-size: 12px; }
.qp-ops .btn { margin: 2px 3px; white-space: nowrap; }
.qp-loading { color: var(--ink-sub); font-size: 12px; }
@media (max-width: 820px) {
  .qp-tbl th, .qp-tbl td { padding-left: 7px; padding-right: 7px; }
}
</style>

<style scoped>
.sr-new-task { animation: sr-row-highlight var(--motion-sr-highlight) ease-out; }
@keyframes sr-row-highlight { from { background: var(--ok-bg); opacity: .3; } to { background: transparent; opacity: 1; } }
@media (prefers-reduced-motion: reduce) { .sr-new-task { animation: none; } }
</style>
