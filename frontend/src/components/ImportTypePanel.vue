<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import type { ImportType } from '../lib/importTypes';

const store = useViewerStore();
const selected = ref<ImportType[]>([]);
const remember = ref(true);
const heading = ref<HTMLElement | null>(null);
const panel = computed(() => store.importPanel);
const count = computed(() => panel.value?.options.reduce((sum, option) =>
  sum + (selected.value.includes(option.key) ? option.count ?? 0 : 0), 0) ?? 0);

let opener: HTMLElement | null = null;
watch(panel, async value => {
  if (!value) {
    if (opener?.isConnected) opener.focus({ preventScroll: true });
    opener = null;
    return;
  }
  opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  selected.value = [...value.selected];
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
          @keydown.esc.stop.prevent="store.cancelImportPanel()" @submit.prevent="store.confirmImportPanel(selected, remember)">
          <div class="import-heading">
            <div>
              <h2 id="viewer-import-title" ref="heading" tabindex="-1">导入类型</h2>
              <p v-if="panel.subtitle">{{ panel.subtitle }}</p>
            </div>
            <button type="button" class="import-close" aria-label="取消" title="取消"
              :disabled="store.importSubmitting" @click="store.cancelImportPanel()">×</button>
          </div>
          <fieldset class="import-choices" :disabled="store.importSubmitting">
            <div class="import-options">
              <label v-for="option in panel.options" :key="option.key" class="import-option" data-press="import"
                :class="{ selected: selected.includes(option.key) }">
                <input v-model="selected" type="checkbox" :value="option.key" />
                <span class="import-check" aria-hidden="true"></span>
                <span>{{ option.label }}<template v-if="option.count !== null"> · {{ option.count }}</template></span>
              </label>
            </div>
            <label v-if="panel.mode === 'batch'" class="import-remember">
              <input v-model="remember" type="checkbox" />记住本机选择
            </label>
          </fieldset>
          <p v-if="store.importError" class="import-error" role="alert">{{ store.importError }}</p>
          <div class="import-actions">
            <span v-if="panel.mode === 'batch'" role="status">已选 {{ selected.length }} 类 · {{ count }} 张</span>
            <button type="submit" data-press="import" :disabled="!selected.length || store.importSubmitting">
              <i v-if="store.importSubmitting" class="import-spinner" aria-hidden="true"></i>
              {{ store.importSubmitting ? (panel.mode === 'settings' ? '正在保存' : '正在导入')
                : panel.mode === 'settings' ? '保存偏好' : `导入 ${count} 张` }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.import-panel { --ease-import-check: cubic-bezier(.22, 1.87, .36, 1); }
.import-option, .import-actions button { -webkit-tap-highlight-color: transparent; }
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
button { font: inherit; cursor: pointer; }
.import-close {
  width: 24px; height: 24px; flex: none; border: 0; border-radius: 6px; background: transparent;
  color: #496255; font-size: 19px; line-height: 20px;
}
.import-close:hover { background: #e9f0ec; }
.import-choices { border: 0; margin: 0; padding: 0; min-width: 0; }
.import-options { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px; margin-top: 8px; }
.import-option {
  position: relative; display: flex; align-items: center; gap: 5px; min-height: 30px; padding: 4px 5px;
  background: #fbfcfb; border: 1px solid #d7e2dc; border-radius: 7px; font-size: 11px; cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard),
    border-color var(--motion-hover) var(--ease-standard), box-shadow var(--motion-hover) var(--ease-standard);
}
.import-option input { position: absolute; width: 1px; height: 1px; opacity: 0; }
.import-option.selected { background: #e8f3eb; border-color: #48816a; }
.import-choices:disabled .import-option, .import-close:disabled { cursor: default; }
.import-option:focus-within, button:focus-visible { outline: 2px solid #376a56; outline-offset: 2px; }
.import-check {
  display: grid; place-items: center; width: 13px; height: 13px; flex: none;
  border: 1px solid #7b9b89; border-radius: 50%; color: #fff;
  transition: background-color var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.import-check::after {
  content: ''; width: 4px; height: 7px; margin-top: -2px;
  border: solid currentColor; border-width: 0 1.5px 1.5px 0;
  opacity: 0; transform: rotate(45deg) scale(.75);
  transition: opacity var(--motion-hover) var(--ease-enter), transform var(--motion-hover) var(--ease-enter);
}
.selected .import-check { background: #326b53; border-color: #326b53; }
.selected .import-check::after {
  opacity: 1; transform: rotate(45deg);
  transition: opacity var(--motion-hover) var(--ease-enter),
    transform var(--motion-live) var(--ease-import-check);
}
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
  .import-choices:not(:disabled) .import-option:hover {
    background: #f0f6f2; border-color: #84a491; box-shadow: 0 1px 3px #315b4816;
  }
  .import-choices:not(:disabled) .import-option.selected:hover { background: #e2f0e8; border-color: #42755e; }
  .import-actions button:not(:disabled):hover { background: #285740; box-shadow: 0 1px 4px #23453738; }
}
.import-panel-enter-active { transition: opacity var(--motion-hover) var(--ease-enter), transform var(--motion-hover) var(--ease-gear-snap); }
.import-panel-leave-active { pointer-events: none; transition: opacity var(--motion-fold) var(--ease-standard); }
.import-panel-enter-from { opacity: 0; transform: translateY(-4px); }
.import-panel-leave-to { opacity: 0; }
.is-settings.import-panel-enter-active { transition: none; }
.is-settings.import-panel-enter-from { opacity: 1; transform: none; }
@media (prefers-reduced-motion: reduce) {
  .import-panel-enter-active, .import-panel-leave-active, .import-option, .import-check,
  .import-check::after, .selected .import-check::after, .import-actions button { transition: none; }
  .import-panel-enter-from { transform: none; }
  .import-spinner { animation: none; }
}
</style>
