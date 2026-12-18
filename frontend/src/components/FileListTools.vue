<script setup lang="ts">
/**
 * FileListTools.vue — 左侧列表顶栏（只有图标，说明全在 title 里）
 * ------------------------------------------------------------------
 * 列表操作共用一颗内容宽的白色胶囊，
 * 间距一律 4px，不再画竖分隔线（那会让相邻间隔变成两种节奏）。
 * 图标键不写可见文字：一排小键上面再压一行字会把列表顶得很高，而每个动作
 * 在悬停 title 里都有一句完整说明（也兼作 aria-label）。
 *
 * 「一键解析」跑批期间整排禁用：批量清理由列表结构驱动，跑着时移除卡片会让
 * 占位卡的原地补齐落空（见 stores/qclist.ts 的 bakeAll），不该从这个口子进。
 */
import { computed, ref } from 'vue';
import { useViewerStore } from '../stores/viewer';
import LayerDisplayMenu from './LayerDisplayMenu.vue';
import { useQcListStore } from '../stores/qclist';
import { useImageRefreshStore } from '../stores/imageRefresh';
import AppIcon from './AppIcon.vue';
import FavoriteStar from './FavoriteStar.vue';
import SceneLibrarySandbox from './SceneLibrarySandbox.vue';
import type { ViewerRec } from '../stores/viewer';

const store = useViewerStore();
const qc = useQcListStore();
const imageRefresh = useImageRefreshStore();
const layersOpen = ref(false);

const favPulseKey = ref(0);
const libraryBatch = ref<ViewerRec[] | null>(null);
function openLibrary(): void {
  const ids = store.selectMode ? store.selectedIds : [store.activeId];
  libraryBatch.value = store.recs.filter(r => ids.includes(r.id));
}

const baking = computed(
  () => qc.bakeState === 'running' || qc.bakeState === 'stopping',
);
const selCount = computed(() => store.selectedIds.length);

/** 选中里全收藏了 → 这颗键变成「取消收藏」（同一颗键两个方向，少一颗）。 */
const selAllFav = computed(() => {
  if (!selCount.value) return false;
  const targets = store.selectedIds
    .map((id) => store.recs.find((r) => r.id === id))
    .filter((r) => !!r);
  return targets.length > 0 && targets.every((r) => r!.fav);
});

const redundantCount = computed(
  () => store.recs.filter((r) => r.statusCls === 'err' && !r.fav).length,
);
const clearableCount = computed(() => store.recs.filter((r) => !r.fav).length);

const bakeHint = '一键解析进行中，先等它跑完或按停止';

const selectTitle = computed(() => {
  if (baking.value) return bakeHint;
  if (!store.recs.length) return '还没有影像：先选择或拖入影像';
  return store.selectMode ? '退出多选（Esc）' : '多选：点卡片勾选，再收藏或移除';
});
const favTitle = computed(() => {
  if (baking.value) return bakeHint;
  if (!store.selectMode) return '收藏选中卡：先点「多选」勾选卡片';
  if (!selCount.value) return '收藏选中卡：先在列表里勾选卡片';
  return selAllFav.value
    ? `取消收藏（${selCount.value} 张）`
    : `收藏选中卡（${selCount.value} 张，置顶且不会被批量清理）`;
});
const removeSelTitle = computed(() => {
  if (baking.value) return bakeHint;
  if (!store.selectMode) return '移除选中：先点「多选」勾选卡片';
  if (!selCount.value) return '移除选中：先在列表里勾选卡片';
  return `移除选中的 ${selCount.value} 张（Delete）`;
});
const redundantTitle = computed(() => {
  if (baking.value) return bakeHint;
  return redundantCount.value
    ? `清理冗余：移除 ${redundantCount.value} 张失败的卡（收藏的保留）`
    : '清理冗余：没有失败的卡';
});
const clearAllTitle = computed(() => {
  if (baking.value) return bakeHint;
  return clearableCount.value
    ? `清理全部：移除 ${clearableCount.value} 张未收藏的卡（收藏的保留）`
    : '清理全部：没有可清理的卡';
});
const undoTitle = computed(() => {
  if (baking.value) return bakeHint;
  return store.canUndo ? `撤回上一次操作：${store.undoLabel}` : '没有可撤回的列表操作';
});
const refreshTitle = computed(() => baking.value ? bakeHint
  : store.refreshingCards ? '正在刷新影像标签'
  : '刷新影像标签、清除失效卡片并重新编号');
function toggleFavorite(): void {
  store.toggleFavorite();
  favPulseKey.value++;
}
</script>

<template>
  <div class="file-tools" data-e2e="file-tools" :class="{ baking }">
    <div class="ft-pill">
      <button
        type="button"
        class="ft-btn"
        :class="{ on: store.selectMode }"
        data-e2e="ft-select"
        :disabled="baking || !store.recs.length"
        :aria-pressed="store.selectMode"
        :aria-label="selectTitle"
        :title="selectTitle"
        @click="store.toggleSelectMode()"
      >
        <AppIcon name="list-plus" :size="16" />
      </button>
      <button
        type="button"
        class="ft-btn"
        data-e2e="ft-fav"
        :disabled="baking || !store.selectMode || !selCount"
        :aria-label="favTitle"
        :title="favTitle"
        @click="toggleFavorite"
      >
        <FavoriteStar :size="16" :filled="selAllFav" :pulse-key="favPulseKey" />
      </button>
      <button type="button" class="ft-btn" data-e2e="ft-add-library"
              :disabled="baking || (store.selectMode ? !selCount : store.activeId === null)"
              title="添加至场景库：多选可批量添加并设置标签，未多选时添加当前影像"
              aria-label="添加至场景库" @click="openLibrary">
        <AppIcon name="database-plus" :size="16" />
      </button>
      <button
        type="button"
        class="ft-btn"
        data-e2e="ft-remove-selected"
        :disabled="baking || !store.selectMode || !selCount"
        :aria-label="removeSelTitle"
        :title="removeSelTitle"
        @click="store.removeSelected()"
      >
        <AppIcon name="x-circle" :size="16" />
      </button>
      <button
        type="button"
        class="ft-btn"
        data-e2e="ft-redundant"
        :disabled="baking || !redundantCount"
        :aria-label="redundantTitle"
        :title="redundantTitle"
        @click="store.removeRedundant()"
      >
        <AppIcon name="brush-cleaning" :size="16" />
      </button>
      <button
        type="button"
        class="ft-btn"
        data-e2e="ft-clear-all"
        :disabled="baking || !clearableCount"
        :aria-label="clearAllTitle"
        :title="clearAllTitle"
        @click="store.removeAll()"
      >
        <AppIcon name="trash" :size="16" />
      </button>
      <button
        type="button"
        class="ft-btn"
        data-e2e="ft-undo"
        :disabled="baking || !store.canUndo"
        :aria-label="undoTitle"
        :title="undoTitle"
        @click="store.undo()"
      >
        <AppIcon name="undo" :size="16" />
      </button>
      <button type="button" class="ft-btn ft-refresh" data-e2e="ft-refresh"
        :disabled="baking || store.refreshingCards || !store.recs.length"
        :aria-busy="store.refreshingCards" :aria-label="refreshTitle" :title="refreshTitle"
        @click="imageRefresh.refreshCards(() => !baking)">
        <AppIcon name="refresh-cw" :size="16" />
      </button>
      <span class="ft-separator" aria-hidden="true"></span>
      <button type="button" class="ft-btn ft-annotations"
              :class="{ 'annotations-visible': store.overlayMasterVisible }"
              data-e2e="ft-annotations"
              :aria-pressed="store.overlayMasterVisible"
              :aria-label="store.overlayMasterVisible ? '隐藏叠加显示' : '恢复叠加显示'"
              :title="store.overlayMasterVisible ? '隐藏叠加显示' : '恢复叠加显示'"
              @click="store.overlayMasterVisible = !store.overlayMasterVisible">
        <AppIcon :name="store.overlayMasterVisible ? 'eye' : 'eye-closed'" :size="16" />
      </button>
      <div class="ft-layers" @keydown.esc.stop="layersOpen = false" @focusout="(event) => { if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node)) layersOpen = false; }">
        <button type="button" class="ft-btn ft-layer-button" data-e2e="ft-layers"
          aria-label="图层显示" :aria-expanded="layersOpen" aria-controls="viewer-layer-menu"
          title="图层显示" @click="layersOpen = !layersOpen">
          <AppIcon name="layers" :size="16" />
        </button>
        <LayerDisplayMenu v-if="layersOpen" id="viewer-layer-menu" class="ft-layer-menu" />
      </div>
    </div>
  </div>
  <SceneLibrarySandbox v-if="libraryBatch" :records="libraryBatch" @close="libraryBatch = null" />
</template>

<style scoped>
/* 顶栏贴住侧栏上沿：负边距抵消 aside 的 10px 内距；滚起来时由这层 chrome 底色
   挡住卡片。胶囊自己再靠白底 + 三层阴影浮起来，所以这层不再画分隔线。 */
.file-tools {
  position: sticky;
  top: 0;
  /* 高于场景聚焦遮罩（.spot-anchor = 10）：工具条永远清晰，遮罩从它下面起铺。
     两边的 z-index 都在 .sidebar 的 isolation 里比较，不外溢。 */
  z-index: 30;
  display: flex;
  justify-content: center;
  margin: -10px -10px 8px;
  padding: 8px 10px;
  background: var(--chrome);
}
/* 三层阴影：近处细而清（1px）、中层过渡（4px）、远处更淡更大（12px）。 */
.ft-pill {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  align-items: center;
  gap: 4px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  box-shadow:
    0 1px 2px rgba(0, 0, 0, 0.04),
    0 4px 12px rgba(0, 0, 0, 0.06),
    0 12px 32px rgba(0, 0, 0, 0.08);
}
.ft-btn {
  width: 26px;
  height: 26px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 50%;                 /* 胶囊内用正圆回应外层的全圆角 */
  background: transparent;
  cursor: pointer;
  /* 图标是黑色素材：<img> 里的 currentColor 取不到按钮的 color，所以状态只靠
     底色与描边表达，别再给 color 写令牌。 */
  transition: background var(--motion-hover) var(--ease-standard),
              border-color var(--motion-hover) var(--ease-standard);
}
/* AppIcon 自带 width/height:auto，会盖掉 size 属性（24 视图的旧素材因此不缩），
   这里把顶栏图标一律钉成 16px。 */
.ft-btn :deep(.app-icon) {
  width: 16px;
  height: 16px;
}
.ft-btn:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: var(--accent-1);
}
.ft-btn:focus-visible {
  outline: 2px solid var(--accent-3);
  outline-offset: 1px;
}
/* 多选开着：这颗键保持按下态，一眼知道卡片为什么点了不换图。 */
.ft-btn.on {
  background: var(--accent-soft);
  border-color: var(--accent-1);
}
.ft-btn:disabled { opacity: .4; cursor: default; }
@media (prefers-reduced-motion: no-preference) {
  .ft-refresh[aria-busy="true"] :deep(.app-icon) { animation: ft-rotate .9s linear infinite; }
  @keyframes ft-rotate { to { transform: rotate(360deg); } }
}
.ft-separator{flex:none;width:1px;height:16px;margin:0 3px;background:var(--line,#d8e4df)}
.ft-btn.ft-annotations{width:32px;height:32px;flex:none;background:var(--surface-2);transition:background-color 150ms,border-color 150ms}
.ft-btn.ft-annotations.annotations-visible{background:var(--tb-active-bg);border-color:var(--tb-active-border)}
.ft-btn.ft-annotations:hover{background:var(--tb-hover);border-color:var(--tb-border)}
.ft-btn.ft-annotations.annotations-visible:hover{background:color-mix(in srgb, var(--tb-active-bg), var(--tb-active-border) 20%);border-color:var(--tb-active-border)}
.ft-layers{position:relative;flex:none}
.ft-layer-button{width:32px;height:32px}
.ft-layer-menu{position:absolute;right:0;top:calc(100% + 8px)}
</style>
