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
/* 区块之间只留 12px 间距，不再叠「1px 线 + 16px 外边距 + 12px 内边距」。
   各区块自己已有标题和卡片边框，再加一条分隔线会变成线、框、框三层。 */
.rt {
  display: flex;
  flex-direction: column;
  gap: var(--space-3, 12px);
  padding: var(--space-3, 12px) var(--tools-gutter, 12px) var(--space-4, 16px);
}
.tool-group > summary { cursor: pointer; font-size: var(--text-title, 13px); font-weight: 650; color: var(--ink-sub); }
.tool-group[open] > summary { color: var(--ink); }
.rt :is(button, summary):focus-visible { outline: 2px solid var(--accent-deep); outline-offset: 2px; }
</style>
