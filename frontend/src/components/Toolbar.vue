<script setup lang="ts">
/**
 * Toolbar.vue — 顶部工具栏（tif-viewer.html #toolbar 直译）
 * ------------------------------------------------------------------
 * 选影像（multiple，tif/tiff/jpg/jpeg）/ 拉伸下拉 / 像素定位 X/Y + 按钮 /
 * 预览下采样档位拖动条 / 绘制掩码 toggle / 保存掩码到盘阵 / 提交 SR。
 * 最小原型删去了 HTML 的「输出目录」三态按钮与「自动JPG」勾选（前端不再导出 JPG）。
 */
import { computed, ref, nextTick, onBeforeUnmount, onMounted } from 'vue';
import { useViewerStore } from '../stores/viewer';
import { useQcListStore } from '../stores/qclist';
import CoordinateInput from './CoordinateInput.vue';
import AutoTourButton from './AutoTourButton.vue';
import { useStructuredCorruption } from '../stores/structuredCorruption';
import { useDiffStore } from '../stores/diff';
import DiffLocateButton from './DiffLocateButton.vue';
import DiffContinueButton from './DiffContinueButton.vue';
import AutoDrawButton from './AutoDrawButton.vue';
import CompareBar from './CompareBar.vue';
import { isIntermediateStage } from '../lib/stage';
import HistogramStretch from './HistogramStretch.vue';
import AppIcon from './AppIcon.vue';
import AgentStatusCheckbox from './AgentStatusCheckbox.vue';
import SRSubmitFeedback from './SRSubmitFeedback.vue';
import LocalRestoreTool from './LocalRestoreTool.vue';
import ResidualBand from './ResidualBand.vue';
import FineTuneTool from './FineTuneTool.vue';
import { findProductionImages } from '../lib/viewerImport';
import { useQueueStore } from '../stores/queue';

const diffLocate = ref<InstanceType<typeof DiffLocateButton> | null>(null);
const queue = useQueueStore();
let queuePulse: Animation | undefined;

/** 消息中心「下一步」入口：打开候选清单并定位到精检 / 勾选，副作用与按钮点击一致。 */
function showRequestedCandidates(event: Event) {
  const action = (event as CustomEvent).detail;
  if (action === 'refine' || action === 'select') diffLocate.value?.showCandidates(action);
}
onMounted(() => window.addEventListener('show-diff-candidates', showRequestedCandidates));
onBeforeUnmount(() => {
  window.removeEventListener('show-diff-candidates', showRequestedCandidates);
  queuePulse?.cancel();
});
function submissionAccepted(_id: number, fresh: boolean) {
  if (!fresh || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const entry = document.querySelector<HTMLAnchorElement>('.nav-links a[href="/queue"]');
  if (!entry) return;
  const rect = entry.getBoundingClientRect();
  if (!rect.width || !rect.height || rect.bottom < 0 || rect.top >= innerHeight) return;
  queuePulse?.cancel();
  queuePulse = entry.animate([{ transform: 'scale(1)' }, { transform: 'scale(1.045)' }, { transform: 'scale(1)' }], { duration: 240, delay: 180 });
}

const store = useViewerStore();
function startBand(restore=false) {
  store.enterDraw();
  if (store.drawMode) {
    store.setDrawTool('rect');
    store.pickingBand = !restore;
    store.pickingRestore = restore;
  }
}
const corruption = useStructuredCorruption();
const compressionCandidates = computed(() => store.activeRec
  ? corruption.regionsFor(store.activeRec).map(region => region.bbox) : []);
const serialOpen = ref(false);
const serialTrigger = ref<HTMLButtonElement | null>(null);
const serialInput = ref<HTMLInputElement | null>(null);
const serialText = ref('');
const serialResult = ref<Awaited<ReturnType<typeof findProductionImages>> | null>(null);
const serialError = ref('');
const searching = ref(false);
const opening = ref(false);
let serialRequest: AbortController | undefined;
const excludedDirectories = ref(new Set<string>());
const eligibleCards = computed(() => store.serialSelection(serialResult.value?.cards ?? []));
const selectedCards = computed(() => eligibleCards.value.filter(card =>
  !excludedDirectories.value.has(card.meta.sceneDir ?? '')));
const eligibleByDirectory = computed(() => {
  const counts = new Map<string, number>();
  for (const card of eligibleCards.value) {
    const directory = card.meta.sceneDir;
    if (directory) counts.set(directory, (counts.get(directory) ?? 0) + 1);
  }
  return counts;
});
const groupCount = computed(() => new Set(selectedCards.value.map(card =>
  store.imageGroupKey(card.meta.sceneDir))).size);

function productSelected(directory: string) {
  return eligibleByDirectory.value.has(directory) && !excludedDirectories.value.has(directory);
}

function toggleSerialProduct(directory: string, event: Event) {
  if ((event.target as HTMLInputElement).checked) excludedDirectories.value.delete(directory);
  else excludedDirectories.value.add(directory);
}

function clearSerialResult() {
  serialRequest?.abort();
  serialRequest = undefined;
  searching.value = false;
  serialResult.value = null;
  excludedDirectories.value.clear();
  serialError.value = '';
}

async function closeSerial() {
  serialOpen.value = false;
  if (searching.value) clearSerialResult();
  await nextTick();
  serialTrigger.value?.focus();
}

function onSerialEscape(event: KeyboardEvent) {
  if (!serialOpen.value) return;
  event.preventDefault();
  event.stopPropagation();
  void closeSerial();
}

async function toggleSerial() {
  if (serialOpen.value) return closeSerial();
  serialOpen.value = true;
  await nextTick();
  serialInput.value?.focus();
}

async function searchSerial() {
  if (searching.value || opening.value || !serialText.value.trim()) return;
  clearSerialResult();
  const request = new AbortController();
  serialRequest = request;
  searching.value = true;
  try {
    const result = await findProductionImages(serialText.value, request.signal);
    if (!request.signal.aborted) serialResult.value = result;
  } catch (error) {
    if (!request.signal.aborted) serialError.value = '查询失败，' + (error instanceof Error ? error.message : String(error));
  } finally {
    if (serialRequest === request) {
      serialRequest = undefined;
      searching.value = false;
    }
  }
}

async function openSerial() {
  if (!groupCount.value || opening.value || store.busy) return;
  opening.value = true;
  serialError.value = '';
  try {
    if (await store.openSerialCards(selectedCards.value)) {
      if (serialOpen.value) await closeSerial();
    } else {
      serialError.value = '打开失败，请重试';
    }
  } catch (error) {
    serialError.value = '打开失败，' + (error instanceof Error ? error.message : String(error));
  } finally {
    opening.value = false;
  }
}

onBeforeUnmount(() => serialRequest?.abort());
const diff = useDiffStore();
const tourSettingsOpen = ref(false);
const qc = useQcListStore();
const maskRipples = new Map<Animation, HTMLElement>();
onBeforeUnmount(() => {
  maskRipples.forEach((element, animation) => { animation.cancel(); element.remove(); });
  maskRipples.clear();
});
function toggleMask(event: MouseEvent) {
  const button = event.currentTarget as HTMLButtonElement;
  if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches && typeof button.animate === 'function') {
    const bounds = button.getBoundingClientRect();
    const diameter = bounds.width * 2.4;
    const x = event.detail === 0 ? bounds.width / 2 : event.clientX - bounds.left;
    const y = event.detail === 0 ? bounds.height / 2 : event.clientY - bounds.top;
    const ripple = document.createElement('span');
    ripple.className = 'mask-ripple';
    ripple.setAttribute('aria-hidden', 'true');
    Object.assign(ripple.style, {width:`${diameter}px`,height:`${diameter}px`,left:`${x-diameter/2}px`,top:`${y-diameter/2}px`});
    button.append(ripple);
    const timing = getComputedStyle(button).getPropertyValue('--motion-mask-ripple').trim();
    const duration = (Number.parseFloat(timing) * (timing.endsWith('ms') ? 1 : 1000)) || 450;
    const animation = ripple.animate([{transform:'scale(0)',opacity:.28},{transform:'scale(1)',opacity:0}],
      {duration,easing:'ease-out'});
    maskRipples.set(animation,ripple);
    animation.onfinish = () => { ripple.remove(); maskRipples.delete(animation); };
  }
  store.drawMode ? store.exitDraw() : store.enterDraw();
}
const fileInput = ref<HTMLInputElement | null>(null);
/** 定位框：一个框装「X,Y」两个数（原先是 X、Y 两个框，拆开填反而要用户自己数着填）。 */
const coordinateIssue = computed(() => qc.rowForScene(store.activeRec?.sceneDir ?? store.activeRec?.lqPath));
const importedCoordinates = computed<readonly [number, number] | null>(() => {
  const it = coordinateIssue.value;
  return it && it.row !== null && it.col !== null && Number.isFinite(it.row) && Number.isFinite(it.col)
    ? [it.row, it.col] : null;
});

/** 盘阵场景激活：只用来决定 title 文案（服务端生成的直方图均衡是二次拉伸的底图，
    均衡不可逆）。**不再**禁用下拉 —— 场景图照样可在显示层换模式，
    默认起手值也同样是直方图均衡（见 lib/scene.startStretch）。
    注意判据是 route==='jpg'：反推关联**命中**的本地 TIF 也会被就地升级成
    route='jpg'（拿的是服务端生成的预览 JPG，见 stores/viewer.tryLinkScenes），
    没命中的才保持本地 route。 */
/** 「提交 SR」可用：这张图有盘阵目录（= 提交时 lq_path 的语义）。
    盘阵场景打开的有，反推关联上的本地 TIF 也**有** —— 判据从「是不是盘阵场景」
    放宽成「有没有盘阵目录」，否则本地关联那条路走通了按钮还是灰的。 */
const srReady = computed(() => !!store.activeRec?.lqPath && !intermediate.value);
/** 当前这张是不是场景里的中间产物（SR / NOSR）。中间产物也有盘阵目录，所以
    「有没有 lqPath」这一条判不出它 —— 得看环节。修复（画掩码 / 写掩码 / 提交 SR）
    一律只在**本体**上做：掩码与 SR 都建在本体影像的网格上，产物的尺寸是它的倍数，
    拿产物那张去写就会把一张产物尺寸的掩码盖到本体的掩码文件上（同样的道理见
    stores/viewer 里那三道门，这里置灰只是别让用户点了才知道）。 */
const intermediate = computed(() => isIntermediateStage(store.activeRec?.stageKind));
const roTitle = computed(() =>
  '本图像是中间产物（' + (store.activeRec?.stageLabel ?? '产物')
  + '），仅用于对比，不作修复 —— 请打开本体再修复与提交');
/** 下拉显示**当前这张图实际**的拉伸模式（store.activeStretch），不是全局那份：
    全局只决定新打开的本地图用什么起手，场景图另有起手值且各记各的。 */

function onPick(e: Event) {
  const el = e.target as HTMLInputElement;
  if (el.files) store.addFiles(el.files);
  el.value = '';   // 允许重复选同一文件（触发 change）
}

</script>

<template>
  <div class="toolbar" :class="{ 'toolbar-popover-open': tourSettingsOpen || diff.open || store.cmpStripOpen || serialOpen }">
    <div class="image-open-buttons" @keydown.esc="onSerialEscape">
      <button
        type="button"
        class="btn file-trigger"
        title="选择 TIFF 或 JPG；核对盘阵后可打开同景影像。GF07 和 KF 可同时选择生产序列号影像与同景短文件名影像"
        :disabled="store.busy"
        @click="fileInput?.click()"
      >
        <AppIcon name="image" :size="15" tint />
        选择影像…
      </button>
      <button ref="serialTrigger" class="btn serial-trigger" type="button"
        :aria-expanded="serialOpen" aria-controls="serial-search-panel" @click="toggleSerial">
        <AppIcon name="scan-text" :size="15" tint />
        按序列号
        <span class="serial-chevron" aria-hidden="true"></span>
      </button>
      <section v-if="serialOpen" id="serial-search-panel" class="serial-panel" aria-label="按序列号查找影像">
        <form @submit.prevent="searchSerial">
          <label for="production-serial">生产序列号</label>
          <div class="serial-form-row">
            <input id="production-serial" ref="serialInput" v-model="serialText" spellcheck="false"
              autocomplete="off" :readonly="opening" @input="clearSerialResult" />
            <button class="btn" type="submit" :disabled="searching || opening || !serialText.trim()">
              {{ searching ? '查找中…' : '查找' }}
            </button>
          </div>
        </form>
        <div class="serial-feedback" aria-live="polite">
          <p v-if="serialError" class="serial-error">{{ serialError }}</p>
          <p v-else-if="searching">正在查找匹配的影像…</p>
          <p v-else-if="serialResult && !serialResult.products.some(product => product.available)">未找到匹配的影像</p>
        </div>
        <template v-if="serialResult?.products.some(product => product.available)">
          <div class="serial-group">
            <strong>影像组</strong>
            <span class="serial-name" :title="serialResult.base">{{ serialResult.base }}</span>
            <ul>
              <li v-for="product in serialResult.products" :key="product.code">
                <label class="serial-product">
                  <span class="serial-checkbox">
                    <input type="checkbox" :aria-label="product.code"
                      :checked="productSelected(product.directory)"
                      :disabled="opening || !eligibleByDirectory.has(product.directory)"
                      @change="toggleSerialProduct(product.directory, $event)" />
                    <AgentStatusCheckbox :checked="productSelected(product.directory)" />
                  </span>
                  <span class="serial-product-name" :title="product.name + '\n' + eligibleCards
                    .filter(card => card.meta.sceneDir === product.directory).map(card => card.row.name).join('\n')">
                    {{ product.name.match(/L\d+(?=[_\s]+(?:PAN|MSS)$)/i)?.[0] }} {{ product.code }} · {{ product.code === 'PAN' ? '全色' : '多光谱' }}
                  </span>
                  <span v-if="!product.available">未找到</span>
                  <span v-else-if="productSelected(product.directory)" class="serial-selected">
                    将打开 {{ eligibleByDirectory.get(product.directory) }} 张
                  </span>
                  <span v-else-if="!eligibleByDirectory.has(product.directory)">关联选择未包含</span>
                  <span v-else>可用 · 未选中</span>
                </label>
              </li>
            </ul>
          </div>
          <p v-if="!eligibleCards.length">当前关联选择没有可打开的影像。</p>
          <button class="btn serial-confirm" type="button" :disabled="!groupCount || opening || store.busy"
            @click="openSerial">{{ opening ? '打开中…' : '打开 ' + groupCount + ' 组' }}</button>
        </template>
      </section>
    </div>
    <input
      ref="fileInput"
      type="file"
      accept=".tif,.tiff,.jpg,.jpeg,.png,.TIF,.TIFF,.JPG,.JPEG,.PNG"
      multiple
      style="display: none"
      @change="onPick"
    />

    <HistogramStretch />

    <CoordinateInput :scene-key="store.activeRec?.id ?? null" :coordinates="importedCoordinates"
      :scene-group="store.activeRec?.sceneDir ? store.sceneOrdinalOf(store.activeRec) : null"
      :import-revision="qc.coordinateImportRevision"
      :source-name="qc.sourceName" :batch-state="qc.bakeState"
      @locate="(x, y) => store.locatePixel(x, y)" @error="store.showErr" />

    <!-- 组间分隔：左段「打开 / 拉伸 / 定位」与中段「对比 / 预览档位」都是看图前先定的参数，
         但性质不同（对一张图动、对两张图动），用一条 1px 细线分开，不另加大面积容器。 -->
    <span class="tb-sep" aria-hidden="true"></span>

    <div class="tb-view-actions">
      <CompareBar />
      <button v-if="store.fineTuneCompareSources || (store.activeRec?.tileSource && (store.activeRec.tileSource.info.displayProfiles
        || (!store.activeRec.displayStretch && store.activeRec.paintedMode === 'equal')))"
        type="button" class="cmp-btn" data-e2e="native-zoom" title="一个原图像素对应一个 Canvas 背板像素"
        @click="store.zoomNative()"><AppIcon name="maximize" :size="15" tint />原生 1:1</button>
    </div>
    <AutoTourButton v-model:open="tourSettingsOpen" />
    <FineTuneTool compression-block :compression-candidates="compressionCandidates" />
    <button type="button" class="outbtn" data-e2e="residual-band" :class="{ on: store.pickingBand }"
      :disabled="!store.pickingBand && (!store.fineTuneTarget() || store.fineTunePublication.busy)"
      title="在 PAN 上拖框选择亮线或暗线，Esc 取消"
      @click="store.pickingBand ? store.exitDraw() : startBand()">
      <AppIcon name="waves-horizontal" tint />{{ store.pickingBand ? '拖框平滑 · Esc 取消' : '残余带平滑' }}
    </button>
    <button type="button" class="outbtn" data-e2e="local-restore" :class="{on:store.pickingRestore}"
      :disabled="!store.pickingRestore && (!store.fineTuneTarget() || store.fineTunePublication.busy)"
      title="框选需要恢复的区域，还原压缩块修复前的原始像元，并平滑处理周围边缘。"
      @click="store.pickingRestore ? store.exitDraw() : startBand(true)">
      <svg width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="1" y="1" width="18" height="18" rx="3" stroke-dasharray="4 2"/><path d="M8 5 5 8l3 3M5 8h7a3 3 0 0 1 0 6H9"/></svg>
      {{store.pickingRestore?'拖框还原 · Esc 取消':'局部还原'}}
    </button>
    <LocalRestoreTool v-if="store.restoreTarget" :target="store.restoreTarget" @close="store.restoreTarget=undefined"/>
    <ResidualBand v-if="store.bandTarget" :target="store.bandTarget" @close="store.bandTarget=undefined"/>
    <span class="tb-sep" aria-hidden="true"></span>

    <div class="tb-work-actions">
      <!-- 对比模式下**也能画**（2026-09-22 改，原来置灰）：掩码只画到活动侧那张 rec 上
           （分屏点哪半哪半就是活动侧，与掩码/云量/统计跟随活动侧同一条规则），所以不再是
           「画到哪一格不明确」。仍置灰的只有一件事：活动侧是本轮超分产物 / NOSR
           （掩码建在本体影像网格上，在产物上画，坐标写进掩码文件整片都是错的）。 -->
      <div class="tb-mask-actions">
        <FineTuneTool />
        <button
          type="button"
          class="outbtn mask-draw-button"
          :class="{ on: store.drawMode }"
          :aria-pressed="store.drawMode"
          :disabled="intermediate"
          :title="intermediate ? roTitle : ''"
          @click="toggleMask"
        >
          绘制掩码
        </button>
      </div>
      <span class="tb-diff-actions">
        <DiffLocateButton ref="diffLocate" />
        <AutoDrawButton @show-candidates="diffLocate?.showCandidates($event)" />
        <button
          type="button"
          class="outbtn"
          :disabled="store.srBusy || !store.activeRec?.lqPath || intermediate"
          :title="intermediate ? roTitle
            : store.activeRec?.lqPath
              ? '把当前掩码写到盘阵场景目录（<输入名>_mask.tif，与提交时去找的那份同源）'
              : '这张图没有盘阵目录，掩码无处可写'"
          @click="store.bakeMaskToServer()"
        >
          <AppIcon name="upload" :size="15" tint />
          {{ store.srBusy ? '写入中…' : '保存掩码到盘阵' }}
        </button>
      </span>
      <DiffContinueButton />
      <span class="tb-sep" aria-hidden="true"></span>
      <div class="tb-end-actions">
        <!-- 提交 SR：工具栏里**唯一**的实心主按钮，且只在真正可提交时才呈现这个权重
             （`srReady` 是业务判据，不是 class 判出来的）；不可提交时落到禁用样式。 -->
        <SRSubmitFeedback compact :idle-label="store.autoSubmission && store.dnSweep ? 'DN 试验' : undefined" :submit="store.submitSr" :navigate-only="!store.autoSubmission || store.dnSweep"
          :disabled="store.srBusy || !srReady" :title="intermediate ? roTitle : store.autoSubmission && store.dnSweep ? '提交五档 DN 试验，原图不变' : store.autoSubmission ? ('使用' + (store.singleSrModel || '默认参数') + (store.singleSrUInt16 ? ' · 方案 C（65535）' : '') + ' 提交 SR，任务回执将在此显示') : '带入当前场景，在任务管理选择修复或 GF 全局超分本地测试'"
          @accepted="submissionAccepted" @query="queue.list()" />

        <!-- 设置（右上角浮层）：对比模式后台预取开关 + 本地预览缓存的行与清空。
             摆在最右端而不是挤进中间那串看图控件里 —— 它是**偏好**，不是一次性动作。
             类名不用 `.btn`：qa-theme.js 用 `document.querySelector('.toolbar .btn')`
             取第一颗主按钮，别去动它。 -->
        <button
          type="button"
          class="set-btn"
          :class="{ on: store.settingsOpen }"
          data-e2e="set-open"
          title="设置：后台预取、本地预览缓存、瓦片性能"
          @click="store.setSettingsOpen(!store.settingsOpen)"
        >
          <AppIcon name="settings" :size="15" tint />
          设置
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mask-draw-button{position:relative;overflow:hidden;isolation:isolate}
.mask-draw-button :deep(.mask-ripple){position:absolute;border-radius:50%;background:currentColor;pointer-events:none}
/* ==========================================================================
   影像操作工具栏：雾白浅底 + 白底细描边控件（2026-10-23，Deep Forest × Mist White）
   --------------------------------------------------------------------------
   层级：品牌导航（--nav-bg 深松绿纯色）→ 本条（--tb-bg 雾白）→ 影像工作区。
   四种按钮视觉（token 见 style.css 的 --tb-*）：
   - Default      .btn / .outbtn / .cmp-btn / .loc-btn      白底、1px 描边、无投影；
   - Mode Active  .outbtn.on / .cmp-btn.on                  浅青绿底，持续可见（不靠 hover）；
   - Primary      .outbtn.primary:not(:disabled)            深青绿实心，只有「提交 SR」；
   - Disabled     :disabled                                 浅灰底灰绿字，不可点。
   `.btn` 仍在（首颗「选择影像」按钮 = e2e 的 `.toolbar .btn` 锚点），只是不再有独立权重。
   图标一律 `tint`（AppIcon 用遮罩按 currentColor 着色），颜色随上面四种状态走。
   ========================================================================== */
.toolbar {
  position: relative;
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  padding: 7px 16px;
  min-height: 48px;
  color: var(--tb-fg);
  background: var(--tb-bg);
  border-bottom: 1px solid var(--tb-divider);
  z-index: 5;
}
.tb-view-actions, .tb-mask-actions, .tb-diff-actions, .tb-end-actions {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 8px;
}
.tb-work-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 6px 8px;
  max-width: 100%;
  margin-inline-start: auto;
}
.tb-diff-actions { flex-wrap: wrap; justify-content: flex-end; max-width: 100%; }

/* ---- 控件共通骨架：高度 / 圆角 / 描边 / 字号 / 过渡只写这一处 ---- */
.diff-visibility{display:inline-flex;align-items:center;gap:4px;flex:none;height:32px;padding:0 7px;border:1px solid var(--tb-border);border-radius:8px;background:var(--tb-surface);color:var(--tb-fg);font:inherit;font-size:12px;cursor:pointer}
.diff-visibility[aria-pressed="true"]{color:var(--tb-primary);background:var(--tb-active-bg)}
.diff-visibility:focus-visible{outline:2px solid var(--tb-focus);outline-offset:2px}
.toolbar.toolbar-popover-open { z-index:13 }
.btn,
.outbtn,
.toolbar :deep(.corruption-trigger),
:deep(.fine-entry .outbtn),
.cmp-btn,
.set-btn,
.loc-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  gap: 6px;
  height: 32px;
  /* 10px 而不是 12px：1366 下「图像对比 · 分屏」带后缀时仍要放得下右端的设置键 */
  padding: 0 10px;
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  line-height: 1;
  white-space: nowrap;
  color: var(--tb-fg);
  background: var(--tb-surface);
  border: 1px solid var(--tb-border);
  border-radius: 8px;
  cursor: pointer;
  user-select: none;
  transition: background var(--motion-hover) var(--ease-standard),
              color var(--motion-hover) var(--ease-standard),
              border-color var(--motion-hover) var(--ease-standard);
}
.btn:hover:not(:disabled),
.outbtn:hover:not(:disabled),
.toolbar :deep(.corruption-trigger:hover:not([aria-disabled="true"])),
:deep(.fine-entry .outbtn:hover:not(:disabled)),
.cmp-btn:hover,
.loc-btn:hover {
  background: var(--tb-hover);
}
.btn:focus-visible,
.outbtn:focus-visible,
.toolbar :deep(.corruption-trigger:focus-visible),
:deep(.fine-entry .outbtn:focus-visible),
.cmp-btn:focus-visible,
.set-btn:focus-visible,
.loc-btn:focus-visible {
  outline: 2px solid var(--tb-focus);
  outline-offset: 1px;
}
.btn:disabled,
.toolbar :deep(.fine-entry .outbtn:disabled),
.outbtn:disabled {
  background: var(--tb-disabled-bg);
  color: var(--tb-disabled-fg);
  border-color: var(--tb-disabled-border);
  cursor: not-allowed;
}

/* 组间分隔：1px 细线分组，不再靠大面积色块 */
.tb-sep {
  flex: none;
  width: 1px;
  height: 20px;
  margin: 0 2px;
  background: var(--tb-divider);
}

/* ---- 拉伸下拉 ---- */
.stretch-sel {
  flex: none;
  height: 32px;
  padding: 0 10px;
  background: var(--tb-surface);
  color: var(--tb-fg);
  font-family: inherit;
  font-size: 13px;
  border: 1px solid var(--tb-border);
  border-radius: 8px;
  cursor: pointer;
  transition: background var(--motion-hover) var(--ease-standard),
              border-color var(--motion-hover) var(--ease-standard);
}
.stretch-sel:hover { background: var(--tb-hover); }
.stretch-sel:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 1px; }



.outbtn.on,
.toolbar :deep(.corruption-trigger.on),
.cmp-btn.on {
  background: var(--tb-active-bg);
  border-color: var(--tb-active-border);
  color: var(--tb-active-fg);
  font-weight: 600;
}
.outbtn.on:hover:not(:disabled),
.cmp-btn.on:hover {
  background: var(--tb-active-bg);
}

/* ---- 主要业务按钮：只有「提交 SR」且可提交时才是深青绿实心 ----
   放在共通 hover 规则之后，同特异度下以本段为准。 */
.outbtn.primary:not(:disabled) {
  background: var(--tb-primary);
  border-color: var(--tb-primary);
  color: var(--tb-primary-fg);
  font-weight: 600;
}
.outbtn.primary:not(:disabled):hover {
  background: var(--tb-primary-hover);
  border-color: var(--tb-primary-hover);
}

/* ---- 设置：Ghost 按钮（无底无框），打开浮层时给一层比模式激活更轻的浅青绿 ---- */
.set-btn {
  background: transparent;
  border-color: transparent;
  color: var(--tb-muted);
}
.set-btn:hover {
  background: var(--tb-hover);
  color: var(--tb-fg);
}
.set-btn.on {
  background: var(--tb-active-bg);
  border-color: transparent;
  color: var(--tb-active-fg);
}
.set-btn.on:hover { background: var(--tb-active-bg); }

.image-open-buttons { position: relative; display: inline-flex; flex: none; }
.image-open-buttons .file-trigger { border-radius: 8px 0 0 8px; }
.image-open-buttons .serial-trigger { border-radius: 0 8px 8px 0; border-left: 0; }
.image-open-buttons > .btn:focus-visible { position: relative; z-index: 1; }
.image-open-buttons .serial-trigger[aria-expanded="true"] { background: var(--tb-active-bg); color: var(--tb-active-fg); }
.serial-chevron {
  width: 5px; height: 5px; border: solid currentColor; border-width: 0 1px 1px 0;
  transform: translateY(-1px) rotate(45deg); transition: transform 150ms var(--ease-standard);
}
.serial-trigger[aria-expanded="true"] .serial-chevron { transform: translateY(2px) rotate(225deg); }
.serial-panel {
  position: absolute; z-index: 2; top: calc(100% + 6px); left: 0;
  box-sizing: border-box; width: min(400px, calc(100vw - 32px)); max-height: min(520px, 72vh);
  overflow: auto; padding: 14px; border: 1px solid var(--tb-border); border-radius: 10px;
  background: var(--tb-surface); box-shadow: 0 4px 16px #142c2124;
  font-size: 13px; line-height: 1.45; animation: serial-enter 150ms var(--ease-standard);
}
@keyframes serial-enter { from { opacity: 0; transform: translateY(-4px); } }
.serial-panel label, .serial-panel strong { font-weight: 600; }
.serial-form-row { display: flex; gap: 6px; margin-top: 5px; }
.serial-form-row input {
  min-width: 0; flex: 1; padding: 0 8px; border: 1px solid var(--tb-border); border-radius: 8px;
  background: var(--tb-bg); color: inherit; font: inherit;
}
.serial-form-row input:focus-visible { outline: 2px solid var(--tb-focus); outline-offset: 1px; }
.serial-feedback p { margin: 8px 0 0; }
.serial-error { color: var(--err); overflow-wrap: anywhere; }
.serial-group { margin: 12px 0; padding: 9px; border: 1px solid var(--tb-divider); border-radius: 8px; }
.serial-name { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--tb-muted); }
.serial-panel ul { list-style: none; padding: 0; margin: 5px 0 0; }
.serial-panel li { display: flex; justify-content: space-between; gap: 8px; padding: 3px 0; }
.serial-panel li + li { border-top: 1px solid var(--tb-divider); }
.serial-panel .serial-product { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 0; white-space: nowrap; font-weight: 400; }
.serial-product:has(input:enabled) { cursor: pointer; }
.serial-checkbox { position: relative; display: inline-flex; flex: none; }
.serial-checkbox input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: inherit; z-index: 1; }
.serial-checkbox:has(input:focus-visible) { outline: 2px solid var(--tb-focus); outline-offset: 2px; border-radius: 4px; }
.serial-checkbox:has(input:disabled) { opacity: .55; }
.serial-product-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.serial-product > :last-child { color: var(--tb-muted); }
.serial-product > .serial-selected {
  padding-inline: 6px; border-radius: 4px;
  background: var(--tb-active-bg); color: var(--tb-active-fg); font-weight: 600;
}
.serial-panel .serial-confirm:not(:disabled) { background: var(--tb-primary); color: var(--tb-primary-fg); }
.serial-panel .serial-confirm:hover:not(:disabled) { background: var(--tb-primary-hover); }
.serial-confirm { width: 100%; margin-top: 10px; }
@media (prefers-reduced-motion: reduce) {
  .serial-panel { animation: none; }
  .serial-chevron { transition: none; }
}
</style>
