<script setup lang="ts">
import { computed, ref, onBeforeUnmount, nextTick } from 'vue';
import '../styles/task-feedback.css';
import AppIcon from './AppIcon.vue';
import type { QueueSubmitResult } from '../lib/api';
import { receiptKind, submissionUnknown } from '../lib/submissionFeedback';
const props = defineProps<{ submit: () => Promise<QueueSubmitResult | undefined>; disabled?: boolean; title?: string; compact?: boolean; navigateOnly?: boolean; idleLabel?: string }>();
const emit = defineEmits<{ accepted: [id: number, fresh: boolean]; query: [] }>();
const state = ref('idle');
const message = ref('');
const receipt = ref<QueueSubmitResult>();
const existing = ref(false);
const visible = ref(false);
const anchor = ref<HTMLButtonElement>();
const card = ref<HTMLElement>();
const position = ref({ left: '0px', top: '0px' });
let disposed = false;
let timers: ReturnType<typeof setTimeout>[] = [];
let closeTimer: ReturnType<typeof setTimeout> | undefined;
const hovered = ref(false);
const focused = ref(false);
const statusDismissed = ref(false);
const statusVisible = computed(() => !statusDismissed.value
  && (state.value === 'error' || state.value === 'unknown'));
const compactMotionMs = 240;
const locked = () => state.value === 'submitting' || state.value === 'unknown'
  || (props.compact && state.value === 'accepted');
const later = (fn: () => void, ms: number) => { timers.push(setTimeout(() => { if (!disposed) fn(); }, ms)); };
function close() { visible.value = false; clearTimeout(closeTimer); }
function dismissStatus() {
  statusDismissed.value = true;
  if (state.value === 'error') { state.value = 'idle'; message.value = ''; }
}
function scheduleClose() {
  clearTimeout(closeTimer);
  if (!hovered.value && !focused.value) closeTimer = setTimeout(close, 6000);
}
function positionCard() {
  const b = anchor.value?.getBoundingClientRect();
  if (!b || !b.width || !b.height) { close(); return; }
  const w = Math.min(300, window.innerWidth - 24);
  const h = card.value?.offsetHeight || 62;
  position.value = { left: `${Math.max(12, Math.min(b.right - w, window.innerWidth - w - 12))}px`,
    top: `${Math.max(12, Math.min(b.bottom + 8 + h <= window.innerHeight - 12 ? b.bottom + 8 : b.top - h - 8, window.innerHeight - h - 12))}px` };
}
async function run() {
  if (props.disabled || locked()) return;
  timers.forEach(clearTimeout); timers = []; close();
  const startedAt = Date.now();
  statusDismissed.value = false;
  state.value = 'submitting'; message.value = '';
  try {
    const r = await props.submit();
    if (disposed) return;
    if (props.navigateOnly) { state.value = 'idle'; return; }
    if (!r) { state.value = 'error'; return; }
    const kind = receiptKind(r);
    if (kind === 'unknown') { state.value = 'unknown'; message.value = '提交结果待确认'; return; }
    const remaining = compactMotionMs - (Date.now() - startedAt);
    if (props.compact && remaining > 0 && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      await new Promise<void>(resolve => setTimeout(resolve, remaining));
      if (disposed) return;
    }
    receipt.value = r; existing.value = kind === 'existing'; state.value = 'accepted';
    message.value = existing.value ? '已关联现有任务' : '任务已加入队列';
    emit('accepted', r.task_id, kind === 'new');
    later(async () => { positionCard(); visible.value = true; await nextTick(); positionCard(); scheduleClose(); }, 0);
    later(() => { state.value = 'idle'; }, 1400);
  } catch (e) {
    if (disposed) return;
    state.value = submissionUnknown(e) ? 'unknown' : 'error';
    message.value = state.value === 'unknown' ? '提交结果待确认。请查询任务，确认前不要再次提交。' : `提交失败：${e instanceof Error ? e.message : String(e)}`;
    if (state.value === 'unknown') emit('query');
  }
}
onBeforeUnmount(() => { disposed = true; timers.forEach(clearTimeout); clearTimeout(closeTimer); window.removeEventListener('resize', positionCard); window.removeEventListener('scroll', positionCard, true); });
window.addEventListener('resize', positionCard);
window.addEventListener('scroll', positionCard, true);
</script>

<template>
  <div class="sr-feedback" :class="{ 'sr-compact': compact }">
    <span class="sr-button-slot">
      <button ref="anchor" type="button" class="sr-submit" :class="state" :title="title"
        :disabled="disabled || locked()" :aria-busy="state === 'submitting'"
        :aria-label="compact && state === 'submitting' ? '正在提交 SR' : undefined" @click="run">
        <span class="sr-content">
          <span class="sr-icon" aria-hidden="true">
            <i v-if="state === 'submitting'" class="sr-spinner" />
            <span v-else-if="state === 'accepted'">✓</span>
            <span v-else-if="state === 'unknown'">!</span>
            <AppIcon v-else name="square-chart-gantt" :size="15" tint />
          </span>
          <span v-if="!compact || state !== 'submitting'">{{ state === 'submitting' ? '正在提交…' : state === 'accepted'
            ? (existing ? '已关联任务' : compact ? '已提交' : '已加入队列') : state === 'unknown' ? '结果待确认' : (idleLabel || '提交 SR') }}</span>
        </span>
      </button>
    </span>
    <span class="sr-status" :class="{ 'sr-status-visible': statusVisible }"
      :role="state === 'error' ? 'alert' : 'status'" aria-live="polite">
      <span class="sr-status-text">{{ message }}</span>
      <button v-if="compact && statusVisible" type="button" class="sr-status-close"
        aria-label="关闭提交提示" title="关闭" @click="dismissStatus">×</button>
    </span>
    <button v-if="state === 'unknown'" class="sr-link" @click="emit('query')">查询已有任务状态 →</button>
    <Teleport to="body">
      <Transition name="task-feedback">
        <aside v-if="visible && receipt" ref="card" class="sr-receipt task-feedback-card" :style="position" aria-label="任务回执" @mouseenter="hovered = true; scheduleClose()" @mouseleave="hovered = false; scheduleClose()" @focusin="focused = true; scheduleClose()" @focusout="focused = !!card?.contains($event.relatedTarget as Node); scheduleClose()">
          <span class="task-feedback-symbol" aria-hidden="true">✓</span>
          <div class="task-feedback-copy">
            <strong>{{ message }}</strong>
            <p :title="receipt.notice">任务 #{{ receipt.task_id }}{{ receipt.state === 'PENDING' ? ' · 等待执行' : receipt.state === 'RUNNING' ? ' · 正在执行' : '' }}</p>
          </div>
          <button type="button" class="sr-close task-feedback-close" aria-label="关闭任务回执" @click="close">×</button>
        </aside>
      </Transition>
    </Teleport>
  </div>
</template>

<style>
:root { --motion-sr-press: 90ms; --motion-sr-content: 150ms; --motion-sr-morph: 260ms; --motion-sr-queue: 240ms; --motion-sr-highlight: 750ms; --ease-sr: cubic-bezier(.22,1,.36,1); }
.sr-feedback { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.sr-compact { flex-wrap: nowrap; position: relative; }
.sr-button-slot { display: inline-grid; place-items: center; }
.sr-compact .sr-button-slot { width: 142px; flex: none; }
.sr-compact .sr-submit {
  display: inline-grid; place-items: center; box-sizing: border-box; padding: 0;
  height: 32px; border-radius: 8px; font-weight: 500;
  transition: width 240ms var(--ease-sr), border-radius 240ms var(--ease-sr), background 240ms var(--ease-sr), color 240ms;
}
.sr-compact .sr-submit.submitting { width: 32px; border-radius: 50%; }
.sr-compact .sr-submit.accepted { background: #287858; color: #fff; opacity: 1; }
.sr-compact .sr-status { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
.sr-compact .sr-status-visible { position: fixed; right: 18px; bottom: 110px; width: min(320px, calc(100vw - 36px)); height: auto; clip-path: none; padding: 12px; border-radius: 8px; background: var(--surface); border: 1px solid var(--warn-line); z-index: 2000; display: flex; align-items: flex-start; gap: 8px; }
.sr-status-text { min-width: 0; overflow-wrap: anywhere; }
.sr-status-close { flex: none; width: 20px; height: 20px; margin: -2px -4px -2px 0; padding: 0; border: 0; border-radius: 5px; background: transparent; color: var(--ink-sub); font: inherit; font-size: 16px; line-height: 1; cursor: pointer; }
.sr-status-close:hover { background: var(--tb-hover); color: var(--ink); }
.sr-status-close:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 1px; }
.sr-submit:disabled:not(.submitting):not(.unknown) { opacity: .55; cursor: not-allowed; }
.sr-receipt { max-height: calc(100vh - 24px); overflow-y: auto; }
.sr-submit { width: 142px; height: 36px; border: 1px solid transparent; border-radius: 9px; background: var(--tb-primary); color: white; font-family: inherit; font-size: 13px; font-weight: 600; cursor: pointer; transition: background var(--motion-sr-morph) var(--ease-sr), color var(--motion-sr-morph), transform 110ms ease-out; }
.sr-submit:active:not(:disabled) { transform: scale(.975); transition-duration: var(--motion-sr-press); }
.sr-submit.accepted { background: var(--ok-bg); color: var(--tb-primary); }
.sr-submit.unknown { background: var(--warn-bg); color: var(--warn); }
.sr-submit:disabled { cursor: default; }
.sr-submit > span { display: inline-flex; align-items: center; gap: 6px; }
.sr-icon { display: inline-flex; align-items: center; justify-content: center; width: 15px; height: 15px; flex: none; }
.sr-spinner { width: 12px; height: 12px; border: 1.5px solid #ffffff60; border-top-color: white; border-radius: 50%; animation: sr-spin .7s linear infinite; }
@keyframes sr-spin { to { transform: rotate(360deg); } }
.sr-status { font-size: 12px; color: var(--ink-sub); }
.sr-receipt { position: fixed; z-index: 2000; width: min(300px, calc(100vw - 24px)); transform-origin: top right; pointer-events: auto; }
.sr-link { background: none; border: 0; cursor: pointer; color: var(--tb-primary); font-size: 12px; font-weight: 600; padding: 0; }
@media (prefers-reduced-motion: reduce) { .sr-submit, .sr-receipt, .sr-submit > span { transform: none !important; transition: none !important; } .sr-spinner { animation: none; } }
</style>
