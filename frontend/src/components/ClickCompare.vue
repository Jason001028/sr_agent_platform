<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue';
import { useViewerStore } from '../stores/viewer';
import type { ViewerRec } from '../stores/viewer';
import { normDir } from '../stores/queue';
import ComparePopover from './ComparePopover.vue';

const store = useViewerStore();
const open = ref(false);
const ids = ref<number[]>([]);
const loading = ref<number | null>(null);
const capsule = ref<InstanceType<typeof ComparePopover>>();
const top = ref(12);
const sceneOf = (rec?: ViewerRec) => normDir(rec?.sceneDir || rec?.lqPath || '');
const candidates = computed(() => {
  const scene = sceneOf(store.activeRec ?? undefined);
  return store.cmpListRecs.filter(rec => !rec.pending).sort((a, b) =>
    Number(!!scene && sceneOf(b) === scene) - Number(!!scene && sceneOf(a) === scene));
});
const byId = computed(() => {
  const entries = new Map(candidates.value.map(rec => [rec.id, rec]));
  if (store.activeRec) entries.set(store.activeRec.id, store.activeRec);
  return entries;
});
const pair = computed(() => ids.value.map(id => byId.value.get(id)).filter((rec): rec is ViewerRec => !!rec));

watch([() => store.activeId, candidates], ([active, options], [previous]) => {
  const existing = ids.value.filter(id => byId.value.has(id));
  if (existing.length === 2 && (active == null || existing.includes(active))) return;
  if (active == null) {
    ids.value = options.slice(0, 2).map(rec => rec.id);
    return;
  }
  const companion = (previous != null && previous !== active && byId.value.has(previous) ? previous : undefined)
    ?? existing.find(id => id !== active) ?? options.find(rec => rec.id !== active)?.id;
  ids.value = companion == null ? [active] : existing[0] === companion ? [companion, active] : [active, companion];
}, { immediate: true });

watch([() => store.drawMode, capsule], async ([drawing], _, cleanup) => {
  let observer: ResizeObserver | undefined;
  let cancelled = false;
  cleanup(() => { cancelled = true; observer?.disconnect(); });
  top.value = 12;
  if (!drawing) return;
  await nextTick();
  const panel = (capsule.value?.$el as HTMLElement | undefined)?.parentElement?.querySelector<HTMLElement>('.draw-panel');
  if (cancelled || !panel) return;
  const place = () => { top.value = panel.offsetTop + panel.offsetHeight + 6; };
  place();
  if (typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(place);
    observer.observe(panel);
  }
});

function shortName(rec: ViewerRec) {
  return rec.name.replace(/\.(?:tiff?|jpe?g|png)$/i, '');
}
function label(rec: ViewerRec) {
  return rec.stageLabel && !pair.value.some(other => other.id !== rec.id && other.stageLabel === rec.stageLabel)
    ? rec.stageLabel : shortName(rec);
}
async function select(rec: ViewerRec) {
  loading.value = rec.thumb ? null : rec.id;
  try { await store.selectClickCompareImage(rec.id); }
  finally { if (loading.value === rec.id) loading.value = null; }
}
</script>

<template>
  <ComparePopover ref="capsule" id="click-compare-images" v-model:open="open" class="click-compare"
    label="选择对比影像" :width="246" within-viewer :style="{ top: top + 'px' }"
    data-e2e="click-compare" @mousedown.stop @dblclick.stop>
    <template #trigger="{ toggle, close }">
      <div v-if="pair.length" class="click-pair" role="group" aria-label="点选对比影像"
        :aria-busy="loading !== null" :class="{ single: pair.length === 1, second: pair[1]?.id === store.activeId }">
        <button v-for="rec in pair" :key="rec.id" type="button" :aria-pressed="rec.id === store.activeId"
          :title="rec.name" :data-rec-id="rec.id" @click="close(false); select(rec)">
          {{ label(rec) }}{{ loading === rec.id ? '…' : '' }}
        </button>
      </div>
      <button type="button" class="click-more" data-compare-trigger data-e2e="click-compare-more"
        :aria-expanded="open" aria-controls="click-compare-images" aria-label="选择对比影像" @click="toggle">···</button>
    </template>
    <template #default="{ close }">
      <p v-if="!candidates.length" class="click-empty">先选择或拖入影像</p>
      <button v-for="rec in candidates" :key="rec.id" type="button" class="compare-popover-item"
        :aria-pressed="rec.id === store.activeId" :title="rec.name" :data-rec-id="rec.id"
        @click="close(); select(rec)">
        <span class="click-file-name">{{ shortName(rec) }}</span>
        <span v-if="rec.id === store.activeId" class="compare-popover-mark" aria-hidden="true"></span>
      </button>
    </template>
  </ComparePopover>
</template>

<style scoped>
.click-compare {
  position: absolute; right: 12px; z-index: 6; align-items: center; gap: 4px;
  max-width: calc(100% - 24px); min-height: 34px; padding: 2px 3px;
  border: 1px solid var(--tb-border); border-radius: 999px; background: var(--tb-bg);
}
.click-pair {
  position: relative; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
  width: 150px; min-width: 0;
}
.click-pair.single { grid-template-columns: minmax(0, 1fr); width: 85px; }
.click-pair::before {
  content: ''; position: absolute; inset: 0 50% 0 0; border-radius: 999px;
  background: var(--tb-primary); opacity: 0;
  transition: transform var(--motion-history-reveal) var(--ease-gear-snap), opacity var(--motion-hover) var(--ease-enter);
}
.click-pair:has([aria-pressed="true"])::before { opacity: 1; }
.click-pair.single::before { right: 0; }
.click-pair.second::before { transform: translateX(100%); }
.click-pair button, .click-more {
  position: relative; min-width: 0; height: 28px; padding: 0 7px;
  border: 0; border-radius: 999px; background: transparent;
  color: var(--tb-muted); font: inherit; font-size: 12.5px; font-weight: 500;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; cursor: pointer;
  transition: color var(--motion-history-reveal) var(--ease-gear-snap), background-color var(--motion-hover) var(--ease-standard);
}
.click-pair button[aria-pressed="true"] { color: white; }
.click-pair button[aria-pressed="false"]:hover, .click-more:hover, .click-more[aria-expanded="true"] { background: var(--tb-hover); }
.click-more { flex: none; width: 27px; padding: 0; font-size: 17px; line-height: 1; }
.click-file-name { min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.click-empty { margin: 0; padding: 6px 8px; color: var(--compare-muted); }
</style>
