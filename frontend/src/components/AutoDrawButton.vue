<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { AUTO_DRAW_GUIDANCE, useDiffStore } from '../stores/diff';
import { useViewerStore } from '../stores/viewer';

const emit = defineEmits<{ showCandidates: [action: 'refine' | 'select'] }>();
const diff = useDiffStore();
const viewer = useViewerStore();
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

watch(() => diff.autoDrawReason, async (reason) => {
  if (guidanceToast && viewer.toast === guidanceToast) viewer.toast = '';
  guidanceToast = '';
  if (reason) { closeHint(true); return; }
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
    guidanceToast = reason;
    viewer.showToast(reason);
    if (reason === AUTO_DRAW_GUIDANCE.analyze || reason === AUTO_DRAW_GUIDANCE.stale) diff.openPanel();
    if (reason === AUTO_DRAW_GUIDANCE.refine) emit('showCandidates', 'refine');
    if (reason === AUTO_DRAW_GUIDANCE.select) emit('showCandidates', 'select');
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
      :title="drawing ? '自动绘制进行中' : diff.autoDrawReason || '将符合条件的区域加入可编辑掩码'"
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
      {{ diff.autoDrawing?.reviewing ? '待审批' : drawing ? '绘制中…' : '自动绘制' }}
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
  width: 106px;
  height: 32px;
  box-sizing: border-box;
  padding: 0 24px 0 9px;
  border: 1px solid #147a71;
  border-radius: 8px;
  background: #147a71;
  color: #fff;
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color var(--motion-live) var(--ease-enter),
    color var(--motion-live) var(--ease-enter), border-color var(--motion-live) var(--ease-enter);
}
.auto-mask-draw:hover { background: #10695f; border-color: #10695f; }
.auto-draw-icon {
  flex: none;
}
.auto-mask-draw::after {
  content: '';
  position: absolute;
  right: 13px;
  top: calc(50% - 3px);
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0;
  transition: opacity var(--motion-live) var(--ease-enter);
}
.auto-mask-draw.ready::after { opacity: 1; }
.auto-mask-draw[aria-disabled="true"] { background: #166c67; border-color: #166c67; cursor: default; }
.auto-mask-draw[aria-disabled="true"]::after { opacity: 0; }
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
.auto-draw-cancel { position: absolute; top: 5px; right: 4px; color: #fff; }
.auto-draw-cancel:hover { background: #ffffff26; }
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
