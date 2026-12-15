<script setup lang="ts">
import type { ComponentPublicInstance } from 'vue';
import type { AgentActivityProjection } from '../lib/agentActivity';
import { toolPayload } from '../lib/agentActivity';
import AgentInspectionCard from './AgentInspectionCard.vue';
import RepairBlockerActions from './RepairBlockerActions.vue';
import AgentActivityTimeline from './AgentActivityTimeline.vue';
import AgentRepairPlanCard from './AgentRepairPlanCard.vue';
import SceneSearchResultCard from './SceneSearchResultCard.vue';
import AgentBatchReceipt from './AgentBatchReceipt.vue';
import AgentAnnotationReference from './AgentAnnotationReference.vue';
import AgentFineTuneDraftCard from './AgentFineTuneDraftCard.vue';
const props = defineProps<{ planCardRef?: (key: string, index: number, card: InstanceType<typeof AgentRepairPlanCard> | null) => void; projection: AgentActivityProjection; index: number; sessionKey?: string | null; developerMode?: boolean; resolvePlan?: (data: unknown) => unknown; trajectoryTarget?: HTMLElement | null; closingTarget?: HTMLElement }>();
const emit = defineEmits<{ openScene: [item: Record<string, unknown>]; planRevised: [source: unknown, replacement: unknown]; toolCallsUpdated: [] }>();
function registerPlanCard(key: string, card: Element | ComponentPublicInstance | null) {
  props.planCardRef?.(key, props.index, card as InstanceType<typeof AgentRepairPlanCard> | null);
}
</script>
<template>
  <div v-if="projection.groups.has(index) || projection.business.has(index)" class="tool-presentation">
    <AgentActivityTimeline v-for="group in projection.groups.get(index)" :key="group.key" :group="group"
      :session-key="sessionKey" :developer-mode="developerMode" :keep-latest="true" />
    <div v-for="step in projection.business.get(index)" :key="step.key" class="tool-result">
      <AgentInspectionCard v-if="step.business === 'inspection'" :data="step.inspection" />
      <RepairBlockerActions v-else-if="step.business === 'blocker'" :data="toolPayload(step.result)" />
      <AgentRepairPlanCard v-else-if="step.business === 'plan'" :ref="card => registerPlanCard(step.key, card)" :data="resolvePlan ? resolvePlan(step.result?.data) : step.result?.data" :auto-start="step.result?.autoStartRepair === true"
        :trajectory-target="trajectoryTarget" :developer-mode="developerMode"
        @plan-revised="emit('planRevised', step.result?.data, $event)" @tool-calls-updated="emit('toolCallsUpdated')">
        <template #closing="{ text }">
          <Teleport :to="closingTarget" :disabled="!closingTarget">
            <div v-if="closingTarget" class="bubble assistant repair-closing" data-e2e="repair-closing-message" role="status">{{ text }}</div>
          </Teleport>
        </template>
      </AgentRepairPlanCard>
      <SceneSearchResultCard v-else-if="step.business === 'scenes'" :data="toolPayload(step.result)" :args="(step.args ?? {}) as Record<string, unknown>" status="completed" @open="emit('openScene', $event)" />
      <AgentBatchReceipt v-else-if="step.business === 'receipt'" :data="step.result?.data" />
      <AgentAnnotationReference v-else-if="step.business === 'annotation'" :data="step.result?.data" />
      <AgentFineTuneDraftCard v-else-if="step.business === 'fine-tune'" :data="toolPayload(step.result)" />
      <!-- request_clarification keeps the existing GoalClarifications action area. -->
    </div>
  </div>
</template>
<style scoped>
.tool-presentation { display:grid; min-width:0; width:100%; }
.tool-presentation > .activity-timeline { margin-block:0; }
.repair-closing {
  margin-top:14px; width:fit-content; max-width:94%; box-sizing:border-box;
  padding:9px 12px; border:1px solid var(--line); border-radius:12px 12px 12px 4px;
  background:var(--surface-2); color:var(--ink-body); line-height:1.55;
}
.tool-result { min-width:0; }
.tool-result:not(:empty) { padding-block:4px; }
</style>
