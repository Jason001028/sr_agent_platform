<script setup lang="ts">
import { SR_WEIGHTS } from '../lib/srWeights';
/**
 * SettingsPanel.vue — 右上角设置浮层
 * ------------------------------------------------------------------
 * 目前几块：聊天流式输出（本机偏好，默认开）、对比模式后台预取（默认关）、
 * 本地预览缓存行 + 清空按钮，以及开发者模式验证。
 *
 * 挂在**页面根**（ViewerPage.vue 里 `<NoticeModal />` 旁边），不要塞进工具栏 ——
 * `.toolbar` 是 `position: static`，fixed 浮层挂它里面会以初始包含块为参照，
 * 位置看着对、滚动起来就飘。同理也不放进 `.stage`（里面有 transform 祖先）。
 *
 * 关法三种：再点一次工具栏那颗按钮、点浮层外的任意处（透明捕手）、Esc。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { useDiffStore } from '../stores/diff';
import { repairSurfaceScope } from '../lib/agentRepairSettings';
import { useQcListStore } from '../stores/qclist';
import { useChatStore } from '../stores/chat';
import { useViewerStore } from '../stores/viewer';
import {
  clearDeveloperMode, isDeveloperMode, verifyDeveloperPassword,
} from '../lib/developerMode';
import { isStreamingEnabled, setStreamingEnabled } from '../lib/streaming';
import { SPOTLIGHT_MODE_OPTIONS } from '../lib/spotlight.js';
import { VIEWER_BACKGROUNDS } from '../lib/viewerBackground';
import { setUiTheme, uiTheme, uiThemeOptions } from '../lib/uiTheme';
import { readTabState, writeTabState } from '../lib/tabState';
import { heatPalette } from '../lib/heatPalette';
import { HEAT_GRADIENT, SMART_HEAT_GRADIENT } from '../lib/diffRender';
import { PREVIEW_TRUE_MAX_EDGE } from '../lib/previewLevel';
import type { RepairCompensationKey } from '../lib/api';
import ImagePickerDialog from './ImagePickerDialog.vue';
import AppIcon from './AppIcon.vue';
import LayerSwitch from './LayerSwitch.vue';
import SettingsOptionSlider from './SettingsOptionSlider.vue';
import DemoRecorder from './DemoRecorder.vue';
import TilePerformance from './TilePerformance.vue';

const store = useViewerStore();
const diff = useDiffStore();
const qc = useQcListStore();
const settingsPanel = ref<HTMLElement | null>(null);
const reopenAfterThemeKey = 'sr.ui-theme.reopen-settings';
const imagePicker = ref<InstanceType<typeof ImagePickerDialog> | null>(null);
const fileInput = ref<HTMLInputElement | null>(null);
const pickerInstaller = `${import.meta.env.BASE_URL}client-explorer/SrExplorer-Setup.zip`;
function browseImages() {
  store.setSettingsOpen(false);
  fileInput.value?.click();
}
function pickImages(event: Event) {
  const input = event.target as HTMLInputElement;
  if (input.files) store.addFiles(input.files);
  input.value = '';
}

/** 聚焦遮罩三档（顺序与文案由 lib/spotlight.ts 统一给，设置与组件不各写一份）。 */
const spotlightOptions = SPOTLIGHT_MODE_OPTIONS.map(option => ({
  ...option, testId: 'set-spotlight-' + option.value,
}));
const heatOptions = [
  { value: 'classic', label: '黑紫 → 浅黄', hint: '黑紫 → 紫红 → 橙 → 浅黄（默认）', default: true },
  { value: 'spectrum', label: '蓝 → 红', hint: '蓝 → 青 → 黄 → 橙 → 红' },
] as const;
const backgroundOptions = VIEWER_BACKGROUNDS.map(option => ({
  value: option.value, label: option.label.replace('（默认）', ''), default: option.value === 'grid',
}));
const memoryOptions = computed(() => store.previewMemoryOptions.map((value, index) => ({
  value, label: (value / 1024) + ' GB', default: index === 0,
})));
const edgeOptions = computed(() => store.previewMaxEdgeOptions.map(value => ({
  value, label: String(value), default: value === PREVIEW_TRUE_MAX_EDGE,
})));
const savingPreviewEdge = ref(false);

function changeUiTheme(value: typeof uiTheme.value) {
  if (!setUiTheme(value)) return;
  const chat = useChatStore();
  const draft = document.querySelector<HTMLTextAreaElement>('.at-input')?.value;
  if (store.recs.length || store.busy || store.imageLoad.active || store.srBusy || qc.loaded
      || chat.sending || chat.recovery?.running || chat.recovery?.waiting || chat.recovery?.checking
      || chat.pendingImages.length || draft) return;
  writeTabState(reopenAfterThemeKey, true);
  if (readTabState<boolean>(reopenAfterThemeKey)) window.location.reload();
}

async function changePreviewMaxEdge(value: number) {
  if (savingPreviewEdge.value || store.previewMaxEdge === value) return;
  savingPreviewEdge.value = true;
  try {
    await store.setPreviewMaxEdge(value);
  } finally {
    savingPreviewEdge.value = false;
  }
}

/** 缓存的展示值。**跟着缓存的内容走**（打开浮层时读一次，之后每逢内容变化再读一次，
    见 store 的 previewCacheRev）—— 改这份缓存的按钮（预取开关）就在这一行上面，
    只读打开时那一次快照，用户点完开关盯着这行数字看，数字永远停在之前的值。 */
const cache = ref({ count: 0, bytes: 0, maxBytes: 0 });
const cacheText = ref('0 项 / 0.0 MB');
const developerPassword = ref('');
const developerError = ref('');
const developerVerified = ref(isDeveloperMode());
/** 聊天流式输出（本机浏览器偏好，下一回合生效）。 */
const streamingOn = ref(isStreamingEnabled());

function toggleStreaming() {
  streamingOn.value = !streamingOn.value;
  setStreamingEnabled(streamingOn.value);
}

function refreshCache() {
  cache.value = store.previewCacheStats();
  cacheText.value = cache.value.count + ' 项 / '
    + (cache.value.bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

watch([() => store.settingsOpen, () => store.previewCacheRev],
  ([open]) => {
    if (!open) return;
    refreshCache();
    // 平台设置由服务端保存，别的机器可能刚改过；打开面板时强制拉一次。
    void store.loadPlatformSettings(true);
  });

const repairCompensationFields = [
  { key: 'repair_brightness_dn', id: 'repair-brightness-dn', label: '亮度（DN）' },
  { key: 'repair_sharpness_pct', id: 'repair-sharpness-pct', label: '锐化（%）' },
  { key: 'repair_contrast_pct', id: 'repair-contrast-pct', label: '对比度（%）' },
] as const;

async function changeRepairCompensation(key: RepairCompensationKey, event: Event) {
  const input = event.target as HTMLInputElement;
  if (!input.checkValidity()) input.reportValidity();
  else await store.setRepairCompensation(key, input.valueAsNumber);
  input.value = String(store.repairCompensation[key]);
}

function clearCache() {
  store.clearPreviewCache();
  refreshCache();
}

function verifyDeveloperMode() {
  developerError.value = '';
  if (!verifyDeveloperPassword(developerPassword.value)) {
    developerError.value = '密码错误';
    return;
  }
  developerPassword.value = '';
  developerVerified.value = true;
}

function revokeDeveloperMode() {
  clearDeveloperMode();
  developerVerified.value = false;
}

function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape' && store.settingsOpen) store.setSettingsOpen(false);
}
const panelTop = ref<number>();
function positionPanel() {
  const button = document.querySelector<HTMLElement>('[data-e2e="set-open"]');
  if (!button) return;
  // A wrapped toolbar can otherwise leave only a few rows of settings visible.
  const anchor = button.getBoundingClientRect().bottom + 8;
  panelTop.value = anchor > window.innerHeight / 3 ? Math.max(12, window.innerHeight - 640) : anchor;
}
watch(() => store.settingsOpen, open => { if (open) positionPanel(); }, { flush: 'post' });
onMounted(() => {
  window.addEventListener('keydown', onKey);
  window.addEventListener('resize', positionPanel);
  if (readTabState<boolean>(reopenAfterThemeKey)) {
    writeTabState(reopenAfterThemeKey, null);
    store.setSettingsOpen(true);
    void nextTick(() => {
      settingsPanel.value?.querySelector<HTMLButtonElement>(
        '[data-e2e="set-ui-theme"] [aria-checked="true"]',
      )?.focus({ preventScroll: true });
    });
  }
});
onUnmounted(() => {
  window.removeEventListener('keydown', onKey);
  window.removeEventListener('resize', positionPanel);
});
</script>

<template>
  <template v-if="store.settingsOpen">
    <!-- 透明捕手：点浮层之外的任何地方即关（比只认「关」按钮省事，也不遮住画面） -->
    <div class="set-catch" @click="store.setSettingsOpen(false)"></div>
    <div ref="settingsPanel" class="set-panel" data-e2e="set-panel" role="dialog" aria-labelledby="set-title"
      :style="{ '--settings-top': panelTop === undefined ? undefined : panelTop + 'px' }">
      <header class="set-header">
        <span class="set-heading-icon"><AppIcon name="settings" :size="16" /></span>
        <h2 id="set-title">设置</h2>
        <button type="button" class="set-close" aria-label="关闭设置" @click="store.setSettingsOpen(false)">×</button>
      </header>
      <div class="set-body">
        <section class="set-section" aria-labelledby="set-appearance-title">
          <h3 id="set-appearance-title">界面配色</h3>
          <SettingsOptionSlider :model-value="uiTheme" :options="uiThemeOptions"
            labelled-by="set-appearance-title" aria-describedby="set-appearance-note"
            data-e2e="set-ui-theme" @update:model-value="changeUiTheme">
            <template #preview="{ value }">
              <span class="theme-swatch" aria-hidden="true">
                <span v-for="color in uiThemeOptions.find(option => option.value === value)?.swatch"
                  :key="color" :style="{ backgroundColor: color }" />
              </span>
            </template>
          </SettingsOptionSlider>
          <div id="set-appearance-note" class="set-note">即时应用，本机记住选择。工作台空闲时会刷新页面并保留设置面板。</div>
        </section>
        <section class="set-section" aria-labelledby="set-analysis-title">
          <h3 id="set-analysis-title">差异分析与修复</h3>
          <div class="set-row">
            <span id="heat-palette-label" class="set-line">差异热力图配色</span>
            <SettingsOptionSlider id="heat-palette" v-model="heatPalette" :options="heatOptions" labelled-by="heat-palette-label">
              <template #preview="{ value }">
                <span class="heat-swatch" :style="{ background: value === 'classic' ? HEAT_GRADIENT : SMART_HEAT_GRADIENT }" aria-hidden="true" />
              </template>
            </SettingsOptionSlider>
            <span class="set-note">三种算法共用，本机记住选择。</span>
          </div>
          <div class="set-row">
            <button type="button" class="set-switch"
              role="switch" aria-label="自动绘制审批" :aria-checked="diff.autoDrawApproval" data-e2e="set-auto-draw-approval"
              @click="diff.setAutoDrawApproval(!diff.autoDrawApproval)">
              <span>自动绘制审批</span><LayerSwitch :selected="diff.autoDrawApproval" />
            </button>
            <div class="set-note">默认选「否」，符合条件的区域直接加入掩码。选「是」后逐区审批。本机记住选择。</div>
          </div>
          <div class="set-row">
            <button type="button" class="set-switch"
              role="switch" aria-label="显示 MSS 水体入口" :aria-checked="store.mssWaterEntryEnabled"
              data-e2e="set-mss-water-entry" @click="store.setMssWaterEntryEnabled(!store.mssWaterEntryEnabled)">
              <span>显示 MSS 水体入口</span><LayerSwitch :selected="store.mssWaterEntryEnabled" />
            </button>
            <div class="set-note">开启后在支持 MSS 水体分析的影像中显示入口，本机浏览器记住选择。</div>
          </div>
          <div class="set-row">
            <button type="button" class="set-switch"
              role="switch" aria-label="MSS 可信陆地校验" :aria-checked="repairSurfaceScope === 'land'"
              data-e2e="set-mss-land-check" @click="repairSurfaceScope = repairSurfaceScope === 'land' ? 'both' : 'land'">
              <span>MSS 可信陆地校验</span><LayerSwitch :selected="repairSurfaceScope === 'land'" />
            </button>
            <div class="set-note">开启后，Viewer 自动绘制只选通过 MSS 校验的陆地，排除水体、岸线保护区和不确定区。Agent 自动修复默认水陆都修，不受此开关影响。</div>
          </div>
          <div class="set-row" role="group" aria-labelledby="repair-compensation-label">
            <span id="repair-compensation-label" class="set-line">局部 SR 补偿</span>
            <div class="repair-compensation-fields">
              <label v-for="field in repairCompensationFields" :key="field.key" :for="field.id">
                {{ field.label }}
                <input :id="field.id" class="set-number" type="number" step="1" required
                  :min="store.repairCompensationBounds[field.key]?.min" :max="store.repairCompensationBounds[field.key]?.max"
                  :value="store.repairCompensation[field.key]"
                  :disabled="!store.repairCompensationBounds[field.key] || store.repairCompensationSaving"
                  aria-describedby="repair-compensation-note" @change="changeRepairCompensation(field.key, $event)"
                  @keydown.enter.prevent="($event.target as HTMLInputElement).blur()">
              </label>
            </div>
            <div id="repair-compensation-note" class="set-note">仅作用于新提交作业的修复区域。0 表示关闭对应补偿。亮度和对比度可调高或调低。</div>
          </div>
          <div class="set-row">
            <button type="button" class="set-switch"
              role="switch" :aria-checked="qc.includeOld" data-e2e="set-qc-old"
              @click="qc.includeOld = !qc.includeOld">
              <span>一键解析包含 old</span><LayerSwitch :selected="qc.includeOld" />
            </button>
          </div>
          <div class="set-row">
            <button type="button" class="set-switch"
              role="switch" :aria-checked="store.autoSubmission" :disabled="store.srBusy" data-e2e="set-auto-submission"
              @click="store.setAutoSubmission(!store.autoSubmission)">
              <span>自动化任务提交</span><LayerSwitch :selected="store.autoSubmission" />
            </button>
            <div class="set-note">
              默认开启：查看器点击「提交 SR」即使用下方权重提交，留在当前影像并显示任务回执；
              任务完成或失败时在右下角提醒。关闭后可在任务管理确认参数，或选择 GF 全局超分本地测试。选择在本机保存。
            </div>
          </div>
          <label v-if="store.autoSubmission">
            <input type="checkbox" v-model="store.dnSweep" :disabled="store.srBusy" />
            提交 SR 时运行五档 DN 回填试验
          </label>
          <label v-if="store.autoSubmission && store.dnSweep" class="set-row">已有结果目录（服务器）
            <input v-model.trim="store.dnOutput" placeholder="/DiskArray/…" />
            <span class="set-note">使用下方权重独立回填五次，保存 5 张 TIF、总览和逐地块剖面图，原图不变。刷新后关闭。</span>
          </label>
          <label v-else>
            <input type="checkbox" v-model="store.singleSrUInt16" :disabled="store.srBusy" />
            单次 SR 方案 C · 按 16 位归一化（65535）
          </label>
          <label class="set-row">单次 SR 预训练权重
            <select v-model="store.singleSrModel" :disabled="store.srBusy">
              <option value="">跟随服务端默认配置</option>
              <option v-for="weight in SR_WEIGHTS" :key="weight">{{ weight }}</option>
            </select>
            <span class="set-note">刷新页面后恢复服务端默认配置，不影响批量修复和本地测试。</span>
          </label>
        </section>
        <section class="set-section" aria-labelledby="set-demo-title">
          <h3 id="set-demo-title">演示与素材</h3>
          <div id="demo-settings"></div>
          <button type="button" class="set-switch" role="switch" :aria-checked="store.loadingGif"
            @click="store.loadingGif = !store.loadingGif">
            加载策略 GIF 导出
            <LayerSwitch :selected="store.loadingGif" />
          </button>
          <template v-if="store.loadingGif">
            <div class="set-note">条带采样与全局降采样跟随预览请求档位<span v-if="store.gifDiv">（当前每边 ÷{{ store.gifDiv }}）</span>，底图受平台限制，最长边 8192 像素、最多 3200 万像素。</div>
            <label class="set-row">放大中心 · 横向（距左边） {{ store.gifX }}%
              <input type="range" min="0" max="100" step="1" v-model.number="store.gifX" />
            </label>
            <label class="set-row">放大中心 · 纵向（距顶部） {{ store.gifY }}%
              <input type="range" min="0" max="100" step="1" v-model.number="store.gifY" />
            </label>
            <div class="set-note">位置保存在本机。停止调整后自动更新当前生产影像的三张放大图。靠近边缘时，取景框会向内移动以保留完整画面。</div>
          </template>
          <div v-if="store.loadingGif" class="set-note">加载组按后台读取和成像耗时播放，完成后停留 2 秒，不包含网络和浏览器显示时间。放大组保留 6 秒演示。同目录切换影像会更新这组文件。</div>
        </section>
        <section class="set-section" aria-labelledby="set-files-title">
          <h3 id="set-files-title">影像导入</h3>

          <div class="set-row">
            <button type="button" class="set-clear" @click="store.openImportPreferences()">导入偏好</button>
          </div>

          <div class="set-row" data-e2e="set-image-picker">
            <span class="set-line">影像路径组件（可选）</span>
            <div class="set-note">默认使用普通文件选择。需要读取真实路径、优先直读盘阵时，可手动下载安装组件。</div>
            <div class="set-actions">
              <a class="set-clear" :href="pickerInstaller" download="SrExplorer-Setup.zip">下载／升级 Windows 组件</a>
              <button type="button" class="set-clear" @click="store.setSettingsOpen(false); imagePicker?.open()">使用组件选择影像…</button>
            </div>
          </div>

        </section>
        <section class="set-section" aria-labelledby="set-viewer-title">
          <h3 id="set-viewer-title">查看器与预览</h3>
          <div class="set-row">
            <span id="canvas-background-label" class="set-line">画布背景</span>
            <SettingsOptionSlider :model-value="store.canvasBackground" :options="backgroundOptions"
              labelled-by="canvas-background-label" data-e2e="set-canvas-background" @update:model-value="store.setCanvasBackground">
              <template #preview="{ value }">
                <span class="background-swatch" :class="'swatch-' + value" aria-hidden="true" />
              </template>
            </SettingsOptionSlider>
            <div class="set-note">仅改变影像周围的画布环境，选择在本机保存。</div>
          </div>

          <div class="set-row">
            <span id="preview-memory-label" class="set-line">预览内存预算</span>
            <SettingsOptionSlider id="preview-memory" :model-value="store.previewMemoryMB" :options="memoryOptions"
              labelled-by="preview-memory-label" data-e2e="set-preview-memory" @update:model-value="store.setPreviewMemoryMB" />
            <div class="set-note">
              超出预算时释放最久未查看的图片，再次点击会重新加载。当前显示的图片始终保留，
              因此可能超过预算。此值仅计算预览画布和像素数组，不代表浏览器总内存；选择会在本机保存。
            </div>
          </div>

          <div class="set-row">
            <span id="preview-max-edge-label" class="set-line">真分辨率长边</span>
            <SettingsOptionSlider id="preview-max-edge" :model-value="store.previewMaxEdge" :options="edgeOptions"
              labelled-by="preview-max-edge-label" data-e2e="set-preview-max-edge" :aria-busy="savingPreviewEdge"
              @update:model-value="changePreviewMaxEdge" />
            <div class="set-note">
              预览实际长边不超过这个值时按真实采样交付，超过才截断。调低能减少内存占用，
              1:1 档位会相应变模糊；调高更清晰但画布与解码内存也更大。32768 只放宽长边，
              整幅面积超过 16384² 时仍会按面积降采样。由服务端保存，所有机器共用同一份。
            </div>
          </div>

          <div class="set-row">
            <span id="spotlight-label" class="set-line">场景聚焦遮罩</span>
            <SettingsOptionSlider :model-value="store.spotlightMode" :options="spotlightOptions" labelled-by="spotlight-label"
              data-e2e="set-spotlight" @update:model-value="store.setSpotlightMode" />
            <div class="set-note">
              在《待修复清单》里选中一行时，左侧同一景的整组卡片保持清晰，列表其余区域
              压暗（工具条、画布与右侧面板不受影响）；再点同一行取消。切换立即生效，
              三个档位都在本机保存。
            </div>
          </div>

          <div class="set-row">
            <button
              type="button"
              class="set-switch"
              role="switch"
              :aria-checked="store.cmpPrefetchOn"
              data-e2e="set-prefetch"
              @click="store.setCmpPrefetch(!store.cmpPrefetchOn)"
            ><span>对比模式后台预取</span><LayerSwitch :selected="store.cmpPrefetchOn" /></button>
            <div class="set-note">
              进对比模式时提前把同场景另两类图的预览取到本地，切图不必现取。
              只取服务端已有现成的那份，不会触发生成预览。
            </div>
            <!-- 上一次预取干了什么。**为「缓存行停在 0 项」提供解释**：
                 第一次打开某个场景时合格项本来就是空的（另两类还没人生成过），
                 不写出来，用户分不清「没东西可预取」与「预取坏了」。 -->
            <div v-if="store.prefetchNote" class="set-out" data-e2e="set-prefetch-note">
              {{ store.prefetchNote }}
            </div>
          </div>

          <div class="set-row set-row-cache">
            <span class="set-line">
              本地预览缓存 <span class="set-num" data-e2e="set-cache-line">{{ cacheText }}</span>
            </span>
            <button
              type="button"
              class="set-clear"
              data-e2e="set-cache-clear"
              :disabled="cache.count === 0"
              title="丢掉本地留着的预览，下次打开重新取一遍"
              @click="clearCache"
            >清空</button>
          </div>
          <TilePerformance />

        </section>
        <section class="set-section" aria-labelledby="set-agent-title">
          <h3 id="set-agent-title">Agent 与开发者模式</h3>
          <div class="set-row">
            <button type="button" class="set-switch" role="switch" :aria-checked="streamingOn"
              data-e2e="set-stream" @click="toggleStreaming">
              <span>聊天流式输出</span><LayerSwitch :selected="streamingOn" />
            </button>
            <div class="set-note">
              Agent 回答逐字上屏，思考过程单独折叠。关闭后等服务端整段生成完再显示；
              对已经开始的回合不生效。服务端 <code>SR_LLM_STREAM=0</code> 是总开关，
              置 0 后本项不生效。
            </div>
          </div>
          <div class="set-row" data-e2e="set-developer">
            <span class="set-line">开发者模式</span>
            <template v-if="developerVerified">
              <div class="set-dev-status">已验证，本机可查看其他机器插件</div>
              <button type="button" class="set-clear" @click="revokeDeveloperMode">关闭</button>
            </template>
            <template v-else>
              <div class="set-dev-form">
                <input
                  v-model="developerPassword"
                  class="set-dev-input"
                  type="password"
                  autocomplete="off"
                  placeholder="输入开发者密码"
                  @keyup.enter="verifyDeveloperMode"
                />
                <button type="button" class="set-clear"
                        :disabled="!developerPassword" @click="verifyDeveloperMode">
                  验证并开启
                </button>
              </div>
              <div v-if="developerError" class="set-dev-error">{{ developerError }}</div>
            </template>
            <div class="set-note">每台机器只需验证一次，验证状态保存在当前机器浏览器中。</div>
          </div>
        </section>
      </div>
    </div>
  </template>
  <DemoRecorder />
  <ImagePickerDialog ref="imagePicker" @browse="browseImages" />
  <input ref="fileInput" type="file" accept=".tif,.tiff,.jpg,.jpeg,.png" multiple hidden @change="pickImages" />
</template>

<style scoped>
.set-catch { position: fixed; inset: 0; z-index: 99; }
.set-panel {
  --settings-top: calc(var(--topbar-h) + 56px);
  position: fixed;
  top: var(--settings-top);
  right: 12px;
  z-index: 100;
  display: flex;
  flex-direction: column;
  box-sizing: border-box;
  width: min(384px, calc(100vw - 24px));
  max-height: calc(100vh - var(--settings-top) - 12px);
  max-height: calc(100dvh - var(--settings-top) - 12px);
  overflow: hidden;
  border: 1px solid var(--tb-border);
  border-radius: 12px;
  background: var(--tb-surface);
  box-shadow: var(--shadow-pop);
  color: var(--tb-fg);
  font-size: 12px;
}
.set-header {
  display: flex;
  flex: none;
  align-items: center;
  gap: 9px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--tb-divider);
}
.set-header h2 { margin: 0; font-size: 14px; font-weight: 650; }
.set-heading-icon {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 7px;
  background: var(--tb-active-bg);
  color: var(--tb-primary);
}
.set-close {
  width: 28px;
  height: 28px;
  margin-inline-start: auto;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--tb-muted);
  font: inherit;
  font-size: 19px;
  line-height: 1;
  cursor: pointer;
}
.set-close:hover { background: var(--tb-hover); color: var(--tb-fg); }
.set-body { min-height: 0; overflow-y: auto; scrollbar-width: thin; padding: 0 14px 14px; }
.set-section { display: grid; gap: 10px; padding-top: 12px; }
.set-section + .set-section { margin-top: 14px; border-top: 1px solid var(--tb-divider); }
.set-section h3 { margin: 0; color: var(--tb-primary); font-size: 12px; font-weight: 650; }
.set-row select { max-width: 100%; padding: 6px; font: inherit; }
.set-row { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.set-line { color: var(--tb-fg); font-weight: 600; }
.set-switch {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 30px;
  padding: 2px 0;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--tb-fg);
  font: inherit;
  font-weight: 600;
  text-align: left;
  cursor: pointer;
}
.set-switch:hover:not(:disabled) { color: var(--tb-primary); }
.set-switch:disabled { opacity: .5; cursor: default; }
.set-panel :is(button, input, a):focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 2px; }
.theme-swatch {
  display: grid;
  grid-template-columns: 2fr 1fr 2fr;
  width: min(56px, 80%);
  height: 14px;
  overflow: hidden;
  border: 1px solid var(--tb-border);
  border-radius: 4px;
}
.heat-swatch { width: 84%; height: 7px; border-radius: 9px; }
.background-swatch {
  width: 38px;
  max-width: 100%;
  height: 18px;
  border: 1px solid #71857c26;
  border-radius: 4px;
  background-color: #e7e9ea;
}
.swatch-grid { background-image: linear-gradient(#425b541a,#425b5400 1px), linear-gradient(90deg,#425b541a,#425b5400 1px); background-size: 9px 9px; }
.swatch-dots { background-image: radial-gradient(circle,#425b5429 .5px,transparent .75px); background-size: 8px 8px; }
.swatch-studio { background: radial-gradient(ellipse,#eff0f0,#dce0e0); }
.swatch-graphite { background: #303738; }
.repair-compensation-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.repair-compensation-fields label { display: grid; gap: 4px; color: var(--tb-muted); }
.set-dev-input,.set-number {
  box-sizing: border-box;
  min-width: 0;
  height: 30px;
  padding: 0 8px;
  border: 1px solid var(--tb-border);
  border-radius: 6px;
  background: var(--tb-bg);
  color: var(--tb-fg);
  font: inherit;
}
.set-number { width: 100%; font-variant-numeric: tabular-nums; }
.set-number:disabled { opacity: .55; }
.set-note,.set-out { color: var(--tb-muted); font-size: 11px; line-height: 1.55; overflow-wrap: anywhere; }
.set-note code { padding: 0 3px; border-radius: 3px; background: var(--surface-2); font-family: var(--font-mono); }
.set-out { padding: 5px 8px; border-radius: 6px; background: var(--tb-active-bg); }
.set-row-cache { flex-direction: row; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
.set-row input[type=range] { accent-color: var(--tb-primary); }
.set-num { font-weight: 400; font-variant-numeric: tabular-nums; }
.set-clear {
  display: inline-flex;
  flex: none;
  align-items: center;
  align-self: flex-start;
  min-height: 28px;
  padding: 3px 9px;
  border: 1px solid var(--tb-border);
  border-radius: 6px;
  background: var(--tb-bg);
  color: var(--tb-fg);
  font: inherit;
  text-decoration: none;
  cursor: pointer;
}
.set-clear:hover:not(:disabled) { color: var(--tb-active-fg); background: var(--tb-hover); }
.set-clear:disabled { opacity: .5; cursor: default; }
.set-actions,.set-dev-form { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.set-dev-input { flex: 1; }
.set-dev-status { color: var(--ok); font-size: 11px; }
.set-dev-error { color: var(--err); font-size: 11px; }
</style>
