<script setup lang="ts">
/**
 * ContextPanel.vue — viewer 右侧上下文侧舱（阶段6 v1.0 需求）
 * ------------------------------------------------------------------
 * 可折叠固定右栏（宽 400 = 左 FileList 的 400，默认展开、展开状态 localStorage 持久化；
 * 掩码绘制模式不自动收起）。顶部 [ROI / 工具] | [Agent]（默认）两个 tab，子内容分别由
 * RoiToolsTab / AgentChatTab 承载（v-show 常驻，切换 tab 不打断队列 SSE / Agent 会话）。
 * DOM = 两个兄弟根节点（ctx-toggle + ctx-rail），与左侧 [sidebar, side-toggle] 镜像。
 *
 * **展开状态 2026-09-20 提升到 store**（原先在组件里）：分屏对比要能自动收起它、退出时
 * 再恢复用户此前的手动状态。localStorage 的 key 与默认值一字未改（见
 * stores/viewer.ts 的 readCtxRailOpen），老用户体验不变。
 */
import { computed, nextTick, ref, watch, onMounted, onBeforeUnmount } from 'vue';
import { useViewerStore } from '../stores/viewer';
import AgentChatTab from './AgentChatTab.vue';
import AgentBotIcon from './AgentBotIcon.vue';
import BatchTaskDock from './BatchTaskDock.vue';
import ComputePulse from './ComputePulse.vue';
import { useChatStore } from '../stores/chat.js';
import { useBatchGoalStore } from '../stores/batchGoal.js';
import { useSidebarMotion } from '../composables/useSidebarMotion';

const store = useViewerStore();
const chat = useChatStore();
const batch = useBatchGoalStore();
type CtxTab = 'roi' | 'agent';
function readTab(): CtxTab {
  try {
    const saved = localStorage.getItem('sr.viewer.ctxTab');
    return saved === 'roi' || saved === 'batch' ? 'roi' : 'agent';
  } catch { return 'agent'; }
}
const tab = ref<CtxTab>(readTab());
function openAnnotationConversation(){tab.value='agent';}
onMounted(()=>window.addEventListener('annotation-conversation',openAnnotationConversation));
onBeforeUnmount(()=>window.removeEventListener('annotation-conversation',openAnnotationConversation));
watch(tab, value => {
  try { localStorage.setItem('sr.viewer.ctxTab', value); } catch { /* Optional persistence. */ }
});
const shownTab = tab;
function openBatchTask() { tab.value = 'roi'; store.setCtxRailOpen(true); }
function openBatchAgent() { tab.value = 'agent'; store.setCtxRailOpen(true); }
onMounted(() => window.addEventListener('batch-agent-handoff', openBatchAgent));
onBeforeUnmount(() => window.removeEventListener('batch-agent-handoff', openBatchAgent));
onMounted(() => window.addEventListener('batch-task-open', openBatchTask));
onBeforeUnmount(() => window.removeEventListener('batch-task-open', openBatchTask));

/** store 里存的是「展开」，组件里用「收起」更自然（CSS 也是 .collapsed）。 */
const collapsed = computed({
  get: () => !store.ctxRailOpen,
  set: (v: boolean) => store.setCtxRailOpen(!v),
});
const railToggle = ref<HTMLButtonElement>();
const rail = ref<HTMLElement>();
useSidebarMotion(rail, () => collapsed.value);
async function showDiffCandidates(action: 'refine' | 'select') {
  tab.value = 'roi';
  store.setCtxRailOpen(true);
  await nextTick();
  const candidates = rail.value?.querySelector<HTMLElement>('.diff-cand');
  const control = candidates?.querySelector<HTMLElement>(action === 'refine'
    ? '[data-diff-refine]:enabled' : '[data-diff-select]:enabled') ?? candidates;
  control?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  control?.focus({ preventScroll: true });
}
defineExpose({ showDiffCandidates });
watch(collapsed, value => {
  if (value && rail.value?.contains(document.activeElement)) railToggle.value?.focus();
});

const toggleGlyph = () => (collapsed.value ? '«' : '»');
const toggleTitle = () => (collapsed.value ? '展开上下文侧舱' : '收起上下文侧舱');
</script>

<template>
  <button
    ref="railToggle"
    type="button"
    class="ctx-toggle"
    :aria-label="toggleTitle()"
    :aria-expanded="!collapsed"
    aria-controls="viewer-context-panel"
    :title="toggleTitle()"
    @click="collapsed = !collapsed"
  >{{ toggleGlyph() }}</button>

  <aside id="viewer-context-panel" ref="rail" class="ctx-rail" :class="{ collapsed }" :inert="collapsed" aria-label="查看器侧舱">
    <div class="ctx-rail-content">
    <ComputePulse :visible="!collapsed" />
    <div class="ctx-tabs" role="group" aria-label="侧舱视图">
      <button
        type="button"
        class="ctx-tab"
        :class="{ on: shownTab === 'roi' }"
        :aria-pressed="shownTab === 'roi'"
        aria-controls="viewer-tools"
        @click="tab = 'roi'"
        >工具栏<span v-if="batch.snapshot && !batch.isDone" class="task-dot" aria-label="有活动批次">•</span></button>
      <button
        type="button"
        class="ctx-tab"
        :class="{ on: shownTab === 'agent' }"
        :aria-pressed="shownTab === 'agent'"
        aria-controls="viewer-agent"
        @click="tab = 'agent'"
        ><AgentBotIcon :status="chat.agentStatus" :size="16" />Agent</button>
    </div>
    <div class="ctx-body">
      <!-- 各块都常驻（v-show），切换不打断队列 SSE / Agent 会话 / 批次事件流；淡入只做
           新进来那块，旧的立即让位。pane 绝对定位叠在同一块区域 —— 否则 v-show 离场
           的那 100ms 里各块各占 100% 高度，正在进入的那块会被挤出可视区。 -->
      <Transition name="ctx-content-fade">
        <div v-show="shownTab === 'roi'" id="viewer-tools" class="ctx-pane tools-pane">
          <button v-if="store.fineTuneCompareAvailable || store.fineTuneCompareOpening"
            type="button" class="outbtn fine-tune-compare-entry" :aria-pressed="!!store.fineTuneCompare"
            :aria-busy="store.fineTuneCompareOpening" @click="store.toggleFineTuneCompare()">对比微调效果</button>
          <BatchTaskDock />
        </div>
      </Transition>
      <Transition name="ctx-content-fade">
        <div v-show="shownTab === 'agent'" id="viewer-agent" class="ctx-pane">
          <AgentChatTab />
        </div>
      </Transition>

    </div>
    </div>
  </aside>
</template>

<style scoped>
/* 右栏 = 左 [sidebar(400) + toggle(26)] 的同族（同 chrome 底、同 toggle 样式），宽度也与
   左栏对齐：置顶的「待修复清单」里要排得下三段式进度条 + 驳回/非模糊通过两个按钮一行，
   再窄就得换行。两栏同时展开时 chrome 占 852px，1366 宽屏上画布只剩约 510px ——
   两边都能收起（各自栏边的 « / »），窄屏上收掉一边即可。 */
.ctx-toggle {
  flex: none;
  width: 26px;
  background: var(--surface-2);
  border: 0;
  border-left: 1px solid var(--line);
  padding: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  color: var(--ink-sub);
  font-size: 13px;
  font-family: inherit;
  user-select: none;
  transition: color var(--motion-hover) var(--ease-standard), background var(--motion-hover) var(--ease-standard);
}
.ctx-toggle:hover {
  color: var(--accent-deep);
  background: var(--accent-soft);
}
.ctx-toggle:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: -2px; }

.ctx-rail {
  --tools-gutter: 16px;
  --tools-line: #dce2e7;
  --rail-width: var(--viewer-sidebar-width, min(400px, 74vw));
  width: calc(var(--rail-width) * var(--sidebar-openness, 1));
  position: relative;
  flex: none;
  background: var(--chrome);
  overflow: clip;
}
.ctx-rail::after {
  content: '';
  position: absolute;
  inset: 0 auto 0 0;
  width: 1px;
  background: var(--tools-line);
  pointer-events: none;
}
.ctx-rail.collapsed { --sidebar-openness: 0; }
.ctx-rail-content {
  position: absolute;
  inset: 0 0 0 auto;
  width: 100%;
  display: flex;
  flex-direction: column;
}
.ctx-rail[data-sidebar-moving] > .ctx-rail-content,
.ctx-rail.collapsed > .ctx-rail-content {
  width: var(--rail-width);
}

.ctx-tabs {
  flex: none;
  display: flex;
  padding: 0 var(--tools-gutter);
  border-bottom: 1px solid var(--tools-line);
  background: var(--surface);
}
.ctx-tab {
  flex: 1;
  min-height: 38px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--ink-sub);
  font-size: 14px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  transition: background var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.ctx-tab:hover { color: var(--accent-deep); background: var(--tb-hover); }
.ctx-tab:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: -2px; }
.ctx-tab.on {
  color: var(--accent-deep);
  border-bottom-color: var(--accent-deep);
}

.ctx-body {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow: hidden;
  background: var(--surface);
}
.task-dot { color: var(--accent-deep); font-size: 14px; }
.tools-pane { display: flex; flex-direction: column; min-height: 0; }
.fine-tune-compare-entry {
  align-self: flex-start;
  flex: none;
  margin: 8px var(--tools-gutter) 4px;
  min-height: 32px;
  padding: 6px 11px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--surface-1);
  color: var(--ink-sub);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.fine-tune-compare-entry:hover, .fine-tune-compare-entry[aria-pressed='true'] {
  color: var(--accent-deep);
  background: var(--accent-soft);
}
.ctx-pane { position: absolute; inset: 0; }
/* 只给**进入**的那块做淡入：离场留空反而干净（交叉淡化会让两段内容叠字）。
   没有 leave 规则 = Vue 认为无过渡，切 tab 时旧内容立即隐藏。 */
.ctx-content-fade-enter-active { transition: opacity var(--motion-fold) var(--ease-standard); }
.ctx-content-fade-enter-from { opacity: 0; }
@media (max-width: 760px) {
  .ctx-rail { --tools-gutter: 12px; }
}
@media (prefers-reduced-motion: reduce) {
  .ctx-content-fade-enter-active { transition: none; }
}
</style>
