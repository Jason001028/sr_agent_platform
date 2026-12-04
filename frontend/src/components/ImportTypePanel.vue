<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { IMPORT_SERIALS } from '../lib/importTypes';
import type { ImportSerial, ImportType } from '../lib/importTypes';
import ImportTypeOption from './ImportTypeOption.vue';

const store = useViewerStore();
const selected = ref<ImportType[]>([]);
const serials = ref<ImportSerial[]>([]);
const remember = ref(true);
const heading = ref<HTMLElement | null>(null);
const panel = computed(() => store.importPanel);
const options = computed(() => panel.value?.options.map(option => ({ ...option,
  count: option.counts ? serials.value.reduce((sum, serial) => sum + (option.counts?.[serial] ?? 0), 0) : null,
})) ?? []);
const serialCount = (serial: ImportSerial) => panel.value?.options.reduce((sum, option) =>
  sum + (option.counts?.[serial] ?? 0), 0) ?? 0;
const selectedOptions = computed(() => options.value.filter(option => selected.value.includes(option.key) && option.count));
const count = computed(() => selectedOptions.value.reduce((sum, option) => sum + (option.count ?? 0), 0));

let opener: HTMLElement | null = null;
watch(panel, async value => {
  if (!value) {
    if (opener?.isConnected) opener.focus({ preventScroll: true });
    opener = null;
    return;
  }
  opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  selected.value = [...value.selection.types];
  serials.value = [...value.selection.serials];
  remember.value = true;
  await nextTick();
  heading.value?.focus({ preventScroll: true });
}, { immediate: true });
</script>

<template>
  <Transition name="import-panel">
    <div v-if="panel" class="import-panel" :class="{ 'is-settings': panel.mode === 'settings' }" data-e2e="import-type-panel">
      <div class="import-panel-clip">
        <form class="import-card" aria-labelledby="viewer-import-title" :aria-busy="store.importSubmitting"
          @keydown.esc.stop.prevent="store.cancelImportPanel()" @submit.prevent="store.confirmImportPanel(selected, remember, serials)">
          <div class="import-heading">
            <div>
              <h2 id="viewer-import-title" ref="heading" tabindex="-1">{{ panel.mode === 'batch' ? '智能导入' : '导入偏好' }}</h2>
              <p v-if="panel.subtitle">{{ panel.subtitle }}</p>
            </div>
            <button type="button" class="import-close" aria-label="取消" title="取消"
              :disabled="store.importSubmitting" @click="store.cancelImportPanel()">×</button>
          </div>
          <fieldset class="import-choices" :disabled="store.importSubmitting">
            <legend>文件命名</legend>
            <div class="import-options">
              <ImportTypeOption v-for="serial in IMPORT_SERIALS" :key="serial.key" v-model="serials" :value="serial.key">
                {{ serial.label }}<template v-if="panel.mode === 'batch'"> · {{ serialCount(serial.key) }}</template>
              </ImportTypeOption>
            </div>
          </fieldset>
          <fieldset class="import-choices" :disabled="store.importSubmitting">
            <legend>影像类型</legend>
            <div class="import-options">
              <ImportTypeOption v-for="option in options" :key="option.key" v-model="selected" :value="option.key">
                {{ option.label }}<template v-if="option.count !== null"> · {{ option.count }}</template>
              </ImportTypeOption>
            </div>
            <label v-if="panel.mode === 'batch'" class="import-remember">
              <input v-model="remember" type="checkbox" />记住本机选择
            </label>
          </fieldset>
          <p v-if="store.importError" class="import-error" role="alert">{{ store.importError }}</p>
          <div class="import-actions">
            <span v-if="panel.mode === 'batch'" role="status">已选 {{ selectedOptions.length }} 类 · {{ count }} 张</span>
            <button type="submit" data-press="import"
              :disabled="!selected.length || !serials.length || (panel.mode === 'batch' && !count) || store.importSubmitting">
              <i v-if="store.importSubmitting" class="import-spinner" aria-hidden="true"></i>
              {{ store.importSubmitting ? (panel.mode === 'settings' ? '正在保存' : '正在导入')
                : panel.mode === 'settings' ? '保存偏好' : `导入 ${count} 张` }}
            </button>
          </div>
          <p v-if="panel.mode === 'batch'" class="import-hint">
            <template v-if="panel.preferenceMismatch">本次选入的影像超出上次偏好，请确认。<br /></template>
            可在左侧「关联选择」修改，也可从右上角「设置 → 导入偏好」打开。
          </p>
        </form>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.import-actions button { -webkit-tap-highlight-color: transparent; }
.import-panel-clip { display: flow-root; }
.import-card {
  margin: 3px 0 8px;
  padding: 10px;
  border: 1px solid #dce6e0;
  border-radius: 12px;
  background: #f8faf8;
  color: #234537;
}
.import-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 6px; }
h2 { margin: 0; font-size: 14px; line-height: 20px; font-weight: 680; }
h2:focus { outline: none; }
p { margin: 2px 0 0; font-size: 11px; color: #50685b; }
.import-hint { margin-top: 8px; }
button { font: inherit; cursor: pointer; }
.import-close {
  width: 24px; height: 24px; flex: none; border: 0; border-radius: 6px; background: transparent;
  color: #496255; font-size: 19px; line-height: 20px;
}
.import-close:hover { background: #e9f0ec; }
.import-choices { border: 0; margin: 8px 0 0; padding: 0; min-width: 0; }
.import-choices legend { padding: 0; font-size: 11px; color: #50685b; }
.import-options { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px; margin-top: 4px; }
.import-close:disabled { cursor: default; }
button:focus-visible { outline: 2px solid #376a56; outline-offset: 2px; }
.import-remember { display: flex; align-items: center; gap: 5px; margin-top: 8px; font-size: 11px; cursor: pointer; }
.import-remember input { margin: 0; accent-color: #326b53; }
.import-error { margin-top: 8px; color: var(--err, #9c463d); }
.import-actions { display: flex; align-items: center; justify-content: flex-end; gap: 5px; margin-top: 8px; }
.import-actions span { flex: 1; font-size: 11px; color: #50685b; }
.import-actions button {
  display: inline-flex; align-items: center; justify-content: center; gap: 5px;
  width: 9em; padding: 4px 8px; min-height: 27px; border: 1px solid #295b45; border-radius: 6px;
  background: #326b53; color: #fff; font-size: 11px; white-space: nowrap;
  transition: background-color var(--motion-hover) var(--ease-standard),
    box-shadow var(--motion-hover) var(--ease-standard);
}
.import-actions button:disabled { opacity: .52; cursor: default; }
.import-card[aria-busy="true"] .import-actions button:disabled { opacity: 1; }
.import-spinner {
  width: 10px; height: 10px; border: 1px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: import-spin var(--motion-spin) var(--ease-linear) infinite;
}
@keyframes import-spin { to { transform: rotate(360deg); } }
@media (hover: hover) and (pointer: fine) {
  .import-actions button:not(:disabled):hover { background: #285740; box-shadow: 0 1px 4px #23453738; }
}
.import-panel-enter-active { transition: opacity var(--motion-hover) var(--ease-enter), transform var(--motion-hover) var(--ease-gear-snap); }
.import-panel-leave-active { pointer-events: none; transition: opacity var(--motion-fold) var(--ease-standard); }
.import-panel-enter-from { opacity: 0; transform: translateY(-4px); }
.import-panel-leave-to { opacity: 0; }
.is-settings.import-panel-enter-active { transition: none; }
.is-settings.import-panel-enter-from { opacity: 1; transform: none; }
@media (prefers-reduced-motion: reduce) {
  .import-panel-enter-active, .import-panel-leave-active, .import-actions button { transition: none; }
  .import-panel-enter-from { transform: none; }
  .import-spinner { animation: none; }
}
</style>
