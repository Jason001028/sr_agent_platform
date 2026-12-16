<script setup lang="ts">
/**
 * QcListPanel.vue — 查看器 ROI/工具 tab 置顶的「待修复清单」面板
 * ------------------------------------------------------------------
 * 导入质检部门给的《待修复清单.txt》（结构见 lib/qclist.ts），把「哪条伪影、在哪个
 * 坐标、谁提的、我走到哪一步」摆在同一屏，修完一键把处置结果写回同一份 .txt。
 *
 * 三条要点：
 * - 面板随清单存在与否两种形态：没导入只有一行「导入 .txt」；导入后是列表 + 编辑区。
 * - 「当前打开的图」自动选中对应行（按场景目录末段 = 生产全名匹配，口径见
 *   store.selectForScene —— 清单那列多半缺产品段，所以要按候选集合对，不能逐字比）。
 *   Source coordinates retain row,col order when passed to locatePixel(X,Y).
 *   Keep this order consistent with Toolbar prefill.
 * - 「同步到 TXT」写回整份文档。
 * - 「一键解析」按清单顺序准备左侧影像卡；点某一行会把左侧
 *   对应的卡点亮并滚到眼前（火候全在 viewer.lightCards / FileList 的 .lit）。
 */
import { computed, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { useQcListStore } from '../stores/qclist';
import { useScenesStore } from '../stores/scenes';
import { useQueueStore } from '../stores/queue';
import { QC_STATUS_LABEL } from '../lib/qclist';
import type { QcIssue } from '../lib/qclist';
import { sceneNameCandidates } from '../lib/qcbatch';
import { requestAgentRepair } from '../lib/batchHandoff';
import { agentRepairSettings } from '../lib/agentRepairSettings';
import fileTextIcon from '../../icon/file-text.svg?raw';
import uploadIcon from '../../icon/upload.svg?raw';

const viewer = useViewerStore();
const qc = useQcListStore();
const scenes = useScenesStore();
const queue = useQueueStore();

const fileInput = ref<HTMLInputElement | null>(null);
const opening = ref(false);

/** 当前打开的图对应的清单行名（没有 / 本地图 → 空串）。
 *
 *  取**场景目录**而不是 lqPath 的末段：中间产物（SR 产物 / NOSR）的 lqPath 可能为空，
 *  而场景目录一定有 —— 批量入列后左右两侧的联动全靠它对上。对上与否交给 store 的
 *  `rowForScene`（它才认「清单缺产品段」这件事，逐字比在这条路上恒不成立）。 */
const activeName = computed(() => {
  const rec = viewer.activeRec;
  const dir = rec?.sceneDir ?? rec?.lqPath;
  return qc.rowForScene(dir)?.name ?? '';
});

const groupNumbers = computed(() => {
  const numbers = new Map<string, number>();
  for (const rec of viewer.recs) {
    const issue = qc.rowForScene(rec.sceneDir);
    if (!issue || numbers.has(issue.name)) continue;
    const number = viewer.sceneOrdinalOf(rec);
    if (number) numbers.set(issue.name, number);
  }
  return numbers;
});
const rows = computed(() => qc.issues.map((issue, index) => {
  const number = groupNumbers.value.get(issue.name);
  const label = number
    ? '影像组 ' + String(number).padStart(2, '0')
    : '清单第 ' + String(index + 1).padStart(2, '0') + ' 景';
  return { issue, label };
}));
const selected = computed(() => rows.value.find(({ issue }) => issue.name === qc.selName));
const problemTypes = computed(() => new Set(qc.issues.map(issue => issue.kind).filter(Boolean)));
const showProblemType = computed(() => problemTypes.value.size > 1);

const progress = computed(() => {
  const failed = Object.keys(qc.bakeFails).length;
  const missing = Object.keys(qc.bakeNotes).filter(name => !qc.bakeFails[name]).length;
  const parsed = qc.bakeParsed.size;
  const processed = parsed + missing + failed;
  return {
    processed,
    segments: [
      { key: 'parsed', label: '已解析', count: parsed },
      { key: 'missing', label: '缺 NOSR', count: missing },
      { key: 'failed', label: '失败', count: failed },
      { key: 'pending', label: '待解析', count: Math.max(0, qc.counts.total - processed) },
    ],
  };
});
const agentReady = computed(() => qc.bakeState === 'done' && !Object.keys(qc.bakeFails).length);
const bakeLabel = computed(() => {
  if (qc.bakeState === 'stopping') return '正在停止…';
  if (qc.bakeState === 'running') return '停止解析';
  return qc.bakeState === 'done' || qc.bakeState === 'stopped' ? '重新解析' : '一键解析';
});
function disposition(name: string): string {
  const status = qc.statusOf(name);
  return status ? QC_STATUS_LABEL[status] : '待复核';
}
function rowStatus(name: string): string {
  if (qc.bakeFails[name]) return '解析失败';
  return qc.bakeNotes[name] ? '缺 NOSR' : disposition(name);
}
function parseStatus(name: string): string {
  if (qc.bakeFails[name]) return '解析失败';
  if (qc.bakeNotes[name]) return '缺 NOSR';
  return qc.bakeParsed.has(name) ? '已解析' : '待解析';
}

function onPick(e: Event) {
  const el = e.target as HTMLInputElement;
  const f = el.files?.[0];
  if (f) void qc.importFile(f);
  el.value = '';                 // 允许重复选同一个文件
}

/* ---------------- 写回 ---------------- */

const syncing = ref(false);

/** 把整份文档写回盘阵上那份 .txt。忙的时候挡住重复点（写盘是不能并行的事）。
 *  出错时 store 已经弹了后端原话，这里不重复报。 */
async function sync() {
  if (syncing.value || !qc.targetPath.trim()) return;
  syncing.value = true;
  try {
    await qc.syncToTarget();
  } finally {
    syncing.value = false;
  }
}

/** 点行：选中；左侧对应的卡点亮并滚到眼前；若这行就是当前打开的图，同时把视图跳过去。
 *
 *  点亮用**候选集合**（这一行的名字补上产品段后的几种形态）去对卡片的场景目录名，
 *  命中的是同一景的**全部**卡（本体 + NOSR 两张）。它与 `qc.select` 的 1:1 名字相等
 *  互不干扰：前者只给左栏上色 + 滚动，后者驱动这一行的选中态与「打开 / 当前」。
 *  没点亮任何一张时只出一声 toast —— 假阴性最坏是多说一句话，绝不会点亮错的一张。
 *
 *  **再点同一行 = 取消选中**：聚焦遮罩要有一个「不聚焦」的出口，否则只能靠关清单或
 *  清空暂存区。取消时点亮与聚焦一起收，左侧不再滚（用户是在收手，不该再动视口）。 */
function onRow(it: QcIssue) {
  if (qc.selName === it.name) {
    qc.select(null);
    viewer.clearLights();
    viewer.clearSpotlight();
    return;
  }
  qc.select(it.name);
  const ids = viewer.lightCards(sceneNameCandidates(it.name, it.imgType));
  if (!ids.length) viewer.showToast('左侧还没有这一景的卡片');
  if (it.name === activeName.value && it.row !== null && it.col !== null) {
    // Preserve source order, consistent with Toolbar prefill.
    viewer.locatePixel(it.row, it.col);
  }
}

/* ---------------- 场景聚焦遮罩 ----------------
   右侧「选中的那一行」就是左侧「聚焦的那一景」。聚焦状态从 `qc.selName` 这**一个**
   来源推出来（不再各处零散地调 setSpotlight）：点行、再点取消、自动选中当前打开的图、
   换清单/关清单把这行清掉 —— 所有改 selName 的路径都自动同步，不会漏；也不会出现
   遮罩停在一景、右侧却选中另一行的错位。

   注意它只管**聚焦窗口**；卡片点亮与滚动仍由 onRow 里那次 lightCards 负责 ——
   自动选中（打开一张卡）不该把列表滚一下，但把窗口挪到那一景是合理的。 */
watch(() => {
  const it = qc.selIssue;
  // 拖入卡片可能在选中行保持不变时才取得 sceneDir。
  return it ? viewer.sceneCardIds(sceneNameCandidates(it.name, it.imgType)) : [];
}, (ids) => {
  if (ids.length) viewer.setSpotlight(ids);
  else viewer.clearSpotlight();
}, { immediate: true });

/* ---------------- 一键解析 ---------------- */

const GO_TITLE = '按清单顺序解析本体和 NOSR，并加入左侧工作区';

/** 按钮只有两种动作：待命时开跑、跑着时收手。正在收手（stopping）时再点没有意义
 *  —— 那一景的取图请求停不下来，得等它生成完。 */
function onBake() {
  if (qc.bakeState === 'running') qc.stopBake();
  else if (qc.bakeState !== 'stopping') void qc.bakeAll();
}

const agentPreparing = ref(false);
async function onAgentRepair() {
  if (agentPreparing.value) return;
  agentPreparing.value = true;
  const list = qc.list;
  const revision = qc.coordinateImportRevision;
  try {
    if (!list || !qc.issues.length) return;
    // 移交给 Agent 后不再聚焦某一景：先收掉选中行、点亮与左侧聚焦遮罩，再开始可能
    // 较久的解析。遮罩显式清一次，不单靠 selName 的 watch —— 交接事件处理期间若
    // 组件被切走，遮罩不该留在查看器上。口径与 onRow 的「再点一行取消选中」一致。
    qc.select(null);
    viewer.clearLights();
    viewer.clearSpotlight();
    if (qc.bakeState !== 'done') await qc.bakeAll();
    if (qc.list !== list || qc.coordinateImportRevision !== revision) {
      viewer.showErr('清单已更换或关闭，请重新点击 Agent协助');
      return;
    }
    if (qc.bakeState !== 'done') {
      viewer.showErr('解析未全部完成，已取消发送 Agent 消息；请完成一键解析后重试');
      return;
    }
    if (Object.keys(qc.bakeFails).length) {
      viewer.showErr('部分场景解析失败，已取消发送 Agent 消息；请查看解析失败记录，重新解析后重试');
      return;
    }
    requestAgentRepair(() => qc.list === list && qc.coordinateImportRevision === revision);
  } catch (e) {
    viewer.showErr('解析失败，未发送 Agent 消息：' + (e instanceof Error ? e.message : String(e)));
  } finally {
    agentPreparing.value = false;
  }
}

/** 去盘阵把这一行对应的场景开出来（不是当前图的行才显示这个入口）。 */
async function onOpen(it: QcIssue) {
  if (opening.value) return;
  opening.value = true;
  try {
    // 名字里**没有产品段**（清单第一列的常态：`…_001_L1`，盘阵上叫 `…_001_L1_PAN`），
    // 补哪一段由后端按这一行的影像类型定 —— 把它一起递过去（`imgType` 是 desc 里那格
    // 「影像类型:pan」，没写就是空串，后端见空串默认 _PAN）。
    // openByName 按「错误串」返回（'' = 成功）：本面板在 /viewer，scenes.error
    // 在那里没人渲染，得把原因接过来喂 viewer 的错误条，否则点了像没反应。
    const err = await scenes.openByName(it.name, it.imgType);
    if (err) viewer.showErr(err);
  } finally {
    opening.value = false;
  }
}

// 当前打开的图变了 → 自动选中对应的行（切图时不用再自己找一遍）。
// watch 的键与 activeName 同源（场景目录优先），否则两边会在中间产物上分歧。
// 这里**只**选中、不点亮：点亮是「人点了一行」的动作，自动选中跟着闪一下反而分不清
// 是「我点的」还是「它自己跳的」。
watch(
  () => viewer.activeRec?.sceneDir ?? viewer.activeRec?.lqPath,
  (dir) => qc.selectForScene(dir),
  { immediate: true },
);

// 提交 SR 后把该行推进到「已提交任务」。tasks 每次都是**整个数组换掉**
// （queue.ts 的 list() 与 SSE 的 mergeJobUpdate 都赋值 tasks.value），所以浅 watch 够。
watch(
  () => queue.tasks,
  (ts) => qc.noteSubmittedDirs(ts.map((t) => t.params.lq_path)),
);
</script>

<template>
  <section class="qc-sec" aria-label="质检 TXT 清单">
    <div class="qc-h">
      <h4 class="qc-title">
        <span class="qc-title-mark" aria-hidden="true" v-html="fileTextIcon"></span>
        <span class="qc-title-text">质检 TXT 清单</span>
      </h4>
      <button type="button" class="qc-ob" @click="fileInput?.click()">
        <span class="qc-ob-icon" aria-hidden="true" v-html="uploadIcon"></span>
        <span>{{ qc.loaded ? '换清单' : '导入 TXT' }}</span>
      </button>
      <input ref="fileInput" type="file" accept=".txt,text/plain" hidden @change="onPick">
    </div>

    <div v-if="qc.loaded" :key="qc.coordinateImportRevision" class="qc-content">
      <div class="qc-progress">
        <div class="qc-progress-head">
          <strong>解析进度</strong>
          <span>已处理 {{ progress.processed }} / {{ qc.counts.total }} 景</span>
        </div>
        <div class="qc-track" aria-hidden="true">
          <span v-for="segment in progress.segments.filter(item => item.count)" :key="segment.key"
            :class="segment.key" :style="{ flexGrow: segment.count }" />
        </div>
        <ul class="qc-segments" aria-label="解析状态">
          <li v-for="segment in progress.segments" :key="segment.key" :class="segment.key">
            {{ segment.label }} {{ segment.count }}
          </li>
        </ul>
      </div>

      <button type="button" class="qc-go" :class="{ 'qc-primary': !agentReady }"
        :disabled="qc.bakeState === 'stopping'" :title="GO_TITLE" @click="onBake">
        {{ bakeLabel }}
      </button>
      <div class="qc-actions">
        <button type="button" class="qc-agent"
          data-e2e="qc-agent-repair" :disabled="agentPreparing"
          :title="agentRepairSettings.inspection_only
            ? '等清单解析完成后，由 Agent 进行只读质检'
            : '等清单解析完成后，由 Agent 准备修复计划'"
          @click="onAgentRepair">{{ agentPreparing ? '等待解析…' : 'Agent 协助' }}</button>
        <button type="button" @click="qc.close()">关闭清单</button>
        <button type="button" v-if="!qc.daily" class="qc-sync" :disabled="syncing || !qc.targetPath.trim()"
          :title="qc.targetPath.trim() ? '同步整份清单' : '未配置同步目标'" @click="sync">
          {{ syncing ? '同步中…' : '同步到 TXT' }}
        </button>
      </div>
      <ul class="qc-list">
        <li v-for="{ issue, label } in rows" :key="issue.name" class="qc-item">
          <button type="button" class="qc-row"
            :class="{ on: qc.selName === issue.name, 'bake-fail': !!qc.bakeFails[issue.name] }"
            :aria-pressed="qc.selName === issue.name" @click="onRow(issue)">
            <span class="qc-ident">
              <strong class="qc-name">{{ label }}</strong>
              <span v-if="showProblemType" class="qc-kind">{{ issue.kind }}</span>
            </span>
            <span class="qc-row-status" :class="{
              failed: qc.bakeFails[issue.name], missing: !qc.bakeFails[issue.name] && qc.bakeNotes[issue.name],
            }">{{ rowStatus(issue.name) }}</span>
          </button>
        </li>
      </ul>

      <div v-if="selected" class="qc-selected">
        <div>
          <strong>{{ selected.label }}</strong>
          <p>{{ parseStatus(selected.issue.name) }} · {{ disposition(selected.issue.name) }}</p>
        </div>
        <button v-if="selected.issue.name !== activeName" type="button" :disabled="opening" @click="onOpen(selected.issue)">
          {{ opening ? '打开中…' : '打开影像' }}
        </button>
      </div>

    </div>
  </section>
</template>

<style scoped>
.qc-sec { min-width: 0; color: var(--ink); }
.qc-h { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0; }
.qc-title { display: flex; align-items: center; gap: 8px; margin: 0; min-width: 0; font-size: var(--text-title, 13px); font-weight: 650; }
.qc-title-mark {
  display: grid; place-items: center; flex: none; width: 26px; height: 26px;
  border-radius: 8px; background: var(--accent-soft); color: var(--accent-deep);
}
.qc-title-mark :deep(svg) { display: block; width: 16px; height: 16px; }
.qc-title-text { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.qc-sec .qc-ob {
  display: inline-flex; align-items: center; flex: none; gap: 5px; white-space: nowrap;
  transition: background var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.qc-sec .qc-ob:hover:enabled { background: var(--accent-soft); color: var(--accent-deep); }
.qc-sec .qc-ob:active:enabled { background: var(--tb-hover); }
.qc-ob-icon { display: inline-flex; flex: none; width: 14px; height: 14px; }
.qc-ob-icon :deep(svg) { display: block; width: 14px; height: 14px; }
.qc-content { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--space-2, 8px); margin-top: var(--space-2, 8px); animation: qc-content-in 180ms var(--ease-enter) both; }
@keyframes qc-content-in {
  from { opacity: 0; transform: translateY(4px); }
  to { opacity: 1; transform: translateY(0); }
}
.qc-progress-head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
.qc-progress-head, .qc-segments { font-size: var(--text-meta, 11px); color: var(--ink-sub); }
.qc-progress-head > span { flex: none; white-space: nowrap; font-variant-numeric: tabular-nums; }
.qc-progress-head strong { color: var(--ink); font-weight: 650; }
.qc-track { display: flex; gap: 2px; height: 8px; margin-block: var(--space-1, 4px); overflow: hidden; border-radius: 4px; }
.qc-track span { min-width: 1px; flex-basis: 0; }
.qc-track .parsed { background: var(--tb-primary); }
.qc-track .missing { background: var(--warn); }
.qc-track .failed { background: var(--err); }
.qc-track .pending { background: var(--tb-border); }
.qc-segments { display: flex; flex-wrap: wrap; gap: 2px 8px; list-style: none; padding: 0; margin: 0; }
.qc-segments li { white-space: nowrap; font-variant-numeric: tabular-nums; }
.missing { color: var(--notice-job-ink); }
.failed, .bake-fail .qc-row-status { color: var(--err); }
.qc-sec button {
  min-height: 30px; padding: 4px 8px; border: 1px solid var(--tb-border); border-radius: 8px;
  background: var(--surface); color: var(--tb-fg); font: inherit; font-size: var(--text-body, 12.5px); cursor: pointer;
}
.qc-sec button:hover:enabled { border-color: var(--accent-deep); }
.qc-sec button:disabled { opacity: .65; cursor: default; }
.qc-sec .qc-go { min-height: 32px; font-size: 13px; font-weight: 650; }
.qc-sec .qc-primary {
  background: var(--tb-primary); border-color: var(--tb-primary); color: var(--tb-primary-fg);
}
.qc-sec .qc-primary:hover:enabled { background: var(--tb-primary-hover); }
.qc-actions { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; }
.qc-actions > button { padding-inline: 2px; }
.qc-list {
  list-style: none; display: grid; gap: 4px; margin: 0; padding: 0;
  max-height: 232px; overflow: auto; scrollbar-width: thin;
}
.qc-sec .qc-row {
  display: flex; align-items: center; justify-content: space-between; gap: 6px;
  width: 100%; height: 44px; padding: 4px 8px; text-align: left;
  border-color: var(--line); border-inline-start-width: 2px;
}
.qc-sec .qc-row.on { background: var(--accent-soft); border-inline-start-color: var(--tb-primary); }
.qc-ident { display: grid; gap: 1px; min-width: 0; }
.qc-name, .qc-kind { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.qc-name { font-size: 13px; font-weight: 650; color: var(--ink); }
.qc-kind, .qc-row-status { font-size: var(--text-meta, 11px); }
.qc-kind { color: var(--ink-sub); }
.qc-row-status { flex: none; white-space: nowrap; }
.qc-selected {
  display: flex; justify-content: space-between; gap: 6px; align-items: center;
  padding: 8px; background: var(--tb-bg); border-radius: 8px;
}
.qc-selected strong { font-size: 13px; font-weight: 650; }
.qc-selected p { margin: 0; color: var(--ink-sub); font-size: var(--text-meta, 11px); }
.qc-sec button:focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 2px; }
.qc-sec .qc-row:focus-visible { outline-offset: -2px; }
@media (prefers-reduced-motion: reduce) { .qc-content { animation: none; } }
</style>
