<script setup lang="ts">
import { animate } from 'motion';
import { computed, onScopeDispose, ref, watch } from 'vue';
import { toolDetails, type ActivityStep } from '../lib/agentActivity';
import { ACTIVITY_LINE_LIMIT } from '../lib/activityDisplay';
const props = defineProps<{ step: ActivityStep; visible: boolean; developerMode?: boolean }>();
const details = computed(() => toolDetails(props.step));
const stateLabels = {running:'执行中',success:'已完成',failed:'失败',interrupted:'结果未确认',deferred:'本轮未执行'};
const now = ref(Date.now());
watch(() => props.step.state === 'running' ? props.step.startedAt : undefined, (startedAt, _, onCleanup) => {
  if (startedAt === undefined) return;
  now.value = Date.now();
  const timer = setInterval(() => { now.value = Date.now(); }, 1000);
  onCleanup(() => clearInterval(timer));
}, { immediate: true });
const duration = computed(() => {
  const { state, startedAt, result } = props.step;
  if (state === 'running' && startedAt !== undefined) {
    const seconds = Math.floor((now.value - startedAt) / 1000);
    return seconds >= 3 ? `已等待 ${seconds} 秒` : '';
  }
  const ms = result?.durationMs;
  return typeof ms === 'number' ? ms < 1000 ? '不到 1 秒' : `${Math.floor(ms / 1000)} 秒` : '';
});
const label = computed(() => [props.step.label, props.step.target].filter(Boolean).join(' · '));
const fullLine = computed(() => [label.value, props.step.summary, duration.value].filter(Boolean).join(' · '));
const lineParts = computed(() => {
  const parts = [label.value, props.step.summary && ` · ${props.step.summary}`, duration.value && ` · ${duration.value}`];
  let remaining = ACTIVITY_LINE_LIMIT;
  return parts.map((part, index) => {
    const characters = Array.from(part);
    const truncated = characters.length > remaining
      || characters.length === remaining && parts.slice(index + 1).some(Boolean);
    const visible = truncated
      ? remaining > 0 ? characters.slice(0, remaining - 1).join('') + '…' : ''
      : part;
    remaining = Math.max(0, remaining - characters.length);
    return visible;
  });
});

let openness = props.visible ? 1 : 0;
let animation: ReturnType<typeof animate> | undefined;
function stopFold() {
  animation?.stop();
  animation = undefined;
}
function fold(element: Element, done: () => void, target: number) {
  const row = element as HTMLElement;
  function finish() {
    openness = target;
    animation = undefined;
    delete row.dataset.folding;
    row.style.removeProperty('grid-template-rows');
    done();
  }
  if (openness === target || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
    finish();
    return;
  }
  // A fractional grid track follows the natural height, including any open details.
  row.dataset.folding = '';
  row.style.gridTemplateRows = `${openness}fr`;
  animation = animate(openness, target, {
    duration: 0.2,
    ease: 'easeOut',
    onUpdate(value) {
      openness = value;
      row.style.gridTemplateRows = `${value}fr`;
    },
    onComplete: finish,
  });
}
onScopeDispose(stopFold);
</script>
<template>
  <Transition :css="false"
    @enter="(element, done) => fold(element, done, 1)"
    @leave="(element, done) => fold(element, done, 0)"
    @enter-cancelled="stopFold" @leave-cancelled="stopFold">
  <li v-show="visible" class="activity-step" :inert.attr="visible ? undefined : true" :data-state="step.state" :data-attention="!!step.attention">
    <details class="step-disclosure">
      <summary class="step-line trace-row">
        <span class="trace-node" :class="{active:step.state === 'running',issue:step.state === 'failed' || step.state === 'interrupted' || step.state === 'deferred' || step.attention}" :aria-label="step.attention || stateLabels[step.state]" role="img"></span>
        <span class="step-label" :title="fullLine">{{ lineParts[0] }}<span v-if="lineParts[1]" class="step-summary" :title="step.summaryTitle || fullLine">{{ lineParts[1] }}</span><span v-if="lineParts[2]" class="step-duration">{{ lineParts[2] }}</span></span>
        <span class="step-chevron" aria-hidden="true">›</span>
      </summary>
      <div class="step-details">
        <p v-if="lineParts.join('') !== fullLine">{{ fullLine }}</p>
        <dl v-if="details.length">
          <template v-for="(detail, index) in details" :key="index">
            <dt>{{ detail.label }}</dt><dd>{{ detail.value }}</dd>
          </template>
        </dl>
        <p v-else>{{ stateLabels[step.state] }}</p>
        <details v-if="developerMode"><summary>开发者详情</summary>
          <pre>{{ JSON.stringify({tool:step.name,call_id:step.callId,arguments:step.args,result:step.result}, null, 2) }}</pre>
        </details>
      </div>
    </details>
  </li>
  </Transition>
</template>
<style scoped>
.activity-step { display:grid; position:relative; min-width:0; list-style:none; font-size:12px; color:var(--ink-sub); }
.activity-step[data-folding] > .step-disclosure { min-height:0; overflow:clip; }
.step-line { display:flex; align-items:center; gap:8px; min-width:0; list-style:none; }
.step-line::-webkit-details-marker { display:none; }
.step-line:focus-visible { outline:2px solid var(--tb-focus); outline-offset:2px; border-radius:3px; }
.step-chevron { flex:none; color:var(--ink-faint); font-size:16px; line-height:1; }
.step-disclosure[open] .step-chevron { transform:rotate(90deg); }
.step-label { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.step-summary { color:var(--ink-faint); } [data-state=failed] .step-summary { color:#ad756c; }
[data-attention=true] .step-summary { color:var(--ink-sub); }
.step-duration { color:var(--ink-faint); font-variant-numeric:tabular-nums; white-space:nowrap; }
.step-details { margin:0 0 6px 22px; overflow-wrap:anywhere; font-size:11px; } summary { cursor:pointer; }
.step-details dl { display:grid; grid-template-columns:minmax(0, 2fr) minmax(0, 3fr); gap:4px 8px; margin:0 0 6px; }
.step-details dt { color:var(--ink-faint); }
.step-details dd,.step-details p { margin:0; }
pre { max-height:220px; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; color:var(--ink-sub); font-size:10px; }
</style>
