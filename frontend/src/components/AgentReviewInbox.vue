<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from 'vue';
import { pendingReviews, type PendingReview } from '../lib/batchQuality';
import { requestMaskReview, requestQualityReview } from '../lib/batchDock';
import { useBatchGoalStore } from '../stores/batchGoal';
import router from '../router';

const props = defineProps<{ session: string }>();
const open = ref(false);
const busy = ref(false);
const error = ref('');
const rows = ref<PendingReview[]>([]);
const offset = ref(0);
let disposed = false;
onBeforeUnmount(() => { disposed = true; });

async function load(start: number) {
  busy.value = true;
  error.value = '';
  try {
    rows.value = await pendingReviews(props.session, start);
    offset.value = start;
  } catch {
    error.value = '读取复核待办失败，请刷新重试。';
  } finally { busy.value = false; }
}

async function review(row: PendingReview) {
  busy.value = true;
  error.value = '';
  try {
    const batch = useBatchGoalStore();
    if (!await batch.selectGoal(row.goal_id)) throw new Error();
    if (disposed || batch.goalId !== row.goal_id) return;
    open.value = false;
    await router.push('/viewer');
    await nextTick();
    if (row.kind === 'mask') requestMaskReview(row.goal_id, row.item_id);
    else requestQualityReview(row.item_id, undefined, row.goal_id, row.review_id);
  } catch {
    error.value = '无法打开此项，请刷新待办。';
  } finally { busy.value = false; }
}
</script>

<template>
  <div class="inbox" @keydown.esc="open = false">
    <button type="button" :aria-expanded="open" @click="open = !open; if (open && !busy) load(0)">复核待办</button>
    <section v-if="open" aria-label="本会话复核待办">
      <header><strong>本会话 · 全部计划</strong>
        <button :disabled="busy" @click="load(0)">刷新</button>
        <button @click="open = false">关闭</button>
      </header>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="busy">正在读取…</p>
      <p v-else-if="!rows.length">暂无待复核影像</p>
      <button v-for="row in rows.slice(0, 50)" :key="row.goal_id + row.item_id" class="entry"
        :disabled="busy" @click="review(row)">
        <span>{{ row.kind === 'mask' ? '掩码复核' : '质量验收' }}</span>{{ row.name }}
      </button>
      <button v-if="offset" :disabled="busy" @click="load(offset - 50)">上一页</button>
      <button v-if="rows.length > 50" :disabled="busy" @click="load(offset + 50)">下一页</button>
    </section>
  </div>
</template>

<style scoped>
.inbox { position: relative; font-size: 12px; }
button { color: inherit; background: transparent; border: 0; cursor: pointer; padding: 4px; font: inherit; }
button:hover { text-decoration: underline; }
section { position: absolute; top: 28px; right: 0; z-index: 20; width: min(300px, 78vw);
  max-height: 50vh; overflow: auto; background: var(--surface); border: 1px solid var(--line);
  padding: 10px; border-radius: 8px; box-shadow: 0 6px 20px #0002; }
header { display: flex; align-items: center; }
strong { margin-right: auto; }
.entry { display: block; width: 100%; text-align: left; padding: 9px 2px;
  border-top: 1px solid var(--line); overflow-wrap: anywhere; }
.entry span { display: block; font-weight: 600; margin-bottom: 3px; }
</style>
