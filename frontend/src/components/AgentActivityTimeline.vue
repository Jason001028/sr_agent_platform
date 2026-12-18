<script setup lang="ts">
import { computed } from 'vue';
import type { ActivityGroup, ActivityStep } from '../lib/agentActivity';
import { activityDisclosure, setActivityDisclosure } from '../lib/activityDisclosure';
import CollectionTrace from './CollectionTrace.vue';
import AgentActivityStep from './AgentActivityStep.vue';
const props = defineProps<{ group: ActivityGroup; sessionKey?: string | null; developerMode?: boolean; keepLatest?: boolean; expandedByDefault?: boolean }>();
const identity = computed(() => `${props.sessionKey ?? 'unbound'}:${props.group.key}`);
const running = computed(() => props.group.steps.filter(s => s.state === 'running'));
const inspection = computed(() => props.group.steps.filter(step => step.inspectionProgress).at(-1));
const attention = computed(() => props.group.steps.filter(s => !!s.attention));
const completed = computed(() => props.group.steps.filter(s => s.state === 'success' && !s.inspectionProgress && !s.attention).length);
const failed = computed(() => props.group.steps.filter(s => s.state === 'failed').length);
const interrupted = computed(() => props.group.steps.filter(s => s.state === 'interrupted').length);
const deferred = computed(() => props.group.steps.filter(s => s.state === 'deferred').length);
const single = computed(() => props.group.steps.length === 1);
const preference = computed(() => activityDisclosure.get(identity.value));
const expanded = computed(() => preference.value ?? (props.expandedByDefault || props.group.expandedByDefault || !inspection.value && running.value.length > 0));
const heading = computed(() => props.group.collection
  ? ['影像收集', running.value.at(-1)?.label ?? props.group.steps.find(s => s.key.endsWith(':result'))?.label,
     '已查 ' + props.group.collection.checked + ' 景', '命中 ' + props.group.collection.matched + ' 景'].filter(Boolean).join(' · ')
  : [
  inspection.value && `质检 · ${inspection.value.inspectionProgress}`,
  completed.value && `已完成 ${completed.value} 项操作`,
  failed.value && `${failed.value} 项失败`,
  attention.value.filter(step => !step.inspectionProgress).length > 0 && '有结果需关注',
  interrupted.value && `${interrupted.value} 项结果未确认`,
  deferred.value && `${deferred.value} 项本轮未执行`,
  running.value.length && `${running.value.length} 项执行中`,
].filter(Boolean).join(' · '));
function toggle() { setActivityDisclosure(identity.value,!expanded.value); }
function isVisible(step: ActivityStep) {
  if (single.value || expanded.value) return true;
  if (props.group.collection && step.key.endsWith(':result') && !step.attention) return false;
  if (step.state === 'failed') return false;
  return step.state !== 'success' || !!step.attention
    || !!(props.keepLatest && !failed.value && !step.inspectionProgress
      && preference.value !== false && step === props.group.steps.at(-1));
}
</script>
<template>
  <section class="activity-timeline agent-trace" aria-label="工具调用记录" :data-group="group.key">
    <div v-if="!single" class="group-header">
      <button type="button" class="group-toggle trace-row" :aria-expanded="expanded" @click="toggle">
        <span class="trace-node" :class="{ active: running.length > 0, issue: group.hasIssue ?? Boolean(failed || interrupted || deferred || attention.length) }" aria-hidden="true"></span>
        <span class="group-label" :title="heading">{{ heading }}</span>
        <span class="chevron" :class="{ expanded }" aria-hidden="true">›</span>
      </button>
    </div>
    <ol class="steps">
      <AgentActivityStep v-for="step in group.steps" :key="step.key" :step="step" :developer-mode="developerMode"
        :visible="isVisible(step)" />
    </ol>
    <CollectionTrace v-if="group.collection" :trace="group.collection" :running="!!running.length"
      :compact="!expanded" />
  </section>
</template>
<style scoped>
.activity-timeline { min-width:0; max-width:100%; margin:4px 0; font-size:12px; color:var(--ink-sub); }
.group-header { display:flex; align-items:center; flex-wrap:wrap; column-gap:8px; }
.group-toggle { display:flex; align-items:center; gap:8px; padding:0; border:0; background:none; color:var(--ink-sub); font:inherit; cursor:pointer; max-width:100%; text-align:left; }
.group-label { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.chevron { width:14px; flex:0 0 14px; font-size:18px; text-align:center; color:var(--ink-faint); transition:transform var(--motion-live) var(--ease-enter); } .chevron.expanded { transform:rotate(90deg); }
.steps { position:relative; padding:0; margin:0; min-height:0; list-style:none; }
.group-toggle:focus-visible { outline:2px solid var(--tb-focus); outline-offset:3px; border-radius:3px; }
</style>
