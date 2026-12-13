<script setup lang="ts">
import { ref, onBeforeUnmount } from 'vue';
import { download, type Report } from '../lib/qualityReport';
const props = defineProps<{
  report: Report;
  disabled?: boolean;
  receipt?: boolean;
  validate?: () => Promise<void>;
}>();
const open = ref(false),
  full = ref(false),
  working = ref(false),
  error = ref('');
let disposed=false;
onBeforeUnmount(()=>{disposed=true});
async function save(doc: boolean) {
  working.value = true;
  error.value = '';
  const snapshot = props.report;
  try {
    await props.validate?.();
    const current = () => !disposed && snapshot === props.report && !props.disabled;
    if (!current()) throw Error('候选已更新');
    await download(snapshot, doc, full.value, current);
    open.value = false;
  } catch (e) {
    error.value = '导出失败，请重试 ' + String(e);
  } finally {
    working.value = false;
  }
}
</script>
<template>
  <div class="exports" @keydown.esc.stop.prevent="open = false">
    <button class="trigger" :disabled="disabled || working" @click="open = !open">
      {{ working ? '生成中…' : receipt ? '本次记录' : '导出报告' }} ▾
    </button>
    <div v-if="open" class="menu">
      <b>{{ report.scope }} · {{ report.entries.length }} 块</b>
      <small>{{ report.status }}</small>
      <button :disabled="working || disabled" @click="save(false)">文本记录 .txt</button>
      <button :disabled="working || disabled" @click="save(true)">图文报告 .docx</button>
      <label><input v-model="full" type="checkbox" /> Word 完整版</label>
      <small v-if="receipt">仅本页当前任务保留</small>
      <span role="alert">{{ error }}</span>
    </div>
  </div>
</template>
<style scoped>
.exports {
  position: relative;
  font-size: 14px;
}
.exports button {
  font: inherit;
  border-radius: 9px;
  color: #09644f;
  background: #f5f9f7;
  padding: 9px 15px;
  border: none;
  cursor: pointer;
}
.exports .trigger {
  background: #09644f;
  color: white;
}
button:disabled {
  opacity: 0.6;
}
.menu {
  position: absolute;
  right: 0;
  top: 100%;
  z-index: 20;
  background: white;
  color: #18332e;
  padding: 16px;
  display: grid;
  gap: 10px;
  min-width: 190px;
  box-shadow: 0 8px 30px #12342830;
  border: 1px solid #dae9e2;
  border-radius: 12px;
}
.menu button:hover {
  background: #def1ea;
}
</style>
