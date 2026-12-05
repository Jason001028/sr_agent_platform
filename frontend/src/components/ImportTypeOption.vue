<script setup lang="ts" generic="T extends string">
const selected = defineModel<T[]>({ required: true });
defineProps<{ value: T; description?: string }>();
</script>

<template>
  <label class="import-option" :class="{ selected: selected.includes(value), described: description }" data-press="import">
    <input v-model="selected" type="checkbox" :value="value" />
    <span class="import-check" aria-hidden="true"></span>
    <span class="import-option-text">
      <span><slot /></span>
      <small v-if="description">{{ description }}</small>
    </span>
  </label>
</template>

<style scoped>
.import-option {
  position: relative; display: flex; align-items: center; gap: 5px; min-height: 30px; padding: 4px 5px;
  background: #fbfcfb; border: 1px solid #d7e2dc; border-radius: 7px; font-size: 11px; cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: background-color var(--motion-hover) var(--ease-standard),
    border-color var(--motion-hover) var(--ease-standard), box-shadow var(--motion-hover) var(--ease-standard);
}
.import-option input { position: absolute; width: 1px; height: 1px; opacity: 0; }
.import-option.selected { background: #e8f3eb; border-color: #48816a; }
.import-option:has(input:disabled) { cursor: default; }
.import-option:focus-within { outline: 2px solid #376a56; outline-offset: -1px; }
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
    transform var(--motion-live) cubic-bezier(.22, 1.87, .36, 1);
}
.described { min-height: 40px; padding: 4px 7px; gap: 7px; color: var(--ink); }
.described .import-option-text { min-width: 0; font-size: 12px; font-weight: 500; line-height: 1.35; }
.described small {
  display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 10.5px; font-weight: 400; color: var(--ink-sub);
}
.described .import-check::after { transform: rotate(45deg); transition: opacity var(--motion-hover) var(--ease-enter); }
@media (hover: hover) and (pointer: fine) {
  .import-option:has(input:enabled):hover { background: #f0f6f2; border-color: #84a491; }
  .import-option.selected:has(input:enabled):hover { background: #e2f0e8; border-color: #42755e; }
  .import-option:not(.described):has(input:enabled):hover { box-shadow: 0 1px 3px #315b4816; }
}
@media (prefers-reduced-motion: reduce) {
  .import-option, .import-check, .import-check::after, .selected .import-check::after { transition: none; }
}
</style>
