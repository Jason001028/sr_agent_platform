<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useWheelZoomMotion } from '../lib/wheelZoomMotion';

const props = defineProps<{
  width: number; height: number; before: Uint8ClampedArray | null; after: Uint8ClampedArray | null; contour: string;
}>();
const layout = ref<'pair' | 'split'>('pair');
const linked = ref(true);
const outline = ref(true);
const divider = ref(50);
const frames = ref<HTMLElement[]>([]);
const canvases = ref<HTMLCanvasElement[]>([]);
const sizes = ref([{ width: 0, height: 0 }, { width: 0, height: 0 }]);
const views = ref([{ zoom: 0, x: 0, y: 0 }, { zoom: 0, x: 0, y: 0 }]);
const sides = ['当前结果', '微调预览'];
let observer: ResizeObserver | undefined;
let drag: { side: number; pointer: number; x: number; y: number } | undefined;
const wheelMotion = useWheelZoomMotion();

function rememberFrame(el: unknown, index: number) { if (el instanceof HTMLElement) frames.value[index] = el; }
function rememberCanvas(el: unknown, index: number) { if (el instanceof HTMLCanvasElement) canvases.value[index] = el; }
function measure() {
  sizes.value = frames.value.map(el => ({ width: el.clientWidth, height: el.clientHeight }));
}
function camera(index: number) { return linked.value || layout.value === 'split' ? views.value[0] : views.value[index]; }
function fitScale(index: number) {
  const size = sizes.value[layout.value === 'split' ? 0 : index];
  return Math.min((size?.width || 1) / props.width, (size?.height || 1) / props.height);
}
function scale(index: number) { return camera(index).zoom || fitScale(index); }
function plane(index: number) {
  const { x, y } = camera(index);
  return {
    width: props.width + 'px', height: props.height + 'px',
    transform: `translate(-50%, -50%) translate(${x}px,${y}px) scale(${scale(index)})`,
  };
}
function draw(index: number, rgba: Uint8ClampedArray | null) {
  if (!rgba) return;
  const canvas = canvases.value[index];
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  const image = ctx.createImageData(props.width, props.height);
  image.data.set(rgba);
  ctx.putImageData(image, 0, 0);
}
watch(() => props.before, async () => { await nextTick(); draw(0, props.before); }, { immediate: true });
watch(() => props.after, async () => { await nextTick(); draw(1, props.after); }, { immediate: true });
watch(layout, async () => { wheelMotion.cancel(); await nextTick(); measure(); });
watch(linked, enabled => { wheelMotion.cancel(); if (!enabled) views.value[1] = { ...views.value[0] }; });
onMounted(() => {
  measure();
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(measure);
    for (const frame of frames.value) observer.observe(frame);
  }
  draw(0, props.before);
  draw(1, props.after);
});
onBeforeUnmount(() => observer?.disconnect());

function wheel(e: WheelEvent, side: number) {
  const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
  const x = e.clientX - rect.left - rect.width / 2, y = e.clientY - rect.top - rect.height / 2;
  wheelMotion.push(e, factor => {
    const view = camera(side), before = scale(side);
    const next = Math.max(Math.min(.04, fitScale(side)), Math.min(12, before * factor));
    view.x = x - (x - view.x) * next / before;
    view.y = y - (y - view.y) * next / before;
    view.zoom = next;
  }, linked.value || layout.value === 'split' ? '' : String(side));
}
function pan(e: PointerEvent, side: number) {
  if (e.button !== 0) return;
  (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  drag = { side, pointer: e.pointerId, x: e.clientX, y: e.clientY };
}
function move(e: PointerEvent) {
  if (!drag || drag.pointer !== e.pointerId) return;
  const view = camera(drag.side);
  view.x += e.clientX - drag.x;
  view.y += e.clientY - drag.y;
  drag.x = e.clientX;
  drag.y = e.clientY;
}
function splitAt(e: PointerEvent) {
  const button = e.currentTarget as HTMLElement;
  const host = button.parentElement;
  if (!host || !button.hasPointerCapture(e.pointerId)) return;
  const rect = host.getBoundingClientRect();
  divider.value = Math.max(0, Math.min(100, (e.clientX - rect.left) / rect.width * 100));
}
function splitDown(e: PointerEvent) {
  (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  splitAt(e);
}
function zoomTo(zoom: number) { wheelMotion.cancel(); views.value = [{ zoom, x: 0, y: 0 }, { zoom, x: 0, y: 0 }]; }
</script>

<template>
  <div class="fine-images" :class="{ split: layout === 'split' }">
    <div v-for="(label, index) in sides" :key="label" :ref="el => rememberFrame(el, index)"
      class="fine-frame" :style="layout === 'split' && index === 1 ? { clipPath: `inset(0 0 0 ${divider}%)` } : undefined"
      @wheel.prevent="wheel($event, index)" @pointerdown="pan($event, index)"
      @pointermove="move" @lostpointercapture="drag = undefined">
      <div class="fine-plane" :style="plane(index)">
        <canvas :ref="el => rememberCanvas(el, index)" :width="width" :height="height" :aria-label="label" />
        <svg v-if="outline && contour" :viewBox="`0 0 ${width} ${height}`" aria-hidden="true">
          <path :d="contour" fill="none" stroke="#32bca1" :stroke-width="1.3 / scale(index)"
            :stroke-dasharray="`${5 / scale(index)} ${4 / scale(index)}`" />
        </svg>
      </div>
      <span class="fine-image-label">{{ label }}</span>
    </div>
    <button v-if="layout === 'split'" type="button" class="fine-divider" :style="{ left: divider + '%' }"
      aria-label="拖动对比分割线" @pointerdown.stop="splitDown" @pointermove.stop="splitAt"
      @keydown.left.prevent="divider = Math.max(0, divider - 2)" @keydown.right.prevent="divider = Math.min(100, divider + 2)" />
  </div>
  <div class="fine-view-tools">
    <div class="fine-segments" aria-label="对照布局">
      <button type="button" :aria-pressed="layout === 'pair'" @click="layout = 'pair'">并排</button>
      <button type="button" :aria-pressed="layout === 'split'" @click="layout = 'split'">分割</button>
    </div>
    <label><input v-model="outline" type="checkbox" role="switch">掩码轮廓</label>
    <label><input v-model="linked" type="checkbox" role="switch" :disabled="layout === 'split'">视野同步</label>
    <div class="fine-zoom">
      <button type="button" @click="zoomTo(1)">1:1</button>
      <button type="button" @click="zoomTo(0)">适配</button>
    </div>
  </div>
</template>

<style scoped>
.fine-images{position:relative;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;height:clamp(200px,43vh,460px)}
.fine-frame{position:relative;min-width:0;overflow:hidden;isolation:isolate;border-radius:10px;background:#222928;cursor:grab;touch-action:none}
.fine-frame:active{cursor:grabbing}
.fine-plane{position:absolute;left:50%;top:50%;pointer-events:none}
.fine-plane canvas,.fine-plane svg{position:absolute;inset:0;width:100%;height:100%;image-rendering:pixelated}
.fine-image-label{position:absolute;top:10px;left:10px;padding:5px 10px;border-radius:8px;background:#15231fe0;color:#f8faf8;font-size:12px;font-weight:650;pointer-events:none}
.split{display:block}
.split .fine-frame{position:absolute;inset:0}
.split .fine-frame:nth-child(2) .fine-image-label{left:auto;right:10px}
.fine-divider{position:absolute;top:0;bottom:0;transform:translateX(-50%);padding:0;width:18px;border:0;background:transparent;cursor:ew-resize;touch-action:none}
.fine-divider::before{content:'';position:absolute;left:8px;top:0;bottom:0;width:2px;background:#e6fff8}
.fine-divider::after{content:'';position:absolute;left:2px;top:50%;width:14px;height:22px;border-radius:5px;background:#e6fff8}
.fine-view-tools{display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin:11px 0}
.fine-view-tools button{cursor:pointer;font:inherit;color:inherit;background:var(--tb-bg);border:1px solid var(--tb-border);padding:5px 12px}
.fine-segments{display:flex;overflow:hidden;border:1px solid var(--tb-border);border-radius:10px}
.fine-segments button{border:0;min-width:62px}
.fine-segments button[aria-pressed="true"]{color:var(--tb-primary-fg);background:var(--tb-primary)}
.fine-view-tools label{display:flex;align-items:center;gap:7px;cursor:pointer;font-size:13px}
.fine-view-tools input{appearance:none;width:29px;height:16px;border-radius:9px;background:var(--tb-active-border);position:relative;cursor:pointer;margin:0}
.fine-view-tools input::before{content:'';position:absolute;top:2px;left:2px;width:12px;height:12px;border-radius:50%;background:var(--tb-primary-fg);transition:transform 150ms ease}
.fine-view-tools input:checked{background:var(--tb-primary)}.fine-view-tools input:checked::before{transform:translateX(13px)}
.fine-view-tools input:disabled{opacity:.65;cursor:default}.fine-zoom{margin-left:auto;display:flex;gap:5px}.fine-zoom button{border-radius:6px}
@media(prefers-reduced-motion:reduce){.fine-view-tools input::before{transition:none}}
</style>
