<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { IMPORT_SERIALS, IMPORT_TYPES } from '../lib/importTypes';
import type { ImportSerial, ImportType } from '../lib/importTypes';
import { cascadeDelay } from '../lib/motion';
import ImportTypeOption from './ImportTypeOption.vue';

const store = useViewerStore();
const expanded = ref(false);
const types = ref<ImportType[]>([]);
const serials = ref<ImportSerial[]>([]);
const error = ref('');
const trigger = ref<HTMLButtonElement>();
const hint = ref(false);
const hintKey = 'sr.viewer.importAssociationHint';
let hintSeen = false;
try { hintSeen = sessionStorage.getItem(hintKey) === '1'; } catch { /* Storage is optional for this hint. */ }
let hintTimer: ReturnType<typeof setTimeout> | undefined;

const labels = computed(() => IMPORT_TYPES
  .filter(option => store.importPreference?.types.includes(option.key))
  .map(option => option.label));
const previewCount = 3;
const summary = computed(() => labels.value.length ? labels.value.join(' · ') : '未设置');
const optionCount = IMPORT_TYPES.length + IMPORT_SERIALS.length;
const optionDelay = (index: number) => (cascadeDelay(index, optionCount, 24, optionCount) ?? 0) + 'ms';

function dismissHint() {
  clearTimeout(hintTimer);
  hint.value = false;
}
function markHintSeen() {
  hintSeen = true;
  try { sessionStorage.setItem(hintKey, '1'); } catch { /* Keep the hint state for this visit. */ }
}
watch(() => store.importPreference, (preference, previous) => {
  if (!preference || previous || hintSeen) return;
  markHintSeen();
  hint.value = true;
  hintTimer = setTimeout(dismissHint, 2600);
});
watch(() => store.importPanel, panel => {
  if (panel) expanded.value = false;
});
onBeforeUnmount(dismissHint);

function close() {
  expanded.value = false;
  trigger.value?.focus({ preventScroll: true });
}
function onEscape(event: KeyboardEvent) {
  if (!expanded.value) return;
  event.stopPropagation();
  event.preventDefault();
  close();
}
function toggle() {
  if (expanded.value) { close(); return; }
  markHintSeen();
  dismissHint();
  types.value = [...store.importSelection.types];
  serials.value = [...store.importSelection.serials];
  error.value = '';
  expanded.value = true;
}
function save() {
  if (!store.saveImportPreference({ types: types.value, serials: serials.value })) {
    error.value = '未能保存本机导入偏好，请重试';
    return;
  }
  close();
}
</script>

<template>
  <div class="association" data-e2e="import-association" :inert="store.sidebarCollapsed" @keydown.esc="onEscape">
    <button ref="trigger" class="association-trigger" type="button" :aria-expanded="expanded"
      aria-controls="import-association-options" :aria-label="'关联选择，' + summary"
      :title="store.importPanel ? '请先完成当前导入选择' : summary" :disabled="!!store.importPanel" @click="toggle">
      <span class="association-title">关联选择</span>
      <span class="association-summary" aria-hidden="true">
        <span class="association-labels">{{ labels.length ? labels.slice(0, previewCount).join(' · ') : summary }}</span>
        <span v-if="labels.length > previewCount" class="association-more">+{{ labels.length - previewCount }}</span>
      </span>
      <span class="association-chevron" aria-hidden="true"></span>
    </button>
    <Transition name="association-hint">
      <div v-if="hint" class="association-hint">
        <span role="status">可在这里修改关联类型</span>
        <button type="button" aria-label="关闭关联选择提示" @click="dismissHint(); trigger?.focus()">×</button>
      </div>
    </Transition>
    <div id="import-association-options" class="association-fold" :class="{ open: expanded }" :inert="!expanded">
      <div class="association-clip">
        <form class="association-form" aria-label="关联选择" @submit.prevent="save">
          <div class="association-options">
            <fieldset>
              <legend>影像类型</legend>
              <div class="association-grid">
                <ImportTypeOption v-for="(option, index) in IMPORT_TYPES" :key="option.key" class="association-option"
                  v-model="types" :value="option.key" :description="option.description"
                  :style="{ '--association-delay': optionDelay(index) }">{{ option.label }}</ImportTypeOption>
              </div>
            </fieldset>
            <fieldset>
              <legend>文件命名</legend>
              <div class="association-grid">
                <ImportTypeOption v-for="(option, index) in IMPORT_SERIALS" :key="option.key" class="association-option"
                  v-model="serials" :value="option.key" :description="option.description"
                  :style="{ '--association-delay': optionDelay(IMPORT_TYPES.length + index) }">{{ option.label }}</ImportTypeOption>
              </div>
            </fieldset>
          </div>
          <p v-if="error" class="association-error" role="alert">{{ error }}</p>
          <div class="association-actions">
            <span>下次导入生效</span>
            <button type="button" @click="close">取消</button>
            <button type="submit" data-press="import" :disabled="!types.length || !serials.length">保存选择</button>
          </div>
        </form>
      </div>
    </div>
  </div>
</template>

<style scoped>
.association { position: relative; margin-bottom: 6px; }
.association-trigger {
  display: flex; align-items: center; gap: 8px;
  width: 100%; min-width: 0; height: 32px; padding: 0 9px;
  border: 1px solid var(--line); border-radius: 7px;
  background: var(--tb-bg); color: var(--ink);
  font: inherit; font-size: 12.5px; font-weight: 500; cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.association-trigger:hover:enabled,
.association-trigger[aria-expanded="true"] { border-color: var(--tb-active-border); background: var(--tb-hover); }
.association-trigger:disabled { cursor: default; }
.association-title { flex: none; white-space: nowrap; }
.association-summary {
  display: flex; align-items: center; gap: 5px; min-width: 0; flex: 1;
  color: var(--accent-deep); font-size: 11.5px; font-weight: 400;
}
.association-labels { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.association-more { flex: none; padding: 0 4px; border-radius: 4px; background: var(--accent-soft); font-variant-numeric: tabular-nums; }
.association-chevron {
  width: 6px; height: 6px; flex: none; margin: 0 1px 3px;
  border: solid var(--ink-sub); border-width: 0 1.5px 1.5px 0;
  transform: rotate(45deg);
  transition: transform var(--motion-history-reveal) var(--ease-gear-snap);
}
.association-trigger[aria-expanded="true"] .association-chevron { transform: translateY(3px) rotate(225deg); }
.association-fold {
  display: grid; grid-template-columns: minmax(0, 1fr); grid-template-rows: 0fr;
  opacity: 0; visibility: hidden;
  transition: grid-template-rows var(--motion-history-reveal) var(--ease-gear-snap),
    opacity var(--motion-history-reveal) var(--ease-enter), visibility 0s var(--motion-history-reveal);
}
.association-fold.open {
  grid-template-rows: 1fr; opacity: 1; visibility: visible;
  transition: grid-template-rows var(--motion-live) var(--ease-gear-snap), opacity var(--motion-live) var(--ease-enter);
}
.association-clip { min-height: 0; overflow: hidden; }
.association-form {
  margin-top: 4px; padding: 7px 8px;
  border: 1px solid var(--line); border-radius: 7px; background: var(--tb-bg);
}
.association-options { max-height: min(270px, 40vh); overflow: auto; overscroll-behavior: contain; scrollbar-width: thin; }
fieldset { min-width: 0; margin: 0; padding: 0; border: 0; }
fieldset + fieldset { margin-top: 7px; }
legend { padding: 0; color: var(--ink-sub); font-size: 11px; }
.association-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px; margin-top: 3px; }
.association-option {
  opacity: 0; transform: translateY(4px);
  transition: opacity var(--motion-hover) var(--ease-enter), transform var(--motion-hover) var(--ease-enter),
    background-color var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.open .association-option {
  opacity: 1; transform: none;
  transition: opacity var(--motion-live) var(--ease-gear-snap) var(--association-delay),
    transform var(--motion-live) var(--ease-gear-snap) var(--association-delay),
    background-color var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.association-actions { display: flex; align-items: center; gap: 5px; margin-top: 7px; }
.association-actions span { flex: 1; color: var(--ink-sub); font-size: 11px; }
.association-actions button, .association-hint button {
  min-height: 26px; padding: 0 7px; border: 1px solid var(--tb-border); border-radius: 5px;
  background: var(--surface); color: var(--ink); font: inherit; font-size: 11px; cursor: pointer;
}
.association-actions button[type="submit"] { border-color: var(--tb-active-border); background: var(--accent-soft); color: var(--accent-deep); }
.association-actions button:hover:enabled { border-color: var(--tb-focus); }
.association-actions button:disabled { opacity: .45; cursor: default; }
.association-error { margin: 5px 0 0; color: var(--err); font-size: 11px; }
button:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: -2px; }
.association-hint {
  position: absolute; z-index: 1; top: 36px; left: 0;
  display: flex; align-items: center; gap: 6px; padding: 3px 5px 3px 8px;
  border: 1px solid var(--tb-active-border); border-radius: 6px;
  background: var(--surface); color: var(--accent-deep); font-size: 11.5px;
}
.association-hint button { min-height: 22px; padding: 0 5px; border-color: transparent; }
.association-hint button:hover { background: var(--tb-hover); }
.association-hint-enter-active, .association-hint-leave-active { transition: opacity var(--motion-history-reveal) var(--ease-enter); }
.association-hint-enter-from, .association-hint-leave-to { opacity: 0; }
@media (prefers-reduced-motion: reduce) {
  .association-fold, .association-fold.open, .association-option, .open .association-option { transition: none; }
  .association-option { transform: none; }
}
</style>
