<script setup lang="ts">
/**
 * ViewerPage.vue — 查看器页（阶段3 组件化 + 阶段6 右侧上下文侧舱 ContextPanel）
 * ------------------------------------------------------------------
 * 组合各组件，onMounted 挂 window.__viewer E2E 钩子。
 * 交互/掩码/导出状态全部在 stores/viewer.ts；TifCanvas 内部是双画布，其 slot 承载
 * 浮动面板（DrawPanel）与遮罩/toast/error（DecodeOverlay）。
 * 布局行 = [FileList(sidebar+side-toggle)] [TifCanvas stage] [ContextPanel(ctx-toggle+rail)]，
 * 右侧 rail 镜像左栏收起布局，默认收起且宽度持久化在 ContextPanel 内（见其组件注释）。
 *
 * 盘阵条目打开入口**不在本页**：统一走「场景库」页，或把本地 tif/jpg 拖进画布按
 * 文件名反推关联（见 stores/viewer.tryLinkScenes）。此前工具栏下方那条横贯整页的
 * 「盘阵场景」路径栏已移除（使用频率低、视觉冗余）。
 */
import { onMounted, onUnmounted, provide, ref } from 'vue';
import Lenis from 'lenis';
import { installButtonPress } from '../lib/buttonPress';
import { mountE2EHooks } from '../viewer/e2eHooks';
import EvidenceComparisonBridge from '../components/EvidenceComparisonBridge.vue';
import Toolbar from '../components/Toolbar.vue';
import ClickCompare from '../components/ClickCompare.vue';
import FileList from '../components/FileList.vue';
import TifCanvas from '../components/TifCanvas.vue';
import ViewerEmptyState from '../components/ViewerEmptyState.vue';
import DrawPanel from '../components/DrawPanel.vue';
import CompareOverlay from '../components/CompareOverlay.vue';
import FlickerControls from '../components/FlickerControls.vue';
import BatchDetectionOverlay from '../components/BatchDetectionOverlay.vue';
import MssWaterOverlay from '../components/MssWaterOverlay.vue';
import RepairLandOverlay from '../components/RepairLandOverlay.vue';
import BatchRepairPlayback from '../components/BatchRepairPlayback.vue';
import BatchQualityOverlay from '../components/BatchQualityOverlay.vue';
import BatchMaskReviewOverlay from '../components/BatchMaskReviewOverlay.vue';
import DiffComparisonViews from '../components/DiffComparisonViews.vue';
import DecodeOverlay from '../components/DecodeOverlay.vue';
import ContextPanel from '../components/ContextPanel.vue';
import NoticeModal from '../components/NoticeModal.vue';
import SettingsPanel from '../components/SettingsPanel.vue';
import StatusBar from '../components/StatusBar.vue';
import { useViewerStore } from '../stores/viewer.js';
import { useDiffStore } from '../stores/diff';
import { useBatchMaskReviewStore } from '../stores/batchMaskReview';
import { sidebarMotionCount } from '../composables/useSidebarMotion';

const viewer = useViewerStore();
provide(sidebarMotionCount, ref(0));
const pageRoot = ref<HTMLElement | null>(null);
const contextPanel = ref<InstanceType<typeof ContextPanel> | null>(null);
let disposePress: (() => void) | undefined;
let wheelScroll: Lenis | undefined;
onMounted(() => { if (pageRoot.value) disposePress = installButtonPress(pageRoot.value); });
onUnmounted(() => disposePress?.());
const diff = useDiffStore();
const maskReview = useBatchMaskReviewStore();

// 页面切到后台就停表：交替对比是「人看着比细节」的工具，后台继续翻面既没意义，
// 也会在回到前台时落在任意一帧。store 每拍也会自查 document.hidden，这里是立即版。
function onVisibility() {
  if (document.hidden) viewer.flickerPause();
  else void viewer.loadPlatformSettings(true);   // 回前台：跟上别的机器改过的全局设置
}

/** 平台级设置（真分辨率长边上限）由服务端保存，进入查看器先同步一次；
 *  窗口回焦 / 回到前台再拉一遍。只在查看器页做，别让聊天页也建一份查看器状态。 */
function syncPlatformSettings() {
  if (document.visibilityState === 'visible') void viewer.loadPlatformSettings(true);
}

onMounted(() => {
  // The Viewer owns this instance, including dialogs teleported to the document body.
  // Keep the app's full-height layout and let Lenis find the actual scrollable panes.
  wheelScroll = new Lenis({
    allowNestedScroll: 'smooth',
    autoRaf: true,
    autoResize: false,
    naiveDimensions: true,
    lerp: 0.2,
    virtualScroll: ({ event }) => !event.defaultPrevented,
    prevent: node => node.matches('input, select, textarea, [contenteditable]:not([contenteditable="false"])'),
  });
  mountE2EHooks();      // window.__viewer（浏览器回归 + 真机验收）
  void viewer.loadPlatformSettings();
  void viewer.restoreWorkspace();
  document.addEventListener('visibilitychange', onVisibility);
  window.addEventListener('focus', syncPlatformSettings);
});

onUnmounted(() => {
  wheelScroll?.destroy();
  document.removeEventListener('visibilitychange', onVisibility);
  window.removeEventListener('focus', syncPlatformSettings);
  viewer.flickerStop();            // 组件卸载 / 换页：不留计时器
  viewer.hideModal();              // 模态提示是全局单例，不关会跟着到别的页面
});
</script>

<template>
  <div ref="pageRoot" class="viewer-page">
    <EvidenceComparisonBridge />
    <Toolbar @show-diff-candidates="contextPanel?.showDiffCandidates($event)" />
    <div class="viewer-body">
      <FileList />
      <TifCanvas>
        <ViewerEmptyState />
        <DrawPanel />
        <CompareOverlay />
        <ClickCompare v-if="viewer.compareMode === 'click' && !viewer.fineTuneCompareSources" />
        <FlickerControls />
        <BatchDetectionOverlay v-if="!maskReview.active" />
        <RepairLandOverlay v-if="!maskReview.active && !diff.comparisonView && viewer.repairLandTarget" />
        <MssWaterOverlay v-else-if="viewer.mssWaterEntryEnabled && !maskReview.active && !diff.comparisonView" />
        <BatchRepairPlayback />
        <BatchQualityOverlay />
        <BatchMaskReviewOverlay />
        <DecodeOverlay />
        <DiffComparisonViews v-if="diff.comparisonView && diff.comparison" />
      </TifCanvas>
      <ContextPanel ref="contextPanel" />
    </div>
    <StatusBar />
    <!-- 挂在页面根（不在 TifCanvas 的 slot 里）：.stage 的 transform 祖先会困住 fixed -->
    <NoticeModal />
    <SettingsPanel />
  </div>
</template>

<style scoped>
/* flush 路由贴边填满：页面底与顶层 chrome 同为浅莫兰迪；画布井位由 .stage 保持中性（不铺绿，利于调色判读） */
.viewer-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--chrome);
  overflow: hidden;
}

.viewer-body {
  --viewer-sidebar-width: min(400px, max(0px, (100vw - 104px) / 2));
  display: flex;
  flex: 1;
  min-height: 0;
}
</style>
