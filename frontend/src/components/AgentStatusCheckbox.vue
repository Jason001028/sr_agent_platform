<script setup lang="ts">
defineProps<{ checked: boolean }>();
</script>

<template>
  <span class="todo-checkbox" :class="{ checked }" aria-hidden="true">
    <Transition name="todo-check">
      <span v-if="checked" class="todo-fill">
        <svg viewBox="0 0 16 16"><path d="m4 8 2.5 2.5L12 5" pathLength="1" /></svg>
      </span>
    </Transition>
  </span>
</template>

<style scoped>
.todo-checkbox {
  position: relative;
  flex: none;
  width: 16px;
  height: 16px;
  border: 1px solid var(--ink-sub, #829087);
  border-radius: 4px;
  box-sizing: border-box;
}
.todo-checkbox.checked { border-color: transparent; }
.todo-fill {
  position: absolute;
  inset: -1px;
  border-radius: inherit;
  background: var(--tb-primary, #166c67);
  color: var(--tb-primary-fg, #fff);
}
.todo-fill svg { display: block; width: 100%; height: 100%; }
.todo-fill path {
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.todo-check-enter-active { animation: todo-check-pop 300ms ease-out both; }
.todo-check-enter-active path {
  stroke-dasharray: 1;
  animation: todo-check-draw 300ms ease-out both;
}
@keyframes todo-check-pop {
  0% { transform: scale(.8); }
  55% { transform: scale(1.14); }
  78% { transform: scale(.96); }
  100% { transform: scale(1); }
}
@keyframes todo-check-draw {
  from { stroke-dashoffset: 1; }
  to { stroke-dashoffset: 0; }
}
@media (prefers-reduced-motion: reduce) {
  .todo-check-enter-active, .todo-check-enter-active path { animation: none; }
}
</style>
