<script setup lang="ts">
import { useViewerStore } from '../stores/viewer';
import { repairSurfaceScope } from '../lib/agentRepairSettings';
import QcListPanel from './QcListPanel.vue';
import CompareListPanel from './CompareListPanel.vue';
import ImageQuickCheck from './ImageQuickCheck.vue';
import RepairScopeSwitch from './RepairScopeSwitch.vue';
import MessageCenter from './MessageCenter.vue';

const viewer = useViewerStore();
</script>

<template>
  <div class="rt">
    <QcListPanel />
    <details v-if="viewer.compareOn" class="tool-group" open>
      <summary>对比工具 · 点选清单</summary>
      <CompareListPanel />
    </details>
    <ImageQuickCheck />
    <RepairScopeSwitch v-model="repairSurfaceScope" />
    <MessageCenter />
  </div>
</template>

<style scoped>
.rt {
  display: flex;
  flex-direction: column;
  padding: 12px var(--tools-gutter, 16px) 20px;
}
.rt > * + * { border-top: 1px solid var(--line); margin-top: 16px; padding-top: 12px; }
.tool-group > summary { cursor: pointer; font-size: 13px; font-weight: 600; color: var(--ink-sub); }
.tool-group[open] > summary { color: var(--ink); }
.rt :is(button, summary):focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 2px; }
</style>
