<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useBatchGoalStore } from '../stores/batchGoal';
import { verificationNote } from '../lib/batchUi';
import { handoffBatch } from '../lib/batchHandoff';
import BatchControls from './BatchControls.vue';
import AgentInspectionCard from './AgentInspectionCard.vue';
import { apiRepairQualityReport, loadSrConfig } from '../lib/api';
import type { BatchSnapshot } from '../lib/api';
const props = defineProps<{ snapshot?: BatchSnapshot | null; repairGoalId?: string; version?: number; embedded?: boolean }>();
const emit = defineEmits<{ ready: [] }>();
const batch = useBatchGoalStore();
const snap = computed(() => props.snapshot ?? batch.snapshot);
const repairReady = computed(() => !!props.repairGoalId || snap.value?.report.repair_quality === true);
const report = ref<Awaited<ReturnType<typeof apiRepairQualityReport>>>();
const error = ref('');
watch(() => [props.repairGoalId || snap.value?.goal.goal_id, repairReady.value,
  props.version ?? snap.value?.goal.last_seq] as const,
  async ([goalId, ready], previous, onCleanup) => {
    if (previous?.[0] !== goalId || !ready) report.value = undefined;
    error.value = '';
    if (!goalId || !ready) return;
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    try {
      const result = await apiRepairQualityReport(loadSrConfig(), goalId, controller.signal);
      if (!controller.signal.aborted) {
        if (!report.value) emit('ready');
        report.value = result;
      }
    } catch (cause) {
      if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : '修复结果读取失败';
    }
  }, { immediate: true });
</script>
<template>
  <section v-if="repairReady || snap?.report.available" class="result" data-e2e="batch-result">
    <template v-if="repairReady">
      <AgentInspectionCard v-if="report" :data="report" :embedded="embedded" />
      <p v-if="error" class="note" role="alert">{{ error }}</p>
      <p v-else-if="!report" class="note" role="status">正在读取修复结果…</p>
    </template>
    <template v-else-if="snap">
    <BatchControls :snapshot="snap" variant="report" report-label="查看结果" />
    <p v-if="verificationNote(snap)" class="note">{{ verificationNote(snap) }}</p>
    <details><summary>结果处置</summary><button @click="handoffBatch('report')">交给 Agent 总结</button><p class="note">质检清单同步仍在下方原有清单中操作。</p></details>
    </template>
  </section>
</template>
<style scoped>.result{display:grid;gap:8px;font-size:12px}.note{font-size:11px;color:var(--ink-sub);margin:0;line-height:1.6}summary{font-size:11px;color:var(--ink-sub);cursor:pointer;padding:5px 0}button{font:inherit;cursor:pointer;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--accent-deep);padding:6px 9px;margin:5px 0}</style>
