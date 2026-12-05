<script setup lang="ts">
import { computed } from 'vue';
import router from '../router';
import { fineTuneDraftData } from '../lib/fineTune';
import { useViewerStore } from '../stores/viewer';

const props = defineProps<{ data: unknown }>();
const viewer = useViewerStore();
const draft = computed(() => fineTuneDraftData(props.data));
const available = computed(() => !!draft.value && viewer.canPreviewFineTuneDraft(draft.value));

async function preview() {
  const current = draft.value;
  if (!current || !viewer.canPreviewFineTuneDraft(current)) return;
  await router.push('/viewer');
  if (viewer.canPreviewFineTuneDraft(current)) viewer.requestedFineTuneDraft = current;
}
</script>

<template>
  <div v-if="draft" class="receipt">
    <strong>{{ draft.mode === 'auto' ? '智能调参建议' : '超分结果微调草稿' }}</strong>
    <span>亮度 {{ draft.params.brightness }} DN · {{ draft.params.sharpness < 0 ? '柔化' : '锐化' }} {{ Math.abs(draft.params.sharpness) }}% · 对比度 {{ draft.params.contrast }}%</span>
    <span v-if="draft.mode === 'auto' && draft.improved === false">未找到稳定改善，可预览后手动调整。</span>
    <span v-if="!available">请在工作台打开草稿对应版本的 PAN。</span>
    <button type="button" :disabled="!available" @click="preview">查看并确认微调</button>
  </div>
</template>

<style scoped>
.receipt{display:grid;gap:6px;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:10px;font-size:12px;background:var(--surface-2)}
button{justify-self:start;min-height:28px;border:1px solid var(--line);border-radius:8px;color:var(--accent-deep);background:var(--surface);cursor:pointer}
button:disabled{opacity:.55;cursor:not-allowed}
</style>
