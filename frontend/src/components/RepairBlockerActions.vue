<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { apiBatchControl, apiBatchSnapshot, apiRepairBlockers, loadSrConfig, type RepairBlockerOwner } from '../lib/api';
import { useChatStore } from '../stores/chat';

const props = defineProps<{ data?: Record<string, unknown> | null; sceneId?: string }>();
const chat = useChatStore();
const scene = computed(() => props.sceneId || (props.data?.repair_target as {scene_id?: string})?.scene_id);
const goal = computed(() => (props.data?.repair_history as {goal_id?: string})?.goal_id);
const owners = ref<RepairBlockerOwner[]>([]);
const notice = ref('');
const pending = ref(false);
const confirmGoal = ref('');
const refresh = ref(0);
watch([scene, goal, refresh], async ([id], _, cleanup) => {
  let current = true;
  cleanup(() => { current = false; });
  owners.value = [];
  confirmGoal.value = notice.value = '';
  if (typeof id !== 'string') return;
  try {
    const rows = await apiRepairBlockers(id, goal.value);
    if (current) {
      owners.value = rows;
      if (!rows.length && (props.sceneId || props.data?.status === 'active_work'))
        notice.value = '暂未找到可打开的占用对话，请刷新核对当前状态。';
    }
  } catch {
    if (current) notice.value = '暂时无法查询占用对话';
  }
}, { immediate: true });

async function jump(owner: RepairBlockerOwner) {
  try {
    await chat.selectSession(owner.session_id);
    await nextTick();
  } catch {
    notice.value = '读取所属对话失败';
    return;
  }
  if (owner.goal_id && chat.sessionId === owner.session_id) {
    const card = [...document.querySelectorAll<HTMLElement>('[data-repair-goal]')].find(el =>
      el.dataset.repairGoal === owner.goal_id || (owner.plan_id && el.dataset.repairPlan === owner.plan_id));
    card?.scrollIntoView({ block: 'center' });
  }
}
async function cancel(owner: RepairBlockerOwner) {
  if (!owner.goal_id || !scene.value || pending.value) return;
  pending.value = true;
  confirmGoal.value = notice.value = '';
  try {
    const cfg = loadSrConfig();
    const rows = await apiRepairBlockers(scene.value, goal.value);
    owners.value = rows;
    if (!rows.some(row => row.goal_id === owner.goal_id && row.session_id === owner.session_id))
      throw new Error('该任务已不再占用此景');
    const { goal: latest } = await apiBatchSnapshot(cfg, owner.goal_id);
    if (latest.session_id !== owner.session_id) throw new Error('任务所属对话已变化');
    const result = await apiBatchControl(cfg, owner.goal_id, 'cancel', latest.control_revision);
    owners.value = rows.map(row => row.goal_id === owner.goal_id ? { ...row, status: result.goal.status } : row);
    notice.value = '已取消后续派发。已提交的 SR 作业仍需等待结束。';
  } catch (err) {
    notice.value = err instanceof Error ? err.message : '取消失败，请刷新重试';
  } finally {
    pending.value = false;
  }
}
</script>
<template>
  <div v-if="owners.length || notice" class="blocker-actions">
    <div v-for="owner in owners" :key="owner.goal_id || owner.session_id">
      <strong>{{ owner.session_title || owner.session_id }} · {{ owner.title }}</strong>
      <button :disabled="chat.sending || pending" @click="jump(owner)">打开所属对话</button>
      <template v-if="owner.goal_id && !['COMPLETED','FAILED','BLOCKED','CANCELLED'].includes(owner.status)">
        <template v-if="confirmGoal === owner.goal_id">
          <span>将取消整批后续派发，已提交的 SR 作业继续运行。</span>
          <button :disabled="pending" @click="cancel(owner)">确认取消整批</button>
          <button @click="confirmGoal = ''">返回</button>
        </template>
        <button v-else :disabled="pending" @click="confirmGoal = owner.goal_id">取消占用计划</button>
      </template>
    </div>
    <p v-if="notice" role="status">{{ notice }} <button :disabled="pending" @click="refresh++">刷新</button></p>
  </div>
</template>
<style scoped>
.blocker-actions { padding: 9px 12px; border: 1px solid var(--line); border-radius: 8px; }
.blocker-actions > div { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.blocker-actions button { font: inherit; cursor: pointer; }
</style>
