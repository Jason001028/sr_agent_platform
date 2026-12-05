<script setup lang="ts">
import { computed } from 'vue';
import { useViewerStore } from '../stores/viewer';
import type { CompareMode } from '../lib/compare';
import ComparePopover from './ComparePopover.vue';

const store = useViewerStore();
const modes = [
  { value: 'click', label: '点选对比' },
  { value: 'split', label: '分屏对比' },
  { value: 'flicker', label: '交替对比' },
  { value: 'off', label: '退出对比' },
] as const;
const siblings = [
  { kind: 'input', label: '输入影像' },
  { kind: 'product', label: '本轮超分产物' },
  { kind: 'nosr', label: 'NOSR' },
  { kind: 'old', label: 'old' },
] as const;
const sceneId = computed(() => store.activeSceneId());
const alternate = computed(() => store.split || store.compareMode === 'flicker');

function select(mode: CompareMode) {
  store.setCompareMode(mode);
}
</script>

<template>
  <ComparePopover id="compare-mode-popover" v-model:open="store.cmpStripOpen" class="compare-entry"
    label="图像对比模式" :width="210">
    <template #trigger="{ toggle, close }">
      <div class="compare-split-button">
        <button type="button" class="cmp-btn compare-primary" data-e2e="cmp-primary"
          :aria-pressed="store.compareMode === 'click'" :title="store.compareMode === 'click' ? '退出点选对比' : '进入点选对比'"
          @click="close(false); select(store.compareMode === 'click' ? 'off' : 'click')">点选对比</button>
        <button type="button" class="cmp-btn compare-arrow" data-compare-trigger data-e2e="cmp-open"
          :class="{ 'alternate-active': alternate }" :aria-expanded="store.cmpStripOpen"
          :aria-label="alternate ? '图像对比模式，当前' + (store.split ? '分屏对比' : '交替对比') : '图像对比模式'"
          aria-controls="compare-mode-popover" @click="toggle">
          <span aria-hidden="true"></span>
        </button>
      </div>
    </template>
    <template #default="{ close }">
      <div role="radiogroup" aria-label="图像对比模式" data-e2e="cmp-bar">
        <button v-for="mode in modes" :key="mode.value" type="button" role="radio"
          class="compare-popover-item cmp-mode" :class="{ on: store.compareMode === mode.value }"
          :aria-checked="store.compareMode === mode.value" :data-e2e="'cmp-mode-' + mode.value"
          @click="select(mode.value); close()">
          {{ mode.label }}
          <span v-if="store.compareMode === mode.value" class="compare-popover-mark" aria-hidden="true"></span>
        </button>
      </div>
      <div v-if="store.split" class="compare-extra compare-split-actions">
        <button type="button" :disabled="!!store.splitPrecisionReason" :title="store.splitPrecisionReason || '切换同步与独立浏览'"
          @click="store.splitLinked = !store.splitLinked">{{ store.splitSynchronized ? '改为独立' : '同步浏览' }}</button>
        <button type="button" data-e2e="cmp-reset" title="分隔线回到中间，两侧重新适配" @click="store.resetSplit()">回正</button>
      </div>
      <details class="compare-extra compare-scenes">
        <summary class="compare-popover-item" data-e2e="cmp-scene-options">同场景影像</summary>
        <div class="compare-scene-grid">
          <button v-for="item in siblings" :key="item.kind" type="button" class="cmp-scene" :data-e2e="'cmp-sib-' + item.kind"
            :disabled="!sceneId || store.busy" @click="close(); store.openSceneSibling(item.kind)">{{ item.label }}</button>
        </div>
        <span v-if="!sceneId" class="compare-scene-note" data-e2e="cmp-sib-note">先打开带盘阵关联的影像</span>
      </details>
    </template>
  </ComparePopover>
</template>

<style scoped>
.compare-split-button {
  display: flex; height: 32px;
  border: 1px solid var(--tb-border); border-radius: 8px; background: var(--tb-surface);
}
.compare-split-button button {
  display: grid; place-items: center; height: 30px;
  padding: 0 10px; border: 0; background: transparent;
  color: var(--tb-fg); font: inherit; font-size: 12px; font-weight: 500; white-space: nowrap;
  cursor: pointer; transition: background-color var(--motion-hover) var(--ease-standard);
}
.compare-split-button button:hover { background: var(--tb-hover); }
.compare-primary { border-radius: 7px 0 0 7px; }
.compare-split-button .compare-arrow {
  width: 27px; padding: 0; border-left: 1px solid var(--tb-divider); border-radius: 0 7px 7px 0;
}
.compare-split-button .compare-primary[aria-pressed="true"],
.compare-split-button .compare-arrow:is([aria-expanded="true"], .alternate-active) {
  background: var(--tb-active-bg); color: var(--tb-active-fg);
}
.compare-arrow span {
  width: 6px; height: 6px; margin-top: -3px;
  border: solid currentColor; border-width: 0 1.5px 1.5px 0;
  transform: rotate(45deg); transition: transform var(--motion-history-reveal) var(--ease-gear-snap);
}
.compare-arrow[aria-expanded="true"] span { transform: translateY(3px) rotate(225deg); }
.compare-extra { margin-top: 4px; }
.compare-split-actions, .compare-scene-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; }
.compare-extra button {
  min-height: 29px; padding: 2px 4px;
  border: 1px solid var(--compare-line); border-radius: 6px; background: transparent;
  color: inherit; font: inherit; cursor: pointer;
}
.compare-extra button:hover:enabled { background: var(--compare-hover); }
.compare-extra button:disabled { opacity: .5; cursor: default; }
.compare-scenes summary { display: list-item; min-height: 32px; color: var(--compare-muted); }
.compare-scene-note { display: block; padding: 5px 3px 1px; color: var(--compare-muted); font-size: 11px; }
</style>
