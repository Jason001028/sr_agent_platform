<script setup lang="ts">
import AgentStatusCheckbox from './AgentStatusCheckbox.vue';
import { computed, ref } from 'vue';
import type { ToolUse } from '../stores/chat';
import { apiUrl, type CollectionRow } from '../lib/api';
import { loadSrConfig } from '../lib/scene';
import { useViewerStore } from '../stores/viewer';

const props = defineProps<{ trace: NonNullable<ToolUse['collection']>; running: boolean; compact?: boolean }>();
const labels = { loading: '读取中', matched: '符合', rejected: '跳过', uncertain: '待确认', missing: '缺图', analyzing: '分析中' };
const busy = computed(() => props.running && !props.trace.done);
function finished(row: CollectionRow) {
  return row.state === 'matched' || row.state === 'rejected';
}
function status(row: CollectionRow) {
  if (row.state === 'loading' || row.state === 'analyzing') {
    if (!busy.value) return '未完成';
    if (row.state === 'analyzing' && props.trace.state === 'waiting_model') return '等待模型';
  }
  return labels[row.state];
}
const expanded = ref(false);
const stopping = ref(false);
const note = ref('');
const rows = computed(() => {
  if (expanded.value && !props.compact) return props.trace.rows;
  if (busy.value) return props.trace.rows.slice(-4);
  const matched = props.trace.rows.filter(r => r.state === 'matched');
  return matched.slice(0, 4);
});
async function stop(action: 'stop' | 'pause') {
  stopping.value = true;
  try {
    const response = await fetch(apiUrl(loadSrConfig(), '/api/scene-collection/' + props.trace.token + '/' + action), { method: 'POST' });
    if (!response.ok || !(await response.json()).stopped) throw new Error();
  } catch { note.value = '未收到停止回执'; stopping.value = false; }
}
function locate(row: CollectionRow) {
  const viewer = useViewerStore();
  const rec = viewer.recs.find(r => r.sceneId === row.scene_id);
  note.value = rec ? '' : '这景影像尚未加入左侧';
  if (rec) void viewer.activate(rec.id);
}
</script>

<template>
  <section v-if="busy || trace.resume_id || (compact ? rows.length : trace.rows.length)" class="collection" :class="{ compact }">
    <header>
      <span v-if="busy">{{ stopping ? '正在停止' : '命中 ' + trace.matched + '/' + trace.target + ' 景' }}</span>
      <span v-if="trace.resume_id && trace.discovered != null">
        {{ trace.day }} · {{ trace.criterion || '生产影像' }} · 候选 {{ trace.discovered }} · 待查 {{ trace.remaining }}
        <template v-if="trace.visual"> · 已判断 {{ trace.judged }} · 缺图 {{ trace.missing }}</template>
        · 排除 {{ trace.excluded }} · 本轮 {{ trace.checked }}/{{ trace.budget }}
      </span>
      <progress v-if="trace.resume_id" :value="trace.matched" :max="trace.target" aria-label="目标完成进度" />
      <button v-if="busy && trace.token && trace.resume_id" :disabled="stopping" @click="stop('pause')">暂停检索</button>
      <button v-if="busy && trace.token" :disabled="stopping" @click="stop('stop')">{{ trace.resume_id ? '停止并保留结果' : '停止' }}</button>
      <button v-if="!compact && (trace.rows.length > rows.length || expanded)" @click="expanded = !expanded">{{ expanded ? '收起' : '查看候选（' + trace.rows.length + '）' }}</button>
    </header>
    <div class="strip">
      <button v-for="row in rows" :key="row.scene_id" type="button"
        :aria-label="[row.name, row.landcover, status(row)].filter(Boolean).join(' · ')"
        :title="[row.name, row.reason].filter(Boolean).join('\n')"
        :class="[row.state, { 'is-complete': finished(row), 'is-focused': busy && ['loading', 'analyzing'].includes(row.state) }]"
        @click="locate(row)">
        <AgentStatusCheckbox v-if="trace.visual && !compact" :checked="finished(row)" />
        <img v-if="row.thumbnail_url" loading="lazy" :src="apiUrl(loadSrConfig(), row.thumbnail_url)" alt="" />
        <span class="scene-name">{{ row.name }}</span>
        <em v-if="row.landcover">{{ row.landcover }}</em>
        <b>{{ status(row) }}</b>
      </button>
    </div>
    <small v-if="note" role="status">{{ note }}</small>
  </section>
</template>

<style scoped>
.collection { margin: 2px 0 6px 22px; min-width: 0; font-size: 12px; }
.compact .strip { display: flex; gap: 4px; }
.compact .strip button { width: auto; padding: 0; }
.compact .strip :is(span,b,em), .compact .strip button:not(:has(img)), header:empty { display: none; }
.compact img { width: 32px; height: 32px; }
em { font-style: normal; font-size: 11px; border-radius: 4px; padding: 1px 4px; color: #23577b; background: #dcefff; }
header, button { display: flex; align-items: center; gap: 6px; }
progress { width: 80px; height: 6px; accent-color: var(--accent-deep, #285b50); }
header { flex-wrap: wrap; margin-bottom: 4px; }
header span { margin-right: auto; }
button { font: inherit; background: transparent; color: inherit; cursor: pointer; border: 0; padding: 3px; border-radius: 5px; }
button:hover { background: #81bcf026; }
.strip { max-height: 248px; overflow: auto; }
.strip button { width: 100%; min-height: 34px; padding: 4px; }
.collection:not(.compact) .strip button { border-bottom: 1px solid var(--line, #e4ebe6); }
.collection:not(.compact) .is-focused { background: #edf5f1; color: var(--accent-deep, #285b50); }
.is-complete .scene-name { color: var(--ink-sub, #64736c); text-decoration: line-through; }
img { flex: none; width: 28px; height: 28px; object-fit: contain; background: #7992aa20; border-radius: 4px; }
.scene-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; }
b, em { flex: none; white-space: nowrap; }
b { font-weight: 500; opacity: .75; }
.matched b { color: #167c59; }
.analyzing b { color: #3689cf; }
</style>
