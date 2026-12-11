<script setup lang="ts">
import { computed, useId } from 'vue';
import { agentRepairSettings, type RepairSurfaceScope } from '../lib/agentRepairSettings';
import AppIcon from './AppIcon.vue';

const options = [
  { value: 'water', label: '仅修复水面', icon: 'waves-horizontal' },
  { value: 'land', label: '仅修复地物', icon: 'mountain-snow' },
  { value: 'both', label: '二者兼顾', icon: 'layers' },
] as const;
const scope = defineModel<RepairSurfaceScope>({ required: true });
const id = useId();
const selectedIndex = computed(() => options.findIndex(option => option.value === scope.value));
const coast = 'M127 -2 C137 6 154 10 148 20 C143 28 120 31 128 42 C135 51 156 48 164 62 C168 69 166 75 175 82';
</script>

<template>
  <fieldset class="scope" :data-scope="scope">
    <legend>自动掩码范围</legend>
    <div class="scope-track" :style="{ '--scope-index': selectedIndex }">
      <span class="scope-thumb" aria-hidden="true" />
      <label v-for="option in options" :key="option.value" class="scope-option">
        <input v-model="scope" type="radio" :name="id" :value="option.value">
        <span class="scope-label">
          <AppIcon :name="option.icon" :size="14" tint />
          {{ option.label }}
        </span>
      </label>
    </div>
    <div v-if="scope === 'water'" class="scope-water-safety">
      <label :for="`${id}-safety`">岸线安全距离（PAN 像素）</label>
      <select :id="`${id}-safety`" v-model.number="agentRepairSettings.water_safety_px">
        <option v-for="distance in 16" :key="distance" :value="distance">{{ distance }}</option>
      </select>
    </div>
    <svg class="scope-map" viewBox="0 0 280 80" preserveAspectRatio="none" aria-hidden="true" focusable="false">
      <defs>
        <clipPath :id="id + '-land'"><path :d="coast + ' H-2 V-2 Z'" /></clipPath>
        <pattern :id="id + '-grid'" width="12" height="12" patternUnits="userSpaceOnUse">
          <path d="M12 0H0V12" fill="none" stroke="#d4e4d5" stroke-opacity=".16" stroke-width=".5" />
        </pattern>
      </defs>
      <g class="scope-water">
        <path fill="#235d68" d="M0 0h280v80H0z" />
        <g fill="none" stroke="#83bec1" stroke-opacity=".31" stroke-width="1.25">
          <ellipse cx="255" cy="33" rx="13" ry="11" />
          <ellipse cx="255" cy="33" rx="31" ry="27" />
          <ellipse cx="255" cy="33" rx="50" ry="43" />
          <ellipse cx="255" cy="33" rx="70" ry="62" />
          <ellipse cx="255" cy="33" rx="92" ry="81" />
        </g>
      </g>
      <g class="scope-land" :clip-path="`url(#${id}-land)`">
        <path fill="#416652" d="M0 0h280v80H0z" />
        <path fill="#567760" d="M0 11 47 0h49L57 25l14 30L16 76 0 52Zm91 5L132 0h49l-33 32-36 17Zm20 37 52-17 21 42-62 8Z" />
        <path fill="#335843" d="m0 24 54-11 9 22-63 24Zm57-5 40-19 10 32-35 17Zm17 38 38-13 13 36H80Z" />
        <path d="M3-3 31 80M28-3l36 83M59-3l27 83M84-3l39 83M116-3l28 83M142-3l33 83M0 21 132-3M0 48 177 2M0 68l176-47M32 82l145-41M111 82l75-25"
          fill="none" stroke="#a4ba95" stroke-opacity=".42" stroke-width="1" />
      </g>
      <path d="M0 0h280v80H0z" :fill="`url(#${id}-grid)`" />
      <path :d="coast" fill="none" stroke="#cfdcaa" stroke-width="1.2" vector-effect="non-scaling-stroke" />
    </svg>
  </fieldset>
</template>

<style scoped>
.scope {
  min-inline-size: 0;
  margin: 0;
  padding: 7px 8px 8px;
  border: 1px solid var(--line);
  border-radius: 10px;
}
.scope legend {
  padding: 0 4px;
  font-weight: 600;
}
.scope-track {
  position: relative;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  padding: 3px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--accent-soft);
}
.scope-thumb {
  position: absolute;
  inset: 3px auto 3px 3px;
  width: calc((100% - 6px) / 3);
  border-radius: 5px;
  background: var(--accent-deep);
  transform: translateX(calc(var(--scope-index) * 100%));
  transition: transform var(--motion-layer-switch) var(--ease-standard);
  pointer-events: none;
}
.scope-option {
  position: relative;
  min-width: 0;
  cursor: pointer;
}
.scope-option input {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  opacity: 0;
  cursor: inherit;
}
.scope-label {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 34px;
  border-radius: 5px;
  color: var(--ink);
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
  pointer-events: none;
}
.scope-option:hover .scope-label { background: color-mix(in srgb, var(--accent-deep) 8%, transparent); }
.scope-option input:checked + .scope-label { color: var(--surface); }
.scope-option input:focus-visible + .scope-label {
  outline: 2px solid var(--tb-focus);
  outline-offset: 2px;
}
.scope-water-safety {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
  color: var(--tb-muted);
  font-size: 11px;
}
.scope-water-safety select {
  min-width: 84px;
  height: 28px;
  padding: 0 6px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--surface);
  color: var(--ink);
  font: inherit;
}
.scope-water-safety select:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 2px; }
.scope-map {
  display: block;
  width: 100%;
  height: 80px;
  margin-top: 8px;
  border-radius: 6px;
  overflow: hidden;
}
.scope-water, .scope-land {
  filter: saturate(1) brightness(1);
  transition: filter var(--motion-live) var(--ease-standard);
}
.scope[data-scope="water"] .scope-land,
.scope[data-scope="land"] .scope-water { filter: saturate(.14) brightness(.53); }
@media (max-width: 360px) {
  .scope { padding-inline: 5px; }
}
@media (prefers-reduced-motion: reduce) {
  .scope-thumb, .scope-water, .scope-land { transition: none; }
}
</style>
