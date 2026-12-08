<script setup lang="ts" generic="T extends string | number">
import { computed } from 'vue';

const props = defineProps<{
  modelValue: T;
  options: readonly { value: T; label: string; hint?: string; default?: boolean; testId?: string }[];
  labelledBy: string;
}>();
const emit = defineEmits<{ 'update:modelValue': [value: T] }>();
const selectedIndex = computed(() => props.options.findIndex(option => option.value === props.modelValue));
const showDefaults = computed(() => props.options.some(option => option.default));

function navigate(event: KeyboardEvent, index: number) {
  const count = props.options.length;
  let next: number;
  switch (event.key) {
    case 'ArrowLeft':
    case 'ArrowUp':
      next = (index + count - 1) % count;
      break;
    case 'ArrowRight':
    case 'ArrowDown':
      next = (index + 1) % count;
      break;
    case 'Home':
      next = 0;
      break;
    case 'End':
      next = count - 1;
      break;
    default:
      return;
  }
  event.preventDefault();
  const group = (event.currentTarget as HTMLElement).parentElement;
  group?.querySelectorAll<HTMLButtonElement>('[role="radio"]')[next]?.focus();
  emit('update:modelValue', props.options[next].value);
}
</script>

<template>
  <div class="option-slider" role="radiogroup" :aria-labelledby="labelledBy"
    :style="{ '--option-count': options.length, '--selected-index': selectedIndex }">
    <span v-if="selectedIndex >= 0" class="option-slider-thumb" aria-hidden="true" />
    <button v-for="(option, index) in options" :key="option.value" type="button" role="radio"
      :aria-checked="index === selectedIndex" :tabindex="index === Math.max(0, selectedIndex) ? 0 : -1"
      :data-value="option.value" :data-e2e="option.testId" :title="option.hint"
      @click="emit('update:modelValue', option.value)" @keydown="navigate($event, index)">
      <slot name="preview" :value="option.value" />
      <span>{{ option.label }}</span>
      <small v-if="showDefaults" :aria-hidden="!option.default">{{ option.default ? '默认' : '' }}</small>
    </button>
  </div>
</template>

<style scoped>
.option-slider {
  position: relative;
  display: grid;
  grid-template-columns: repeat(var(--option-count), minmax(0, 1fr));
  padding: 3px;
  border: 1px solid var(--tb-border);
  border-radius: 8px;
  background: var(--tb-bg);
}
.option-slider-thumb {
  position: absolute;
  inset: 3px auto 3px 3px;
  width: calc((100% - 6px) / var(--option-count));
  border-radius: 5px;
  background: var(--tb-active-bg);
  box-shadow: inset 0 0 0 1px var(--tb-active-border);
  transform: translateX(calc(100% * var(--selected-index)));
  transition: transform var(--motion-layer-switch) var(--ease-standard);
  pointer-events: none;
}
.option-slider button {
  position: relative;
  display: grid;
  justify-items: center;
  align-content: center;
  gap: 3px;
  min-height: 32px;
  min-width: 0;
  padding: 5px 2px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--tb-fg);
  font: inherit;
  text-align: center;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.option-slider button[aria-checked="true"] { color: var(--tb-primary); font-weight: 600; }
.option-slider button:hover { text-decoration: underline; text-underline-offset: 2px; }
.option-slider button:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: -2px; }
.option-slider small { min-height: 1.2em; color: var(--tb-muted); font-size: 10px; }
@media (prefers-reduced-motion: reduce) {
  .option-slider-thumb { transition: none; }
}
</style>
