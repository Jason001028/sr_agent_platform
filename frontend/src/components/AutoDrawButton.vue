<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { AUTO_DRAW_GUIDANCE, useDiffStore } from '../stores/diff';
import { useViewerStore } from '../stores/viewer';
import type { ViewerRec } from '../stores/viewer';
import { useMessageCenterStore } from '../stores/messageCenter';
import { agentRepairSettings } from '../lib/agentRepairSettings';
import {
  autoDrawBlockedMessage, messageGroupLabel, type MessageAction,
} from '../lib/messageCenter';

const emit = defineEmits<{ showCandidates: [action: 'refine' | 'select'] }>();
const diff = useDiffStore();
const viewer = useViewerStore();
const messageCenter = useMessageCenterStore();

/** 自动绘制被前置条件挡住时的消息文案与下一步入口；五种 guidance 之外仍走原 toast。 */
const AUTO_DRAW_BLOCKED: Record<string, { reason: string; nextStep: string; action: MessageAction }> = {
  [AUTO_DRAW_GUIDANCE.analyze]: {
    reason: '自动绘制需要先完成差异定位。',
    nextStep: '打开差异定位并完成分析后，再点自动绘制。',
    action: { kind: 'diff-panel', label: '打开差异定位' },
  },
  [AUTO_DRAW_GUIDANCE.refine]: {
    reason: '当前差异结果来自智能比较，需要先完成原图精检。',
    nextStep: '在候选清单里完成原图精检后重试。',
    action: { kind: 'diff-candidates', label: '完成原图精检', value: 'refine' },
  },
  [AUTO_DRAW_GUIDANCE.select]: {
    reason: '智能比较结果需要先勾选修复区域。',
    nextStep: '在候选清单里勾选要绘制的区域后重试。',
    action: { kind: 'diff-candidates', label: '勾选修复区域', value: 'select' },
  },
  [AUTO_DRAW_GUIDANCE.stale]: {
    reason: '差异分析结果已过期。',
    nextStep: '重新执行差异分析后再绘制。',
    action: { kind: 'diff-panel', label: '重新执行分析' },
  },
  [AUTO_DRAW_GUIDANCE.mismatch]: {
    reason: '当前影像与分析结果不匹配。',
    nextStep: '切换到与结果匹配的影像，或重新分析后再绘制。',
    action: { kind: 'diff-panel', label: '打开差异定位' },
  },
};

function messageGroup() {
  const rec = viewer.activeRec as ViewerRec | null;
  const groupKey = (rec ? viewer.imageGroupKey(rec.sceneDir) : '') || rec?.sceneDir || rec?.lqPath || rec?.name || 'current';
  const ordinal = rec ? viewer.sceneOrdinalOf(rec) : 0;
  return { groupKey, groupLabel: messageGroupLabel(groupKey, ordinal) };
}

/** 原有的副作用：按类型打开差异面板或触发候选选择。 */
function applyGuidanceSideEffects(reason: string) {
  if (reason === AUTO_DRAW_GUIDANCE.analyze || reason === AUTO_DRAW_GUIDANCE.stale) diff.openPanel();
  if (reason === AUTO_DRAW_GUIDANCE.refine) emit('showCandidates', 'refine');
  if (reason === AUTO_DRAW_GUIDANCE.select) emit('showCandidates', 'select');
}
const drawing = computed(() => diff.autoPreparing || !!diff.autoDrawing);
const ready = computed(() => !diff.autoDrawReason);
const iconBase = `${import.meta.env.BASE_URL}icon/`;
const readyIconFailed = ref(false);
const showReadyIcon = computed(() => ready.value && !drawing.value && !readyIconFailed.value);
const hintOpen = ref(false);
const hintOffset = ref(0);
const entry = ref<HTMLElement>();
const button = ref<HTMLButtonElement>();
const hint = ref<HTMLElement>();
const shownAnalyses = new Set<string>();
const usedKey = 'sr-viewer-auto-draw-used';
let used = false;
try { used = sessionStorage.getItem(usedKey) === 'true'; } catch { /* Storage may be unavailable. */ }
let hintTimer: ReturnType<typeof setTimeout> | undefined;
let guidanceToast = '';

function positionHint() {
  if (!entry.value || !hint.value) return;
  const { left } = entry.value.getBoundingClientRect();
  hintOffset.value = Math.min(0, window.innerWidth - 12 - left - hint.value.offsetWidth);
}

function closeHint(restoreFocus = false) {
  clearTimeout(hintTimer);
  if (restoreFocus && hint.value?.contains(document.activeElement)) button.value?.focus();
  hintOpen.value = false;
}

watch(() => [diff.autoDrawReason, agentRepairSettings.value.water_only] as const, async ([reason, waterOnly]) => {
  if (guidanceToast && viewer.toast === guidanceToast) viewer.toast = '';
  guidanceToast = '';
  if (reason || waterOnly) { closeHint(true); return; }
  const id = diff.result?.autoMask?.analysis_id;
  if (used || !id || shownAnalyses.has(id)) return;
  shownAnalyses.add(id);
  hintOpen.value = true;
  hintTimer = setTimeout(() => closeHint(true), 2600);
  await nextTick();
  positionHint();
});

onMounted(() => window.addEventListener('resize', positionHint));
onBeforeUnmount(() => {
  clearTimeout(hintTimer);
  window.removeEventListener('resize', positionHint);
});

function run() {
  if (drawing.value) return;
  const reason = diff.autoDrawReason;
  if (reason) {
    const blocked = AUTO_DRAW_BLOCKED[reason];
    if (blocked) {
      messageCenter.report(autoDrawBlockedMessage({
        ...messageGroup(), title: reason,
        reason: blocked.reason, nextStep: blocked.nextStep, action: blocked.action,
      }));
      applyGuidanceSideEffects(reason);
      return;
    }
    guidanceToast = reason;
    viewer.showToast(reason);
    applyGuidanceSideEffects(reason);
    return;
  }
  used = true;
  try { sessionStorage.setItem(usedKey, 'true'); } catch { /* Keep the in-memory preference. */ }
  closeHint();
  void diff.autoDraw();
}
</script>

<template>
  <span ref="entry" class="auto-draw-entry" @keydown.esc="closeHint(true)">
    <button
      ref="button"
      type="button"
      class="auto-mask-draw"
      :class="{ ready }"
      data-e2e="auto-mask-draw"
      data-press="auto-draw"
      :aria-disabled="drawing"
      :aria-busy="drawing"
      :title="drawing ? diff.autoDrawPhase || '自动绘制进行中' : diff.autoDrawReason || (agentRepairSettings.water_only ? '将当前 PAN 的整景水域加入可编辑掩码' : diff.kfDrawPair ? '将 ori 与 NOSR 的差异绘制到同景 PAN 本体' : '将符合条件的区域加入可编辑掩码')"
      @click="run"
    >
      <img
        class="auto-draw-icon"
        :src="`${iconBase}auto-draw-${showReadyIcon ? 'ready' : 'static'}.svg`"
        width="16"
        height="16"
        alt=""
        aria-hidden="true"
        @error="readyIconFailed = readyIconFailed || showReadyIcon"
      />
      {{ diff.autoDrawing?.reviewing && !diff.autoReviewBusy ? '待审批' : drawing ? diff.autoDrawPhase || '绘制中…' : agentRepairSettings.water_only ? '绘制整景水域' : '自动绘制' }}
    </button>
    <button
      v-if="drawing"
      type="button"
      class="auto-draw-cancel"
      aria-label="取消自动绘制"
      title="取消自动绘制（Esc）"
      @click="diff.cancelAutoDraw(); button?.focus()"
    >×</button>
    <Transition name="auto-draw-hint">
      <span v-if="hintOpen" ref="hint" class="auto-draw-hint" :style="{ left: hintOffset + 'px' }">
        <span role="status">已发现可绘制区域，点击生成掩码</span>
        <button type="button" aria-label="关闭就绪提示" @click="closeHint(true)">×</button>
      </span>
    </Transition>
  </span>
</template>

<style scoped>
.auto-draw-entry { position: relative; display: inline-flex; flex: none; }
.auto-mask-draw {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 32px;
  box-sizing: border-box;
  padding: 0 9px 0 9px;
  border: 1px solid var(--tb-primary);
  border-radius: 8px;
  background: var(--tb-primary);
  color: var(--tb-primary-fg);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color var(--motion-live) var(--ease-enter),
    color var(--motion-live) var(--ease-enter), border-color var(--motion-live) var(--ease-enter);
}
.auto-mask-draw:not([aria-disabled="true"]):hover {
  background: var(--tb-primary-hover);
  border-color: var(--tb-primary-hover);
}
.auto-draw-icon {
  flex: none;
}
.auto-mask-draw[aria-disabled="true"] {
  width: 106px;
  padding-right: 24px;
  cursor: default;
}
.auto-draw-cancel, .auto-draw-hint button {
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--tb-muted);
  font: inherit;
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
}
.auto-draw-cancel { position: absolute; top: 5px; right: 4px; color: var(--tb-primary-fg); }
.auto-draw-cancel:hover { background: color-mix(in srgb, var(--tb-primary-fg) 15%, transparent); }
.auto-draw-hint button:hover { background: var(--tb-hover); color: var(--tb-fg); }
button:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 2px; }
.auto-draw-hint {
  position: absolute;
  z-index: 1;
  top: calc(100% + 6px);
  display: flex;
  align-items: center;
  gap: 6px;
  width: max-content;
  max-width: calc(100vw - 24px);
  box-sizing: border-box;
  padding: 5px 5px 5px 9px;
  border: 1px solid var(--tb-active-border);
  border-radius: 8px;
  background: var(--tb-surface);
  color: var(--tb-active-fg);
  font-size: 12px;
}
.auto-draw-hint-enter-active, .auto-draw-hint-leave-active {
  transition: opacity var(--motion-history-reveal) var(--ease-enter),
    transform var(--motion-history-reveal) var(--ease-enter);
}
.auto-draw-hint-enter-from, .auto-draw-hint-leave-to { opacity: 0; transform: translateY(4px); }
@media (prefers-reduced-motion: reduce) {
  .auto-draw-hint-enter-from, .auto-draw-hint-leave-to { transform: none; }
}
</style>
