<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';
import { useViewerStore, type ViewerRec } from '../stores/viewer';
import { normDir } from '../stores/queue';
import { apiSceneSiblings, loadSrConfig, type SceneSibling, type SceneSiblings } from '../lib/api';
import type { CompareMode } from '../lib/compare';
import ComparePopover from './ComparePopover.vue';

const store = useViewerStore();
const modes = [
  { value: 'click', label: '点选对比' },
  { value: 'split', label: '分屏对比' },
  { value: 'flicker', label: '交替对比' },
  { value: 'off', label: '退出对比' },
] as const;
type Role = SceneSibling['kind'] | 'old';
type ImageOption = { key: string; label: string; name: string; role?: Role; recId?: number;
  resolved?: { scene: SceneSiblings; item: SceneSibling } };
const labels: Record<Role, string> = { input: '输入影像', product: '本轮超分产物', nosr: 'NOSR', old: 'old' };
const order: Record<Role, number> = { input: 0, product: 1, nosr: 2, old: 3 };
const sceneId = computed(() => store.activeSceneId());
const alternate = computed(() => store.split || store.compareMode === 'flicker');
const siblings = shallowRef<SceneSiblings>();
const oldSiblings = shallowRef<SceneSiblings>();
const loading = shallowRef(false);

watch([() => store.cmpStripOpen, sceneId], ([open, id], _, cleanup) => {
  siblings.value = oldSiblings.value = undefined;
  loading.value = open && !!id;
  if (!open || !id) return;
  const request = new AbortController();
  cleanup(() => request.abort());
  const cfg = loadSrConfig();
  const load = async (target: typeof siblings, suffix?: string) => {
    const scene = await apiSceneSiblings(cfg, id, suffix, false, [], request.signal);
    if (!request.signal.aborted) target.value = scene;
  };
  void Promise.allSettled([load(siblings), load(oldSiblings, 'old')]).then(() => {
    if (!request.signal.aborted) loading.value = false;
  });
});

const sceneOf = (rec: ViewerRec) => normDir(rec.sceneDir || rec.lqPath || '');
const keyOf = (rec: ViewerRec) => rec.sceneId ?? `card:${rec.id}`;
function roleOf(rec: ViewerRec): Role | undefined {
  if (rec.stageKind === 'mask' || rec.viewerRole === 'other') return;
  return rec.stageKind === 'product' && (rec.resolvedSuffix?.toLowerCase() === 'old' || rec.stageLabel === 'old')
    ? 'old' : rec.stageKind;
}
const currentKey = computed(() => store.activeRec ? keyOf(store.activeRec) : undefined);
const images = computed(() => {
  const active = store.activeRec;
  const choices = new Map<string, ImageOption>();
  const add = (scene?: SceneSiblings, old = false) => {
    for (const item of scene?.items ?? []) {
      if (!scene || !item.id || !item.exists || !item.W || !item.H || choices.has(item.id)) continue;
      if (old && item.kind !== 'product') continue;
      const role = old || (item.kind === 'product' && scene.suffix?.toLowerCase() === 'old') ? 'old' : item.kind;
      const name = item.name ?? labels[role];
      const label = [...choices.values()].some(option => option.role === role) ? name : labels[role];
      choices.set(item.id, { key: item.id, role, label, name, resolved: { scene, item } });
    }
  };
  add(siblings.value);
  add(oldSiblings.value, true);
  const directory = active && sceneOf(active);
  for (const rec of store.recs) {
    if (rec.pending || (rec.id !== active?.id && (!directory || sceneOf(rec) !== directory))) continue;
    const key = keyOf(rec);
    const known = choices.get(key);
    if (known) {
      known.recId = rec.id;
      continue;
    }
    const role = roleOf(rec);
    const label = role && ![...choices.values()].some(item => item.role === role) ? labels[role]
      : rec.stageLabel || rec.name;
    choices.set(key, { key, role, label, name: rec.name, recId: rec.id });
  }
  return [...choices.values()].sort((a, b) => (a.role ? order[a.role] : 4) - (b.role ? order[b.role] : 4));
});
const currentLabel = computed(() => images.value.find(item => item.key === currentKey.value)?.label
  ?? (store.activeRec?.stageLabel || store.activeRec?.name));

function select(mode: CompareMode) {
  store.setCompareMode(mode);
}

function selectImage(option: ImageOption) {
  if (option.key === currentKey.value) return;
  if (option.recId !== undefined) {
    if (store.compareMode === 'click' && store.compareList.includes(option.recId)) {
      void store.selectClickCompareImage(option.recId);
    } else {
      void store.activate(option.recId, store.split ? store.activeSide : undefined);
    }
  } else if (option.role && option.resolved) {
    void store.openSceneSibling(option.role, option.resolved);
  }
}
</script>

<template>
  <ComparePopover id="compare-mode-popover" v-model:open="store.cmpStripOpen" class="compare-entry"
    label="图像对比模式" :width="306">
    <template #trigger="{ toggle, close }">
      <div class="compare-split-button">
        <button type="button" class="cmp-btn compare-primary" data-e2e="cmp-primary"
          :aria-pressed="store.compareMode === 'click'" :title="store.compareMode === 'click' ? '退出点选对比' : '进入点选对比'"
          @click="close(false); select(store.compareMode === 'click' ? 'off' : 'click')">
          <svg width="14" height="14" viewBox="0 0 20 20" fill="none" aria-hidden="true">
            <path d="m10 2 8 4.5-8 4.5L2 6.5 10 2Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" />
            <path d="m2 10 8 4.5 8-4.5M2 13.5 10 18l8-4.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          点选对比
        </button>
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
          class="compare-popover-item cmp-mode" :class="{ on: store.compareMode === mode.value, 'cmp-exit': mode.value === 'off' }"
          data-press="compare-option"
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
      <section class="compare-scenes" aria-labelledby="compare-scenes-label" :aria-busy="loading" data-e2e="cmp-scene-options">
        <header class="compare-scenes-heading">
          <span id="compare-scenes-label">同场景影像</span>
          <small>快速切换</small>
        </header>
        <div v-if="images.length" class="compare-scene-grid">
          <button v-for="item in images" :key="item.key" type="button" class="cmp-scene"
            :data-e2e="item.role && 'cmp-sib-' + item.role" :data-scene-key="item.key"
            :aria-pressed="item.key === currentKey" :title="item.name" :disabled="store.busy"
            data-press="compare-option" @click="close(); selectImage(item)">
            <span class="compare-image-label">{{ item.label }}</span>
            <span v-if="item.key === currentKey" class="compare-popover-mark" aria-hidden="true"></span>
          </button>
        </div>
        <span v-else class="compare-scene-note" data-e2e="cmp-sib-note">{{ loading ? '正在读取同场景影像…' : '先打开带盘阵关联的影像' }}</span>
        <div v-if="currentLabel" class="compare-current" data-e2e="cmp-current-image" role="status">
          <span>当前影像 · {{ currentLabel }}</span>
        </div>
      </section>
    </template>
  </ComparePopover>
</template>

<style scoped>
.compare-entry {
  --compare-popover-travel: 6px;
  --compare-popover-max-height: 410px;
}
.compare-entry :deep(#compare-mode-popover) {
  --compare-ink: var(--tb-fg);
  --compare-muted: var(--tb-muted);
  --compare-hover: var(--tb-hover);
  --compare-selected: var(--tb-active-bg);
  --compare-emphasis: var(--tb-active-fg);
  --compare-line: var(--tb-divider);
  padding: 6px;
  border-radius: 11px;
  background: var(--tb-surface);
  box-shadow: var(--shadow-pop);
}
.compare-split-button {
  display: flex; height: 32px;
  border: 1px solid var(--compare-trigger-border, #e1eee5);
  border-radius: 9px;
  background: var(--compare-trigger-bg, var(--tb-active-bg));
}
.compare-split-button button {
  display: grid; place-items: center; height: 30px;
  padding: 0 10px; border: 0; background: transparent;
  color: var(--compare-trigger-fg, var(--tb-active-fg)); font: inherit; font-size: 13px; white-space: nowrap;
  cursor: pointer; transition: background-color var(--motion-hover) var(--ease-standard);
}
.compare-split-button button:hover { background: var(--compare-trigger-hover, #d7eade); }
.compare-split-button button:focus-visible {
  outline: 2px solid var(--compare-trigger-focus, var(--tb-focus)); outline-offset: -2px;
}
.compare-split-button .compare-primary {
  display: flex; align-items: center; gap: 5px; padding-inline: 20px; border-radius: 8px 0 0 8px;
  font-weight: 600;
}
.compare-split-button .compare-arrow {
  position: relative; width: 28px; padding: 0; border-radius: 0 8px 8px 0;
}
.compare-arrow::before {
  content: ''; position: absolute; left: 0; top: 4px; bottom: 4px;
  border-left: 1px solid var(--compare-trigger-divider, #c8dfd1);
}
.compare-split-button .compare-primary[aria-pressed="true"] { background: var(--compare-trigger-active, #dceee3); }
.compare-split-button .compare-arrow:is([aria-expanded="true"], .alternate-active) {
  background: var(--compare-trigger-active, #d5eade);
}
.compare-arrow span {
  width: 5px; height: 5px; margin-top: -2px;
  border: solid currentColor; border-width: 0 1.5px 1.5px 0;
  transform: rotate(45deg); transition: transform var(--motion-history-reveal) var(--ease-gear-snap);
}
.compare-arrow[aria-expanded="true"] span { transform: translateY(2px) rotate(225deg); }
.cmp-mode {
  min-height: 32px; padding: 0 9px; border-radius: 7px; font-size: 13px;
  transition: background-color var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.cmp-exit:not(.on) { color: var(--compare-muted); font-weight: 400; }
.cmp-mode.on { font-weight: 600; }
.compare-popover-mark { width: 8px; height: 4px; }
.compare-extra { margin-top: 4px; }
.compare-split-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; }
.compare-extra button {
  min-height: 29px; padding: 2px 4px;
  border: 1px solid var(--compare-line); border-radius: 6px; background: transparent;
  color: inherit; font: inherit; cursor: pointer;
}
.compare-extra button:hover:enabled { background: var(--compare-hover); }
.compare-extra button:disabled { opacity: .5; cursor: default; }
.compare-scenes { margin: 6px 2px 1px; padding-top: 6px; border-top: 1px solid var(--compare-line); }
.compare-scenes-heading { display: flex; align-items: center; justify-content: space-between; height: 18px; margin: 0 4px 5px; }
#compare-scenes-label { display: inline-flex; align-items: center; gap: 6px; color: var(--accent-ink); font-size: 12px; font-weight: 600; }
#compare-scenes-label::before { content: ''; width: 2px; height: 11px; border-radius: 2px; background: var(--tb-primary); }
.compare-scenes-heading small { color: var(--compare-muted); font-size: 10px; }
.compare-scene-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px; }
.cmp-scene {
  display: flex; align-items: center; justify-content: space-between; gap: 5px; min-width: 0; min-height: 36px;
  padding: 0 8px; border: 1px solid var(--tb-border); border-radius: 7px; background: var(--surface-2);
  color: var(--compare-ink); text-align: left; font: inherit; font-size: 12px; cursor: pointer;
  transition: background-color var(--motion-hover) var(--ease-standard),
              border-color var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.cmp-scene:hover:enabled { background: var(--tb-hover); }
.cmp-scene[aria-pressed="true"] { background: var(--tb-active-bg); border-color: var(--tb-active-border); color: var(--tb-active-fg); font-weight: 600; }
.cmp-scene:disabled { opacity: .55; cursor: default; }
.cmp-scene:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: -2px; }
.compare-image-label, .compare-current span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.compare-scene-note { display: block; padding: 5px 8px; color: var(--compare-muted); font-size: 11px; }
.compare-current {
  display: flex; align-items: center; gap: 6px; min-height: 26px; margin-top: 6px; padding: 0 7px;
  border-radius: 7px; background: var(--tb-hover); color: var(--tb-fg); font-size: 11px;
}
.compare-current::before { content: ''; flex: none; width: 5px; height: 5px; border-radius: 50%; background: var(--tb-primary); }
</style>
