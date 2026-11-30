<script setup lang="ts">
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
import { onMounted, onUnmounted, ref, watch } from 'vue';
import { useDiffStore } from '../stores/diff';
import { agentRepairSettings } from '../lib/agentRepairSettings';
import { useQcListStore } from '../stores/qclist';
import { useViewerStore } from '../stores/viewer';
import {
  clearDeveloperMode, isDeveloperMode, verifyDeveloperPassword,
} from '../lib/developerMode';
import { isStreamingEnabled, setStreamingEnabled } from '../lib/streaming';
import { SPOTLIGHT_MODE_OPTIONS } from '../lib/spotlight.js';
import { VIEWER_BACKGROUNDS } from '../lib/viewerBackground';
import { heatPalette } from '../lib/heatPalette';
import { PREVIEW_TRUE_MAX_EDGE } from '../lib/previewLevel';
import type { RepairCompensationKey } from '../lib/api';
import ImagePickerDialog from './ImagePickerDialog.vue';

const store = useViewerStore();
const diff = useDiffStore();
const qc = useQcListStore();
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
const spotlightOptions = SPOTLIGHT_MODE_OPTIONS;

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

/** 上限保存失败时把选择框拨回服务端的值，避免界面显示一个没生效的数字。 */
async function changePreviewMaxEdge(event: Event) {
  const select = event.target as HTMLSelectElement;
  await store.setPreviewMaxEdge(Number(select.value));
  select.value = String(store.previewMaxEdge);
}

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
onMounted(() => window.addEventListener('keydown', onKey));
onUnmounted(() => window.removeEventListener('keydown', onKey));
</script>

<template>
  <template v-if="store.settingsOpen">
    <!-- 透明捕手：点浮层之外的任何地方即关（比只认「关」按钮省事，也不遮住画面） -->
    <div class="set-catch" @click="store.setSettingsOpen(false)"></div>
    <div class="set-panel" data-e2e="set-panel" role="dialog" aria-label="设置">
      <div class="set-row">
        <label class="set-line" for="heat-palette">差异热力图配色</label>
        <select id="heat-palette" v-model="heatPalette" class="set-sw">
          <option value="classic">黑紫 → 紫红 → 橙 → 浅黄（默认）</option>
          <option value="spectrum">蓝 → 青 → 黄 → 橙 → 红</option>
        </select>
        <span class="set-line">三种算法共用，本机记住选择</span>
      </div>
      <div class="set-row">
        <button type="button" class="set-sw" :class="{ on: diff.autoDrawApproval }"
          role="switch" aria-label="自动绘制审批" :aria-checked="diff.autoDrawApproval" data-e2e="set-auto-draw-approval"
          @click="diff.setAutoDrawApproval(!diff.autoDrawApproval)">
          自动绘制审批 · {{ diff.autoDrawApproval ? '是' : '否' }}
        </button>
        <div class="set-note">默认选「否」，符合条件的区域直接加入掩码。选「是」后逐区审批。本机记住选择。</div>
      </div>
      <div class="set-row">
        <button type="button" class="set-sw" :class="{ on: store.mssWaterEntryEnabled }"
          role="switch" aria-label="显示 MSS 水体入口" :aria-checked="store.mssWaterEntryEnabled"
          data-e2e="set-mss-water-entry" @click="store.setMssWaterEntryEnabled(!store.mssWaterEntryEnabled)">
          显示 MSS 水体入口 · {{ store.mssWaterEntryEnabled ? '开' : '关' }}
        </button>
        <div class="set-note">开启后在支持 MSS 水体分析的影像中显示入口，本机浏览器记住选择。</div>
      </div>
      <div class="set-row">
        <button type="button" class="set-sw" :class="{ on: agentRepairSettings.require_mss_land }"
          role="switch" aria-label="MSS 可信陆地校验" :aria-checked="agentRepairSettings.require_mss_land"
          data-e2e="set-mss-land-check" @click="agentRepairSettings.require_mss_land = !agentRepairSettings.require_mss_land">
          MSS 可信陆地校验 · {{ agentRepairSettings.require_mss_land ? '开' : '关' }}
        </button>
        <div class="set-note">关闭时，新建自动修复计划使用差异掩码，水面也可能纳入修复。开启时仅修复通过 MSS 校验的可信陆地。</div>
      </div>
      <div class="set-row" role="group" aria-labelledby="repair-compensation-label">
        <span id="repair-compensation-label" class="set-line">局部 SR 补偿</span>
        <div class="repair-compensation-fields">
          <label v-for="field in repairCompensationFields" :key="field.key" :for="field.id">
            {{ field.label }}
            <input :id="field.id" class="set-sw" type="number" step="1" required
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
        <button type="button" class="set-sw" :class="{ on: qc.includeOld }"
          role="switch" :aria-checked="qc.includeOld" data-e2e="set-qc-old"
          @click="qc.includeOld = !qc.includeOld">一键解析包含 old{{ qc.includeOld ? ' ? ON' : ' ? OFF' }}</button>
      </div>

      <div class="set-title">设置</div>

      <div class="set-row">
        <button type="button" class="set-clear" @click="store.openImportPreferences()">导入偏好</button>
      </div>

      <div class="set-row" data-e2e="set-image-picker">
        <span class="set-line">影像路径组件（可选）</span>
        <div class="set-note">默认使用普通文件选择。需要读取真实路径、优先直读盘阵时，可手动下载安装组件。</div>
        <a class="set-clear" :href="pickerInstaller" download="SrExplorer-Setup.zip">下载／升级 Windows 组件</a>
        <button type="button" class="set-clear" @click="store.setSettingsOpen(false); imagePicker?.open()">使用组件选择影像…</button>
      </div>

      <div class="set-row">
        <span class="set-line">画布背景</span>
        <div class="background-options" role="group" aria-label="画布背景">
          <button v-for="option in VIEWER_BACKGROUNDS" :key="option.value" type="button"
            class="background-option" :class="{on:store.canvasBackground===option.value}"
            :aria-pressed="store.canvasBackground===option.value" :data-background-option="option.value"
            @click="store.setCanvasBackground(option.value)">
            <span class="background-swatch" :class="'swatch-'+option.value" aria-hidden="true" />
            <span>{{ option.value==='grid'?'工程网格':option.label }}<small v-if="option.value==='grid'">默认</small></span>
          </button>
        </div>
        <div class="set-note">仅改变影像周围的画布环境，选择在本机保存。</div>
      </div>

      <div class="set-row">
        <button type="button" class="set-sw" :class="{ on: store.autoSubmission }"
          role="switch" :aria-checked="store.autoSubmission" :disabled="store.srBusy" data-e2e="set-auto-submission"
          @click="store.setAutoSubmission(!store.autoSubmission)">
          自动化任务提交{{ store.autoSubmission ? ' · 开' : ' · 关' }}
        </button>
        <div class="set-note">
          默认开启：查看器点击「提交 SR」即使用默认参数提交，留在当前影像并显示任务回执；
          任务完成或失败时在右下角提醒。关闭后进入任务管理确认参数再提交。选择在本机保存。
        </div>
      </div>

      <div class="set-row">
        <label class="set-line" for="preview-memory">预览内存预算</label>
        <select id="preview-memory" class="set-sw" :value="store.previewMemoryMB"
          data-e2e="set-preview-memory"
          @change="store.setPreviewMemoryMB(Number(($event.target as HTMLSelectElement).value))">
          <option v-for="mb in store.previewMemoryOptions" :key="mb" :value="mb">
            {{ (mb / 1024) + ' GB' }}{{ mb === store.previewMemoryOptions[0] ? '（默认）' : '' }}
          </option>
        </select>
        <div class="set-note">
          超出预算时释放最久未查看的图片，再次点击会重新加载。当前显示的图片始终保留，
          因此可能超过预算。此值仅计算预览画布和像素数组，不代表浏览器总内存；选择会在本机保存。
        </div>
      </div>

      <div class="set-row">
        <label class="set-line" for="preview-max-edge">真分辨率长边</label>
        <select id="preview-max-edge" class="set-sw" :value="store.previewMaxEdge"
          data-e2e="set-preview-max-edge"
          @change="changePreviewMaxEdge">
          <option v-for="edge in store.previewMaxEdgeOptions" :key="edge" :value="edge">
            {{ edge }}{{ edge === PREVIEW_TRUE_MAX_EDGE ? '（默认）' : '' }}
          </option>
        </select>
        <div class="set-note">
          预览实际长边不超过这个值时按真实采样交付，超过才截断。调低能减少内存占用，
          1:1 档位会相应变模糊；调高更清晰但画布与解码内存也更大。32768 只放宽长边，
          整幅面积超过 16384² 时仍会按面积降采样。由服务端保存，所有机器共用同一份。
        </div>
      </div>

      <div class="set-row">
        <span class="set-line">场景聚焦遮罩</span>
        <div class="set-seg" role="radiogroup" aria-label="场景聚焦遮罩模式" data-e2e="set-spotlight">
          <button
            v-for="opt in spotlightOptions"
            :key="opt.value"
            type="button"
            class="set-seg-btn"
            :class="{ on: store.spotlightMode === opt.value }"
            role="radio"
            :aria-checked="store.spotlightMode === opt.value"
            :data-e2e="'set-spotlight-' + opt.value"
            :title="opt.hint"
            @click="store.setSpotlightMode(opt.value)"
          >{{ opt.label }}</button>
        </div>
        <div class="set-note">
          在《待修复清单》里选中一行时，左侧同一景的整组卡片保持清晰，列表其余区域
          压暗（工具条、画布与右侧面板不受影响）；再点同一行取消。切换立即生效，
          三个档位都在本机保存。
        </div>
      </div>

      <div class="set-row">
        <button
          type="button"
          class="set-sw"
          :class="{ on: streamingOn }"
          role="switch"
          :aria-checked="streamingOn"
          data-e2e="set-stream"
          @click="toggleStreaming"
        >聊天流式输出{{ streamingOn ? ' · 开' : ' · 关' }}</button>
        <div class="set-note">
          Agent 回答逐字上屏，思考过程单独折叠。关闭后等服务端整段生成完再显示；
          对已经开始的回合不生效。服务端 <code>SR_LLM_STREAM=0</code> 是总开关，
          置 0 后本项不生效。
        </div>
      </div>

      <div class="set-row">
        <button
          type="button"
          class="set-sw"
          :class="{ on: store.cmpPrefetchOn }"
          role="switch"
          :aria-checked="store.cmpPrefetchOn"
          data-e2e="set-prefetch"
          @click="store.setCmpPrefetch(!store.cmpPrefetchOn)"
        >对比模式后台预取{{ store.cmpPrefetchOn ? ' · 开' : ' · 关' }}</button>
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

      <div class="set-row set-row-developer" data-e2e="set-developer">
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
    </div>
  </template>
  <ImagePickerDialog ref="imagePicker" @browse="browseImages" />
  <input ref="fileInput" type="file" accept=".tif,.tiff,.jpg,.jpeg,.png" multiple hidden @change="pickImages" />
</template>

<style scoped>
/* 与工具栏同一套语义 token（--tb-*）：白底、灰绿细描边、10px 圆角、轻量投影。
   它不是模态：没有压暗背景，右上角一张卡片，点外面就关。 */
.set-catch {
  position: fixed;
  inset: 0;
  z-index: 99;
}
.set-panel {
  position: fixed;
  /* 品牌导航（--topbar-h 52px）+ 工具栏 48px + 8px 缝：浮层落在工具栏**下方**，
     不压住右端的「提交 SR / 设置」两键。 */
  top: calc(var(--topbar-h) + 56px);
  right: 16px;
  z-index: 100;
  display: flex;
  flex-direction: column;
  gap: 12px;
  width: 320px;
  max-height:calc(100vh - var(--topbar-h) - 80px);
  max-height:calc(100dvh - var(--topbar-h) - 80px);
  overflow-y:auto;
  padding: 14px 16px;
  background: var(--tb-surface);
  border: 1px solid var(--tb-border);
  border-radius: 10px;
  box-shadow: var(--shadow-pop);
  font-size: 12px;
  color: var(--tb-fg);
}
.set-title { color: var(--tb-fg); font-size: 14px; font-weight: 600; }
.background-options{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.background-option{display:flex;align-items:center;gap:7px;min-width:0;padding:6px;border:1px solid var(--tb-border);border-radius:7px;background:var(--tb-bg);color:var(--tb-muted);font:inherit;cursor:pointer;text-align:left}
.background-option.on{border-color:var(--tb-active-border);background:var(--tb-active-bg);color:var(--tb-active-fg)}
.background-option>span:last-child{white-space:nowrap;font-size:11px}.background-option small{margin-left:3px;font-size:8px;opacity:.7}
.background-option:focus-visible{outline:2px solid var(--tb-focus);outline-offset:2px}
.background-swatch{width:27px;height:25px;flex:none;border-radius:4px;border:1px solid #71857c26;background-color:#e7e9ea}
.swatch-grid{background-image:linear-gradient(#425b541a,#425b5400 1px),linear-gradient(90deg,#425b541a,#425b5400 1px);background-size:9px 9px}
.swatch-dots{background-image:radial-gradient(circle,#425b5429 .5px,transparent .75px);background-size:8px 8px}
.swatch-studio{background:radial-gradient(ellipse,#eff0f0,#dce0e0)}.swatch-graphite{background:#303738}

.set-row { display: flex; flex-direction: column; gap: 6px; }
.repair-compensation-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.repair-compensation-fields label { display: grid; gap: 4px; color: var(--tb-muted); }
.repair-compensation-fields input { width: 100%; min-width: 0; box-sizing: border-box; }
.set-row-cache {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

/* 开关：与 CompareBar 的 .cmp-mode 同一族（按钮 + .on，全仓没有 type=checkbox）。
   选中面取工具栏的 --tb-active-*，浮层与工具栏是同一套视觉语言。 */
.set-sw {
  align-self: flex-start;
  height: 26px;
  padding: 0 12px;
  border: 1px solid var(--tb-border);
  border-radius: var(--r-pill);
  background: var(--tb-bg);
  color: var(--tb-muted);
  font-family: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard), border-color var(--motion-hover) var(--ease-standard);
}
.set-sw:hover { color: var(--tb-active-fg); }
.set-sw.on {
  background: var(--tb-active-bg);
  border-color: var(--tb-active-border);
  color: var(--tb-active-fg);
}
/* 聚焦遮罩的三档分段控件：档位要能并排一眼比较，所以不用单按钮 toggle 那套；
   选中面沿用工具栏的 --tb-active-*，与浮层其余控件同一视觉语言。 */
.set-seg {
  display: flex;
  align-self: flex-start;
  gap: 2px;
  padding: 2px;
  border: 1px solid var(--tb-border);
  border-radius: var(--r-pill);
  background: var(--tb-bg);
}
.set-seg-btn {
  height: 24px;
  padding: 0 10px;
  border: 0;
  border-radius: var(--r-pill);
  background: transparent;
  color: var(--tb-muted);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.set-seg-btn:hover { color: var(--tb-active-fg); }
.set-seg-btn.on {
  background: var(--tb-active-bg);
  color: var(--tb-active-fg);
  box-shadow: inset 0 0 0 1px var(--tb-active-border);
}

.set-note { color: var(--tb-muted); font-size: 11px; line-height: 1.6; opacity: 0.9; }
.set-note code {
  font-family: var(--font-mono);
  font-size: 0.95em;
  background: var(--surface-2);
  border-radius: 3px;
  padding: 0 3px;
}
/* 预取结果行：与说明同字号，但**不透明度更低** —— 它是过程回执，不是说明。 */
.set-out {
  color: var(--tb-muted);
  font-size: 11px;
  line-height: 1.6;
  opacity: 0.75;
}

.set-line { color: var(--tb-muted); }
.set-num { color: var(--tb-fg); font-variant-numeric: tabular-nums; }
.set-clear {
  flex: none;
  height: 26px;
  padding: 0 12px;
  border: 1px solid var(--tb-border);
  border-radius: var(--r-pill);
  background: var(--tb-bg);
  color: var(--tb-muted);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background var(--motion-hover) var(--ease-standard), color var(--motion-hover) var(--ease-standard);
}
.set-clear:hover:not(:disabled) { color: var(--tb-active-fg); background: var(--tb-hover); }
.set-clear:disabled { opacity: 0.5; cursor: not-allowed; }
.set-row-developer { border-top: 1px solid var(--tb-divider); padding-top: 10px; }
.set-dev-form { display: flex; gap: 7px; align-items: center; }
.set-dev-input { flex: 1; min-width: 0; height: 28px; padding: 0 9px; border: 1px solid var(--tb-border); border-radius: 8px; background: var(--tb-bg); color: var(--tb-fg); font: inherit; font-size: 12px; }
.set-dev-input:focus { border-color: var(--tb-focus); outline: none; }
.set-dev-status { color: var(--ok); font-size: 11px; line-height: 1.5; }
.set-dev-error { color: var(--err); font-size: 11px; }
</style>
