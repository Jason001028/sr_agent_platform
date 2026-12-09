<script setup lang="ts">
import { ref, watch } from 'vue';
import type { CSSProperties } from 'vue';

const props = defineProps<{ id: string; label: string; width: number; withinViewer?: boolean }>();
const open = defineModel<boolean>('open', { required: true });
const root = ref<HTMLElement>();
const panel = ref<HTMLElement>();
const position = ref<CSSProperties>();
let focusOnOpen = false;

function close(restoreFocus = true) {
  if (!open.value) return;
  focusOnOpen = false;
  open.value = false;
  if (restoreFocus) root.value?.querySelector<HTMLElement>('[data-compare-trigger]')?.focus({ preventScroll: true });
}

function toggle() {
  if (open.value) { close(); return; }
  focusOnOpen = true;
  open.value = true;
}

function place() {
  const anchor = root.value;
  if (!anchor) return;
  const rect = anchor.getBoundingClientRect();
  const bounds = props.withinViewer ? anchor.parentElement?.getBoundingClientRect() : undefined;
  const left = Math.max(0, bounds?.left ?? 0) + 8;
  const right = Math.min(window.innerWidth, bounds?.right ?? window.innerWidth) - 8;
  const top = Math.max(0, bounds?.top ?? 0) + 8;
  const bottom = Math.min(window.innerHeight, bounds?.bottom ?? window.innerHeight) - 8;
  const width = Math.max(0, Math.min(props.width, right - left));
  const below = bottom - rect.bottom - 6;
  const above = rect.top - top - 6;
  const flip = below < 148 && above > below;
  position.value = {
    width: width + 'px',
    maxHeight: `min(${Math.max(0, flip ? above : below)}px, var(--compare-popover-max-height, 100vh))`,
    left: Math.max(left, Math.min(rect.right, right) - width) - rect.left + 'px',
    right: 'auto',
    top: flip ? 'auto' : 'calc(100% + 6px)',
    bottom: flip ? 'calc(100% + 6px)' : 'auto',
    '--compare-popover-origin': flip ? 'bottom right' : 'top right',
    '--compare-popover-offset': flip ? 'var(--compare-popover-travel, 5px)' : 'calc(-1 * var(--compare-popover-travel, 5px))',
  };
}

function outside(event: PointerEvent) {
  if (!root.value?.contains(event.target as Node)) close(false);
}
function escape(event: KeyboardEvent) {
  if (event.key !== 'Escape' || event.defaultPrevented) return;
  event.preventDefault();
  event.stopPropagation();
  close();
}
watch([open, root], ([visible], _, cleanup) => {
  if (!visible) return;
  place();
  const focusFrame = focusOnOpen ? requestAnimationFrame(() => {
    panel.value?.querySelector<HTMLElement>('button:not(:disabled)')?.focus({ preventScroll: true });
  }) : 0;
  focusOnOpen = false;
  const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(place);
  if (root.value) {
    observer?.observe(root.value);
    if (root.value.parentElement) observer?.observe(root.value.parentElement);
  }
  window.addEventListener('resize', place);
  document.addEventListener('pointerdown', outside, true);
  document.addEventListener('keydown', escape);
  cleanup(() => {
    if (focusFrame) cancelAnimationFrame(focusFrame);
    observer?.disconnect();
    window.removeEventListener('resize', place);
    document.removeEventListener('pointerdown', outside, true);
    document.removeEventListener('keydown', escape);
  });
}, { flush: 'post' });
</script>

<template>
  <div ref="root" class="compare-popover-anchor">
    <slot name="trigger" :toggle="toggle" :close="close" />
    <Transition name="compare-popover">
      <div v-show="open" :id="id" ref="panel" class="compare-popover" role="group" :aria-label="label"
        :style="position" :inert="!open" @mousedown.stop @dblclick.stop>
        <slot :close="close" />
      </div>
    </Transition>
  </div>
</template>

<style>
.compare-popover-anchor { position: relative; display: inline-flex; flex: none; min-width: 0; }
.compare-popover {
  --compare-ink: var(--tb-fg);
  --compare-muted: var(--tb-muted);
  --compare-hover: var(--tb-hover);
  --compare-selected: var(--tb-active-bg);
  --compare-emphasis: var(--tb-active-fg);
  --compare-line: var(--tb-divider);
  position: absolute; z-index: 1;
  top: calc(100% + 6px); right: 0;
  box-sizing: border-box; padding: 6px;
  overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin;
  border: 1px solid var(--compare-line); border-radius: 11px;
  background: var(--tb-surface); color: var(--compare-ink);
  box-shadow: var(--shadow-card);
  font-size: 12px;
  transform-origin: var(--compare-popover-origin, top right);
}
.compare-popover-item {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  width: 100%; min-height: 35px; padding: 4px 8px;
  border: 0; border-radius: 6px; background: transparent; color: inherit;
  text-align: left; font: inherit; font-size: 12.5px; font-weight: 500; cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard);
}
.compare-popover-item:hover, .compare-popover-item:focus-visible { background: var(--compare-hover); }
.compare-popover-item[aria-pressed="true"], .compare-popover-item[aria-checked="true"] {
  background: var(--compare-selected); color: var(--compare-emphasis);
}
.compare-popover-mark { width: 9px; flex: none; height: 5px; border: solid currentColor; border-width: 0 0 1.5px 1.5px; transform: translateY(-1px) rotate(-45deg); }
.compare-popover-enter-active { transition: opacity var(--motion-live) var(--ease-gear-snap), transform var(--motion-live) var(--ease-gear-snap); }
.compare-popover-leave-active { pointer-events: none; transition: opacity var(--motion-hover) var(--ease-gear-snap), transform var(--motion-hover) var(--ease-gear-snap); }
.compare-popover-enter-from, .compare-popover-leave-to { opacity: 0; transform: translateY(var(--compare-popover-offset, -5px)) scale(.985); }
@media (prefers-reduced-motion: reduce) {
  .compare-popover-enter-from, .compare-popover-leave-to { transform: none; }
}
</style>
