import { jpegPlans } from '../lib/previewPlan';
import type { PreviewPlan, PreviewSource } from '../lib/previewPlan';
import { isDeveloperMode } from '../lib/developerMode';
import { imageRef, spatialId } from '../lib/spatial';
import { planeStats, samplePlane, sharedStats, presetRange } from '../lib/histogramStretch';
import type { DisplayStretch, PixelPlane, ToneAdjustment } from '../lib/histogramStretch';
import { tourImageFromEvidence, tourPairRefusal } from '../lib/tourCompare';
import { precisePairReason } from '../lib/compareCapabilities';
import { decodeJpegBitmap } from '../lib/jpegBitmap';
import { registerViewerContext, snapshotViewer } from '../lib/viewerContext.js';
import { readTabState, writeTabState } from '../lib/tabState';
/**
 * stores/viewer.ts — 查看器状态 + 编排（tif-viewer.html 交互层 Vue 化）
 * ------------------------------------------------------------------
 * 「移植不重写」：HTML 全局状态（recs/activeRec/view/curStretch/drawMode/...）平移到
 * Pinia store；动作逐函数直译（activate/decode/paintStretch/掩码），仅把「直接操作 DOM」
 * 改为「状态变更 + renderTick 驱动 TifCanvas 重绘」。
 * 最小原型删去了 HTML 的 browser JPG 导出/输出目录授权一条链路（前端不再落盘）。
 *
 * 重字段（Float32Array src / canvas thumb / BandStats stats）用 markRaw 存放，避免深代理。
 * renderTick 计数器是 TifCanvas 的重绘信号：任何影响视图的状态变更后 ++，TifCanvas watch 后重绘
 * （语义等价 HTML 各处直接调 render()/renderDraw()）。
 */
import { defineStore } from 'pinia';
import { ref, computed, markRaw, nextTick, shallowReactive, shallowRef, toRaw, watch } from 'vue';
import {
  probeImage, stretchRgba,
  setSparseMin as setSparseMinLib,
} from '../lib/tifDecode.js';
import type { ProbeInfo, BandStats, StretchMode, KitCanvas } from '../lib/tifDecode.js';
import type { Poly, Pt, WaterSelection } from '../lib/maskgen.js';
import { MaskHistory, replaceAutoGroup } from '../lib/maskHistory';
import type { OwnedPoly } from '../lib/maskHistory';
import {
  rowIntervals,
  mergeOverlappingMasks, sameMaskCoverage, buildTiff, buildMaskTxt,
} from '../lib/maskgen.js';
import { runNativeWand } from '../lib/wandWorker';
import { fitView, locateView, wheelZoom, sourcePixelAt, thumbToSource, sourceToMaskThumb, clampSourcePixel, origToThumb, thumbToDisplaySource, visibleThumbRect,
  clampSplitRatio, splitRects, paneAtX, wheelZoomBoth, panBoth,
  remapViewForImage, easeOutCubic, lerpView, nativePreviewScale, paneRasterTransform, nearestVisiblePolygonPoint } from '../lib/viewMath.js';
import type { ViewState, Rect, PaneRect } from '../lib/viewMath.js';
import { planShot, drawShot } from '../lib/chatShot.js';
import type { ChatShot } from '../lib/chatShot.js';
import { VIEW_FIT_MS, VIEW_RESET_MS, cascadeDelay } from '../lib/motion.js';
import {
  parseCompareMode, loadSplitRatio, saveSplitRatio, seedCompareList,
  addCompareEntry, removeCompareEntry, pruneCompareList, DEFAULT_SPLIT_RATIO,
  loadCmpPrefetch, saveCmpPrefetch, placeInSplit,
} from '../lib/compare.js';
import type { CompareMode } from '../lib/compare.js';
import {
  FLICKER_INTERVALS_MS, parseFlickerInterval, loadFlickerInterval, saveFlickerInterval,
  registrationRefusal, pickFlickerPartner, flickerPairLabel, flickerLabel,
  aspectDeviation, FLICKER_ASPECT_TOLERANCE,
} from '../lib/flicker.js';
import type { FlickerImageMeta } from '../lib/flicker.js';
import { FileSource } from '../lib/source.js';
import { browserKit } from '../lib/browserKit.js';
import { decodeOne } from '../lib/decode.js';
import type { DecodedRec } from '../lib/decode.js';
import {
  sceneDecodeCanvas, loadSrConfig, startStretch, SCENE_PREVIEW_DIVS, previewDivLabel, rasterPreviewWins,
  sceneAnchors,
} from '../lib/scene.js';
import {
  applyPreviewTrueMaxEdge, automaticPreviewDiv, getPreviewTrueMaxEdge, imagePreviewDiv,
  PREVIEW_TRUE_MAX_EDGE_OPTIONS, previewResolutionNote,
} from '../lib/previewLevel.js';
import {
  apiResolveScene, apiSceneTiffFiles, HttpError, apiBakeMask, apiPreparePan, apiSceneSiblings, fetchSceneJpg, fetchDropSceneJpg,
  siblingRow, nosrItemOf, previewCacheStats, clearPreviewCache, watchPreviewCache,
  apiGetSettings, apiSaveSettings,
  apiSceneCardStatus, forgetScenePreviewBlobs,
} from '../lib/api.js';
import type { FineTuneBlock, FineTuneDraft, FineTuneOpenTarget, FineTuneParams, FineTuneRevision, FineTuneTarget } from '../lib/fineTune';
import { fineTuneCompare as fetchFineTunePair, fineTuneCompareDisplay, FineTuneRequestError, prepareStagedBlocks, type StagedBlock, writeFineTune, type FineTuneCompareVersion } from '../lib/fineTune';
import type { RepairCompensationBounds, RepairCompensationKey, RepairCompensationSettings, SceneResolveResult, SceneSibling, SceneSiblings } from '../lib/api.js';
import { classifyImages, imageKindOf, isZeroLengthImageFile,
  zeroLengthImageMessage } from '../lib/imageFiles.js';
import { joinBase } from '../lib/scene.js';
import type { SceneOpenMeta, SceneRow } from '../lib/scene.js';
import { sourceFingerprint, localPreviewBudget, localTiffPreviewEdge, LARGE_LOCAL_TIFF_BYTES } from '../lib/local_preview.js';
import { LoadControl, isLoadAbort } from '../lib/loadControl';
import { decodeLocalFile } from '../lib/localDecodeWorker';
import { createPreviewAsset, uploadPreviewFile, fetchAssetTile, fetchAssetTileStats, fetchPreviewAsset, ImageOpenError, waitPicker } from '../lib/imageOpen';
import { bootstrapTileLevel, openTileSource, overviewDiv, retryableTileRead, tileDisplayKey, TILE_OVERVIEW_EDGE,
  unavailableTiles, withTileDisplay, readNativeDnWindow } from '../lib/tileSource';
import type { TileSource } from '../lib/tileSource';
import { withRequestDeadline } from '../lib/signals';
import type { PreviewAsset } from '../lib/imageOpen';
import { IMPORT_SERIALS, IMPORT_TYPES, importFamily, readImportTypes, saveImportTypes, SHORT_IMPORT_TIFF } from '../lib/importTypes';
import type { ImportSelection, ImportSerial, ImportType } from '../lib/importTypes';
import { EXPERIMENT_TIFF, importRevisionKey, isImportCandidate, prepareImportBatch, productionGroupName } from '../lib/viewerImport';
import type { ImportCard, ImportSource } from '../lib/viewerImport';
import type { LocalPixels, LocalSourceInfo } from '../lib/localDecodeWorker';
import { wholeJpegFits } from '../lib/progressivePreview';
import type { PreviewFrame } from '../lib/progressivePreview';
import { gfProductionImageLabel, isIntermediateStage, sceneImageLabel, stageRefusal } from '../lib/stage.js';
import type { StageKind } from '../lib/stage.js';
import { readSpotlightMode, saveSpotlightMode } from '../lib/spotlight.js';
import { readViewerBackground, saveViewerBackground, isViewerBackground } from '../lib/viewerBackground';
import type { ViewerBackground } from '../lib/viewerBackground';
import type { ViewHistoryEntry } from '../lib/viewHistory';
import {VIEW_HISTORY_MS} from '../lib/motion';
import type { SpotlightMode } from '../lib/spotlight.js';
import { buildStats, luma, STAT_HI, STAT_MAX_PX } from '../lib/roiStats.js';
import type { RoiStats } from '../lib/roiStats.js';
import { downloadBlob } from '../lib/saver.js';
import { useQueueStore, pathLeafOf, defaultForm, formToSubmit, normDir } from './queue.js';
import { isAutoSubmissionEnabled, saveAutoSubmission } from '../lib/autoSubmission';
import {
  messageGroupLabel, missingMaskMessage, missingMaskMessageId, missingSceneMessage, unlinkedImageMessage, wandTooComplexMessage, rectRejectedMessage,
} from '../lib/messageCenter';
import { useMessageCenterStore } from './messageCenter';
import router from '../router/index.js';

export type DrawTool = 'rect' | 'polygon' | 'wand' | 'rectBlock' | 'del';

/** 一条解码记录（HTML rec 直译；thumb/src/stats 为 markRaw 重字段） */
export interface ViewerRec {
  collectionLabel?: string;
  collectionReason?: string;
  mtfcAdded?: boolean;
  displayStretch?:DisplayStretch;
  stretchDefaultMode?:StretchMode;
  stretchPreview?:KitCanvas;
  progressiveDN?:PixelPlane;
  dnDomain?: LocalSourceInfo;
  previewAsset?: PreviewAsset;
  tileSource?: TileSource | null;
  tileDisplay?: string;
  tileOverviewKey?: string;
  previewPlan?: PreviewPlan;
  resolvedSuffix?: string | null;
  /** Display only. Partial pixels must never become ROI or repair input. */
  progressivePreview?: KitCanvas;
  tourIdentity?: import('../lib/tourCompare').TourImage;
  spatialIdentity?: string;
  spatialIdentityToken?: number;
  id: number;
  file: File;
  probe: ProbeInfo | null;
  name: string;
  size: number;
  W: number;
  H: number;
  thumb: KitCanvas | null;
  src: Float32Array | Uint8Array | null;
  previewPixelsDeferred?: boolean;
  srcw: number;
  srch: number;
  nbands: number;
  invert: boolean;
  stats: BandStats[] | null;
  /** 解码路由；'jpg' = 盘阵场景（服务端生成的预览 JPG，可提交 SR）；
      'img' = 本地打开的 .jpg/.jpeg（同一像素管线，但无 sceneId/lqPath → 不可提交）。 */
  route: 'utif' | 'sparse' | 'chunked' | 'jpg' | 'img' | null;
  /** 阶段4 不透明场景 id（route='jpg' 时必有；掩码生成 POST /api/masks 用）。 */
  sceneId: string | null;
  /** 阶段6 scene 文件父目录绝对路径（= run_sr 目录语义，与 /api/queue
   *  params.lq_path 同值）；任务区用它关联当前场景的队列行。未核对的本地文件为 null，
   *  除非 tryLinkScenes 命中了盘阵目录并把它升级成 route='jpg'。 */
  lqPath: string | null;
  /** 掩码写到服务端后，服务端告知的绝对路径（`bakeMaskToServer` 成功才非空）。
   *  显示用；提交时真正的值由后端按同一规则重新推导。 */
  serverMaskPath?: string | null;
  /** 盘阵场景里的环节（盘阵 JPG 才有）：本体输入 / 本轮超分产物 / NOSR。
   *  **与 `lqPath` 正交** —— 三者都在同一个场景目录里，`lqPath` 都是同一个值；
   *  能不能修复只看这一项（见 lib/stage.ts 顶部那段）。 */
  stageKind?: StageKind;
  /** 环节标签（`PAN` / `本体` / `SR` / `NOSR`），卡片小标用。 */
  stageLabel?: string;
  /** 这一行**所属的场景目录**（知道了就一定写，与能不能提交无关）。
   *  与 `lqPath` 的区别只在中间产物上：那类的 `lqPath` 被服务端置空（不可提交），
   *  但它仍属于某个场景目录 —— 卡片上那颗「同一景共用一个序号」的小标按这一项
   *  分组。无伴随件的 .tif / 场景库之外的单张图没有场景目录，这里与 `lqPath` 同为 null。 */
  sceneDir?: string | null;
  /** 仅预览源（`SR_PREVIEW_ROOTS`）：换档位走只读的 `/preview`，不走会往场景目录
   *  写文件的 `/preview-drop`。缺省 false = 盘阵场景的既有行为。 */
  previewOnly?: boolean;
  /** 源文件身份：换档位时喂给 `fetchSceneJpg` 的临时行，让本地预览 blob 缓存
   *  随源修订失效（源没变则键不变，照常命中）。 */
  srcRev?: string | null;
  /** 「一键解析」批量入列的卡片：**只有身份、没有像素**，附上「第一次点开时去哪儿取图」
   *  的两样东西 —— 取图认的库行 + 装回像素要的元数据。
   *
   *  为什么不在入列时就把像素装上：批量一次几十景，而一份大图预览在
   *  `applySceneJpgToRec` 之后会同时留下 thumb（canvas RGBA）与 src（Float32Array）；
   *  16384 长边时两者各约 1GB，**一景两张卡就是数个 GB** —— 浏览器单次分配上限约
   *  2GB，批量必爆。
   *  所以批量只负责把 jpg 生成到盘上，点开时再取（那时命中服务端缓存，秒回）。
   *  拖入链与场景库链的卡片创建时像素就在手，这个字段恒为 undefined。 */
  detailDiv?: number;
  previewPanSize?: {W:number;H:number};
  card?: { row: SceneRow; meta: SceneOpenMeta };
  /** 批量入列的占位卡：先按清单行排满，解析成功后原地补齐身份。占位期间不可点/拖/删。 */
  pending?: boolean;
  /** 占位卡对应的清单行名；补齐后清空。 */
  pendingRow?: string;
  /** 占位卡解析失败的原因（状态标签的 title）。 */
  pendingError?: string;
  /** 入场动画延迟（ms）：批量插入的卡才有。 */
  enterDelay?: number;
  /** 收藏：置顶，且「清理冗余 / 清理全部 / 一键解析前清空」都不动它。
   *  `favAt` 只决定置顶组内的先后（同一批一起收藏的按 id 排）。 */
  fav?: boolean;
  favAt?: number;
  /** 已经预热过缩放的那份**显示画布**（`=== thumb` 即热过）。存引用而不是布尔：
   *  换过像素（重新解码 / 换预览档位）就是新画布，缩放缓存不作数，得重新热。 */
  warmed?: KitCanvas | null;
  /** 已经试过反推关联盘阵目录（成功或失败都算）。每个文件只试一次 ——
   *  切来切去不该反复打同一个请求、反复弹同一条错。网络失败/超时不算「试过」，
   *  那种情况不留痕，下次激活还能再试。 */
  linkTried?: boolean;
  /** 反推关联失败时服务端给的原因（原样展示）。单独一个字段而不是写进
   *  `status`：activate 里紧接着的本地解码几百毫秒内就会覆盖 status，写在那儿
   *  等于没写；用户与 e2e 都只看得到这一份。 */
  linkNote?: string;
  /** Verified scene identity may exist independently of server JPG pixels. */
  serverSourceVerified?: boolean;
  discoveredTiff?: boolean;
  viewerRole?: SceneResolveResult['resolved']['viewer_role'];
  verifiedFileName?: string;
  dropAnchor?: string | null;
  preferLocalTiff?: boolean;
  resolvingSource?: boolean;
  localPreviewJpeg?: Blob;
  /** 像素写令牌：每次「有新的写者要接管这张图的像素」时 +1（本地解码
   *  `decodeRec` / 盘阵 JPG 升级 `applySceneJpgToRec`）。落笔前比对，对不上就说
   *  明期间有更新的写者接手，自己这份已经过期 —— 真机上本地解码要几十秒，
   *  切图/升级完全可能挤在中间完成，旧解码结果绝不能盖到新图上。 */
  token: number;
  layout: string;              // 受控属性探测得到的布局摘要
  status: string;
  statusCls: '' | 'ok' | 'err' | 'muted';
  paintedMode: StretchMode | null;
  maskRois: Poly[] | null;     // 缩略图坐标 ROI
}

/** 渲染器的一格（图像对比，2026-09-20）。
 *
 * `rect` 是画布内的屏幕矩形，`view` 是**这一格自己的局部坐标**（原点 = 该格左上角）——
 * 于是 fitView/locateView/visibleThumbRect/mouseToThumb 全部原样可用。
 * 单屏时 `panes` 只含一个铺满全画布的格子，渲染走与今天逐字相同的快速路径。 */
export interface Pane {
  side: 'A' | 'B';
  rect: PaneRect;
  view: ViewState;
  rec: ViewerRec | null;
  active: boolean;
}

const WAND_WIN = 4096;
const WAND_EDGE = 64;
/** 云叠画布长边上限：整幅降到 ≤2048（RGBA ≤16MB），避免 8192² 全幅叠加再撞画布/内存上限。 */
const CLOUD_OVERLAY_MAX = 2048;

/** 限制显示层尺寸：后续 RGBA 拷贝和 Float32 像素也按此尺寸分配。
 *  上限 = 平台设置里的「真分辨率」长边（默认 32768，可调 4096/8192/16384）；
 *  超过或整幅面积超过画布上限才截断。 */
async function decodeJpgToCanvas(blob: Blob, onSourceSize?: (size: { width: number; height: number }) => void): Promise<HTMLCanvasElement> {
  const bmp = await decodeJpegBitmap(blob, undefined, onSourceSize);
  try {
    const { width, height } = bmp;
    const cv = browserKit.createCanvas(width, height) as unknown as HTMLCanvasElement;
    const ctx = cv.getContext('2d');
    if (!ctx) throw new Error('取不到 2d 上下文');
    ctx.drawImage(bmp, 0, 0, width, height);
    return cv;
  } finally {
    bmp.close();
  }
}

/* 选中 ROI 在「当前显示层（stretch 后 thumb 画布 8bit）」上的确定性统计（阶段6）。
   实现 = ROI bbox 局部 getImageData + 多边形平移进局部坐标系 → buildStats。
   平移保持像元集合不变（区域内 (c,r) 相对坐标 = 全局坐标 − bbox 原点），局部裁剪让
   大图不整张拷贝，只读 ROI 覆盖的行列；无 canvas / 多边形在画布外 → null。 */
function roiStatsOnCanvas(rec: ViewerRec, poly: Poly): RoiStats | null {
  const cv = rec.thumb as unknown as HTMLCanvasElement | null;
  if (!cv) return null;
  const tw = cv.width, th = cv.height;
  const ctx = cv.getContext('2d');
  if (!ctx || tw <= 0 || th <= 0 || poly.length < 3) return null;
  let minx = Infinity, maxx = -Infinity, miny = Infinity, maxy = -Infinity;
  for (let i = 0; i < poly.length; i++) {
    const x = poly[i][0], y = poly[i][1];
    if (x < minx) minx = x;
    if (x > maxx) maxx = x;
    if (y < miny) miny = y;
    if (y > maxy) maxy = y;
  }
  if (!isFinite(minx) || !isFinite(miny)) return null;
  const bx0 = Math.max(0, Math.floor(minx));
  const by0 = Math.max(0, Math.floor(miny));
  const bx1 = Math.min(tw - 1, Math.max(0, Math.ceil(maxx)));
  const by1 = Math.min(th - 1, Math.max(0, Math.floor(maxy)));
  const bw = bx1 - bx0 + 1, bh = by1 - by0 + 1;
  if (bw < 1 || bh < 1) return null;
  const region = canvasStatsRegion(ctx, bx0, by0, bw, bh);
  const shifted = poly.map((p) => [p[0] - bx0, p[1] - by0] as Pt);
  return buildStats(region, shifted);
}

/* ---------------- 云量估算（阶段6 侧栏云量卡：数字 + 疑似云区红叠，纯前端启发） ----------------
   语义与 ROI 统计同源：整景/视野矩形多边形喂 buildStats，阈值 STAT_HI(=200) 高亮占比即
   「疑似云占比」——PAN 没有真实云掩码时这是亮度启发估算，亮雪/亮建筑会同样计入，非入库云量口径。 */

const LARGE_PREVIEW_PIXELS = 8_000_000;

function canvasStatsRegion(ctx: CanvasRenderingContext2D, x: number, y: number, width: number, height: number) {
  return width * height <= STAT_MAX_PX ? ctx.getImageData(x, y, width, height)
    : { width, height, readRow: (row: number) => ctx.getImageData(x, y + row, width, 1).data };
}

export function materializePreviewPixels(rec: ViewerRec): boolean {
  if (rec.src) return true;
  const ctx = rec.previewPixelsDeferred && (rec.thumb as HTMLCanvasElement | null)?.getContext('2d');
  if (!ctx || !rec.thumb) return false;
  const { width, height } = rec.thumb;
  const rows = Math.max(1, Math.min(512, Math.floor(16 * 1024 * 1024 / (width * 4))));
  const decoded = width * height >= LARGE_PREVIEW_PIXELS
    ? sceneDecodeCanvas(ctx, width, height, rows, true) : sceneDecodeCanvas(ctx, width, height, rows);
  rec.src = markRaw(decoded.src);
  rec.stats = decoded.stats ? markRaw(decoded.stats) : null;
  if (rec.previewPlan) rec.previewPlan = { ...rec.previewPlan, dnBytes: decoded.src.byteLength };
  delete rec.previewPixelsDeferred;
  return true;
}

/** Large canvases read only the rows used by the existing statistics and overlay samples. */
function buildSceneCloud(rec: ViewerRec, wantOverlay: boolean): { stats: RoiStats | null; overlay: HTMLCanvasElement | null } {
  const cv = rec.thumb as unknown as HTMLCanvasElement | null;
  if (!cv) return { stats: null, overlay: null };
  const tw = cv.width, th = cv.height;
  if (tw <= 0 || th <= 0) return { stats: null, overlay: null };
  const ctx = cv.getContext('2d');
  if (!ctx) return { stats: null, overlay: null };
  let stats: RoiStats;
  const readRow = (y: number) => ctx.getImageData(0, y, tw, 1).data;
  let region: ReturnType<typeof canvasStatsRegion>;
  try {
    region = canvasStatsRegion(ctx, 0, 0, tw, th);
    stats = buildStats(region, [[0, 0], [tw, 0], [tw, th], [0, th]]);
  } catch { return { stats: null, overlay: null }; }
  let overlay: HTMLCanvasElement | null = null;
  if (wantOverlay) {
    try {
      const pixels = 'data' in region ? region.data : undefined;
      overlay = makeCloudOverlay(pixels ? y => pixels.subarray(y * tw * 4, (y + 1) * tw * 4) : readRow, tw, th);
    } catch { overlay = null; }
  }
  return { stats, overlay };
}

/** 把整幅 RGBA 降采样成 ≤CLOUD_OVERLAY_MAX 的半透明红叠画布：源像元 luma≥STAT_HI → 红。
    逐目标像元按 step 抽源点（云是大片高亮区，抽样已足够）→ 输出画布 ≤2048² RGBA（≤16MB）。 */
function makeCloudOverlay(readRow: (y: number) => Uint8ClampedArray, tw: number, th: number): HTMLCanvasElement {
  const step = Math.max(1, Math.ceil(Math.max(tw, th) / CLOUD_OVERLAY_MAX));
  const ow = Math.max(1, Math.ceil(tw / step));
  const oh = Math.max(1, Math.ceil(th / step));
  const out = new Uint8ClampedArray(ow * oh * 4);
  for (let ry = 0; ry < oh; ry++) {
    const sy = Math.min(th - 1, ry * step);
    const data = readRow(sy);
    for (let cx = 0; cx < ow; cx++) {
      const sx = Math.min(tw - 1, cx * step);
      const o4 = sx * 4;
      const Y = luma(data[o4], data[o4 + 1], data[o4 + 2]);
      if (Y >= STAT_HI) {
        const p = (ry * ow + cx) * 4;
        out[p] = 255; out[p + 1] = 70; out[p + 2] = 70; out[p + 3] = 130;
      }
    }
  }
  const cv = browserKit.createCanvas(ow, oh) as unknown as HTMLCanvasElement;
  const ctx = cv.getContext('2d');
  if (!ctx) throw new Error('取不到 2d 上下文');
  ctx.putImageData(new ImageData(out, ow, oh), 0, 0);
  return cv;
}

/** 整数像素矩形精确裁剪 → 全幅 buildStats（避免多边形 gap 端点 off-by-one；缩略图坐标）。 */
function statsOnRect(rec: ViewerRec, r: Rect): RoiStats | null {
  const cv = rec.thumb as unknown as HTMLCanvasElement | null;
  if (!cv) return null;
  const tw = cv.width, th = cv.height;
  if (tw <= 0 || th <= 0) return null;
  const x0 = Math.max(0, r.x0), y0 = Math.max(0, r.y0);
  const x1 = Math.min(tw - 1, r.x1), y1 = Math.min(th - 1, r.y1);
  if (x0 > x1 || y0 > y1) return null;
  const w = x1 - x0 + 1, h = y1 - y0 + 1;
  const ctx = cv.getContext('2d');
  if (!ctx) return null;
  try {
    return buildStats(canvasStatsRegion(ctx, x0, y0, w, h), [[0, 0], [w, 0], [w, h], [0, h]]);
  } catch { return null; }
}

function fmtBytes(n: number): string {
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
}
function fmtTime(ms: number): string {
  if (ms >= 60000) return (ms / 60000).toFixed(1) + ' 分钟';
  if (ms >= 1000) return (ms / 1000).toFixed(1) + ' 秒';
  return ms + ' 毫秒';
}

let nextId = 1;
let markerTimer: ReturnType<typeof setTimeout> | null = null;
let toastTimer: ReturnType<typeof setTimeout> | null = null;
let errTimer: ReturnType<typeof setTimeout> | null = null;
/** 落位提示的续期定时器（每次 dragover 重置，见 setDragHint）。 */
let dragHintTimer: ReturnType<typeof setTimeout> | null = null;

/* ---------------- 右侧栏展开状态（从 ContextPanel 提升，2026-09-20） ----------------
   分屏要能自动收起它、退出时再恢复，所以这份状态不能再留在组件里。
   保留原 key 与手动折叠记录；未保存偏好时默认展开 Agent。 */
const CTX_RAIL_KEY = 'sr.viewer.ctxRailOpen';
function readCtxRailOpen(): boolean {
  try {
    if (typeof localStorage === 'undefined') return true;
    return localStorage.getItem(CTX_RAIL_KEY) !== '0';
  } catch {
    return true;
  }
}
function saveCtxRailOpen(open: boolean): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(CTX_RAIL_KEY, open ? '1' : '0');
  } catch {
    /* 忽略：存不下不影响本次会话 */
  }
}

export const useViewerStore = defineStore('viewer', () => {
  /** 消息中心：卡堆登记与临时回执。 */
  const messages = useMessageCenterStore();
  /* ---------------- 状态 ---------------- */
  const recs = ref<ViewerRec[]>([]);
  /** 当前左侧临时工作区版本；清空/刷新后旧 Agent 上下文立即失效。 */
  const workspaceVersion = ref(0);
  const activeId = ref<number | null>(null);
  /** 最近一次**用户主动**改变视图的序号（选图/缩放/平移/分屏/切侧）。
   *  Batch 自动跟随监听它：变化即退出跟随。程序化跟随打开不带这个序号。 */
  const userIntentSeq = ref(0);
  /** 当前要绘制的 Batch 检测叠加层（来自「批次」面板或 URL 初始值）。 */
  const batchOverlayTarget = ref<{ goalId: string; itemId: string; overlayReady?: boolean } | null>(null);
  const repairLandTarget = ref<import('../lib/api').RepairLandItem | null>(null);
  /** 用户明确关掉叠加层时，URL 里的初始目标也不能复活它。 */
  const batchOverlayOff = ref(false);
  /** Programmatic playback may change the layout without counting as a user
   *  gesture; otherwise the playback would stop itself. */
  let suppressUserIntent = 0;
  function withSilentIntent<T>(fn: () => T): T {
    suppressUserIntent += 1;
    try { return fn(); } finally { suppressUserIntent -= 1; }
  }
  function noteUserIntent(): void {
    if (suppressUserIntent > 0) return;
    userIntentSeq.value += 1;
    // 平移 / 缩放 / 切图 / 切侧 / 改分隔 / 开新图都会走这里 —— 交替对比里
    // 任何主动操作都先停播，画面停在用户此刻看到的那一帧（要求 7）。
    if (flickerPlaying.value) pauseFlicker();
  }

  /* ---------------- 左侧列表的工具条状态 ----------------
     列表顺序与收藏分开存：`recs` 保持插入顺序（批量占位卡按清单行序追加），
     收藏只在**渲染时**排到前面。于是「取消收藏」自然回到原位置，无需记原索引。 */
  const recsOrdered = computed<ViewerRec[]>(() => {
    const all = recs.value;
    if (!all.some((r) => r.fav)) return all;
    const favs = all.filter((r) => r.fav);
    favs.sort((a, b) => (a.favAt ?? 0) - (b.favAt ?? 0) || a.id - b.id);
    return [...favs, ...all.filter((r) => !r.fav)];
  });
  const favCount = computed(() => recs.value.reduce((n, r) => n + (r.fav ? 1 : 0), 0));

  /** 多选模式：卡片点击改成勾选而不是激活 —— 勾一张大图只为收藏太亏。 */
  const selectMode = ref(false);
  const selectedIds = ref<number[]>([]);
  function isSelected(id: number): boolean {
    return selectedIds.value.includes(id);
  }
  function toggleSelectMode(): void {
    selectMode.value = !selectMode.value;
    if (!selectMode.value) selectedIds.value = [];
  }
  function toggleSelected(id: number): void {
    if (!selectMode.value) return;
    const rec = recs.value.find((r) => r.id === id);
    if (!rec || rec.pending) return;          // 占位卡还没身份，不给勾
    const i = selectedIds.value.indexOf(id);
    if (i >= 0) selectedIds.value.splice(i, 1);
    else selectedIds.value.push(id);
  }
  function clearSelection(): void {
    selectedIds.value = [];
  }

  /** 撤回栈里的一格：只记「列表是什么样」，不记像素。
   *  快照里存的是 rec 对象本身 —— 撤回不重新解码，所以是瞬时的；代价是它只该
   *  撤销**列表结构**（增删、顺序、收藏、哪张在屏上），不该拿来撤销拉伸/掩码。 */
  interface ListSnapshot {
    label: string;
    recs: ViewerRec[];
    /** id → favAt（null = 当时没收藏）。收藏是 rec 上的字段，得单独记才撤得回来。 */
    fav: readonly (readonly [number, number | null])[];
    activeId: number | null;
    paneA: number | null;
    paneB: number | null;
    activeSide: 'A' | 'B';
    compareList: number[];
    viewA: ViewState;
    viewB: ViewState;
    viewFor: { A: { w: number; h: number } | null; B: { w: number; h: number } | null };
  }
  const UNDO_MAX = 10;
  /** shallowRef：快照里的 rec 数组不该被 Vue 再代理一层（identity 会漂）。 */
  const undoStack = shallowRef<ListSnapshot[]>([]);
  const canUndo = computed(() => undoStack.value.length > 0);
  const undoLabel = computed(
    () => undoStack.value[undoStack.value.length - 1]?.label ?? '',
  );
  // 总开关只影响展示，不覆盖各模块的选择或编辑状态。
  const overlayMasterVisible = ref(true);
  const repairOverlaySelected = ref(true);
  const roiOverlaySelected = ref(true);
  const agentAnnotationsVisible = ref(true);
  function setAgentAnnotationsVisible(visible: boolean) { agentAnnotationsVisible.value=visible; }
  function toggleAgentAnnotations() { setAgentAnnotationsVisible(!agentAnnotationsVisible.value); }
  const canvasSize = ref({ w: 0, h: 0 });
  /** 查看器画布此刻是否挂着（TifCanvas 挂载/卸载时写）。`canvasSize`/`view`
   *  在 SPA 换页后**保留旧值**（store 比页面活得久），光看尺寸会把「/chat 页
   *  点截图」误判成「还开着查看器」，于是拿上一个视口去裁。截图路径只看这个。 */
  const canvasAttached = ref(false);
  const renderTick = ref(0);
  const renderedLod = ref('');
  const nativeZoomCue = shallowRef<{ x: number; y: number } | null>(null);
  const nativeDetail = ref<'loading' | 'ready' | null>(null);
  const marker = ref<{ tx: number; ty: number; until: number } | null>(null);
  /** 指针在**原图全分辨率**下的像素坐标（底部状态栏右段）。
   *  由 TifCanvas 的 window mousemove 写；指针不在活动格影像上时为 null（显示「—」）。
   *  切图 / 切活动侧 / 进出分屏时由 TifCanvas 清空，免得上一条图的坐标留在新图上。 */
  const cursor = ref<Pt | null>(null);
  /** 只在跨像素时才写：mousemove 每秒几十次，同一点反复赋新数组会白白触发重渲。 */
  function setCursor(p: Pt | null): void {
    const c = cursor.value;
    if (!p) { if (c) cursor.value = null; return; }
    if (c && c[0] === p[0] && c[1] === p[1]) return;
    cursor.value = [p[0], p[1]];
  }
  const stretchMode = ref<StretchMode>('linear');
  /** 预览缩放档位（各边 ÷N），平台级设置，初值从 localStorage 来。
   *  工具栏那条拖动条读写它；取图的两处调用点也读它。 */
  // Browser regression hooks can pin a tier for fixtures; normal opens are automatic.
  const previewDivOverride = ref<number>();
  const drawMode = ref(false);
  const drawTool = ref<DrawTool>('polygon');
  // Manual drafts use native pixel indices, independent of preview resolution.
  const pendingRect = ref<{ x0: number; y0: number; x1: number; y1: number } | null>(null);
  const pendingPts = ref<Pt[] | null>(null);
  const hoverPt = ref<Pt | null>(null);
  const hoverRoi = ref(-1);
  const flashRoi = ref(-1);
  /** 阶段6 侧舱选中的 ROI（按对象身份指向 rec.maskRois 里的多边形；切图/删改失效即清）。 */
  const selRoi = ref<Poly | null>(null);
  /** 选中 ROI 在「当前显示层」上的确定性统计缓存（stretch/选区变化后由 refresh 重算）。 */
  const roiStats = ref<RoiStats | null>(null);
  /** 云量估算（阶段6 启发卡，同源 buildStats/STAT_HI=200）：整景 / 当前视野 的亮像元统计。 */
  const sceneCloudCache = shallowReactive(new WeakMap<KitCanvas, {
    stats: RoiStats;
    mode: ViewerRec['paintedMode'];
    version: number | undefined;
    revision: ViewerRec['srcRev'];
  }>());
  function cachedSceneCloud(rec: ViewerRec | null): RoiStats | null {
    const cached = rec?.thumb ? sceneCloudCache.get(rec.thumb) : undefined;
    return cached && rec && !rec.stretchPreview && cached.mode === rec.paintedMode
      && cached.version === rec.displayStretch?.version && cached.revision === rec.srcRev ? cached.stats : null;
  }
  const cloudScene = computed(() => cachedSceneCloud(activeRec.value));
  const cloudView = ref<RoiStats | null>(null);
  /** 疑似云区红叠开关（默认关，保持现行为；开启时图上亮云区半透明红）。 */
  const cloudShow = ref(false);
  /** 疑似云区红叠画布（≤2048，draw 时放大；整幅读失败/关闭 → null）。markRaw 重字段。 */
  const cloudOverlay = ref<HTMLCanvasElement | null>(null);
  let cloudStatsFrame = 0;
  const wandTol = ref(20);
  const merging = ref(false);
  const overlay = ref({ visible: false, title: '', sub: '', bar: false, progress: 0, indeterminate: true });
  const imageLoad = ref({ active: false, recId: 0, stage: '', state: 'running' as 'running' | 'pausing' | 'paused' | 'stopped' });
  let imageLoadOwner: { rec: ViewerRec; control: LoadControl } | null = null;
  const loadControlFor = (rec: ViewerRec) => imageLoadOwner?.rec === rec ? imageLoadOwner.control : undefined;
  function pauseImageLoad() { imageLoadOwner?.control.pause(); }
  function resumeImageLoad() { imageLoadOwner?.control.resume(); }
  function stopImageLoad() { imageLoadOwner?.control.stop(); }
  async function withImageLoad<T>(rec: ViewerRec, run: (control: LoadControl) => Promise<T>, stopped: T): Promise<T> {
    const existing = loadControlFor(rec);
    if (existing && !existing.signal.aborted) return run(existing);
    imageLoadOwner?.control.stop();
    const owner = { rec, control: new LoadControl() };
    imageLoadOwner = owner;
    const sync = () => {
      if (imageLoadOwner === owner) {
        if(imageLoad.value.stage!==owner.control.stage) {
          overlay.value.progress=0;overlay.value.indeterminate=true;overlay.value.sub='';
        }
        imageLoad.value = { active: true, recId: rec.id, stage: owner.control.stage, state: owner.control.state };
        if (owner.control.stage && owner.control.state !== 'stopped') {
          rec.status = (owner.control.state === 'paused' ? '已暂停：' : '') + owner.control.stage;
          rec.statusCls = '';
        }
      }
    };
    const off = owner.control.subscribe(sync);
    sync(); busy.value = true;
    showMask('正在加载影像', '', true);
    try { return await run(owner.control); }
    catch (error) {
      if (isLoadAbort(error)) {
        if (imageLoadOwner === owner && recs.value.includes(rec)) {
          rec.status = rec.thumb && rec.detailDiv === effectivePreviewDiv(rec) ? '已停止后台处理，保留已完成预览'
            : rec.progressivePreview ? '已停止细节回填，保留概览；点选可重试' : '已停止加载，可点选重试';
          rec.statusCls = '';
          if (!rec.serverSourceVerified) rec.linkTried = false;
        }
        return stopped;
      }
      throw error;
    } finally {
      off();
      if (imageLoadOwner === owner) {
        imageLoadOwner = null; imageLoad.value.active = false;
        busy.value = false; hideMask();
      }
    }
  }
  const toast = ref('');
  const error = ref('');
  /** 模态提示：**不自动消失**，得用户点掉。给的是后端那些一长串、需要照着做的
   *  原因（toast 六秒既看不完也留不住）。全局只有一个，后弹的顶掉先弹的。 */
  const modal = ref({ visible: false, title: '', body: '', hint: '', raw: '' });
  const sidebarCollapsed = ref(false);
  const busy = ref(false);
  const srBusy = ref(false);       // 「提交 SR」进行中（掩码服务端生成）

  /* ---------------- 图像对比（2026-09-20） ----------------

     分屏 = **一个画布、两个裁剪矩形**：每格一套 ViewState（viewA/viewB），下面那个
     `view` 是**可写 computed**，代理到活动侧那一套。于是全仓读 `view.value` 的地方
     （TifCanvas 与 store 内约十二处）一行都不用改。

     `activeId` 仍是「活动侧那张 rec」：`placeRec` 在 `activate` 开头把两者对齐，
     掩码 / ROI 统计 / 云量卡 / 任务状态 / 待修复清单自动选中 / StatusBar /
     Toolbar 可用性（约四十处 activeRec 消费点）全部自动跟随活动侧。

     三态与纯判据（归属、清单增删、比例解析）在 lib/compare.ts；分屏几何在
     lib/viewMath.ts。这里只放状态与编排。 */

  const compareMode = ref<CompareMode>('off');
  /** 顶部对比模式浮窗是否展开，刷新即回关闭。 */
  const cmpStripOpen = ref(false);
  const paneA = ref<number | null>(null);
  const paneB = ref<number | null>(null);
  /** 非分屏恒为 'A'。 */
  const activeSide = ref<'A' | 'B'>('A');
  /** 分隔比例。跨会话记住 —— 只有它持久化，对比模式本身不。 */
  const splitRatio = ref(loadSplitRatio());
  const splitLinked = ref(true);
  const splitPrecisionReason = computed(() => precisePairReason(recForSide('A'), recForSide('B')));
  const splitSynchronized = computed(() => splitLinked.value && !splitPrecisionReason.value);
  const viewA = ref<ViewState>({ scale: 1, ox: 0, oy: 0 });
  const viewB = ref<ViewState>({ scale: 1, ox: 0, oy: 0 });
  /** 点选清单成员（有序 rec id）。 */
  const compareList = ref<number[]>([]);
  const dragHint = ref<{ active: boolean; side: 'A' | 'B' | null }>({ active: false, side: null });
  /** 右侧栏是否展开（从 ContextPanel 提升）。进分屏自动收起、退出时按 prev 还原。 */
  const ctxRailOpen = ref(readCtxRailOpen());
  /** 最近一次**显示过**的场景目录（`recs` 里带 `lqPath` 的那张被换上来时记一次）。
   *  拖 jpg 时它当 `anchor` 递给后端 —— 名字里没有场景身份的 jpg（RC 场景的产物
   *  `PAN_<suffix>.jpg`）反推不出目录，只有「用户当前在看哪一景」这条线索。
   *  **不是响应式 state**：它只喂请求，不上屏。 */
  let lastSceneDir: string | null = null;
  const ctxRailPrevOpen = ref<boolean | null>(null);

  /* ---------------- 交替对比（Flicker Comparison，2026-11-03） ----------------

     与分屏并列的第四态。**单画布**：同一视口里只画当前可见的那一张，定时把
     `flickerIndex` 在 0/1 之间翻。两张图都不重新解码、不重新取图、不重建画布 ——
     切换只是 `panes[0].rec` 换了个引用，渲染器照旧 drawImage。

     视口用**参考图**（pair[0]）的缩略图坐标存一份 `flickerView`；另一张的视图
     由 `remapViewForImage` 按「整幅 = 同一地面」实时换算（归一化坐标对应）。
     因此两张图宽高比必须一致 —— 这是 `lib/flicker.ts::registrationRefusal` 的门槛，
     过不了就不让自动交替，并把原因说出来。

     `viewA`/`viewB` **一律不碰**：交替对比退出后，分屏/单屏的原始视口原样还在，
     「切换模式恢复原始查看状态」由「根本没改」保证，不需要快照回滚。 */

  const flickerIntervalMs = ref(loadFlickerInterval());
  const flickerPlaying = ref(false);
  /** 当前可见的是 pair[0]（参考图）还是 pair[1]。 */
  const flickerIndex = ref<0 | 1>(0);
  /** 参与的这两条 rec（id）。进入模式时定一次；之后列表变化由 watcher 收口。 */
  const flickerPair = ref<{ a: number; b: number } | null>(null);
  /** 参考图（pair[0]）的视图。另一张的视图是它的纯换算结果。 */
  const flickerView = ref<ViewState>({ scale: 1, ox: 0, oy: 0 });
  let flickerTimer: ReturnType<typeof setTimeout> | null = null;
  /** 进入交替对比时是不是从分屏来的。从分屏来时，viewA/viewB 存的是**半幅**视口，
   *  退到单屏模式要重新适配整幅；从单屏进来则原样恢复，不 fit。 */
  let flickerFromSplit = false;
  /** 进入交替对比时的活动图 id。退出时若它变了（用户在交替中切过图），
   *  把当前 flickerView 交给单屏；没变就原样保留 viewA（进入前的状态）。 */
  let flickerEnterActiveId: number | null = null;

  function flickerMeta(rec: ViewerRec): FlickerImageMeta {
    return {
      id: rec.id, w: rec.W, h: rec.H,
      sceneDir: rec.sceneDir ?? rec.lqPath ?? null,
      stageKind: rec.stageKind ?? null,
      stageLabel: rec.stageLabel ?? null,
      name: rec.name,
      pending: !!rec.pending,
    };
  }

  const flickerRefRec = computed<ViewerRec | null>(() => {
    const p = flickerPair.value;
    return p ? recs.value.find((r) => r.id === p.a) ?? null : null;
  });
  const flickerAltRec = computed<ViewerRec | null>(() => {
    const p = flickerPair.value;
    return p ? recs.value.find((r) => r.id === p.b) ?? null : null;
  });
  const flickerCurrentRec = computed<ViewerRec | null>(() =>
    flickerIndex.value === 1 ? flickerAltRec.value : flickerRefRec.value);
  /** 正在显示的是不是配对里的第二张（叠加层要据此避让，见 TifCanvas.renderDraw）。 */
  const flickerShowingAlt = computed(() =>
    compareMode.value === 'flicker' && flickerIndex.value === 1);

  /** 另一张的视图：按参考图视图换算；图还没像素时退回参考图视图（不画第二张）。 */
  const flickerDisplayView = computed<ViewState>(() => {
    if (flickerIndex.value !== 1) return flickerView.value;
    const a = flickerRefRec.value;
    const b = flickerAltRec.value;
    if (!a?.thumb || !b?.thumb) return flickerView.value;
    return remapViewForImage(
      flickerView.value,
      { w: a.thumb.width, h: a.thumb.height },
      { w: b.thumb.width, h: b.thumb.height },
      canvasSize.value.w, canvasSize.value.h,
    );
  });

  /** 两图能否自动交替：能 → null；不能 → 一句原因（配准 / 缺图 / 未加载完）。 */
  const flickerReason = computed<string>(() => {
    if (compareMode.value !== 'flicker') return '';
    const p = flickerPair.value;
    if (!p) {
      return '没有可交替的第二张影像 —— 先在分屏对比里放两张同场景影像，'
        + '或用「输入影像 / 本轮超分产物 / NOSR」芯片打开同景的另一张';
    }
    const a = flickerRefRec.value;
    const b = flickerAltRec.value;
    if (!a || !b) return '参与交替的影像已被关闭，请重新进入交替对比';
    const evidenceReason = precisePairReason(a, b);
    if (evidenceReason) return '精确交替不可用：' + evidenceReason + '；仍可分屏预览';
    const refusal = registrationRefusal(flickerMeta(a), flickerMeta(b));
    if (refusal) return refusal;
    if (!a.thumb || !b.thumb) return '对比影像还在加载，加载完成后即可播放';
    return '';
  });

  const flickerReady = computed(() => compareMode.value === 'flicker' && !flickerReason.value);

  /** 胶囊上的配对文字（PAN/NOSR）与当前可见那张的名字。 */
  const flickerPairName = computed(() => {
    const a = flickerRefRec.value;
    const b = flickerAltRec.value;
    if (a && b) return flickerPairLabel(flickerMeta(a), flickerMeta(b));
    if (a) return flickerLabel(flickerMeta(a));
    return '';
  });
  const flickerCurrentName = computed(() => {
    const r = flickerCurrentRec.value;
    return r ? r.name : '';
  });
  /** 胶囊上两端的短标签（PAN / NOSR …），用来高亮「现在看的是哪张」。 */
  const flickerNames = computed<{ a: string; b: string }>(() => ({
    a: flickerRefRec.value ? flickerLabel(flickerMeta(flickerRefRec.value)) : '',
    b: flickerAltRec.value ? flickerLabel(flickerMeta(flickerAltRec.value)) : '',
  }));

  /** 展示层那张：交替对比时是当前可见图，其余时候就是活动图。
   *  只给**显示相关**的读取点用（状态栏、光标坐标）；掩码/ROI/Agent 仍认 activeRec。 */
  const displayRec = computed<ViewerRec | null>(() =>
    compareMode.value === 'flicker'
      ? (flickerCurrentRec.value ?? activeRec.value)
      : activeRec.value);

  /** 活动侧的视图变换。**全仓 `view.value = …` 只有 5 处，都在本文件内**，
     读点一个都不用改。Pinia 会解包 computed，`store.view.ox` 照旧可用。

     交替对比是第六处：读的是「当前可见那张」的视图，写回去时**换算回参考图**
     —— 这样滚轮/拖动改的永远是同一份 `flickerView`，两张图不会各自漂移。 */
  function toFlickerReferenceView(v: ViewState): ViewState {
    const a = flickerRefRec.value;
    const b = flickerAltRec.value;
    return flickerIndex.value === 1 && a?.thumb && b?.thumb
      ? remapViewForImage(v, { w: b.thumb.width, h: b.thumb.height },
        { w: a.thumb.width, h: a.thumb.height }, canvasSize.value.w, canvasSize.value.h)
      : v;
  }

  const view = computed<ViewState>({
    get: () => {
      if (compareMode.value === 'flicker') return flickerDisplayView.value;
      return activeSide.value === 'B' ? viewB.value : viewA.value;
    },
    set: (v) => {
      if (compareMode.value === 'flicker') {
        flickerView.value = toFlickerReferenceView(v);
        return;
      }
      if (activeSide.value === 'B') viewB.value = v; else viewA.value = v;
    },
  });

  /** 分屏中（关闭 / 点选对比都是单屏）。 */
  const split = computed(() => compareMode.value === 'split');
  /** 任一对比模式 —— 拖放门、只读、右栏自动收起都看它。 */
  const compareOn = computed(() => compareMode.value !== 'off');

  /** 分隔线在画布局部坐标里的 x。 */
  const splitX = computed(
    () => splitRects(splitRatio.value, canvasSize.value.w, canvasSize.value.h).a.w,
  );

  /** 某一格的视口矩形。单屏 = 铺满画布（与今天同义）。 */
  function rectForSide(side: 'A' | 'B'): PaneRect {
    const { w, h } = canvasSize.value;
    if (!split.value) return { x: 0, y: 0, w, h };
    const r = splitRects(splitRatio.value, w, h);
    return side === 'A' ? r.a : r.b;
  }

  function activePaneRect(): PaneRect {
    return rectForSide(activeSide.value);
  }

  function setCanvasAttached(v: boolean): void {
    canvasAttached.value = v;
  }

  /* ---------------- 聊天截图（§3.2.1） ----------------
     口径：**所见即所得**，且**不动用户视口**。所以这里不调 `activate` ——
     它会把图 `placeRec` 到活动侧、把用户正在看的画面换掉，一次「加个附件」
     不该有这种副作用。

       - 图正显示在某一格（且画布挂着）→ 用**那一格自己的** view 与 rect 裁剪；
       - 否则（在列表里但没上屏，或人在 /chat 页）→ 截整幅缩略图；
       - 空卡（「一键解析」批量入列、只有身份没有像素）→ `loadCardPixels` 现取
         像素（它只装像素、不换图，自带进度遮罩），再按整幅截。
     返回 null = 截不出来（没这张图 / 取图失败），原因已由 `showErr` 说明。 */
  async function captureForChat(recId: number, bounds?: [number,number,number,number]): Promise<ChatShot | null> {
    let rec = recs.value.find((r) => r.id === recId);
    if (!rec) return null;

    if (!rec.thumb && rec.card) await loadCardPixels(rec);
    rec = recs.value.find((r) => r.id === recId);       // 取图期间可能被移除
    if (!rec) return null;
    if (!rec.thumb) {
      showErr('「' + rec.name + '」还没有可截的画面');
      return null;
    }

    const side = canvasAttached.value ? sideOfRec(recId) : null;
    const rect = side ? rectForSide(side) : null;
    const view = side === 'A' ? viewA.value : side === 'B' ? viewB.value : null;
    let plan = planShot(view, rect?.w ?? 0, rect?.h ?? 0,
                          rec.thumb.width, rec.thumb.height);
    if (bounds) {
      const [x,y,right,bottom]=bounds;
      if (![x,y,right,bottom].every(Number.isFinite) || x<0 || y<0 || right>rec.W || bottom>rec.H || right<=x || bottom<=y) return null;
      const sx=x*rec.thumb.width/rec.W, sy=y*rec.thumb.height/rec.H;
      const sw=(right-x)*rec.thumb.width/rec.W, sh=(bottom-y)*rec.thumb.height/rec.H;
      const factor=Math.min(1,1280/Math.max(sw,sh));
      plan={sx,sy,sw,sh,dw:Math.max(1,Math.round(sw*factor)),dh:Math.max(1,Math.round(sh*factor))};
    }
    if (!plan) return null;
    try {
      const dataUrl=drawShot(rec.thumb as unknown as HTMLCanvasElement, plan);
      let spatial: ChatShot['spatial'];
      try { spatial=(() => {
                 const image = imageRef(rec); if (!image) return undefined;
                 return { input_ref: spatialId(), image_ref: image, width: plan.dw, height: plan.dh,
                   crop: [plan.sx * rec.W / rec.thumb!.width, plan.sy * rec.H / rec.thumb!.height,
                     plan.sw * rec.W / rec.thumb!.width, plan.sh * rec.H / rec.thumb!.height] as [number,number,number,number] };
               })(); } catch { /* Optional spatial metadata must not break image attachments. */ }
      return { dataUrl, name:rec.name, spatial };

    } catch (e) {
      showErr('截图失败：' + (e instanceof Error ? e.message : String(e)));
      return null;
    }
  }

  /** 这张 rec 此刻摆在哪个格（单屏 = 活动那张；分屏 = 查两格）。 */
  function sideOfRec(recId: number): 'A' | 'B' | null {
    if (!split.value) return activeId.value === recId ? 'A' : null;
    if (paneA.value === recId) return 'A';
    if (paneB.value === recId) return 'B';
    return null;
  }

  const defaultPreviewMemoryMB = 8 * 1024;
  const previewMemoryOptions = [8, 16, 24, 32, 40].map(gb => gb * 1024);
  const previewMemoryMB = ref((() => {
    try {
      const saved = Number(localStorage.getItem('sr-preview-memory-mb'));
      return previewMemoryOptions.includes(saved) ? saved : defaultPreviewMemoryMB;
    } catch { return defaultPreviewMemoryMB; }
  })());
  function setPreviewMemoryMB(value: number) {
    if (!previewMemoryOptions.includes(value)) return;
    previewMemoryMB.value = value;
    try { localStorage.setItem('sr-preview-memory-mb', String(value)); } catch { /* 本次仍生效 */ }
  }

  const mssWaterEntryKey = 'sr.viewer.mss-water-entry';
  const mssWaterEntryEnabled = ref((() => {
    try { return localStorage.getItem(mssWaterEntryKey) === 'true'; }
    catch { return false; }
  })());
  function setMssWaterEntryEnabled(enabled: boolean) {
    mssWaterEntryEnabled.value = enabled;
    try { localStorage.setItem(mssWaterEntryKey, String(enabled)); } catch { /* 本次仍生效 */ }
  }

  /* 真分辨率长边上限：**平台级**设置，服务端 SQLite 存一份，所有机器共用。
     与上面的预览内存预算（本机 localStorage）不同，这里不能乐观更新：改动会
     让服务端生成与缓存判据一起换口径，必须等服务端确认后再改本地。 */
  const previewMaxEdgeOptions = PREVIEW_TRUE_MAX_EDGE_OPTIONS;
  const previewMaxEdge = ref(getPreviewTrueMaxEdge());
  const repairCompensation = ref<RepairCompensationSettings>({
    repair_brightness_dn: 25, repair_sharpness_pct: 0, repair_contrast_pct: 0,
  });
  const repairCompensationBounds = ref<RepairCompensationBounds>({});
  const repairCompensationSaving = ref(false);
  let repairCompensationRevision = 0;
  let platformSettingsLoaded = false;

  /** 上限变了以后重载当前可见影像：旧尺寸不能继续占着内存、显示层也不能继续
   *  按旧口径报「真分辨率」。只动可见格（与 setPreviewDiv 同一范围），隐藏图
   *  等下次打开时自然按新上限解码。 */
  function reloadVisibleForPreviewCap() {
    const flickerIds = compareMode.value === 'flicker' && flickerPair.value
      ? [flickerPair.value.a, flickerPair.value.b] : [];
    const visible = new Set([paneA.value, ...(split.value ? [paneB.value] : []), ...flickerIds]);
    const rows = recs.value.filter(rec => visible.has(rec.id));
    void (async () => {
      for (const rec of rows) {
        if (rec.route === 'jpg' && (rec.sceneId || rec.previewAsset)) {
          await reloadPreviewLevel(rec);
        } else if (rec.route === 'sparse' || rec.route === 'chunked'
                   || rec.route === 'utif' || rec.route === 'img') {
          // 'img'（本地 JPG）也按新上限从原文件重缩放：不重载就会继续占着旧尺寸。
          await decodeRec(rec, true);
        }
      }
    })().catch(error => {
      if (!isLoadAbort(error)) showErr(error instanceof Error ? error.message : String(error));
    });
  }

  /** 启动时同步一次；设置面板打开 / 窗口回焦时可 `force` 刷新，看到别的机器
   *  刚改的值。远端改过也走同一条重载路径，保持「所有机器同一口径」。 */
  async function loadPlatformSettings(force = false) {
    if (platformSettingsLoaded && !force) return;
    const compensationRevision = repairCompensationRevision;
    try {
      const body = await apiGetSettings(loadSrConfig());
      if (!repairCompensationSaving.value && compensationRevision === repairCompensationRevision) {
        for (const key of Object.keys(repairCompensation.value) as RepairCompensationKey[]) {
          repairCompensationBounds.value[key] = body.options?.[key];
          const value = body.settings?.[key];
          if (value !== undefined) repairCompensation.value[key] = value;
        }
      }
      const edge = Number(body?.settings?.preview_max_edge);
      const changed = Number.isFinite(edge) && edge !== previewMaxEdge.value;
      if (applyPreviewTrueMaxEdge(edge)) {
        previewMaxEdge.value = edge;
        if (changed) reloadVisibleForPreviewCap();
      }
      platformSettingsLoaded = true;
    } catch { /* 读不到就用默认 32768，不阻塞查看 */ }
  }

  async function setRepairCompensation(key: RepairCompensationKey, value: number) {
    const range = repairCompensationBounds.value[key];
    if (!range || !Number.isInteger(value) || value < range.min || value > range.max
        || repairCompensationSaving.value || value === repairCompensation.value[key]) return;
    repairCompensationSaving.value = true;
    try {
      const body = await apiSaveSettings(loadSrConfig(), { [key]: value });
      repairCompensation.value[key] = body.settings[key];
      repairCompensationRevision++;
    } catch (e) {
      showErr('保存局部 SR 补偿失败。' + (e instanceof Error ? e.message : String(e)));
    } finally {
      repairCompensationSaving.value = false;
    }
  }

  /** 改全局上限；成功后立刻重载当前可见影像，旧尺寸不会继续占着内存。 */
  async function setPreviewMaxEdge(edge: number) {
    if (!(previewMaxEdgeOptions as readonly number[]).includes(edge)
        || edge === previewMaxEdge.value) return;
    try {
      const body = await apiSaveSettings(loadSrConfig(), { preview_max_edge: edge });
      const saved = Number(body?.settings?.preview_max_edge);
      if (!applyPreviewTrueMaxEdge(saved)) return;
      previewMaxEdge.value = saved;
      platformSettingsLoaded = true;
    } catch (e) {
      showErr('保存真分辨率上限失败：' + (e instanceof Error ? e.message : String(e)));
      return;
    }
    reloadVisibleForPreviewCap();
  }
  // 按用户预算淘汰最久未使用的预览；正在显示的两格永不淘汰。
  // 交替对比的两张也算「正在显示」—— 被淘汰一张，下一拍就会黑屏或退回参考图。
  const previewUse = new Map<number, number>();
  let previewClock = 0;
  const onScreenId = (id: number): boolean =>
    sideOfRec(id) !== null
    || (compareMode.value === 'flicker'
      && (flickerPair.value?.a === id || flickerPair.value?.b === id));
  const previewRecords = computed(() => {
    const records = new Map(recs.value.map(rec => [rec.id, rec]));
    for (const snapshot of undoStack.value) {
      for (const rec of snapshot.recs) if (!records.has(rec.id)) records.set(rec.id, rec);
    }
    return [...records.values()];
  });
  const canvasBytes = (canvas?: KitCanvas | null) => canvas ? canvas.width * canvas.height * 4 : 0;
  const previewBytes = (rec: ViewerRec) => {
    const { thumb, src, stretchPreview, progressivePreview, progressiveDN } = rec;
    const edge = Math.max(thumb?.width ?? 0, thumb?.height ?? 0);
    // Reserve backing storage for the gesture/eagle-eye copy while the source is retained.
    const screenBytes = thumb && edge > SCREEN_PREVIEW_EDGE
      ? 4 * Math.max(1, Math.round(thumb.width * SCREEN_PREVIEW_EDGE / edge))
        * Math.max(1, Math.round(thumb.height * SCREEN_PREVIEW_EDGE / edge)) : 0;
    return canvasBytes(thumb) + canvasBytes(stretchPreview) + canvasBytes(progressivePreview) + screenBytes
      + (src?.byteLength ?? 0) + (progressiveDN?.src === src ? 0 : progressiveDN?.src.byteLength ?? 0);
  };
  watch(() => [previewMemoryMB.value, activeId.value, split.value, paneA.value, paneB.value,
    flickerPair.value?.a, flickerPair.value?.b, compareMode.value,
    ...previewRecords.value.flatMap(r => [r.thumb, r.src, r.stretchPreview, r.progressivePreview, r.progressiveDN])], () => {
    const resident = previewRecords.value.filter(r => previewBytes(r) > 0);
    const residentIds = new Set(resident.map(r => r.id));
    const liveIds = new Set(recs.value.map(r => r.id));
    const visible = (id: number) => liveIds.has(id) && onScreenId(id);
    for (const r of resident) {
      if (visible(r.id) || !previewUse.has(r.id)) {
        previewUse.set(r.id, ++previewClock);
      }
    }
    let total = resident.reduce((sum, r) => sum + previewBytes(r), 0);
    const idle = resident.filter(r => !visible(r.id) && !loadControlFor(r))
      .sort((a, b) => Number(liveIds.has(a.id)) - Number(liveIds.has(b.id))
        || (previewUse.get(a.id) ?? 0) - (previewUse.get(b.id) ?? 0));
    while (idle.length && total > previewMemoryMB.value * 1024 * 1024) {
      const r = idle.shift()!;
      total -= previewBytes(r);
      r.token++; // 已离屏的旧异步结果不能重新装回像素。
      if (r.thumb) {
        releaseScreenPreview(r.thumb);
        r.thumb.width = 1;
        r.thumb.height = 1;
      }
      r.thumb = null;
      delete r.stretchPreview;
      delete r.progressivePreview;
      delete r.progressiveDN;
      delete r.previewPixelsDeferred;
      r.src = null;
      r.stats = null;
      r.probe = null;
      r.status = '预览已释放，点击重新加载';
      previewUse.delete(r.id);
    }
    for (const id of previewUse.keys()) {
      if (!residentIds.has(id)) previewUse.delete(id);
    }
  }, { flush: 'post' });

  /* 交替对比的口径收口：列表/活动图变了以后，配对不能还指着旧 id。
     - 活动图换了（用户点列表、拖入、Batch 跟随）→ 以新活动图为参考图重新配一对；
     - 配对里有一张被关掉 → 停表、清配对，由胶囊说明原因（不静默替用户选一张）。
     切图时 `noteUserIntent` 已经先暂停，这里只负责重配，不会「自动接着播」。 */
  watch(
    () => [compareMode.value, activeId.value,
      recs.value.map((r) => r.id).join(',')] as const,
    () => {
      if (compareMode.value !== 'flicker') return;
      const p = flickerPair.value;
      if (!p) return;
      const live = (id: number) => recs.value.some((r) => r.id === id);
      if (!live(p.a) || !live(p.b)) {
        stopFlicker();
        flickerPair.value = null;
        flickerIndex.value = 0;
        // 另一张还在、活动图也还在 → 按当前活动图重新配一对，别让模式卡在「无配对」。
        // 连活动图都没了（清空列表）就保持空配对，等用户下次打开。
        if (activeRec.value) rebuildFlickerPair();
        renderTick.value++;
        return;
      }
      if (p.a !== activeId.value) {
        stopFlicker();
        rebuildFlickerPair();
        renderTick.value++;
      }
    },
    { flush: 'post' },
  );

  const activeRec = computed<ViewerRec | null>(() =>
    recs.value.find((r) => r.id === activeId.value) || null,
  );

  const gifKey = 'sr.loadingGif';
  function gifPosition(axis: string) {
    const key = gifKey + axis;
    const saved = Number(typeof localStorage === 'undefined' ? 25 : localStorage.getItem(key) ?? 25);
    const value = ref(Number.isInteger(saved) && saved >= 0 && saved <= 100 ? saved : 25);
    watch(value, n => localStorage.setItem(key, String(n)));
    return value;
  }
  const gifX = gifPosition('X');
  const gifY = gifPosition('Y');
  const loadingGif = ref(typeof localStorage !== 'undefined' && localStorage.getItem(gifKey) === '1');
  const gifDiv = computed(() => {
    const rec = activeRec.value;
    return rec ? previewRequestDiv(rec, rec.stageKind, rec.previewPanSize) : null;
  });
  watch(loadingGif, enabled => localStorage.setItem(gifKey, enabled ? '1' : '0'));
  watch(() => {
    if (!loadingGif.value) return null;
    const rec = activeRec.value;
    return rec?.thumb && !rec.previewOnly && rec.sceneId
      ? JSON.stringify([rec.sceneId, rec.srcRev, gifX.value, gifY.value, gifDiv.value]) : null;
  }, (key, _, cleanup) => {
    if (!key) return;
    const id = encodeURIComponent(activeRec.value!.sceneId!);
    const url = joinBase(loadSrConfig().apiBase, `/api/scenes/${id}/loading-gifs?div=${gifDiv.value}&x=${gifX.value}&y=${gifY.value}`);
    const timer = setTimeout(() => {
      void fetch(url, { method: 'POST' }).then(response => {
        if (!response.ok) console.warn('GIF 导出请求失败', response.status);
      }).catch(error => console.warn('GIF 导出请求失败', error));
    }, 500);
    cleanup(() => clearTimeout(timer));
  });

  const fineTuneCompare = shallowRef<{ id: number; version: string; before: TileSource; after: TileSource;
    stats: Awaited<ReturnType<typeof fetchAssetTileStats>> } | null>(null);
  const fineTuneCompareVersion = ref<FineTuneCompareVersion>('after');
  const fineTuneCompareWanted = ref<FineTuneCompareVersion>('after');
  const fineTuneCompareOpening = ref(false);
  let fineTuneCompareRequest: AbortController | undefined;
  const fineTuneCompareIdentity = computed(() => {
    const rec = activeRec.value;
    return compareMode.value === 'off' && rec?.thumb && rec.sceneId && rec.srcRev && !rec.previewOnly
      ? JSON.stringify([rec.id, rec.sceneId, rec.srcRev]) : null;
  });
  const fineTuneCompareAvailable = ref(false);
  function closeFineTuneCompare(message?: string) {
    fineTuneCompareRequest?.abort();
    fineTuneCompareRequest = undefined;
    fineTuneCompareOpening.value = false;
    fineTuneCompare.value = null;
    fineTuneCompareVersion.value = fineTuneCompareWanted.value = 'after';
    if (message) showToast(message);
  }
  watch(fineTuneCompareIdentity, (identity, _, cleanup) => {
    closeFineTuneCompare();
    fineTuneCompareAvailable.value = false;
    if (!identity) return;
    const [, scene, revision] = JSON.parse(identity) as [number, string, string];
    const request = new AbortController();
    cleanup(() => request.abort());
    void fetchFineTunePair(scene, revision, request.signal, true).then(result => {
      if (!request.signal.aborted) fineTuneCompareAvailable.value = result.available;
    }).catch(() => { /* A missing or invalid version remains unavailable. */ });
  }, { flush: 'post' });

  async function toggleFineTuneCompare() {
    if (fineTuneCompare.value || fineTuneCompareOpening.value) { closeFineTuneCompare(); return; }
    const identity = fineTuneCompareIdentity.value;
    if (!identity || !fineTuneCompareAvailable.value) return;
    const [id, scene, revision] = JSON.parse(identity) as [number, string, string];
    const request = new AbortController();
    fineTuneCompareRequest = request;
    fineTuneCompareOpening.value = true;
    try {
      const pair = await fetchFineTunePair(scene, revision, request.signal);
      if (!pair.available || pair.revision !== revision || pair.after.sourceRev !== revision) {
        fineTuneCompareAvailable.value = false;
        throw new Error('微调对比版本已失效');
      }
      const [before, after] = await Promise.all([openTileSource(pair.before, request.signal), openTileSource(pair.after, request.signal)]);
      if (!before?.info.displayProfiles || !after?.info.displayProfiles || before.key === after.key
          || before.info.width !== after.info.width || before.info.height !== after.info.height
          || after.info.width !== activeRec.value?.W || after.info.height !== activeRec.value?.H) {
        throw new Error('无法核对微调对比的原生瓦片');
      }
      const stats = await fetchAssetTileStats(pair.after, after.info.band, request.signal);
      if (stats.rasterVersion !== after.info.rasterVersion) throw new Error('微调对比的显示版本已变化');
      if (!request.signal.aborted && fineTuneCompareIdentity.value === identity) {
        fineTuneCompare.value = markRaw({ id, version: pair.version, before, after, stats });
      }
    } catch (error) {
      if (!request.signal.aborted && fineTuneCompareIdentity.value === identity) {
        closeFineTuneCompare(error instanceof Error ? error.message : '无法打开微调对比');
      }
    } finally {
      if (fineTuneCompareRequest === request) {
        request.abort();
        fineTuneCompareRequest = undefined;
        fineTuneCompareOpening.value = false;
      }
    }
  }
  async function selectFineTuneCompare(version: FineTuneCompareVersion) {
    const pair = fineTuneCompare.value;
    const rec = activeRec.value;
    if (!pair || !rec?.srcRev || !rec.sceneId || version === fineTuneCompareWanted.value) return;
    fineTuneCompareWanted.value = version;
    fineTuneCompareRequest?.abort();
    const request = new AbortController();
    fineTuneCompareRequest = request;
    const invalidate = () => {
      if (request.signal.aborted || fineTuneCompare.value !== pair) return;
      fineTuneCompareAvailable.value = false;
      closeFineTuneCompare('微调对比版本已失效，已恢复正式成品');
    };
    try {
      if (!(await fetchFineTunePair(rec.sceneId, rec.srcRev, request.signal, true)).available) invalidate();
    } catch (error) {
      if (error instanceof FineTuneRequestError && [403, 404, 409, 410, 422].includes(error.status)) invalidate();
    } finally {
      if (fineTuneCompareRequest === request) fineTuneCompareRequest = undefined;
    }
  }
  const fineTuneCompareSources = computed(() => {
    const pair = fineTuneCompare.value;
    const rec = activeRec.value;
    if (!pair || !rec || rec.id !== pair.id || rec.srcRev !== pair.after.asset.sourceRev || compareMode.value !== 'off') return null;
    const display = fineTuneCompareDisplay(rec.tileDisplay ?? rec.paintedMode ?? 'equal', pair.stats);
    return { before: withTileDisplay(pair.before, display), after: withTileDisplay(pair.after, display) };
  });

  /** 当前这张图**实际**的拉伸模式 —— 工具栏下拉显示它。
     不是 stretchMode：那份全局值只决定「新打开的图用什么起手」（盘阵场景另有
      起手值，见 startStretch），一张图画过之后就以它自己的 paintedMode 为准。
      没画过（paintedMode 还是 null）才回退到起手值，下拉不至于空着。 */
  const activeStretch = computed<StretchMode>(() => {
    const rec = activeRec.value;
    if (!rec) return stretchMode.value;
    return rec.paintedMode ?? startStretch(rec.route, stretchMode.value);
  });

  /** 某一格上摆着哪张 rec。**单屏时与 `activeRec` 同源** —— 于是渲染器只有
      `panes` 一个输入，不必分「单屏走老路、分屏走新路」。 */
  function recForSide(side: 'A' | 'B'): ViewerRec | null {
    if (!split.value) {
      // 交替对比：画布上摆着的是「当前可见那张」，不是 activeRec（它固定为参考图）。
      if (compareMode.value === 'flicker' && side === 'A') {
        return flickerCurrentRec.value ?? activeRec.value;
      }
      return activeRec.value;
    }
    const id = side === 'A' ? paneA.value : paneB.value;
    return id === null ? null : recs.value.find((r) => r.id === id) ?? null;
  }

  /** 渲染器的唯一输入：单屏 = 一个铺满的格子（`length === 1` 走逐字保留的快速
      路径），分屏 = 左右两格。 */
  const panes = computed<Pane[]>(() => {
    const { w, h } = canvasSize.value;
    if (!split.value) {
      const flicker = compareMode.value === 'flicker';
      return [{
        side: 'A', rect: { x: 0, y: 0, w, h },
        view: flicker ? flickerDisplayView.value : viewA.value,
        rec: recForSide('A'), active: true,
      }];
    }
    const r = splitRects(splitRatio.value, w, h);
    return [
      { side: 'A', rect: r.a, view: viewA.value, rec: recForSide('A'), active: activeSide.value === 'A' },
      { side: 'B', rect: r.b, view: viewB.value, rec: recForSide('B'), active: activeSide.value === 'B' },
    ];
  });

  function hiddenFlickerPanes(): Pane[] {
    if (compareMode.value !== 'flicker') return [];
    const a = flickerRefRec.value, b = flickerAltRec.value;
    if (!a?.thumb || !b?.thumb) return [];
    const shown = panes.value[0];
    if (flickerIndex.value === 1) return [{ ...shown, rec: a, view: flickerView.value }];
    return [{ ...shown, rec: b, view: remapViewForImage(flickerView.value,
      { w: a.thumb.width, h: a.thumb.height }, { w: b.thumb.width, h: b.thumb.height },
      shown.rect.w, shown.rect.h) }];
  }

  /* ---------------- 归位（placeRec）：新图进哪一格 ---------------- */

  /** 把这 id 放进它该在的格子，并让它成为活动侧。**整套放置规则就这一个函数**：
   *
   *  - 单屏（关闭 / 点选对比）→ 唯一格子，直接顶掉当前这张。于是「点选对比拖进来
   *    就覆盖当前这张」不需要任何特判。
   *  - 分屏 + 给了 side（拖放位置）→ 落那一格；
   *  - 分屏 + 没给 side（文件列表点击 / 盘阵栏 / 待修复清单「打开」）→ 落活动侧。
   *
   *  分屏的那一支（进哪一格、要不要互换、目标格空着怎么办）全在纯函数
   *  `lib/compare.placeInSplit` 里 —— 它是判据，值得单测；这里只把结果写进响应式状态。
   *
   *  返回「目标格换了一张图」（= 那一格的视口需要重新适配）。调用方据此决定要不要
   *  `fit()` —— 同一张图留在原格时不重适配，用户的缩放不该被一次多余的点选抹掉。 */
  /** 一张 rec 属于哪个场景目录（盘阵 POSIX）。中间产物的 `lqPath` 是空的 —— 它不
   *  可提交 —— 但 `sceneDir` 有，而「用户在看的这一景」两个都算。 */
  function sceneDirOf(r: ViewerRec | null | undefined): string | null {
    return r?.sceneDir ?? r?.lqPath ?? null;
  }

  /** 记下「用户当前打开的这一景」。拖 jpg 时当 `anchor` 递给后端（见 tryLinkScenes）。 */
  function noteSceneDir(r: ViewerRec | null | undefined): void {
    const d = sceneDirOf(r);
    if (d) lastSceneDir = d;
  }

  function placeRec(id: number, side?: 'A' | 'B'): boolean {
    noteSceneDir(recs.value.find((r) => r.id === id));      // 换进来的那张
    if (!split.value) {
      const changed = paneA.value !== id;
      paneA.value = id;
      paneB.value = null;
      activeSide.value = 'A';
      activeId.value = id;
      return changed;
    }
    const r = placeInSplit(paneA.value, paneB.value, id, side ?? null, activeSide.value);
    paneA.value = r.paneA;
    paneB.value = r.paneB;
    activeSide.value = r.side;
    activeId.value = id;
    return r.moved;
  }

  /** 切图/切侧时的公共重置。`activate` 与 `setActiveSide` 共用 —— 两处各写一遍
      迟早漂移，漏一个就是「云量卡还挂着上一张的数」。 */
  function switchActive(id: number, doFit = false) {
    if (activeId.value !== id) stopViewAnim();
    marker.value = null;
    activeId.value = id;
    clearRoiSel();                   // 侧舱选择/统计随图失效
    clearCloud();                    // 云量数字/红叠随图失效（随后 refresh 补回）
    if (drawMode.value) {
      pendingPts.value = null;
      pendingRect.value = null;
      hoverPt.value = null;
    }
    const rec = recs.value.find((r) => r.id === id);
    if (rec && rec.thumb) {
      if (doFit) fit();
      refreshCloudStats(true);
    }
  }

  /** 手动切活动侧（点分屏的另一半）。
   *  **刻意不调 `activate`**：两格本来就都显示着自己的图，切的是「哪一侧在响应
   *  掩码/云量/任务状态」，不该重新解码、重新适配、惊动侧舱。 */
  function setActiveSide(side: 'A' | 'B') {
    if (!split.value || activeSide.value === side) return;
    const id = side === 'A' ? paneA.value : paneB.value;
    if (id === null) return;               // 空侧没什么可切的，忽略（点击退化为平移）
    // 绘制期间不让活动侧落到不可绘制的那张（分屏里点产物那一半就是这条路）：
    // 掩码只认活动侧（见 enterDraw），放过去就等于「在产物上画掩码」。
    // 不静默忽略 —— 点了没反应比一句说明更让人迷惑。
    const next = recs.value.find((r) => r.id === id) ?? null;
    if (drawMode.value && !canDrawOn(next)) {
      showToast('绘制掩码中：活动侧停在可绘制的那张图（' +
        (next?.stageLabel ?? '产物') + '不能画掩码），先点「完成」再切');
      return;
    }
    noteUserIntent();
    activeSide.value = side;
    switchActive(id);
    renderTick.value++;
  }

  /* ---------------- 分屏适配 ---------------- */

  /** 每格当前的 ViewState 是**按哪个缩略图尺寸**算出来的（null = 这格没适配过 / 现在空着）。
   *
   *  换图时靠它决定「该 remap 还是该 fit」—— 它记的就是「此前摆在这格的是多大的图」。
   *  `activate` 与 `afterPixels` 这两条换图路径是**异步**的（.jpg 要先解码），把账记在
   *  这里就不必跨 await 传「上一张是谁」。
   *
   *  **非响应式**：只参与判断，不进渲染 —— 画布尺寸、比例、视图各自有 ref 在管它。 */
  const viewFor: { A: { w: number; h: number } | null; B: { w: number; h: number } | null }
    = { A: null, B: null };

  function setSideView(side: 'A' | 'B', v: ViewState) {
    if (side === 'B') viewB.value = v; else viewA.value = v;
  }

  /** 外部组件（鹰眼）改某一格的视口。交替对比只有一份视口，且 `panes[0].view` 在
   *  第二张时是**换算出来的临时对象** —— 直接改它不会留下任何状态，必须走这里。 */
  function setPaneView(side: 'A' | 'B', v: ViewState) {
    stopViewAnim();
    noteViewGesture();
    if (compareMode.value === 'flicker') view.value = v;
    else setSideView(side, v);
    renderTick.value++;
  }

  /** 这一格适配后的目标视图；同时记下 `viewFor`（记账与「是否立即落位」无关）。
     空白格（没图 / 没像素）返回 null，**不记账** —— 「这格没适配过」正是
     「往空格里拖图该老实 fit」的判据。 */
  function fitTarget(side: 'A' | 'B'): ViewState | null {
    const rec = recForSide(side);
    const image = rec?.thumb ?? rec?.progressivePreview;
    if (!image) return null;
    const rect = rectForSide(side);
    viewFor[side] = { w: image.width, h: image.height };
    return fitRaster(rec, image.width, image.height, rect.w, rect.h);
  }

  function fitRaster(rec: ViewerRec | null, tw: number, th: number, w: number, h: number) {
    return fitView(tw, th, w, h, rec?.tileSource ? nativePreviewScale(tw, th, rec.W, rec.H, 1) : 1);
  }

  /** 只适配某一格（按它自己的视口矩形），立即落位。 */
  function fitSide(side: 'A' | 'B') {
    stopViewAnim();
    const v = fitTarget(side);
    if (v) setSideView(side, v);
  }

  /** 两格各自适配 —— 进分屏、回正、画布尺寸变化时用。半幅是新的视口，
     沿用全幅那次的适配两边都不对。 */
  function fitBoth() {
    fitSide('A');
    fitSide('B');
  }

  /* ---------------- 视图缓动（双击适配 / 回正） ----------------

     只对**一次性归位**插值；滚轮与拖动永远即时 —— 画 ROI、对像素时指针与影像必须
     一一对应，缓动会把这段对应关系拖慢一拍。用户一动手就 stop（滚轮/平移/换图/
     改比例都会调它），后续手势不会和动画抢 viewA/viewB。

     动画只写 viewA/viewB；渲染、ROI 描边、云量红叠、分屏裁剪都读同一份状态，
     中间帧天然对齐，不会出现「影像走了、标注没跟上」。
     系统偏好减少动画时直接落位（与样式层的 prefers-reduced-motion 同口径）。 */
  let viewAnimId = 0;
  let viewAnimFrame: number | null = null;
  const viewAnimating=ref(false);

  function prefersReducedMotion(): boolean {
    try {
      return typeof matchMedia === 'function'
        && matchMedia('(prefers-reduced-motion: reduce)').matches;
    } catch { return false; }
  }

  function stopViewAnim() {
    viewAnimating.value=false;
    viewAnimId++;
    if (viewAnimFrame !== null) {
      if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(viewAnimFrame);
      viewAnimFrame = null;
    }
  }

  function animateViewsTo(
    targets: { A?: ViewState; B?: ViewState; F?: ViewState }, duration = VIEW_FIT_MS,
    ease = easeOutCubic,
  ) {
    stopViewAnim();
    const toA = targets.A;
    const toB = targets.B;
    const toF = targets.F;
    if (!toA && !toB && !toF) { renderTick.value++; return; }

    if (typeof requestAnimationFrame !== 'function' || prefersReducedMotion()) {
      if (toA) viewA.value = { ...toA };
      if (toB) viewB.value = { ...toB };
      if (toF) flickerView.value = { ...toF };
      renderTick.value++;
      return;
    }

    const fromA = { ...viewA.value };
    const fromB = { ...viewB.value };
    const fromF = {...flickerView.value};
    viewAnimating.value=true;
    const id = viewAnimId;
    const t0 = performance.now();
    const step = (now: number) => {
      if (id !== viewAnimId) return;                 // 被新动画或手势接管
      noteViewGesture();
      const p = Math.min(1, Math.max(0, (now - t0) / duration));
      const e = ease(p);
      if (toA) viewA.value = lerpView(fromA, toA, e);
      if (toB) viewB.value = lerpView(fromB, toB, e);
      if (toF) flickerView.value = lerpView(fromF, toF, e);
      renderTick.value++;
      viewAnimFrame = p < 1 ? requestAnimationFrame(step) : null;
      if(p===1)viewAnimating.value=false;
    };
    viewAnimFrame = requestAnimationFrame(step);
  }

  function captureNavigationView():ViewHistoryEntry|null {
    if(!canvasAttached.value||busy.value||!panes.value.some(p=>p.rec?.thumb))return null;
    const flicker=compareMode.value==='flicker',ref=flickerRefRec.value;
    const entry:ViewHistoryEntry={mode:compareMode.value,active:activeSide.value,panes:panes.value.map(p=>{
      const r=flicker?ref:p.rec,v=flicker?flickerView.value:p.view;
      const w=r?.thumb?.width??0,h=r?.thumb?.height??0;
      return {side:p.side,id:r?.id??null,revision:r?.srcRev??'',cx:w?(p.rect.w/2-v.ox)/(w*v.scale):0,cy:h?(p.rect.h/2-v.oy)/(h*v.scale):0,zoom:w?v.scale*w/r!.W:1};
    })};
    if(flicker){entry.altId=flickerAltRec.value?.id;entry.altRevision=flickerAltRec.value?.srcRev??'';entry.showingAlt=flickerShowingAlt.value;}
    return entry;
  }
  function navigationViewAvailable(entry:ViewHistoryEntry):boolean {
    return entry.mode===compareMode.value&&(entry.mode!=='flicker'||entry.panes[0].id===flickerRefRec.value?.id&&entry.altId===flickerAltRec.value?.id)&&entry.panes.every(p=>p.id===null||recs.value.some(r=>r.id===p.id&&r.thumb&&(r.srcRev??'')===p.revision))&&
      (entry.altId===undefined||recs.value.some(r=>r.id===entry.altId&&r.thumb&&(r.srcRev??'')===entry.altRevision));
  }
  function restoreNavigationView(entry:ViewHistoryEntry):boolean {
    if(!navigationViewAvailable(entry)||drawMode.value||busy.value)return false;
    noteUserIntent();stopViewAnim();
    const flicker=entry.mode==='flicker';
    if(flicker){
      setTourLayer(!!entry.showingAlt);
    }else{
      paneA.value=entry.panes.find(p=>p.side==='A')?.id??null;
      paneB.value=entry.mode==='split'?entry.panes.find(p=>p.side==='B')?.id??null:null;
      activeSide.value=entry.active;
      const id=entry.active==='A'?paneA.value:paneB.value;
      if(id!==null)switchActive(id);
    }
    const targets:{A?:ViewState;B?:ViewState;F?:ViewState}={};
    for(const p of entry.panes){
      const r=recs.value.find(r=>r.id===p.id);if(!r?.thumb)continue;
      const rect=rectForSide(p.side),scale=p.zoom*r.W/r.thumb.width;
      targets[flicker?'F':p.side]={scale,ox:rect.w/2-p.cx*r.thumb.width*scale,oy:rect.h/2-p.cy*r.thumb.height*scale};
      viewFor[p.side]={w:r.thumb.width,h:r.thumb.height};
    }
    animateViewsTo(targets,VIEW_HISTORY_MS);return true;
  }

  /** **换图**之后那一格的适配：对比模式下按相对视野搬过去，其余情况老实 fit。
   *
   *  `side` = 这张图落在哪一格（`placeRec` 之后 `activeSide` 就是它）。
   *  `viewFor[side]` 为空 = 这一格此前空着（进分屏时的右格）或从没适配过 → 老实 fit，
   *  否则用户会看到一张缩在左上角的图。 */
  function fitAfterImageChange(side: 'A' | 'B', rec: ViewerRec) {
    if (!rec.thumb) return;
    // 交替对比：画布上那只是参考图，只改 flickerView；viewA/viewB 保持原样。
    if (compareMode.value === 'flicker') {
      const size = { w: rec.thumb.width, h: rec.thumb.height };
      const { w, h } = canvasSize.value;
      const prev = viewFor.A;
      flickerView.value = prev
        ? remapViewForImage(flickerView.value, prev, size, w, h)
        : fitRaster(rec, size.w, size.h, w, h);
      viewFor.A = size;
      return;
    }
    const rect = rectForSide(side);
    const size = { w: rec.thumb.width, h: rec.thumb.height };
    const prev = viewFor[side];
    const cur = side === 'B' ? viewB.value : viewA.value;
    setSideView(side, (compareOn.value && prev)
      ? remapViewForImage(cur, prev, size, rect.w, rect.h)
      : fitRaster(rec, size.w, size.h, rect.w, rect.h));
    viewFor[side] = size;
  }

  /** 解码/取图完成后的收尾。旧写法是 `if (activeId === rec.id) { fit(); … }`——
     分屏下这张可能在**非活动侧**解码完成，那样那一格的 ViewState 会停在 {1,0,0}
     （图缩在左上角）。所以改成「显示着这张 rec 的格子各适配一次」。

     2026-09-20：两块都改走 `fitAfterImageChange` —— 对比模式下换图不再把用户的
     缩放与位置抹掉（按相对视野搬过去）。关闭模式 `compareOn` 为假，仍然走 `fit()`。 */
  function afterPixels(rec: ViewerRec, previousSize?: { w: number; h: number }) {
    if (activeId.value === rec.id || (split.value && (paneA.value === rec.id || paneB.value === rec.id))) stopViewAnim();
    updateMaskGrid(rec);
    // 交替对比：只有**参考图**的视口由 flickerView 保管，另一张靠换算。
    // 不走下面分屏那套写 viewA/viewB 的路 —— 那会把「退出后恢复原视口」破坏掉。
    if (compareMode.value === 'flicker') {
      const p = flickerPair.value;
      if (p && rec.id === p.a && rec.thumb) {
        const size = { w: rec.thumb.width, h: rec.thumb.height };
        const { w, h } = canvasSize.value;
        flickerView.value = previousSize
          ? remapViewForImage(flickerView.value, previousSize, size, w, h)
          : fitRaster(rec, size.w, size.h, w, h);
        viewFor.A = size;
      }
      refreshCloudStats();
      refreshRoiStats();
      renderTick.value++;
      return;
    }
    if (previousSize && rec.thumb) {
      for (const side of ['A', 'B'] as const) {
        if ((side === 'A' ? paneA.value : paneB.value) !== rec.id) continue;
        const rect = rectForSide(side);
        const size = { w: rec.thumb.width, h: rec.thumb.height };
        const current = side === 'B' ? viewB.value : viewA.value;
        setSideView(side, remapViewForImage(current, previousSize, size, rect.w, rect.h));
        viewFor[side] = size;
      }
      refreshCloudStats();
      refreshRoiStats();
      renderTick.value++;
      return;
    }
    if (split.value) {
      if (paneA.value === rec.id) fitAfterImageChange('A', rec);
      if (paneB.value === rec.id) fitAfterImageChange('B', rec);
      if (activeId.value === rec.id) refreshCloudStats();
      renderTick.value++;
      return;
    }
    if (activeId.value === rec.id) {
      if (compareOn.value) fitAfterImageChange('A', rec);
      else fit();
      refreshCloudStats();
      renderTick.value++;
    }
  }

  /* ---------------- 模式切换 ---------------- */

  /** 进分屏：自动收起右侧栏，并记住用户此前的展开状态（退出时还原）。
      只记第一次 —— 从点选切到分屏不该把已经记住的手动状态覆盖掉。 */
  function collapseRailForCompare() {
    if (ctxRailPrevOpen.value === null) ctxRailPrevOpen.value = ctxRailOpen.value;
    ctxRailOpen.value = false;
    saveCtxRailOpen(false);
  }
  function restoreRailAfterCompare() {
    if (ctxRailPrevOpen.value === null) return;
    ctxRailOpen.value = ctxRailPrevOpen.value;
    saveCtxRailOpen(ctxRailOpen.value);
    ctxRailPrevOpen.value = null;
  }

  /* ---------------- 交替对比：配对、计时、预加载 ---------------- */

  /** 进入交替对比。返回 false = 没有可用的当前图，模式没变。 */
  function setTourLayer(alternate: boolean) {
    pauseFlicker();
    if (!flickerReady.value) return false;
    flickerIndex.value = alternate ? 1 : 0;
    renderTick.value++;
    return true;
  }
  function setTourCamera(v: ViewState) {
    flickerView.value = v;
    renderTick.value++;
  }
  /** Exploratory viewing never implies a shared pixel grid or permission to submit SR. */
  async function openPreviewPair(aId: number, bId: number, silent = false, wanted?: () => boolean): Promise<boolean> {
    if (drawMode.value || aId === bId) return false;
    const a = recs.value.find(r => r.id === aId), b = recs.value.find(r => r.id === bId);
    if (!a || !b) return false;
    const intent = userIntentSeq.value;
    try { await Promise.all([a.thumb ? undefined : loadCardPixels(a), b.thumb ? undefined : loadCardPixels(b)]); }
    catch (e) { showErr(String(e)); return false; }
    if (wanted?.() === false || intent !== userIntentSeq.value || drawMode.value || !a.thumb || !b.thumb ||
      !recs.value.includes(a) || !recs.value.includes(b)) return false;
    const apply = () => {
      setCompareMode('split', silent);
      paneA.value = aId; paneB.value = bId; activeSide.value = 'A';
      switchActive(aId); splitLinked.value = false;
      fitBoth(); renderTick.value++;
    };
    if (silent) withSilentIntent(apply); else apply();
    return true;
  }

  /** Both cached previews must be ready before changing the visible pair. */
  function selectTourPair(aId:number,bId:number) {
    const a=recs.value.find(r=>r.id===aId),b=recs.value.find(r=>r.id===bId);
    if(!a?.thumb||!b?.thumb||precisePairReason(a,b))return false;
    // 预览按各自分辨率缩放，尺寸取整会让比例差几个像素；按宽高比容差放行，
    // 远大于 1% 的偏差仍拒绝，避免共享同一视口时出现可见的纵向漂移。
    if(aspectDeviation(a.thumb.width,a.thumb.height,b.thumb.width,b.thumb.height)>FLICKER_ASPECT_TOLERANCE)return false;
    if(registrationRefusal(flickerMeta(a),flickerMeta(b)))return false;
    const previous=compareMode.value==='flicker'?flickerRefRec.value:activeRec.value;
    const previousView=compareMode.value==='flicker'?flickerView.value:viewA.value;
    pauseFlicker();stopViewAnim();
    flickerView.value=previous?.thumb?remapViewForImage(previousView,{w:previous.thumb.width,h:previous.thumb.height},{w:a.thumb.width,h:a.thumb.height},canvasSize.value.w,canvasSize.value.h):{...viewA.value};
    flickerFromSplit=false;flickerEnterActiveId=activeId.value;
    flickerPair.value={a:aId,b:bId};flickerIndex.value=0;compareMode.value='flicker';renderTick.value++;
    return true;
  }
  /** 差异定位：把同景候选装成身份卡片（只建身份，不取像素）。
   *
   *  与 `loadTourImage` 的区别：不要求 `tourIdentity` —— 差异分析只需要宽高与场景
   *  身份；`/siblings` 的 `items`（本体 / 本轮产物 / NOSR）没有巡览证据，但照样应
   *  出现在差异定位的可选列表里。返回 rec id；身份不全（无 id / 尺寸未知）返回 null。 */
  function ensureSceneImage(item:SceneSibling,res:SceneSiblings):number|null {
    const W=item.tourIdentity?.width??item.W,H=item.tourIdentity?.height??item.H;
    if(!item.id||!item.exists||!W||!H)return null;
    const meta:SceneOpenMeta={name:item.name??item.id,W,H,sceneId:item.id,lqPath:res.lqPath,sceneDir:res.lqPath,srcRev:item.srcRev??null,stageKind:item.kind,previewPanSize:siblingPanSize(res)};
    return insertSceneCard(meta,siblingRow(res,item));
  }

  /** 差异定位：确保某张卡片已有像素；本来就打开的返回 true。
   *  取图走「点开卡片」同一条路（含进度遮罩与失败提示），不另开一条链路。 */
  async function ensureCardPixels(id:number):Promise<boolean> {
    const rec=recs.value.find(r=>r.id===id);
    if(!rec||rec.pending)return false;
    if(rec.thumb&&materializePreviewPixels(rec))return true;
    if(!rec.card)return false;
    await loadCardPixels(rec);
    return !!rec.thumb&&materializePreviewPixels(rec);
  }

  async function loadTourImage(item:SceneSibling,res:SceneSiblings,stillWanted:()=>boolean=()=>true) {
    if(!item.id||!item.tourIdentity||!item.exists)throw new Error('影像身份不完整');
    const row=siblingRow(res,item);
    const meta:SceneOpenMeta={name:item.name!,W:item.tourIdentity.width,H:item.tourIdentity.height,sceneId:item.id,lqPath:res.lqPath,sceneDir:res.lqPath,srcRev:item.srcRev,stageKind:item.kind,previewPanSize:siblingPanSize(res)};
    const id=insertSceneCard(meta,row),rec=recs.value.find(r=>r.id===id)!;
    if(!rec.thumb||rec.srcRev!==item.srcRev){rec.card=markRaw({row,meta});await fetchCardPixels(rec,stillWanted);}
    if(!stillWanted())throw new Error('配对载入已取消');
    if(!rec.thumb||rec.srcRev!==item.srcRev)throw new Error('影像预览版本不匹配，请重新载入配对');
    rec.tourIdentity=tourImageFromEvidence(id,item.tourIdentity,rec.srcRev);
    return id;
  }
  /** 用一对指定影像进入交替对比（差异定位候选清单的「双图交替」）。
   *
   *  与 `selectTourPair` 的区别：不要求巡览身份（tourIdentity），只要求像素就绪、
   *  同宽高比、`registrationRefusal` 放行 —— 差异定位本来就只处理同网格的一对图。 */
  function openComparePair(aId: number, bId: number): boolean {
    const a = recs.value.find((r) => r.id === aId);
    const b = recs.value.find((r) => r.id === bId);
    if (!a?.thumb || !b?.thumb || a.id === b.id) return false;
    if (precisePairReason(a, b)) return false;
    if (registrationRefusal(flickerMeta(a), flickerMeta(b))) return false;
    const previous = compareMode.value === 'flicker' ? flickerRefRec.value : activeRec.value;
    const previousView = compareMode.value === 'flicker' ? flickerView.value : viewA.value;
    pauseFlicker();
    stopViewAnim();
    flickerView.value = previous?.thumb
      ? remapViewForImage(previousView,
        { w: previous.thumb.width, h: previous.thumb.height },
        { w: a.thumb.width, h: a.thumb.height },
        canvasSize.value.w, canvasSize.value.h)
      : { ...viewA.value };
    flickerFromSplit = false;
    flickerEnterActiveId = activeId.value;
    flickerPair.value = { a: aId, b: bId };
    flickerIndex.value = 0;
    compareMode.value = 'flicker';
    compareList.value = seedCompareList(recs.value.map((r) => r.id));
    void prepareFlickerPixels();
    renderTick.value++;
    return true;
  }

  function enterFlickerMode(): boolean {
    const active = activeRec.value;
    if (!active) {
      showToast('先打开一张影像，再进入交替对比');
      return false;
    }
    const wasSplit = split.value;
    flickerFromSplit = wasSplit;
    let partnerId: number | null = null;
    if (wasSplit) {
      // 分屏里用户已经摆好两张 → 就用这对，不再自作主张换一张。
      const other = paneA.value === active.id ? paneB.value : paneA.value;
      if (other !== null && other !== active.id) partnerId = other;
    }
    if (partnerId === null) {
      const partner = pickFlickerPartner(
        flickerMeta(active),
        recs.value.map((r) => flickerMeta(r)),
      );
      if (partner) partnerId = partner.id;
    }
    flickerPair.value = partnerId === null ? null : { a: active.id, b: partnerId };
    flickerIndex.value = 0;
    flickerEnterActiveId = active.id;
    // 分屏的半幅视口不能直接搬到整块画布（会缩在左上角）→ 参考图重新适配；
    // 单屏本来就是这个视口，原样接过来，进入模式时画面不跳。
    flickerView.value = wasSplit && active.thumb
      ? fitRaster(active, active.thumb.width, active.thumb.height, canvasSize.value.w, canvasSize.value.h)
      : { ...viewA.value };
    if (active.thumb) viewFor.A = { w: active.thumb.width, h: active.thumb.height };
    compareMode.value = 'flicker';
    compareList.value = seedCompareList(recs.value.map((r) => r.id));
    // 分屏期间收起的右栏**保持收起**：交替对比仍是看图模式，展开它会改画布宽度、
    // 触发一次重新适配，刚接过来的视口会跳。退出到单屏模式时再还原（见 setCompareMode）。
    void prepareFlickerPixels();
    renderTick.value++;
    return true;
  }

  /** 预加载配对里还没像素的那张（「一键解析」的懒卡）。已有像素时是空操作。 */
  async function prepareFlickerPixels(): Promise<void> {
    const p = flickerPair.value;
    if (!p) return;
    for (const id of [p.a, p.b]) {
      if (compareMode.value !== 'flicker') return;   // 期间用户已经切走了
      if (flickerPair.value !== p) return;           // 配对换了
      const rec = recs.value.find((r) => r.id === id);
      if (!rec || rec.thumb || !rec.card) continue;
      await loadCardPixels(rec);
    }
    if (compareMode.value === 'flicker' && flickerPair.value === p) renderTick.value++;
  }

  function clearFlickerTimer(): void {
    if (flickerTimer !== null) {
      clearTimeout(flickerTimer);
      flickerTimer = null;
    }
  }

  function scheduleFlickerTick(): void {
    clearFlickerTimer();
    if (!flickerPlaying.value) return;
    flickerTimer = setTimeout(() => {
      flickerTimer = null;
      if (!flickerPlaying.value || compareMode.value !== 'flicker') return;
      // 页面隐藏 / 系统要求减少动态效果 → 停，不继续在后台闪。
      if ((typeof document !== 'undefined' && document.hidden) || prefersReducedMotion()) {
        pauseFlicker();
        return;
      }
      flickerIndex.value = flickerIndex.value === 0 ? 1 : 0;
      marker.value = null;             // 红叉属于上一张图，翻面后不能留在新图上
      renderTick.value++;
      scheduleFlickerTick();
    }, flickerIntervalMs.value);
  }

  function startFlicker(): boolean {
    if (compareMode.value !== 'flicker') return false;
    if (flickerPlaying.value) return true;
    if (!flickerReady.value) {
      if (flickerReason.value) showToast(flickerReason.value);
      return false;
    }
    if (prefersReducedMotion()) {
      showToast('系统已开启「减少动态效果」，不自动交替；可以手动查看两张图');
      return false;
    }
    flickerPlaying.value = true;
    scheduleFlickerTick();
    return true;
  }

  /** 暂停：画面停在当前这一帧（不回到 pair[0]）。 */
  function pauseFlicker(): void {
    clearFlickerTimer();
    if (flickerPlaying.value) {
      flickerPlaying.value = false;
      renderTick.value++;
    }
  }

  function stopFlicker(): void {
    clearFlickerTimer();
    flickerPlaying.value = false;
  }

  function toggleFlicker(): void {
    if (flickerPlaying.value) pauseFlicker(); else startFlicker();
  }

  function setFlickerInterval(ms: number): void {
    const next = parseFlickerInterval(ms);
    if (next === flickerIntervalMs.value) return;
    flickerIntervalMs.value = next;
    saveFlickerInterval(next);
    if (flickerPlaying.value) scheduleFlickerTick();   // 下一拍就按新节拍走
  }

  /** 配对成员被关掉 / 活动图换了 → 重新定一对（播放在调用方先停）。 */
  function rebuildFlickerPair(): void {
    if (compareMode.value !== 'flicker') return;
    const active = activeRec.value;
    if (!active) { flickerPair.value = null; return; }
    const partner = pickFlickerPartner(flickerMeta(active), recs.value.map((r) => flickerMeta(r)));
    flickerPair.value = partner ? { a: active.id, b: partner.id } : null;
    flickerIndex.value = 0;
    // 活动图就是刚换上的这张。若 `activate` 已经按相对视野把 flickerView 换过来了
    // （viewFor.A 与新图尺寸一致），原样保留；否则老实适配，别让图缩在左上角。
    if (active.thumb) {
      const size = { w: active.thumb.width, h: active.thumb.height };
      const prev = viewFor.A;
      const { w, h } = canvasSize.value;
      flickerView.value = prev && prev.w === size.w && prev.h === size.h
        ? flickerView.value
        : fitRaster(active, size.w, size.h, w, h);
      viewFor.A = size;
    } else {
      flickerView.value = { ...viewA.value };
    }
    void prepareFlickerPixels();
  }

  /** 切「关闭 / 点选对比 / 分屏对比 / 交替对比」。 */
  function setCompareMode(mode: CompareMode, silent = false) {
    const next = parseCompareMode(mode);
    if (next === compareMode.value) return;
    if (!silent) noteUserIntent();
    stopViewAnim();
    const wasSplit = split.value;
    const wasFlicker = compareMode.value === 'flicker';
    const wasOff = compareMode.value === 'off';
    // **刻意不再 exitDraw()**（2026-09-22）：对比模式下可以继续画掩码（活动侧那张），
    // 切模式不该把用户画了一半的框丢掉。pendingRect/pendingPts 存的是原图像素坐标，
    // 换了视口也仍然指着同一片影像区域，所以留着是对的。

    if (next === 'flicker') {
      if (!enterFlickerMode()) return;
      return;
    }

    // 离开交替对比：停表、丢掉配对。**viewA/viewB 一直没被改过**，
    // 所以分屏/单屏的原始视口天然还在。
    const flickerWasFromSplit = flickerFromSplit;
    const flickerActiveChanged = wasFlicker
      && flickerEnterActiveId !== null && activeId.value !== flickerEnterActiveId;
    let flickerExitSize: { w: number; h: number } | null = null;
    if (wasFlicker) {
      const pair = flickerPair.value;
      const ref = flickerRefRec.value;
      flickerExitSize = ref?.thumb ? { w: ref.thumb.width, h: ref.thumb.height } : null;
      flickerFromSplit = false;
      flickerEnterActiveId = null;
      stopFlicker();
      flickerPair.value = null;
      flickerIndex.value = 0;
      if (next === 'split') {
        paneA.value = pair?.a ?? activeId.value;
        paneB.value = pair?.b ?? null;
        viewFor.A = null;
        viewFor.B = null;
        activeSide.value = 'A';
      }
    }

    if (next === 'split') {
      if (!wasSplit && !wasFlicker) {
        // 进分屏：当前这张进左格，右格空着等拖入。两侧都是新视口 → 两边重新适配。
        paneA.value = activeId.value;
        paneB.value = null;
        viewFor.B = null;                  // 右格空着 = 没适配过（往它里面落图该老实 fit）
        activeSide.value = 'A';
      }
      compareMode.value = next;
      compareList.value = seedCompareList(recs.value.map((r) => r.id));
      collapseRailForCompare();
      fitBoth();
      if (wasOff) void maybePrefetchCompare();
      renderTick.value++;
      return;
    }

    if (wasSplit) {
      // 退出分屏：留下**此前活动侧**那张（单屏显示它），重新适配整幅。
      const keep = recForSide(activeSide.value);
      compareMode.value = next;
      paneB.value = null;
      viewFor.B = null;
      activeSide.value = 'A';
      if (keep) { paneA.value = keep.id; activeId.value = keep.id; }
      restoreRailAfterCompare();
      if (next === 'off') { compareList.value = []; stopPrefetch(); }
      fit();                               // 重记 viewFor.A（单屏视口，全幅）
      renderTick.value++;
      return;
    }

    // 关闭 ↔ 点选（含「从交替对比退到这两种」）：单屏语义不变，只换模式与清单播种。
    compareMode.value = next;
    if (next === 'off') {
      compareList.value = [];
      paneB.value = null;
      viewFor.B = null;
      activeSide.value = 'A';
      paneA.value = activeId.value;
      stopPrefetch();
    } else {
      paneA.value = activeId.value;
      paneB.value = null;
      viewFor.B = null;
      activeSide.value = 'A';
      compareList.value = seedCompareList(recs.value.map((r) => r.id));
      if (wasOff) void maybePrefetchCompare();
    }
    // 右栏若因进分屏被收起，离开对比时还原。画布宽度变了会由 ResizeObserver →
    // setCanvasSize 走既有的重新适配；宽度没变时**不 fit** —— 交替期间 viewA/viewB
    // 一个数都没动，用户进入前的缩放/位置原样还在，这里再 fit 一次反而把它抹了。
    if (wasFlicker) {
      restoreRailAfterCompare();
      if (flickerWasFromSplit) {
        // 从分屏进来的那对：viewA/viewB 是半幅视口，退到单屏要重新适配整幅
        // （与 split→off 同口径）。
        fit();
      } else if (flickerActiveChanged && flickerExitSize) {
        // 交替期间用户切过图：单屏该显示**新活动图 + 刚才看到的视口**，
        // 而不是换图前那张的旧视口（viewA 一直没被交替写过，直接读会错位）。
        viewA.value = { ...flickerView.value };
        viewFor.A = flickerExitSize;
      }
      // 没切过图 → viewA 就是进入前的状态，一个数都不用动。
    }
    renderTick.value++;
  }

  function setCmpStripOpen(open: boolean) {
    cmpStripOpen.value = !!open;
  }

  /* ---------------- 设置浮层 ---------------- */

  const settingsOpen = ref(false);
  const dnSweep = ref(false);
  const dnOutput = ref('');
  const singleSrUInt16 = ref(false);
  const singleSrModel = ref('');
  const autoSubmission = ref(isAutoSubmissionEnabled());
  function setAutoSubmission(enabled: boolean) {
    autoSubmission.value = enabled;
    saveAutoSubmission(enabled);
  }
  function setSettingsOpen(open: boolean) {
    settingsOpen.value = !!open;
  }

  /** 本地预览缓存的**代数**：内容一变就 +1，设置浮层那一行靠它保持实时。
   *
   *  不做成「把 stats() 挂成响应式」：那样每次取图都要重算一次渲染。代数只在缓存
   *  一进一出时各响一次（见 lib/api.ts 的 watchPreviewCache），而**它必须响** ——
   *  改缓存的那颗按钮（预取开关）就在那一行上面，不响的话用户永远看不到自己刚触发
   *  的那一次，只会得出「预取没生效，缓存始终是 0 项」。 */
  const previewCacheRev = ref(0);
  watchPreviewCache(() => { previewCacheRev.value++; });

  /* ---------------- 对比模式后台预取（用户开关，默认关） ----------------

     进对比模式时提前把同场景另两类图的预览取到本地：真机上切图的等待几乎全在
     「取一份几 MB 的盘阵 jpg」上，提前取好就是零等待。

     **绝不触发服务端生成预览**：只取 `hasPreview && previewDiv === div` 的那几类
     （服务端已经现成生成好的那份），判据本身就把「会重新生成的」挡在外面 —— 真机上
     「我什么都没点，盘阵却在读大图」是件让人不安的事。开关默认关，装好后行为
     与没有这个功能时完全一样。 */

  const cmpPrefetchOn = ref(loadCmpPrefetch());
  /** 上一次预取干了什么（设置浮层里那个开关下面一行）。**空串 = 还没跑过**。
   *
   *  为什么要说出来：预取的合格项是「盘上已有一份现成预览」，第一次打开某个场景时
   *  这个集合**本来就是空的**（另两类还没人生成过）。这时缓存行会如实停在 0 项，用户
   *  无从分辨「没东西可预取」与「预取坏了」—— 所以结果必须自己讲出来。 */
  const prefetchNote = ref('');
  /** 已经预取过的 `sceneId|档位`。同一个场景 + 同一档位只做一次。
   *  离开对比模式时清空 —— 那时 blob 缓存可能也被清过，重进该重取一遍。 */
  const prefetched = new Set<string>();
  /** 代数计数：离开对比模式 / 换场景就 +1，在飞的预取自己发现过期就收手。
   *  取图的两个 API 都不收 AbortSignal（它们要兼容静态 URL 那条支路），
   *  所以取消做成「不开始下一项」而不是「掐断在飞的那个」。 */
  let prefetchGen = 0;

  function setCmpPrefetch(on: boolean) {
    const next = !!on;
    if (next === cmpPrefetchOn.value) return;
    cmpPrefetchOn.value = next;
    saveCmpPrefetch(next);
    if (next) void maybePrefetchCompare();   // 当场打开就当场开始，不用等下次切图
    else stopPrefetch();                     // 关掉就收手，并把上一次的结果行擦掉
  }

  /** 收手：离开对比模式、或活动图不再是盘阵场景时调。 */
  function stopPrefetch() {
    prefetchGen++;
    prefetched.clear();
    prefetchNote.value = '';
  }

  /** 预取同场景另两类图的预览。三道门：对比模式 + 开关开 + 活动图有 sceneId。 */
  async function maybePrefetchCompare(): Promise<void> {
    if (!compareOn.value || !cmpPrefetchOn.value) return;
    const sid = activeSceneId();
    if (!sid) return;
    const override = previewDivOverride.value;
    const key = sid + '|' + (override ?? 'auto');
    if (prefetched.has(key)) return;
    prefetched.add(key);                    // 先记上：免得连着几次 activate 各起一轮
    const my = prefetchGen;
    const cfg = loadSrConfig();
    let res: SceneSiblings;
    try {
      res = await apiSceneSiblings(cfg, sid);
    } catch {
      prefetchNote.value = '预取没问成：同场景三类图没查到';
      return;                               // 预取失败不打扰用户，点的时候照旧会去取
    }
    if (my !== prefetchGen || override !== previewDivOverride.value) return;
    const pan = siblingPanSize(res);
    // 只挑「服务端已有一份现成预览、且档位对得上」的那几类，且**没开着的**。
    const todo = res.items.filter((it) => it.exists && it.id && it.name
      && it.W != null && it.H != null
      && it.hasPreview && it.previewDiv === previewRequestDiv(it, it.kind, pan)
      && !recs.value.some((r) => r.sceneId === it.id));
    if (!todo.length) {
      prefetchNote.value = '这次没有可预取的：另两类在盘上还没有现成预览'
        + '（预取不触发生成预览，打开过一次之后就有了）';
      return;
    }
    let done = 0;
    for (const it of todo) {
      if (my !== prefetchGen || override !== previewDivOverride.value) return;
      prefetchNote.value = `正在预取 ${done + 1}/${todo.length}…`;
      try {
        // 顺序取（并发 1）：真机上别同时读几份盘阵预览。
        // **不传 onPhase**：预取不该占用遮罩，用户此刻在看别的。
        await fetchSceneJpg(cfg, siblingRow(res, it), previewRequestDiv(it, it.kind, pan));
        done++;
      } catch {
        /* 单张失败就跳过，接着取下一张 */
      }
    }
    if (my !== prefetchGen) return;
    prefetchNote.value = done === todo.length
      ? `已预取 ${done} 项，切图不必现取`
      : `预取了 ${done}/${todo.length} 项（其余没取到）`;
  }

  /* ---------------- 分隔比例 ---------------- */

  /** 设比例。**同时持久化**：一次 localStorage 写 20 字节，比这次改动触发的重绘
      便宜得多，不值得为它多开一个 commit 接口。 */
  function setSplitRatio(r: number) {
    stopViewAnim();
    const next = clampSplitRatio(r, canvasSize.value.w);
    if (next === splitRatio.value) return;
    noteUserIntent();
    splitRatio.value = next;
    saveSplitRatio(next);
    renderTick.value++;
  }

  /** 回正：比例回 0.5 **且两侧重新适配**。只把线挪回中间而不重新适配，会让两侧
      各留一半旧视口，看起来像「图被裁掉了」。
      **分隔线即时归位**（线是指针的视觉参照，缓动会让人觉得没跟上手），只让两侧
      影像用 140ms 缓动到新视口；e2e 在 150ms 后读状态，这个时长留得出余量。 */
  function resetSplit() {
    splitRatio.value = clampSplitRatio(DEFAULT_SPLIT_RATIO, canvasSize.value.w);
    saveSplitRatio(splitRatio.value);
    const a = fitTarget('A');
    const b = fitTarget('B');
    animateViewsTo({ A: a ?? undefined, B: b ?? undefined }, VIEW_RESET_MS);
  }

  /* ---------------- 落位提示 ---------------- */

  /** 落位提示的开关，**每次 dragover 续期一次**（500ms 没再来就自己熄）。
      用超时而不是 dragenter/dragleave 计数：指针穿过画布上的子元素时计数会失配，
      提示就卡住了。drop / dragend / window blur 会立即清掉它。
      **刻意不碰 renderTick** —— dragover 是高频事件，每次重绘整张画布没有必要，
      overlay 是 Vue 组件，读 dragHint 自己会重渲。 */
  const DRAG_HINT_TTL = 500;
  function setDragHint(active: boolean, side: 'A' | 'B' | null) {
    if (dragHintTimer) { clearTimeout(dragHintTimer); dragHintTimer = null; }
    if (!active) {
      if (dragHint.value.active || dragHint.value.side !== null) {
        dragHint.value = { active: false, side: null };
      }
      return;
    }
    const next = { active: true, side };
    dragHint.value = next;
    dragHintTimer = setTimeout(() => {
      dragHintTimer = null;
      dragHint.value = { active: false, side: null };
    }, DRAG_HINT_TTL);
  }

  /* ---------------- 侧栏卡片拖进画布（2026-09-21） ---------------- */

  /** 页面内拖放的载荷类型：侧栏文件卡（值为 `rec.id`）。
   *
   *  **刻意不用 `text/plain`**：画面上拖一段选中的文字、拖个链接也都是 text/plain，
   *  那两种落进画布什么都不该发生。自定义 MIME 同时也是 TifCanvas 的落图门 ——
   *  `dataTransfer.types` 在 dragover 阶段就能读到（浏览器不让读值，但类型名给读），
   *  所以落位提示能跟拖文件时一样提前亮。 */
  const REC_MIME = 'application/x-sr-rec';

  /** 卡片开始被拖：只在 dataTransfer 里放一张「票」（rec.id），**不搬像素**。
   *  落位由 TifCanvas 的 `dropSide` 算，最终还走 `activate(id, side)` 那条老路
   *  （换格 / 适配 / 重绘 / 进点选清单它都做齐了）。 */
  function startRecDrag(rec: ViewerRec, e: DragEvent): void {
    if (rec.pending || !e.dataTransfer) return;
    e.dataTransfer.setData(REC_MIME, String(rec.id));
    e.dataTransfer.effectAllowed = 'copy';
  }

  /** 拖放结束（含中途按 Esc、拖出窗口）：熄掉落位提示。`drop` 自己也会熄一次，
   *  这条是兜底 —— 否则提示得等 500ms 超时。 */
  function endRecDrag(): void {
    setDragHint(false, null);
  }

  /* ---------------- 同景序号（卡片小标） ---------------- */

  const serialOpenedGroup = shallowRef<{ key: string } | null>(null);
  function imageGroupKey(directory?: string | null) {
    const name = directory?.split(/[\\/]/).filter(Boolean).at(-1) ?? '';
    const production = productionGroupName(name);
    return production ? 'production:' + production.replace(/\s+/g, '_').toUpperCase()
      : (directory ?? '').replace(/[/\\]+$/, '');
  }

  // 按侧栏收藏置顶后的首次出现顺序编号，业务关联仍使用组键。
  const sceneOrdinals = computed(() => {
    const numbers = new Map<string, number>();
    for (const rec of recsOrdered.value) {
      const key = imageGroupKey(rec.sceneDir || rec.lqPath);
      if (key && !numbers.has(key)) numbers.set(key, numbers.size + 1);
    }
    return numbers;
  });
  function sceneOrdinalOf(rec: ViewerRec, fallbackGroup = ''): number {
    const key = imageGroupKey(rec.sceneDir || rec.lqPath) || fallbackGroup;
    return sceneOrdinals.value.get(key) ?? 0;
  }

  /** 消息中心里的影像组身份：同组同缺项只留一条；未关联文件退回文件名。 */
  function messageGroupFor(rec: ViewerRec | null | undefined) {
    const groupKey = (rec ? imageGroupKey(rec.sceneDir) : '') || rec?.sceneDir || rec?.lqPath
      || rec?.name || 'current';
    const ordinal = rec ? sceneOrdinalOf(rec) : 0;
    return { groupKey, groupLabel: messageGroupLabel(groupKey, ordinal) };
  }

  watch(() => [activeRec.value, activeRec.value?.maskRois?.length] as const, ([rec, count]) => {
    if (rec && count) messages.dismiss(missingMaskMessageId(messageGroupFor(rec).groupKey));
  });

  /* ---------------- 点亮（右侧清单行 → 左侧卡片） ---------------- */

  /** 被「点亮」的卡片 id（《待修复清单》里点中某一行时落下来的那一景）。
   *
   *  **刻意与 `qclist.selName` 分开**，不做成它的 computed：`selName` 另有写者
   *  （`selectForScene` 的自动选中、导入/关闭时的复位），那些都不该让左侧列表滚一下；
   *  匹配基数也不同 —— `selName` 是「行名 1:1 相等」，点亮是「场景目录 1:N」（一景
   *  落两张卡：本体 + NOSR）。 */
  const litIds = ref<number[]>([]);
  /** 点亮代数：每次点亮 +1，FileList watch 它来滚动（**不 watch `litIds`**：同一批
   *  卡片被连着点亮两次时数组内容一样，watch 不会触发，用户按了第二次却什么都没发生）。 */
  const litTick = ref(0);

  /** 点亮场景目录末段落在 `cands` 里的**全部**卡片，返回被点亮的 id。
   *
   *  排在最前的那张是滚动的目标：**当前活动的那张**优先（用户此刻就在看它），
   *  其次是本体（可修复的那张），最后按列表顺序。 */
  function lightCards(cands: readonly string[]): number[] {
    const want = new Set(cands.filter(Boolean));
    if (!want.size) { clearLights(); return []; }
    const hit = recs.value.filter((r) => {
      const leaf = r.sceneDir ? pathLeafOf(r.sceneDir) : '';
      return !!leaf && want.has(leaf);
    });
    const first = hit.find((r) => r.id === activeId.value)
      ?? hit.find((r) => (r.stageKind ?? 'input') === 'input')
      ?? hit[0];
    const ids = first ? [first.id, ...hit.filter((r) => r.id !== first.id).map((r) => r.id)] : [];
    litIds.value = ids;
    if (ids.length) litTick.value++;
    return ids;
  }

  function clearLights(): void {
    if (litIds.value.length) litIds.value = [];
  }

  /* ---------------- 场景聚焦遮罩（Spotlight Focus） ----------------
     聚焦的是**左侧列表里的一整组卡**（同一场景目录：本体 + 产物），由《待修复清单》
     的选中行驱动。状态放在这里而不是 qclist：遮罩画在左侧，得按卡片 id 找 DOM；
     也不做成 `selName` 的 computed —— 那份会被自动选中/导入/关闭改写，而遮罩只该
     跟着「用户点了哪一行」走（谁触发谁负责调 `setSpotlight`/`clearSpotlight`）。 */

  const spotlightMode = ref<SpotlightMode>(readSpotlightMode());
  const canvasBackground = ref<ViewerBackground>(readViewerBackground());
  function setCanvasBackground(value:ViewerBackground):void {
    if(!isViewerBackground(value))return;
    canvasBackground.value=value;
    saveViewerBackground(value);
  }
  /** 三档遮罩模式立即生效并持久化（设置面板与组件共用这一个入口）。 */
  function setSpotlightMode(mode: SpotlightMode): void {
    if (spotlightMode.value === mode) return;
    spotlightMode.value = mode;
    saveSpotlightMode(mode);
  }

  /** 正在聚焦的卡片 id（一景可能多张）。空数组 = 没有聚焦。 */
  const spotlightIds = ref<number[]>([]);

  /** 候选场景名 → 列表里属于这些场景的**全部**卡片 id（不点亮、不滚动）。 */
  function sceneCardIds(cands: readonly string[]): number[] {
    const want = new Set(cands.filter(Boolean));
    if (!want.size) return [];
    return recs.value
      .filter((r) => {
        const leaf = r.sceneDir ? pathLeafOf(r.sceneDir) : '';
        return !!leaf && want.has(leaf);
      })
      .map((r) => r.id);
  }

  /** 设聚焦窗口。已经是这组卡时不换数组（Scroll/Resize 每条都调，内容没变就别触发重算）。
   *  已不在列表里的 id 顺手滤掉：拖走/删掉的那张不该撑着一个空窗口。 */
  function setSpotlight(ids: readonly number[]): void {
    const live = new Set(recs.value.map((r) => r.id));
    const next = ids.filter((id) => live.has(id));
    if (next.length === spotlightIds.value.length
        && next.every((id, i) => spotlightIds.value[i] === id)) return;
    spotlightIds.value = next;
  }

  function clearSpotlight(): void {
    if (spotlightIds.value.length) spotlightIds.value = [];
  }

  /** 列表删卡后把已消失的 id 滤掉（删的是别的卡时它是不动声色的 no-op）。 */
  function pruneSpotlight(): void {
    if (spotlightIds.value.length) setSpotlight(spotlightIds.value);
  }

  /* ---------------- 交互绘制源（LOD） ----------------
     16384 长边档位的缩略画布有上亿像素，Canvas2D 的 drawImage 没有 mipmap：
     整幅缩放时每一帧都从这张巨大源采样，真机上表现为缩放 / 拖拽一顿一顿。
     对策是按需从 thumb 生成一份长边 ≤4096 的副本 —— 手势期间只画它，停手 160ms
     再补一帧全分辨率；鹰眼本来就要缩到几百像素，也一直画它。副本只影响屏幕显示，
     DN、掩码坐标与统计仍走 rec.src 与元数据，换 thumb 时按引用自动作废旧副本。 */
  const SCREEN_PREVIEW_EDGE = 4096;
  const GESTURE_SETTLE_MS = 160;
  const gestureActive = ref(false);
  let gestureTimer: ReturnType<typeof setTimeout> | null = null;
  /** 缩略画布 → 降采样副本。键用 thumb 本身：换像素即换引用，旧副本自然作废。 */
  const screenPreviews = new WeakMap<object, KitCanvas>();

  function releaseScreenPreview(thumb: KitCanvas) {
    const copy = screenPreviews.get(thumb);
    if (!copy) return;
    screenPreviews.delete(thumb);
    copy.width = 1;
    copy.height = 1;
  }

  /** 小副本；原图长边不超过阈值时返回 null（直接用 thumb 更省）。 */
  function screenPreviewFor(rec: ViewerRec): KitCanvas | null {
    const thumb = rec.thumb;
    if (!thumb) return null;
    const edge = Math.max(thumb.width, thumb.height);
    if (edge <= SCREEN_PREVIEW_EDGE) return null;
    const cached = screenPreviews.get(thumb);
    if (cached) return cached;
    const scale = SCREEN_PREVIEW_EDGE / edge;
    const cv = browserKit.createCanvas(
      Math.max(1, Math.round(thumb.width * scale)),
      Math.max(1, Math.round(thumb.height * scale)),
    );
    const ctx = cv.getContext('2d');
    if (!ctx) return null;
    ctx.imageSmoothingQuality = 'medium';
    ctx.drawImage(thumb, 0, 0, cv.width, cv.height);
    screenPreviews.set(thumb, cv);
    return cv;
  }

  /** 手势（滚轮 / 拖动 / 归位动画 / 鹰眼拖视口）中置位；停手后补一帧全分辨率。 */
  function noteViewGesture(): void {
    gestureActive.value = true;
    if (gestureTimer !== null) clearTimeout(gestureTimer);
    gestureTimer = setTimeout(() => {
      gestureTimer = null;
      if (!gestureActive.value) return;
      gestureActive.value = false;
      renderTick.value++;            // 停手后的那一帧改用全分辨率
    }, GESTURE_SETTLE_MS);
  }

  /** 手势期间主画布该用的小源；不在手势中返回 null（保持全分辨率）。 */
  function gestureSourceFor(rec: ViewerRec, deviceScale: number): KitCanvas | null {
    if (!gestureActive.value || !rec.thumb) return null;
    const edge = Math.max(rec.thumb.width, rec.thumb.height);
    return edge * deviceScale <= SCREEN_PREVIEW_EDGE ? screenPreviewFor(rec) : null;
  }

  /* ---------------- 点选清单 ---------------- */

  /** 新拖入的图自动加入清单（幂等）。 */
  function noteCompareEntry(id: number) {
    if (!compareOn.value) return;
    compareList.value = addCompareEntry(compareList.value, id);
  }

  /** 「清除」：**只把这一条移出清单**。文件列表条目、像素、屏幕上那张、activeId
      都不动 —— 屏幕上那张继续显示，只是不再参与清单轮换。
      文件列表点击**不会**把它加回清单（只有新拖入或重新进入对比模式才会），
      这样「清除」才是粘住的。 */
  function clearCompareEntry(id: number) {
    compareList.value = removeCompareEntry(compareList.value, id);
  }

  /** 清单里的 rec（按 id 顺序，找不到的跳过 —— removeRec 会剪枝，这里是双保险）。 */
  const cmpListRecs = computed<ViewerRec[]>(() =>
    compareList.value
      .map((id) => recs.value.find((r) => r.id === id))
      .filter((r): r is ViewerRec => !!r),
  );

  async function selectClickCompareImage(id: number) {
    const rec = cmpListRecs.value.find(item => item.id === id) ?? (activeRec.value?.id === id ? activeRec.value : null);
    if (!rec || rec.pending || compareMode.value !== 'click') return;
    noteUserIntent();
    if (activeId.value === id) return;
    if (!rec.thumb && rec.card) {
      const intent = userIntentSeq.value;
      try {
        // 先把概览装入现有缓存，再交给 activate 映射当前视口。
        await fetchCardPixels(rec, () => recs.value.includes(rec), true);
      } catch (error) {
        if (intent === userIntentSeq.value) showToast('取图失败：' + (error instanceof Error ? error.message : String(error)));
        return;
      }
      if (intent !== userIntentSeq.value || compareMode.value !== 'click' || !rec.thumb || !compareList.value.includes(id)) return;
    }
    await activate(id, undefined, 'user', rec.detailDiv);
  }

  function setCtxRailOpen(open: boolean) {
    ctxRailOpen.value = !!open;
    saveCtxRailOpen(ctxRailOpen.value);
  }

  /* ---------------- 场景内快捷入口：三张图的廉价通道 ----------------

     为什么需要它：后端关联盘阵时是拿**场景输入影像的 stem** 去比用户拖进来的文件名
     （backend/api/app.py 的 `_fingerprint_mismatch`），产物叫 `<输入名>_<suffix>.tif`、
     `_NOSR` 更不必说，名字永远对不上 → 拖这两类进来必然 404，退回浏览器本地稀疏解码
     （真机大图几十秒、几百 MB，还拿不到 lqPath/sceneId，掩码没处写）。
     `/siblings` 恰好给了三类各自的 id，拿它调 `/preview` 就是服务端生成好的下采样 jpg。

     芯片绑**活动侧 rec 的 sceneId**：活动侧是本地文件（没有 sceneId）时整排禁用。 */

  /** 当前活动侧那张图的场景 id（没有 → null，芯片整排禁用）。 */
  function activeSceneId(): string | null {
    const rec = activeRec.value;
    return rec && rec.sceneId ? rec.sceneId : null;
  }

  /** 打开活动侧场景里的某一类图（input / product / nosr），落在活动侧。 */
  function previewRequestDiv(image: Parameters<typeof automaticPreviewDiv>[0], kind?: string, pan?: { W: number; H: number }) {
    const override = previewDivOverride.value;
    if (override == null) return automaticPreviewDiv(image);
    return imagePreviewDiv(override, kind, { W: image.W ?? 0, H: image.H ?? 0 }, pan);
  }
  function effectivePreviewDiv(rec:Pick<ViewerRec,'W'|'H'|'stageKind'|'sceneDir'|'previewPanSize'|'tileSource'>) {
    const pan=rec.sceneDir?recs.value.find(r=>r.sceneDir===rec.sceneDir&&r.stageKind==='input'&&r.W>0&&r.H>0):undefined;
    const div = previewRequestDiv(rec,rec.stageKind,pan??rec.previewPanSize);
    return rec.tileSource ? overviewDiv(rec.W, rec.H, div) : div;
  }
  function siblingPanSize(res:SceneSiblings) {
    const pan=res.items.find(item=>item.kind==='input'&&item.exists&&item.W&&item.H);
    return pan?{W:pan.W!,H:pan.H!}:undefined;
  }
  async function openSceneSibling(kind: SceneSibling['kind'] | 'old',
    resolved?: { scene: SceneSiblings; item: SceneSibling }): Promise<boolean> {
    const sid = activeSceneId();
    if (!sid) { showToast('先打开一张带盘阵关联的图，才能取同场景的其它图'); return false; }
    busy.value = true;
    showMask('正在查找同场景的图…', '输入 / 本轮超分产物 / NOSR / old', false);
    try {
      const res = resolved?.scene ?? await apiSceneSiblings(loadSrConfig(), sid, kind === 'old' ? 'old' : undefined);
      const item = resolved?.item ?? res.items.find((it) => it.kind === (kind === 'old' ? 'product' : kind));
      if (!item || !item.id || !item.exists) {
        // 「找不到」如实交代：把试过哪些名字一并说出来，别只说一句「没有」。
        const kindName = kind === 'input' ? '输入影像'
          : kind === 'product' ? '本轮超分产物' : kind === 'old' ? 'old 旧影像' : 'NOSR';
        // 两个类别的名字来源不同，试过的名字也就不是同一串：产物的名字靠 suffix，
        // NOSR 的名字由输入影像的 stem 拼（与 suffix 无关），各报各的。
        const cands = kind === 'nosr' ? res.nosrCandidates : res.productCandidates;
        const tried = cands.length
          ? '（试过 ' + cands.join(' / ') + '）' : '';
        const why = kind === 'product' && !res.suffix
          ? '—— 这个场景还没有可用的 suffix，拼不出产物名'
          : tried;
        showToast('盘阵上没有' + kindName + why);
        hideMask(); busy.value = false;
        return false;
      }
      if (item.W == null || item.H == null) {
        // 尺寸读不出来就不能开：掩码换算按 rec.W/H 建画布，0 会让掩码位置全错。
        showErr('「' + (item.name ?? kind) + '」读不出影像尺寸，不能打开');
        hideMask(); busy.value = false;
        return false;
      }
      // 已经开着这张就别去要像素了：`/preview` 是一次可能几 MB 的往返，而这张图的
      // 像素已经在 rec 里。判据与 `openSceneJpg` 的 `findRecByMeta` 同源（认 `sceneId`）
      // —— 同一个场景若开出两条 rec，两份 maskRois 就各写各的了。
      // 于是「同一枚芯片连点两次」= 一次 `/siblings`（仍要问，才知道它对应哪条 rec）+ 零次 `/preview`。
      const opened = recs.value.find((r) => r.sceneId === item.id);
      if (opened) {
        opened.previewPanSize=siblingPanSize(res);
        hideMask(); busy.value = false;
        await activate(opened.id, split.value ? activeSide.value : undefined);
        return true;
      }
      const row = siblingRow(res, item);
      const previewPanSize=siblingPanSize(res);
      const div=previewRequestDiv(item,item.kind,previewPanSize);
      const phase = (text: string) => {
        showMask('正在加载同场景的图…', text, false);
      };
      const tiled = /\.tiff?$/i.test(item.name ?? '')
        ? await fetchTiledSceneOverview(row, div, phase) : null;
      const blob = tiled?.blob ?? await fetchSceneJpg(loadSrConfig(), row, div, phase);
      hideMask(); busy.value = false;
      // 名字取 stem：与场景库那些行一个口径（列表里两个名字并排时不至于一个带后缀
      // 一个不带）。lqPath 用场景目录 —— 任务区靠它关联当前场景的队列行。
      // 环节照实带上：产物/NOSR**不是可修复对象**（掩码与 SR 都建在本体网格
      // 上），拖拽那条路进来的产物已经有这个字段了，这条入口没有的话，同一份产物
      // 就成了「拖进来不能改、芯片打开能改」两个说法。
      const stem = (item.name ?? kind).replace(/\.(tif|tiff|jpg|jpeg)$/i, '');
      await openSceneJpg({
        name: stem, W: item.W, H: item.H,
        sceneId: item.id, lqPath: res.lqPath, sceneDir: res.lqPath,
        serverMaskPath: null,
        stageKind: item.kind, stageSuffix: res.suffix,
        previewPanSize,
        srcRev: item.srcRev ?? null,
      }, blob, split.value ? activeSide.value : undefined, 'user', undefined, tiled);
      if (res.suffixFrom !== 'query') {
        showToast('suffix 用的是'
          + (res.suffixFrom === 'task' ? '「最近跑过的任务」' : '「配置缺省」')
          + ' ' + res.suffix + '，若与实际不符请核对');
      }
      return true;
    } catch (e) {
      hideMask(); busy.value = false;
      showErr('打开失败：' + (e instanceof Error ? e.message : String(e)));
      return false;
    }
  }

  /* ---------------- 文件打开（HTML openFiles/openOne） ---------------- */
  /** 选文件 / 拖入：TIF 走解码管线，.jpg/.jpeg 走显示就绪图片管线（§4.6）。
   *  `side` 只在分屏下由拖放位置给出（落在左半是 'A'、右半是 'B'）；选文件对话框、
   *  场景快捷入口、以及任何别的调用都不给 → 落活动侧。 */
  const importPanel = shallowRef<{
    mode: 'batch' | 'settings'; subtitle: string; selection: ImportSelection;
    options: { key: ImportType; label: string; counts?: Record<ImportSerial, number> }[];
    preferenceMismatch?: boolean;
  } | null>(null);
  const importSubmitting = ref(false);
  const importError = ref('');
  const importPreference = shallowRef(readImportTypes());
  const importSelection = computed<ImportSelection>(() => importPreference.value ?? {
    types: IMPORT_TYPES.map(option => option.key), serials: IMPORT_SERIALS.map(option => option.key),
  });

  function saveImportPreference(selection: ImportSelection) {
    const preference = {
      types: IMPORT_TYPES.map(option => option.key).filter(key => selection.types.includes(key)),
      serials: IMPORT_SERIALS.map(option => option.key).filter(key => selection.serials.includes(key)),
    };
    if (!preference.types.length || !preference.serials.length || !saveImportTypes(preference)) return false;
    importPreference.value = preference;
    return true;
  }
  let reviewImport: {
    promise: Promise<boolean>; finish: (confirmed: boolean) => void;
    commit?: (selection: ImportSelection) => number;
  } | null = null;
  let importQueue = Promise.resolve();
  let importRequest: AbortController | null = null;

  function showImportPanel(panel: NonNullable<typeof importPanel.value>, commit?: (selection: ImportSelection) => number) {
    sidebarCollapsed.value = false;
    let finish!: (confirmed: boolean) => void;
    const promise = new Promise<boolean>(resolve => { finish = resolve; });
    reviewImport = { promise, finish, commit };
    importPanel.value = panel;
    return promise;
  }

  function finishImportPanel(confirmed: boolean) {
    reviewImport?.finish(confirmed);
    reviewImport = null;
    importPanel.value = null;
    importSubmitting.value = false;
    importError.value = '';
  }

  async function confirmImportPanel(types: ImportType[], remember: boolean, serials?: ImportSerial[]) {
    const panel = importPanel.value;
    const review = reviewImport;
    if (!panel || !review || importSubmitting.value) return;
    const selection = {
      types: panel.options.map(option => option.key).filter(key => types.includes(key)),
      serials: IMPORT_SERIALS.map(option => option.key).filter(key => (serials ?? panel.selection.serials).includes(key)),
    };
    if (!selection.types.length || !selection.serials.length || (panel.mode === 'batch' && !panel.options.some(option =>
      selection.types.includes(option.key) && selection.serials.some(serial => option.counts?.[serial])))) return;
    importError.value = '';
    importSubmitting.value = true;
    const previous = panel.preferenceMismatch && remember ? readImportTypes() : null;
    const preference = previous ? { ...selection, types: IMPORT_TYPES.map(option => option.key).filter(key =>
      selection.types.includes(key) || (previous.types.includes(key) && !panel.options.some(option => option.key === key))),
    } : selection;
    if ((panel.mode === 'settings' || remember) && !saveImportPreference(preference)) {
      importError.value = panel.mode === 'settings' ? '未能保存本机导入偏好，请重试' : '未能保存本机偏好，可取消记住后重试';
      importSubmitting.value = false;
      return;
    }
    try {
      const count = await review.commit?.(selection);
      if (reviewImport !== review) return;
      if (count !== undefined) messages.showReceipt('已导入 ' + count + ' 张', 'import-images');
      finishImportPanel(true);
    } catch (error) {
      if (reviewImport !== review) return;
      importError.value = error instanceof Error ? error.message : '导入失败，请重试';
      importSubmitting.value = false;
    }
  }

  function cancelImportPanel() {
    if (!importSubmitting.value) finishImportPanel(false);
  }

  function openImportPreferences() {
    setSettingsOpen(false);
    sidebarCollapsed.value = false;
    if (importPanel.value) return;
    void showImportPanel({ mode: 'settings', subtitle: '',
      selection: importSelection.value,
      options: [...IMPORT_TYPES],
    });
  }

  function newImportCards(cards: readonly ImportCard[]) {
    const ids = new Set(recs.value.map(rec => rec.sceneId));
    const revisions = new Set(recs.value.map(rec => importRevisionKey(rec.sceneDir, rec.srcRev)).filter(Boolean));
    return cards.filter(({ row, meta }) => !ids.has(row.id)
      && !revisions.has(importRevisionKey(meta.sceneDir, row.srcRev)));
  }

  function matchesImportSelection(card: ImportCard, selection: ImportSelection) {
    return selection.types.includes(card.type) && selection.serials.includes(card.serial);
  }

  function commitImportBatch(cards: readonly ImportCard[], selection: ImportSelection, animate: boolean) {
    const selected = newImportCards(cards).filter(card => matchesImportSelection(card, selection));
    selected.forEach(({ row, meta, discovered }, index) => {
      const id = insertSceneCard(meta, row, undefined, true, animate ? cascadeDelay(index, selected.length) : undefined);
      const rec = recs.value.find(item => item.id === id)!;
      rec.srcRev = row.srcRev;
      if (discovered) {
        rec.discoveredTiff = true;
        rec.viewerRole = 'stage';
        rec.status = '待打开';
      }
    });
    return selected.length;
  }

  function serialSelection(cards: readonly ImportCard[]) {
    return cards.filter(card => matchesImportSelection(card, importSelection.value));
  }

  async function openSerialCards(cards: readonly ImportCard[]) {
    const selected = serialSelection(cards);
    if (!selected.length) return false;
    commitImportBatch(selected, importSelection.value, false);
    const first = selected.find(card => card.type === 'input') ?? selected[0];
    const revision = importRevisionKey(first.meta.sceneDir, first.row.srcRev);
    const rec = recs.value.find(item => item.sceneId === first.row.id
      || (revision && importRevisionKey(item.sceneDir, item.srcRev) === revision));
    if (!rec) return false;
    const key = imageGroupKey(rec.sceneDir);
    await activate(rec.id);
    if (!recs.value.includes(rec) || !rec.thumb) return false;
    serialOpenedGroup.value = { key };
    return true;
  }

  function queueImportBatch(sources: ImportSource[], anchor: string | null, side?: 'A' | 'B', listOnly = false) {
    const workspace = workspaceVersion.value;
    const unique = [...new Set(sources)];
    importQueue = importQueue.then(async () => {
      if (workspace !== workspaceVersion.value) return;
      const request = new AbortController();
      importRequest = request;
      try {
        const batch = await prepareImportBatch(unique, anchor, request.signal);
        if (request.signal.aborted) return;
        const smart = batch.cards.length > 0;
        if (reviewImport && newImportCards(batch.cards).length) await reviewImport.promise;
        if (request.signal.aborted) return;
        const cards = newImportCards(batch.cards);
        const saved = readImportTypes();
        const outsidePreference = saved ? cards.filter(card => card.requested && !matchesImportSelection(card, saved)) : [];
        if (cards.length && (!saved || outsidePreference.length)) {
          const options = IMPORT_TYPES.flatMap(option => {
            const matching = cards.filter(card => card.type === option.key);
            const production = matching.filter(card => card.serial === 'production').length;
            return matching.length ? [{ ...option, counts: { production, nonProduction: matching.length - production } }] : [];
          });
          const families = [...new Set(cards.map(card => card.family))].sort().join(' / ');
          const confirmed = await showImportPanel({ mode: 'batch',
            subtitle: `${families} 系列 · ${cards.length} 张 · ${options.length} 类`,
            preferenceMismatch: outsidePreference.length > 0,
            options, selection: {
              types: options.map(option => option.key).filter(key => !saved || saved.types.includes(key)
                || outsidePreference.some(card => card.type === key)),
              serials: IMPORT_SERIALS.map(option => option.key).filter(key => !saved || saved.serials.includes(key)
                || outsidePreference.some(card => card.serial === key)),
            },
          }, selection => commitImportBatch(cards, selection, true));
          if (!confirmed || request.signal.aborted) return;
        } else if (smart) {
          messages.showReceipt('已导入 ' + (saved ? commitImportBatch(cards, saved, false) : 0) + ' 张', 'import-images');
        }
        for (const { row, resolved } of batch.directPan) {
          if (request.signal.aborted) return;
          const id = insertSceneCard({ name: row.name, W: row.W!, H: row.H!, sceneId: row.id,
            sceneDir: resolved.dir, lqPath: null, srcRev: row.srcRev, previewOnly: true,
          }, { ...row, lq_path: null }, undefined, true);
          const rec = recs.value.find(item => item.id === id);
          if (rec && !rec.thumb) {
            rec.srcRev = row.srcRev;
            rec.viewerRole = 'other';
            rec.stageKind = undefined;
            rec.stageLabel = sceneImageLabel(undefined, undefined, rec.name, rec.sceneDir, 'other');
          }
          if (!smart && !listOnly) await activate(id, side);
        }
        const files = batch.ordinary.filter((source): source is File => source instanceof File);
        if (files.length) addOrdinaryFiles(files, side, listOnly || smart, anchor);
        for (const asset of batch.ordinary) {
          if (request.signal.aborted) break;
          if (!(asset instanceof File)) await openPreviewAsset(asset, smart);
        }
      } finally {
        if (importRequest === request) importRequest = null;
      }
    }).catch(error => {
      if (!isLoadAbort(error)) showErr(error instanceof Error ? error.message : String(error));
    });
    return importQueue;
  }

  function addFiles(fileList: FileList | File[] | File, side?: 'A' | 'B', listOnly = false) {
    const files = Array.from(fileList instanceof File ? [fileList] : fileList);
    const anchor = sceneDirOf(side ? recForSide(side) : activeRec.value) ?? lastSceneDir;
    if (files.some(file => file.size > 0 && isImportCandidate(file, anchor))) {
      void queueImportBatch(files, anchor, side, listOnly);
    } else addOrdinaryFiles(files, side, listOnly, anchor);
  }

  function importPickerAssets(assets: PreviewAsset[], anchor = sceneDirOf(activeRec.value) ?? lastSceneDir) {
    return queueImportBatch(assets, anchor);
  }

  const nativePicker = ref({ pending: false, paused: false, error: '', label: '' });
  let nativePickerControl: LoadControl | undefined;
  function stopNativePicker() { nativePickerControl?.stop(); }
  function toggleNativePickerPause() {
    const control = nativePickerControl;
    if (!control) return;
    if (control.paused) control.resume(); else control.pause();
    nativePicker.value.paused = control.paused;
  }
  async function completeNativePicker(token: string) {
    if (nativePickerControl) return;
    const control = new LoadControl();
    nativePickerControl = control;
    nativePicker.value = { pending: true, paused: false, error: '', label: '等待选择影像…' };
    const anchor = sceneDirOf(activeRec.value) ?? lastSceneDir;
    const assets: PreviewAsset[] = [];
    try {
      await waitPicker(token, control, state => {
        nativePicker.value.label = state.files.length ? state.files.map(file => {
          const status = file.state === 'error' ? '失败' : file.state === 'ready' ? '已就绪'
            : `${Math.floor(file.received / Math.max(1, file.size) * 100)}% 已上传`;
          return `${file.name}：${status}`;
        }).join('；') : '等待 Windows 文件选择框；未弹出时请停止并升级组件';
      }, async asset => { assets.push(asset); });
    } catch (error) {
      if (!isLoadAbort(error)) nativePicker.value.error = error instanceof Error ? error.message : String(error);
    } finally {
      nativePickerControl = undefined;
      nativePicker.value.pending = nativePicker.value.paused = false;
    }
    if (!control.signal.aborted && assets.length) await importPickerAssets(assets, anchor);
  }

  function addOrdinaryFiles(files: File[], side: 'A' | 'B' | undefined, listOnly: boolean, anchor: string | null) {
    const { tifs, imgs } = classifyImages(files);
    if (!tifs.length && !imgs.length) {
      showErr('没有识别到影像文件（支持 .tif/.tiff/.jpg/.jpeg）');
      return;
    }
    // 失效条目：资源管理器里还挂着，文件本体已删除/移动，浏览器拿到的是 0 字节
    // File。继续往下走只会被后端报成「文件大小无效」，这里先说清原因。
    const unreadable = [...tifs, ...imgs].filter(isZeroLengthImageFile);
    if (unreadable.length) showErr(zeroLengthImageMessage(unreadable.map((f) => f.name)));
    const readableTifs = tifs.filter((f) => !isZeroLengthImageFile(f));
    const readableImgs = imgs.filter((f) => !isZeroLengthImageFile(f));
    if (!readableTifs.length && !readableImgs.length) return;
    const dupOf = (f: File): ViewerRec | undefined => EXPERIMENT_TIFF.test(f.name) ? undefined :
      recs.value.find((r) => r.file.name === f.name && (r.previewAsset?r.size:r.file.size) === f.size);
    const queued: {id?:number;file?:File}[]=[];
    if (listOnly) {
      readableTifs.forEach(file => { if (!dupOf(file)) openOne(file, anchor); });
      readableImgs.forEach(file => { if (!dupOf(file)) openOne(file, anchor, 'img'); });
      return;
    }
    const productionFiles = readableTifs.filter(file => importFamily(file.name));
    // A browser picker provides names only. In a single-scene selection the
    // verified production file can anchor the short names in that same batch.
    const sceneFile = productionFiles.length === 1 && readableTifs.some(file => SHORT_IMPORT_TIFF.test(file.name))
      ? productionFiles[0] : undefined;
    let sceneFileId: number | undefined;
    if (sceneFile) {
      sceneFileId = openOne(sceneFile, anchor);
      queued.push({ id: sceneFileId });
    }
    readableTifs.forEach(file => { if (file !== sceneFile) queued.push({ id: openOne(file, anchor) }); });
    readableImgs.forEach((f) => {
      const dup = dupOf(f);
      queued.push(dup?{id:dup.id}:{file:f});
    });
    // One chooser batch shares the foreground instead of cancelling every
    // preceding upload as the next file is enqueued.
    void (async()=>{
      let verifiedScene: string | null = null;
      for(const item of queued){
        if(item.id!==undefined){
          const rec=recs.value.find(row=>row.id===item.id);if(!rec)return;
          if (verifiedScene && SHORT_IMPORT_TIFF.test(rec.name)) rec.dropAnchor = verifiedScene;
          await activate(item.id,side);
          if(!recs.value.includes(rec)||rec.status.startsWith('已停止'))return;
          if (item.id === sceneFileId && rec.serverSourceVerified) verifiedScene = rec.sceneDir ?? null;
        }else if(item.file){
          await openUploadedImage(item.file,side);
          if(recs.value.some(row=>row.file===item.file&&row.status.startsWith('已停止')))return;
        }
      }
    })().catch(error=>{if(!isLoadAbort(error))showErr(error instanceof Error?error.message:String(error));});
  }

  function openOne(file: File, dropAnchor?: string | null, route: ViewerRec['route'] = null):number {
    const rec: ViewerRec = {
      id: nextId++, file: markRaw(file), dropAnchor,
      probe: null, name: file.name, size: file.size,
      W: 0, H: 0, thumb: null, src: null, srcw: 0, srch: 0, nbands: 0, invert: false,
      stats: null, route, sceneId: null, lqPath: null,
      layout: '', status: '等待…', statusCls: '',
      paintedMode: null, maskRois: null, token: 0,
    };
    recs.value.push(rec);
    // 属性探测纳入受控解码，避免另起不可暂停的头部读取。
    return rec.id;
  }

  /* ---------------- 激活 / 解码（HTML activate + decodeGeoTiff/decodeUtif） ---------------- */
  function isPreviewTierReady(rec: ViewerRec, readyDiv?: number): boolean {
    return rec.detailDiv !== undefined
      && (rec.detailDiv === effectivePreviewDiv(rec) || rec.detailDiv === readyDiv);
  }

  /** 激活一条 rec。`side` 只在分屏下有意义（拖放位置算出来的那一半）；不给就是
      「落活动侧」（文件列表点击 / 盘阵栏 / 待修复清单「打开」都不给）。 */
  async function activate(id: number, side?: 'A' | 'B',
                          origin: 'user' | 'follow' = 'user', readyDiv?: number) {
    const rec = recs.value.find(r => r.id === id);
    if (!rec || rec.pending) return;
    const running = loadControlFor(rec);
    if (rec.discoveredTiff && running && !running.signal.aborted) return;
    if (imageLoadOwner && imageLoadOwner.rec !== rec) imageLoadOwner.control.stop();
    if (!rec.thumb || (!isPreviewTierReady(rec, readyDiv)
      && (rec.previewAsset || (rec.route === 'jpg' && rec.sceneId && rec.detailDiv !== undefined)
        || ['sparse', 'chunked', 'utif'].includes(rec.route ?? '')))) {
      return withImageLoad(rec, () => activateCore(id, side, origin, readyDiv), undefined);
    }
    return activateCore(id, side, origin, readyDiv);
  }
  async function activateCore(id: number, side?: 'A' | 'B',
                          origin: 'user' | 'follow' = 'user', readyDiv?: number) {
    if (origin === 'user') noteUserIntent();
    stopViewAnim();                       // 换图/切侧优先于缓动
    const rec = recs.value.find((r) => r.id === id);
    if (!rec || rec.pending) return;
    const already = activeId.value === id;
    const moved = placeRec(id, side);
    noteCompareEntry(id);                // 对比模式下露面的这张要进点选清单（幂等）
    const previewReady = isPreviewTierReady(rec, readyDiv);
    if (rec.previewAsset && (!rec.thumb || !previewReady)) {
      const loading = sidebarAssets.get(id);
      if (loading) {
        const owner = loadControlFor(rec);
        await loading.catch(() => {});
        if (!owner || owner.signal.aborted || loadControlFor(rec) !== owner || !recs.value.includes(rec)
          || (rec.thumb && isPreviewTierReady(rec, readyDiv))) return;
      }
      await loadPreviewAsset(rec,rec.previewAsset,loadControlFor(rec)!);return;
    }
    if (rec.thumb && rec.route === 'jpg' && rec.sceneId && rec.detailDiv !== undefined && !previewReady) {
      await reloadPreviewLevel(rec);return;
    }
    if (rec.thumb && ['sparse', 'chunked', 'utif'].includes(rec.route ?? '') && !previewReady) {
      await decodeRec(rec, true);
      return;
    }
    if (already && rec.thumb && (!rec.card || previewReady)) {
      // 已经是活动侧这张：只重画。**只有它真的换了格子才重新适配** ——
      // 同一张图留在原格时若也 fit，一次多余的点选就把用户的缩放抹了。
      // 换了格子（两格互换）也走 `fitAfterImageChange`：新格子的视口与图都换了，
      // 对比模式下按相对视野搬过去，与「换图」同一套规矩。
      if (moved) fitAfterImageChange(activeSide.value, rec);
      repaintOnActivate(rec);
      renderTick.value++;
      return;
    }
    marker.value = null;
    activeId.value = id;
    clearRoiSel();                      // 切换图像：侧舱选择/统计随图失效
    clearCloud();                       // 云量数字/红叠随图失效（解码/缓存分支随后 refresh 补回）
    if (drawMode.value) {
      pendingPts.value = null; pendingRect.value = null; hoverPt.value = null;
    }
    if (rec.thumb && (!rec.card || previewReady)) {
      repaintOnActivate(rec);
      // 分屏（对比）下换图保住用户的缩放与位置，其余情况看全幅；见 fitAfterImageChange。
      fitAfterImageChange(activeSide.value, rec);
      refreshCloudStats(true);       // 切回已解码文件 → 优先回显已有整景云量
      void maybePrefetchCompare();   // 对比模式里换了另一张 → 可能换了场景
      renderTick.value++;
      return;
    }
    // 「一键解析」批量入列的盘阵卡片：只有身份、没有像素（见 insertSceneCard）。
    // 第一次点它才去取图 —— 取法与拖入链同源（applySceneJpgToRec），所以点开之后
    // 这张卡与拖进来那张完全同类（含掩码坐标与提交 SR）。
    // **必须排在下面两条路之前**：这条路没有本地文件可解码，掉进 decodeRec 就会拿着
    // 那个 0 字节的 File 去 probeImage，报一句莫名其妙的「无法读取文件属性」。
    if (rec.card) { await loadCardPixels(rec); return; }
    if (rec.route === 'jpg' || rec.route === 'img') {
      // 保留文件/场景身份和掩码，只重建显示像素。
      const my = ++rec.token;
      try {
        const cv = await decodeJpgToCanvas(rec.file);
        if (rec.token !== my || !recs.value.includes(rec)) return;
        const d = sceneDecodeCanvas(cv.getContext('2d')!, cv.width, cv.height);
        rec.thumb = markRaw(cv as unknown as KitCanvas);
        rec.src = markRaw(d.src); rec.srcw = d.tw; rec.srch = d.th;
        rec.nbands = d.nbands; rec.stats = d.stats ? markRaw(d.stats) : null;
        paintStretch(rec, rec.paintedMode ?? startStretch(rec.route, stretchMode.value));
        rec.status = '已重新加载'; rec.statusCls = 'ok';
        afterPixels(rec);
      } catch (e) { if (rec.token === my) failRec(rec, e); }
      return;
    }
    // 未解码：先试着反推盘阵目录。**命中就直接用服务端生成的预览 JPG，不做本地解码** ——
    // 真机上一次全图解码要几十秒、几百 MB，而盘阵那份 1/2 预览已经在手边上；
    // 同时也避开了「本地图先画出来、几百毫秒后又被 JPG 换掉」的闪烁。
    // 盘阵场景（route='jpg'）不走这条路：它们的目录是 resolve 按绝对路径给出的
    // 权威值，而反推只能拿裸文件名去猜，猜出来的可能是另一个目录（同名不同景），
    // 拿它提交 SR 就是错的；tryLinkScenes 里也会再挡一次。
    // 未命中（盘阵上没有 / 指纹不符 / 后端不可达）才回落本地解码，能力不变。
    if (!rec.route && await tryLinkScenes(rec)) return;
    if (!recs.value.includes(rec)) return;      // 关联期间被移除了
    if (!rec.route && !rec.serverSourceVerified && !rec.preferLocalTiff && rec.file.size < LARGE_LOCAL_TIFF_BYTES) {
      const control = loadControlFor(rec)!;
      try {
        const asset = await uploadPreviewFile(rec.file, control, updateProgressUI);
        rec.previewAsset = markRaw(asset);
        await loadPreviewAsset(rec, asset, control);
        return;
      } catch (error) {
        if (isLoadAbort(error) || control.signal.aborted) throw error;
        delete rec.previewAsset;
        showToast('服务端临时 JPG 不可用，改用本地预览：' + (error instanceof Error ? error.message : String(error)));
      }
    }
    await decodeRec(rec);
    // 解完才有 sceneId（本地解码的那条路不会命中盘阵，这里多半直接返回）。
    void maybePrefetchCompare();
  }

  async function decodeRec(rec: ViewerRec, preserveView = false): Promise<void> {
    if (!loadControlFor(rec) || loadControlFor(rec)!.signal.aborted) return withImageLoad(rec, () => decodeRec(rec, preserveView), undefined);
    const control = loadControlFor(rec)!;
    const my = ++rec.token;                     // 领号：本地解码要接管像素了
    const div = previewDivOverride.value == null ? undefined : effectivePreviewDiv(rec);
    const previousSize = preserveView && rec.thumb ? { w: rec.thumb.width, h: rec.thumb.height } : undefined;
    busy.value = true;
    try {
    await control.checkpoint('读取本地 TIFF');
    showMask('正在生成本地 TIFF 预览…', rec.name, true);
    // All native image decoding and CPU-heavy sampling lives off the UI thread.
    if (typeof Worker !== 'undefined' && typeof OffscreenCanvas !== 'undefined') {
      let committed = false;
      let readyStatus = '';
      const wanted = () => imageLoadOwner?.control === control && !control.signal.aborted && rec.token === my && recs.value.includes(rec);
      const commitPixels = (result: LocalPixels) => {
        if (!wanted()) return;
        if (rec.serverSourceVerified && (rec.W !== result.W || rec.H !== result.H)) throw new Error('本地 TIFF 尺寸与已核对的服务端源不一致');
        const prior = previousSize ?? (rec.progressivePreview ? { w: rec.progressivePreview.width, h: rec.progressivePreview.height } : undefined);
        const cv = browserKit.createCanvas(result.srcw, result.srch);
        rec.dnDomain=result.dnDomain;
        const { rgba, paintedMode, ...pixels } = result;
        delete rec.progressivePreview;
        applyDecoded(rec, { ...pixels, thumb: cv }, my, prior, { rgba, mode: paintedMode });
        readyStatus = rec.status;
        delete rec.localPreviewJpeg;
        rec.layout = result.layout; rec.detailDiv = result.previewDiv ?? div ?? automaticPreviewDiv(result); committed = true;
      };
      const result = await decodeLocalFile(rec.file, div, rec.paintedMode ?? startStretch('sparse', stretchMode.value), control, f => {
        if (imageLoadOwner?.control === control) updateProgressUI(f);
      }, {
        preview: (frame: PreviewFrame) => {
          if (!wanted()) return;
          if (rec.serverSourceVerified && (rec.W !== frame.W || rec.H !== frame.H)) throw new Error('概览尺寸与已核对的服务端源不一致');
          let canvas = rec.progressivePreview;
          if (frame.kind === 'overview' || !canvas) {
            const scale = Math.min(1, 2048 / Math.max(frame.canvasWidth,frame.canvasHeight));
            canvas = browserKit.createCanvas(Math.max(1,Math.round(frame.canvasWidth*scale)), Math.max(1,Math.round(frame.canvasHeight*scale)));
            rec.progressivePreview = markRaw(canvas);
            if (!rec.thumb) {
              for (const p of panes.value.filter(p => p.rec === rec)) {
                setSideView(p.side, fitView(canvas.width, canvas.height, p.rect.w, p.rect.h));
              }
            }
          }
          const block = browserKit.createCanvas(frame.width, frame.rows);
          block.getContext('2d')!.putImageData(browserKit.createImageData(frame.rgba, frame.width, frame.rows), 0, 0);
          if (frame.kind === 'overview') canvas.getContext('2d')!.drawImage(block, 0, 0, canvas.width, canvas.height);
          else canvas.getContext('2d')!.drawImage(block, 0, 0, frame.width, frame.rows, 0,
            frame.y * canvas.height / frame.canvasHeight, canvas.width, frame.rows * canvas.height / frame.canvasHeight);
          if(frame.values&&frame.stats){
            if(frame.dnDomain)rec.dnDomain=frame.dnDomain;
            if(frame.kind==='overview'||!rec.progressiveDN){
              const scale=Math.min(1,1024/Math.max(frame.canvasWidth,frame.canvasHeight));
              const w=Math.max(1,Math.round(frame.canvasWidth*scale)),h=Math.max(1,Math.round(frame.canvasHeight*scale));
              rec.progressiveDN=markRaw({src:new Float32Array(w*h),w,h,nb:1,stats:frame.stats,invert:!!frame.invert});
            }
            const p=rec.progressiveDN;
            const y0=frame.kind==='overview'?0:Math.ceil(frame.y*p.h/frame.canvasHeight);
            const y1=frame.kind==='overview'?p.h:Math.min(p.h,Math.ceil((frame.y+frame.rows)*p.h/frame.canvasHeight));
            for(let y=y0;y<y1;y++)for(let x=0;x<p.w;x++){
              const sy=frame.kind==='overview'?Math.min(frame.rows-1,Math.floor(y*frame.rows/p.h)):
                Math.max(0,Math.min(frame.rows-1,Math.floor(y*frame.canvasHeight/p.h)-frame.y));
              p.src[y*p.w+x]=frame.values[sy*frame.width+Math.min(frame.width-1,Math.floor(x*frame.width/p.w))];
            }
            displaySamples.delete(p.src);
            validateDisplayDomain(rec);
            if(rec.displayStretch)renderDisplayStretch(rec,true);
          }
          renderTick.value++;
        },
        pixels: commitPixels,
      }, localTiffPreviewEdge(rec.file));
      await control.checkpoint();
      if (rec.token !== my || !recs.value.includes(rec)) return;
      if (!committed) commitPixels(result);
      if (result.jpeg) rec.localPreviewJpeg = markRaw(result.jpeg);
      if (result.exportError) showToast('影像已显示，本地 JPG 导出失败：' + result.exportError);
      rec.status = readyStatus + (result.exportError ? ' · 本地 JPG 导出失败' : ' · 本地 JPG 可下载');
      rec.statusCls = 'ok';
      return;
    }
    // Older environments retain the existing decoder with cooperative gates.
    let probe: ProbeInfo | null = null;
    try { probe = await control.wait(probeImage(rec.file), '读取 TIFF 属性'); } catch (e) { if (isLoadAbort(e)) throw e; probe = null; }
    rec.probe = probe;
    if(probe)rec.dnDomain={bits:probe.bits,sampleFormat:probe.sampleFormat};
    if (!probe) {
      if (rec.token !== my) return;             // 已过期：别覆盖新写者的状态
      rec.status = '解码失败：无法读取文件属性';
      rec.statusCls = 'err';
      if (activeId.value === rec.id) showErr('「' + rec.name + '」解码失败：无法读取文件属性');
      busy.value = false;
      return;
    }
    const source = new FileSource(rec.file, rec.name, control);
    try {
      const localDiv = div ?? automaticPreviewDiv(probe);
      const d = await decodeOne(source, probe, rec.file, browserKit, {
        previewDiv: localDiv, previewMaxEdge: localTiffPreviewEdge(rec.file),
        checkpoint: stage => control.checkpoint(stage),
        onOverlay: (title, sub, bar) => { if (imageLoadOwner?.control === control) showMask(title, sub, bar); },
        onProgress: (f) => {
          if (rec.token !== my || !recs.value.includes(rec)) throw new Error('预览请求已替换');
          if (activeId.value === rec.id) updateProgressUI(f);
        },
      });
      if (rec.token !== my || !recs.value.includes(rec)) return;
      rec.detailDiv = localDiv;
      applyDecoded(rec, d, my, previousSize);
      // 遮罩还盖着（finally 里才收）：把首次缩放那笔一次性重采样在这里付掉
      await warmZoom(rec);
    } catch (e) {
      if (isLoadAbort(e)) throw e;
      if (rec.token === my) failRec(rec, e);
    }
    } catch (e) {
      if (isLoadAbort(e)) throw e;
      if (rec.token === my) failRec(rec, e);
    }
  }

  const assetAssociations = new Map<number,{assetId:string;controller:AbortController}>();
  function cancelAssetAssociation(id:number) {
    assetAssociations.get(id)?.controller.abort();assetAssociations.delete(id);
  }
  function associatePreviewAsset(rec:ViewerRec,asset:PreviewAsset) {
    if(!asset.serverPath||rec.serverSourceVerified||rec.card||EXPERIMENT_TIFF.test(asset.name))return;
    if(assetAssociations.get(rec.id)?.assetId===asset.id)return;
    cancelAssetAssociation(rec.id);
    const job={assetId:asset.id,controller:new AbortController()};
    assetAssociations.set(rec.id,job);
    rec.linkNote='服务端 JPG 已显示，正在后台核对盘阵关联；核对完成前仅预览。';
    const wanted=()=>assetAssociations.get(rec.id)===job&&recs.value.includes(rec)&&rec.previewAsset?.id===asset.id&&!rec.serverSourceVerified;
    const signal=AbortSignal.any([job.controller.signal,AbortSignal.timeout(20000)]);
    void apiResolveScene(loadSrConfig(),{path:asset.serverPath,source_fingerprint:asset.fingerprint},
      {signal}).then(resolved=>{
      if(!wanted())return;
      if(resolved.row.srcRev!==asset.sourceRev||resolved.row.W!==asset.W||resolved.row.H!==asset.H) {
        rec.linkNote='服务端 JPG 已显示；盘阵源身份或尺寸已变化，未授予业务关联。';return;
      }
      rememberVerifiedSource(rec,resolved);
      rec.linkNote='源文件已核对；使用服务端缓存 JPG。';
    }).catch(error=>{
      if(!wanted())return;
      rec.linkNote=(error as Error)?.name==='TimeoutError'||signal.reason?.name==='TimeoutError'
        ?'服务端 JPG 已显示；后台盘阵核对超时，仅预览，可稍后关联。'
        :'服务端 JPG 已显示；未确认盘阵业务关联，仅预览。';
    }).finally(()=>{if(assetAssociations.get(rec.id)===job)assetAssociations.delete(rec.id);});
  }
  async function coarseAssetTile(source: TileSource, level: number, signal?: AbortSignal) {
    const { asset, info } = source;
    const display = source.display === 'binary' ? 'binary' : 'equal';
    const { tile, blob } = info.displayProfiles
      ? await fetchAssetTile(asset, level, 0, 0, signal, info.band, display, 'nearest', info.stretchVersion)
      : await fetchAssetTile(asset, level, 0, 0, signal);
    if (tile.rasterVersion !== info.rasterVersion || tile.sourceWidth !== asset.W
      || tile.sourceHeight !== asset.H || (info.displayProfiles
        && (tile.displayKey !== display || tile.stretchVersion !== info.stretchVersion)))
      throw new Error('概览源版本、尺寸或显示映射已变化，请重新打开影像');
    return { blob, width: tile.width, height: tile.height };
  }

  /** First cached tier among `divs`; never starts generation. */
  async function cachedAssetOverview(source: TileSource, divs: number[], signal: AbortSignal) {
    for (const div of divs) {
      try {
        return await fetchPreviewAsset(source.asset, div, signal, undefined, true);
      } catch (error) {
        if (signal.aborted) throw error;
        if (error instanceof ImageOpenError && error.status === 404) continue;
        if (retryableTileRead(error)) continue;
        throw error;
      }
    }
    throw new ImageOpenError('该档位尚无已生成的预览', 404);
  }

  async function coarseAssetOverview(source: TileSource, div: number, signal?: AbortSignal,
    phase?: (text: string) => void, previewDiv = div) {
    if (source.info.cacheOnlyPreview && source.display !== 'binary') {
      // Probe the same tier the rest of the platform bakes (automatic preview
      // div), then one coarser tier. Either cached JPEG is preferable to the
      // byte-budgeted whole-image tile below. Never generate finer than the
      // display-bounded overview div.
      const fallbackDiv = Math.min(32, Math.max(div, previewDiv * 2));
      const divs = [...new Set([previewDiv, fallbackDiv])];
      phase?.('正在核对服务端 JPG 缓存…');
      try {
        return await withRequestDeadline(2500, requestSignal =>
          cachedAssetOverview(source, divs, requestSignal), signal);
      } catch (error) {
        if (signal?.aborted || (!retryableTileRead(error)
          && !(error instanceof ImageOpenError && error.status === 404))) throw error;
      }
      // Cold cache: generate the coarser tier instead of sampling a whole-image
      // raw tile. It halves the read work and leaves a reusable JPEG behind.
      phase?.('正在生成服务端 JPG 概览…');
      try {
        return await fetchPreviewAsset(source.asset, fallbackDiv, signal, phase);
      } catch (error) {
        if (signal?.aborted || !unavailableTiles(error)) throw error;
      }
    }
    phase?.('正在读取整图瓦片概览…');
    const level = bootstrapTileLevel(source.info);
    try {
      return await coarseAssetTile(source, level, signal);
    } catch (error) {
      if (signal?.aborted || !retryableTileRead(error)) throw error;
      return withRequestDeadline(3000, requestSignal =>
        coarseAssetTile(source, Math.min(level + 1, source.info.maxLevel), requestSignal), signal);
    }
  }

  async function readAssetOverview(asset: PreviewAsset, source: TileSource | null, div: number,
    signal?: AbortSignal, phase?: (text: string) => void, previewDiv = div) {
    const edge = Math.max(asset.W, asset.H);
    // Very large strip TIFFs normally answer from the JPEG cache or generate a
    // coarser tier; the whole-image tile is only a final fallback.
    const largeStrip = source?.info.layout === 'strip' && edge > 4 * TILE_OVERVIEW_EDGE;
    if (source && (source.display === 'binary' || largeStrip || edge / div > TILE_OVERVIEW_EDGE)) {
      try {
        return await coarseAssetOverview(source, div, signal, phase, previewDiv);
      } catch (error) {
        if (signal?.aborted || source.display === 'binary' || !unavailableTiles(error)) throw error;
      }
    }
    try {
      // The bounded tile-overview div keeps the display JPEG inside the
      // first-frame size budget; only the cache probe may use the automatic tier.
      return await (phase ? fetchPreviewAsset(asset, div, signal, phase)
        : fetchPreviewAsset(asset, div, signal));
    } catch (error) {
      if (signal?.aborted || !source || !(error instanceof ImageOpenError) || error.status !== 422) throw error;
      // P0 guards its full-image decoder on large compressed TIFFs. A single
      // coarse P1 tile can still cover the complete raster in this case.
      return coarseAssetOverview(source, div, signal, phase, previewDiv);
    }
  }

  async function fetchTiledSceneOverview(row: Pick<SceneRow, 'id'|'W'|'H'|'srcRev'>, div: number,
    phase?: (text: string) => void, stillWanted = () => true) {
    let asset: PreviewAsset;
    try {
      asset = await createPreviewAsset({ sceneId: row.id });
    } catch (error) {
      if (unavailableTiles(error)) return null;
      throw error;
    }
    if (!stillWanted()) return null;
    if (asset.W !== row.W || asset.H !== row.H || (row.srcRev && row.srcRev !== asset.sourceRev)) {
      throw new ImageOpenError('场景的源版本或尺寸已变化，请重新打开影像', 409);
    }
    const source = await openTileSource(asset);
    if (!source || !stillWanted()) return null;
    const overview = overviewDiv(asset.W, asset.H, div);
    const result = await readAssetOverview(asset, source, overview, undefined, phase, div);
    return stillWanted() ? { source, blob: result.blob, div: overview } : null;
  }

  async function loadPreviewAsset(rec:ViewerRec,asset:PreviewAsset,control:LoadControl) {
    await control.checkpoint('获取服务端影像概览');
    const selected = previewDivOverride.value;
    let source = rec.tileSource?.asset.id === asset.id ? rec.tileSource
      : await control.request(signal => openTileSource(asset, signal), '检查影像窗口');
    if (rec.tileDisplay === 'binary') {
      if (!source?.info.displayProfiles) throw new Error('服务端黑白掩码预览不可用');
      source = withTileDisplay(source, 'binary');
    }
    // Automatic preview tier (before the tile-overview divisor is applied):
    // this is the tier the platform bakes and the background upgrade asks for.
    const requested = effectivePreviewDiv({ ...rec, W: asset.W, H: asset.H, tileSource: null });
    const div = source ? overviewDiv(asset.W, asset.H, requested) : requested;
    const result=await control.request(signal=>readAssetOverview(asset,source,div,signal,undefined,requested),'服务端影像概览');
    await control.checkpoint('装载服务端影像概览');
    if(!recs.value.includes(rec)||previewDivOverride.value!==selected)return;
    const note=previewResolutionNote(asset.W,asset.H,result.width,result.height,jpegPlans.get(result.blob)?.limits);
    const format = result.blob.type === 'image/png' ? '服务端 PNG' : '服务端缓存 JPG';
    const servedDiv=jpegPlans.get(result.blob)?.requestedDiv??div;
    const layout=`${format} · ${source ? '整图概览档位' : '概览请求'} ${previewDivLabel(servedDiv)}${note?' · '+note:''} · 缓存定期清理`;
    const applied=await applySceneJpgToRec(rec,{
      name:rec.name,W:asset.W,H:asset.H,sceneId:rec.sceneId!,lqPath:rec.lqPath,
      sceneDir:rec.sceneDir,serverMaskPath:rec.serverMaskPath,stageKind:rec.stageKind,
      stageSuffix:rec.card?.meta.stageSuffix??rec.resolvedSuffix,previewOnly:rec.card?!!rec.card.meta.previewOnly:rec.serverSourceVerified?rec.previewOnly:true,srcRev:asset.sourceRev,previewPanSize:rec.previewPanSize,
    },result.blob,layout,true,()=>!control.signal.aborted,control,source);
    if(!applied)return;
    rec.previewAsset=markRaw(asset);rec.detailDiv=div;
    renderTick.value++;
    rec.localPreviewJpeg=markRaw(result.blob);
    rec.status=rec.discoveredTiff ? '已打开' : layout;rec.statusCls='ok';
    if (!rec.discoveredTiff) {
      rec.linkNote=rec.serverSourceVerified?`源文件已核对，使用${format}。`:`${format}用于预览，未关联盘阵业务场景。`;
    }
    if(!rec.file.size)rec.file=markRaw(new File([result.blob],asset.name,{type:result.blob.type}));
    // The asset already authorizes preview. Optional scene classification must
    // not hold up this JPG, the next image, or the foreground loading controls.
    if (rec.tileDisplay !== 'binary') associatePreviewAsset(rec,asset);
  }

  async function openPreviewAsset(asset:PreviewAsset, listOnly = false):Promise<void> {
    const existing=recs.value.find(rec=>rec.previewAsset?.id===asset.id);
    if(existing){
      if (listOnly) return;
      await activate(existing.id);
      const source = await openTileSource(asset);
      if (source && recs.value.includes(existing) && existing.previewAsset?.id === asset.id
        && existing.tileSource?.key !== source.key) {
        existing.tileSource = markRaw(source);
        renderTick.value++;
      }
      return;
    }
    const rec:ViewerRec={id:nextId++,file:markRaw(new File([],asset.name)),name:asset.name,size:asset.size,
      W:asset.W,H:asset.H,probe:null,thumb:null,src:null,srcw:0,srch:0,nbands:0,invert:false,stats:null,
      route:null,sceneId:null,lqPath:null,layout:'',status:'等待服务端 JPG…',statusCls:'',paintedMode:null,maskRois:null,token:0,previewAsset:markRaw(asset)};
    recs.value.push(rec);
    if (listOnly) return;
    try{await activate(rec.id);}catch(error){if(!isLoadAbort(error))failRec(rec,error);throw error;}
  }

  async function openUploadedImage(file:File,side?:'A'|'B') {
    const rec:ViewerRec={id:nextId++,file:markRaw(file),name:file.name,size:file.size,W:0,H:0,probe:null,thumb:null,
      src:null,srcw:0,srch:0,nbands:0,invert:false,stats:null,route:null,sceneId:null,lqPath:null,layout:'',
      status:'准备服务端 JPG…',statusCls:'',paintedMode:null,maskRois:null,token:0};
    recs.value.push(rec);let opened=false,stopped=false;
    const live=recs.value.find(row=>row.id===rec.id)!;
    await withImageLoad(live,async control=>{
      placeRec(rec.id,side);
      try {const asset=await uploadPreviewFile(file,control,f=>updateProgressUI(f));live.previewAsset=markRaw(asset);await loadPreviewAsset(live,asset,control);opened=true;}
      catch(error){if(isLoadAbort(error)||control.signal.aborted){stopped=true;throw error;}delete live.previewAsset;showToast('服务端 JPG 不可用，改用本地图片：'+(error instanceof Error?error.message:String(error)));}
    },undefined);
    if(!opened&&!stopped&&recs.value.find(r=>r.id===rec.id)&&!live.thumb) {
      const position=recs.value.findIndex(r=>r.id===rec.id);if(position>=0)recs.value.splice(position,1);
      // Explicit Stop is final, never a request to launch another decoder.
      await openLocalImage(file,side);
    }
  }

  function recordPreview(rec: ViewerRec, source: PreviewSource, div: number, width: number, height: number,
    mode: PreviewPlan['mode'], decodeMs: number, plan?: PreviewPlan, limits: PreviewPlan['limits'] = []) {
    const exact = plan && plan.width === width && plan.height === height;
    rec.previewPlan = exact ? {
      ...plan, dnBytes: rec.route === 'jpg' ? (rec.src?.byteLength ?? 0) : plan.dnBytes,
    } : {
      source, requestedDiv: div, width, height, mode, limits: plan ? [...plan.limits, 'reader'] : limits,
      scaleX: width / source.width, scaleY: height / source.height,
      pixels: width * height, decodedBytes: width * height * 4,
      dnBytes: rec.route === 'jpg' ? (rec.src?.byteLength ?? 0)
        : width * height * 4 * (mode === 'local-progressive' ? rec.nbands : 1),
      cache: plan?.cache,
    };
    if (import.meta.env.DEV || isDeveloperMode()) {
      console.debug('[image-preview]', { ...rec.previewPlan, decodeMs, route: rec.route });
    }
  }

  function applyDecoded(rec: ViewerRec, d: DecodedRec, token: number, previousSize?: { w: number; h: number }, rendered?: { rgba: Uint8ClampedArray; mode: StretchMode }) {
    // 解码是几十秒级的异步过程：期间这张图可能已经被升级成盘阵 JPG（或又被解码
    // 一次），那份结果比这份新。令牌对不上就整份丢掉，一个字都不写。
    if (rec.token !== token) return;
    rec.thumb = markRaw(d.thumb);
    rec.W = d.W; rec.H = d.H;
    rec.src = markRaw(d.src);
    rec.srcw = d.srcw; rec.srch = d.srch;
    rec.nbands = d.nbands;
    rec.invert = d.invert;
    rec.stats = d.stats ? markRaw(d.stats) : null;
    rec.route = d.route;
    const domain = rec.dnDomain ?? rec.probe;
    const div = effectivePreviewDiv(rec);
    const { limits, size } = localPreviewBudget(d.W, d.H, d.nbands, div, localTiffPreviewEdge(rec.file));
    if (size.w !== d.srcw || size.h !== d.srch) limits.push('reader');
    recordPreview(rec, {
      width: d.W, height: d.H, identity: rec.sceneId ?? `${rec.file.name}:${rec.file.size}:${rec.file.lastModified}`,
      version: rec.srcRev ?? String(rec.file.lastModified),
      bandCount: rec.dnDomain?.bandCount ?? rec.probe?.spp ?? d.nbands,
      noData: rec.dnDomain?.noData ?? rec.probe?.noData,
      dtype: domain ? (domain.sampleFormat === 3 ? 'float' : domain.sampleFormat === 2 ? 'int' : 'uint') + domain.bits : undefined,
      serverWindowRead: false, localFile: true,
    }, div, d.srcw, d.srch, 'local-progressive', d.ms, undefined, limits);
    validateDisplayDomain(rec);
    const routeText = d.route === 'sparse'
      ? '（稀疏条带预览：' + d.sparseInfo + '）'
      : '';
    rec.status = '完成，' + (d.route === 'utif' ? '解码' : '读取') + '耗时 ' + fmtTime(d.ms) + routeText;
    rec.statusCls = 'ok';
    const note = previewResolutionNote(d.W, d.H, d.srcw, d.srch, limits);
    if (note) rec.status += ' · ' + note;
    // 像素刚换过 → 一律重画。已选过模式的（同一 rec 重复解码）沿用原模式，不重置。
    if (rendered) {
      const ctx = (rec.thumb as unknown as HTMLCanvasElement).getContext('2d');
      ctx?.putImageData(new ImageData(rendered.rgba as Uint8ClampedArray<ArrayBuffer>, d.srcw, d.srch), 0, 0);
      rec.paintedMode = rendered.mode;
    } else paintStretch(rec, rec.paintedMode ?? startStretch(rec.route, stretchMode.value));
    delete rec.progressiveDN;
    if(rec.displayStretch)renderDisplayStretch(rec,false);
    afterPixels(rec, previousSize);                // 分屏下这张可能在非活动侧解码完成
  }

  function failRec(rec: ViewerRec, e: unknown) {
    let msg = e instanceof Error ? e.message : String(e);
    if (rec.probe) {
      msg += '  [属性 ' + rec.probe.W + '×' + rec.probe.H + '，' + rec.probe.bits + 'bit/' +
        rec.probe.spp + '通道，类型' + rec.probe.sampleFormat + '，压缩' +
        (rec.probe.compression != null ? rec.probe.compression : '?') + ']';
    }
    rec.status = '解码失败：' + msg;
    rec.statusCls = 'err';
    if (activeId.value === rec.id) showErr('「' + rec.name + '」解码失败：' + msg);
  }

  /* ---------------- 本地影像（.jpg/.jpeg，route='img'） ----------------
     本地 JPG 与盘阵 JPG 都是 8bit 显示就绪图，共用同一条像素管线
     （createImageBitmap → 画布 RGBA → sceneDecodeCanvas 单波段 0..255）。
     差别只在来源：本地图没有 sceneId/lqPath，故不能提交 SR，也不打「盘阵」徽标 —
     所以给它独立的 route='img'，让「盘阵场景」相关的判断（徽标 / 拉伸禁用 /
     ScenesPage 的 W/H 提示 / 提交 SR）都继续只认 route==='jpg'。
     有 src + stats，因此拉伸模式、掩码绘制、云量卡、ROI 统计照常可用。 */
  async function openLocalImage(file: File, side?: 'A' | 'B') {
    busy.value = true;
    showMask('正在读取图片…', file.name, false);
    try {
      let original: { width: number; height: number } | undefined;
      const started = performance.now();
      const cv = await decodeJpgToCanvas(file, size => { original = size; });
      const decodeMs = performance.now() - started;
      const tw = cv.width, th = cv.height;
      const ctx = cv.getContext('2d');
      if (!ctx) throw new Error('取不到 2d 上下文');
      const d = sceneDecodeCanvas(ctx, tw, th);
      const rec: ViewerRec = {
        id: nextId++, file: markRaw(file),
        probe: null, name: file.name, size: file.size,
        W: original?.width ?? tw, H: original?.height ?? th,
        thumb: markRaw(cv as unknown as KitCanvas),
        src: markRaw(d.src), srcw: d.tw, srch: d.th, nbands: d.nbands,
        invert: false, stats: d.stats ? markRaw(d.stats) : null,
        route: 'img', sceneId: null, lqPath: null,
        layout: '本地 JPG（8bit 显示就绪，' + tw + '×' + th + '）',
        // 状态只留短词：文件名是卡片标题那一行，尺寸在上一行的图属性里 —— 三行里
        // 三处同名同数，2026-09-18 收掉。
        status: '已读取',
        statusCls: 'ok', paintedMode: null, maskRois: null, token: 0,
      };
      recordPreview(rec, {
        width: rec.W, height: rec.H, identity: `${file.name}:${file.size}:${file.lastModified}`,
        version: String(file.lastModified), dtype: 'uint8', serverWindowRead: false, localFile: true,
      }, 1, tw, th, 'whole-jpeg', decodeMs, undefined,
      tw === rec.W && th === rec.H ? [] : ['reader']);
      recs.value.push(rec);
      // 入列之后一律用 recs 里那份（响应式代理）：上面这个局部变量是**原始对象**，
      // 直接改它的字段不会触发渲染 —— 关联成功后工具栏那两颗按钮会一直是灰的
      // （store 里的值是对的，页面上的 DOM 不更新）。其余入口都是 recs.find(...)
      // 拿的代理，只有这里差点漏掉。
      const live = recs.value.find((r) => r.id === rec.id) ?? rec;
      const ready = live.status;
      // 先上屏再预热：预热要在「这张 rec 真的摆在格子里」时才做（否则热的是别张图
      // 的画布）。activate 对已有像素的 rec 是同步走完的，等它不吃亏。
      await activate(live.id, side);
      await warmZoom(live);
      hideMask(); busy.value = false;
      // 盘阵场景目录里那份 jpg 就是这条 rec 自己（拖进来的是生产全名，后端能反推
      // 出目录），所以同时试一次关联：命中就按场景身份升级，拿到 lqPath 才能提交
      // SR / 保存掩码。**不 await** —— 关联要发请求，本地图该显示就先显示。
      // 没连上（盘阵上没有这个目录 / 后端不可达）就什么都不改，本地图能力不变。
      void tryLinkScenes(live).then((linked) => {
        // 关联失败时 tryLinkScenes 已经把状态改成了「正在关联盘阵目录…」，而这条
        // 路后面没有解码会去覆盖它 —— 不还原的话状态栏就永远卡在那句上。
        if (linked || !recs.value.includes(live) || live.route !== 'img') return;
        live.status = ready; live.statusCls = 'ok';
      });
    } catch (e) {
      hideMask(); busy.value = false;
      showErr('读取图片失败：' + (e instanceof Error ? e.message : String(e)));
    }
  }

  /* ---------------- 盘阵场景（阶段4：读服务端生成的预览 JPG，route='jpg'） ----------------
     JPG 是按预览策略采样并均衡后的显示产物，不再读原始
     TIF 字节、不做二次拉伸、不本地导出 JPG（服务端生成的 JPG 即交付物）。掩码仍照旧 ——
     缩略图坐标按元数据 W/H 换算回全分辨率（thumbToOrig scale 来自 rec.W/H 而非
     probe，所以 JPG 尺寸变了也不影响掩码位置）。 */
  /** 按场景身份找已在列表里的 rec：先认 `sceneId`（权威），退回名字。
   *
   *  升级过的 rec 名字仍是用户拖进来的那个文件名（`SC.tif`），而库行给的名字是
   *  `SC` —— 只按名字找会漏，于是同一个场景会开出两条 rec、两份 maskRois。 */
  function findRecByMeta(meta: { sceneId?: string | null; name: string })
      : ViewerRec | undefined {
    const exact = meta.sceneId ? recs.value.find(r => r.sceneId === meta.sceneId) : undefined;
    return exact ?? recs.value.find(r => r.name === meta.name && (!meta.sceneId || !r.sceneId));
  }

  /** 整图瓦片的层级受首帧字节预算约束；方形大条带图可能被压到几十像素。
   *  它只适合当占位：按自动档补一张正常尺寸的预览 JPG，装回时保持当前视野。
   *  预览 JPG 就绪前粗瓦片继续显示，取不到时也保留它。 */
  const coarseUpgrades = new WeakMap<ViewerRec, { generation: number; abort: AbortController }>();

  function upgradeCoarseOverview(rec: ViewerRec, meta: SceneOpenMeta, tiles: TileSource,
                                 fromCoarseJpeg = false) {
    if (rec.tileDisplay === 'binary') return;
    const previous = coarseUpgrades.get(rec);
    previous?.abort.abort();
    const generation = (previous?.generation ?? 0) + 1;
    const abort = new AbortController();
    coarseUpgrades.set(rec, { generation, abort });
    const asset = tiles.asset;
    const div = previewRequestDiv(rec, rec.stageKind, rec.previewPanSize);
    const current = () => coarseUpgrades.get(rec)?.generation === generation
      && !abort.signal.aborted && recs.value.includes(rec)
      && rec.tileSource?.asset.id === asset.id && rec.srcRev === asset.sourceRev;
    // Read through a widened view: the apply below replaces this field, which
    // TypeScript would otherwise narrow to the placeholder mode.
    const previewMode = (): string | undefined => rec.previewPlan?.mode;
    void (async () => {
      try {
        // One request: the server returns the cached JPEG or generates it.
        const result = await fetchPreviewAsset(asset, div, abort.signal);
        if (!current() || (previewMode() !== 'tiles'
          && !(fromCoarseJpeg && previewMode() === 'whole-jpeg'))) return;
        const note = previewResolutionNote(asset.W, asset.H, result.width, result.height,
          jpegPlans.get(result.blob)?.limits);
        const layout = `盘阵 JPG（概览 ${previewDivLabel(div)} + 直方图均衡，服务端已生成）`
          + (note ? ' · ' + note : '');
        const applied = await applySceneJpgToRec(rec, { ...meta, srcRev: asset.sourceRev },
          result.blob, layout, true, current, undefined, tiles);
        // The installed thumbnail is the automatic tier while the window can
        // serve finer tiles; record the effective tier so activation does not
        // treat this preview as stale and reload it again.
        if (applied && current() && previewMode() === 'whole-jpeg') {
          rec.detailDiv = effectivePreviewDiv(rec);
        }
      } catch { /* Keep the coarse placeholder when the JPEG is unavailable. */ }
    })();
  }

  /** 把「服务端生成的预览 JPG + 元数据」装进一条**已有**的 rec（新建 / 就地升级共用）。
   *
   *  收尾动作一个都不能少：云量卡要 `refreshCloudStats`、拉伸起手值要按新 route
   *  走 `startStretch`、画面要重绘 —— 漏一个就是「云量卡不刷 / 拉伸下拉显示错 /
   *  画面不重画」。返回是否真的装上了（令牌对不上 = 期间有更新的写者接手，没装）。
   *
   *  `rec.file`/`name`/`size` 归调用方管：拖拽升级那条路要**保持**用户拖进来的
   *  那个文件名与字节数（FileList 展示与 addFiles 查重都靠它），只换像素与身份。 */
  async function applySceneJpgToRec(rec: ViewerRec, meta: SceneOpenMeta,
                                    blob: Blob, layout?: string, preserveView = false, stillWanted:()=>boolean=()=>true,
                                    ownedControl?:LoadControl, tiles?: TileSource | null): Promise<boolean> {
    const control = ownedControl??loadControlFor(rec);
    await control?.checkpoint('解码服务端 JPG');
    const my = ++rec.token;                     // 领号：JPG 要接管像素了
    const override = previewDivOverride.value;
    const plan = jpegPlans.get(blob);
    const reuse = plan?.artifactId && plan.artifactId === rec.previewPlan?.artifactId
      && rec.route === 'jpg' && (rec.src || rec.previewPixelsDeferred)
      && rec.thumb?.width === plan.width && rec.thumb.height === plan.height;
    const decodeStarted = performance.now();
    const cv = reuse ? rec.thumb as unknown as HTMLCanvasElement
      : control ? await control.wait(decodeJpgToCanvas(blob)) : await decodeJpgToCanvas(blob);
    const decodeMs = reuse ? 0 : performance.now() - decodeStarted;
    await control?.checkpoint('装载服务端预览');
    if (previewDivOverride.value !== override) return false;
    if (!stillWanted() || rec.token !== my || !recs.value.includes(rec)) return false;
    const tw = cv.width, th = cv.height;
    const previousSize = preserveView && rec.thumb
      ? { w: rec.thumb.width, h: rec.thumb.height } : undefined;
    if (!reuse) {
      const ctx = cv.getContext('2d');
      if (!ctx) throw new Error('取不到 2d 上下文');
      rec.thumb = markRaw(cv as unknown as KitCanvas);
      rec.src = null;
      rec.srcw = tw; rec.srch = th; rec.nbands = 1;
      rec.invert = false;
      rec.stats = null;
      rec.previewPixelsDeferred = true;
      const native = tiles === undefined ? rec.tileSource : tiles;
      if (!native?.info.displayProfiles || tw * th < LARGE_PREVIEW_PIXELS) materializePreviewPixels(rec);
    }
    rec.W = plan?.source.width ?? meta.W;
    rec.H = plan?.source.height ?? meta.H;
    rec.route = 'jpg';
    const source = plan?.source ?? {
      width: rec.W, height: rec.H, identity: meta.sceneId ?? rec.name,
      version: meta.srcRev ?? null, serverWindowRead: false, localFile: blob === rec.file,
    };
    const coarseTile = !!tiles && blob.type === 'image/png';
    // A cold-cache fallback is served as JPEG one tier coarser than the normal
    // preview. Keep that first frame, but still upgrade to the baked tier so
    // later readers (diff, fine-tune, status) see the same preview as before.
    const servedDiv = plan?.requestedDiv;
    const coarseJpeg = !!tiles && blob.type === 'image/jpeg' && typeof servedDiv === 'number'
      && servedDiv > previewRequestDiv(rec, rec.stageKind, rec.previewPanSize);
    recordPreview(rec, source, effectivePreviewDiv(rec), tw, th, coarseTile ? 'tiles' : 'whole-jpeg', decodeMs, plan);
    rec.sceneId = meta.sceneId ?? null;
    rec.lqPath = meta.lqPath ?? null;
    rec.sceneDir = meta.sceneDir ?? null;
    rec.previewOnly = meta.previewOnly === true;
    rec.srcRev = plan?.source.version ?? meta.srcRev ?? null;
    if (tiles !== undefined) rec.tileSource = tiles ? markRaw(tiles) : null;
    if (rec.tileSource && rec.tileSource.asset.sourceRev !== rec.srcRev) rec.tileSource = null;
    rec.tileOverviewKey = coarseTile && tiles?.info.displayProfiles ? tiles.key : undefined;
    if (rec.previewAsset && rec.previewAsset.sourceRev !== rec.srcRev) delete rec.previewAsset;
    validateDisplayDomain(rec);
    // 候选图后台备好预览时，拖入本地影像仍应沿用当前活动景的锚点。
    if (activeId.value === rec.id) noteSceneDir(rec);
    // 环节（本体 / 产物 / NOSR）：两处入口（拖拽升级、快捷芯片）都在 meta 里给，
    // 缺省按本体 —— 只有盘阵场景才有这一项，本地图片 stageKind 保持 undefined。
    // 标签在这一个漏斗里算出来，卡片直接渲染，不必各自再判一遍。
    rec.stageKind = (rec.viewerRole === 'reference' && meta.stageKind !== 'nosr') || rec.viewerRole === 'other'
      ? undefined : meta.stageKind ?? 'input';
    if (meta.stageSuffix != null) rec.resolvedSuffix = meta.stageSuffix;
    rec.previewPanSize=meta.previewPanSize??rec.previewPanSize;
    rec.detailDiv=plan?.requestedDiv ?? effectivePreviewDiv(rec);
    rec.stageLabel = sceneImageLabel(rec.stageKind, meta.stageSuffix, rec.verifiedFileName ?? rec.name,
      rec.sceneDir, rec.viewerRole);
    // 默认是服务端生成预览那份的口径；拖本地 jpg 升级进来的那条路自报来源
    // （它的像素是用户拖进来的原图，写成「服务端已生成」与事实不符）。
    // 记录请求尺度供缓存判断，显示尺寸以解码结果为准。
    const sizeNote = previewResolutionNote(rec.W, rec.H, tw, th, plan ? rec.previewPlan?.limits : undefined);
    rec.layout = layout
      ?? (coarseTile ? `服务端 PNG 概览 · ${tw}×${th}`
        : `盘阵 JPG（${tiles ? '整图概览档位' : '请求'} ${previewDivLabel(rec.detailDiv)} + 直方图均衡，服务端已生成）${sizeNote ? ' · ' + sizeNote : ''}`);
    // 同上：名字与尺寸卡片上已有（标题行、图属性行、布局行），状态只表态
    rec.status = '场景就绪';
    rec.statusCls = 'ok';
    rec.linkNote = undefined;                   // 关联成功了，旧的失败原因留着是误导
    // 手工场景由 resolve 带着权威掩码路径进来（场景库页那条入口也走这里）；
    // 库行没有这个字段 → null，写掩码时再拿后端回的值。
    rec.serverMaskPath = meta.serverMaskPath ?? null;
    // 像素刚换过 → 一律重画（沿用已选模式，不重置用户的选择）
    if (!reuse) {
      const mode = rec.paintedMode ?? startStretch(rec.route, stretchMode.value);
      if (rec.tileSource && mode === 'equal' && !rec.displayStretch) rec.paintedMode = mode;
      else paintStretch(rec, mode);
      afterPixels(rec, previousSize);
    }
    if ((coarseTile || coarseJpeg) && tiles) upgradeCoarseOverview(rec, meta, tiles, coarseJpeg);
    return true;
  }

  /* ---------------- 一键解析：批量入列的「空卡」 ----------------
     批量一次几十景（每景两张卡），而 `applySceneJpgToRec` 装一次像素会留下
     thumb（canvas RGBA）+ src（Float32Array）——16384 长边时各约 1GB，一景两张卡
     就是数个 GB；浏览器单次分配上限约 2GB，装到第三四张就爆。所以批量只负责
     **把 jpg 生成到盘上**，
     卡片生下来只有身份；第一次点开时 `activate` 的懒分支才去取图（那时命中服务端
     缓存，秒回）。「没打开过的图没有像素」本来就是这套代码的既有状态，见
     FileThumb.vue 顶部那段注释。 */

  /** 入列一张只有身份、没有像素的盘阵场景卡，返回 rec id。
   *
   *  **不 activate、不弹遮罩、不 warmZoom、不碰 busy** —— 批量几十张，任何一样都会
   *  把界面锁住或把用户的视野抢走。其余字段按「打开过」的口径一次填足（尺寸、字节数、
   *  环节标签都在），列表里看着是一张齐了的卡，只有小图横幅是占位。 */
  function insertSceneCard(meta: SceneOpenMeta, row: SceneRow, afterId?: number, strictIdentity = false, enterDelay?: number): number {
    const dup = strictIdentity ? recs.value.find(r => r.sceneId === meta.sceneId) : findRecByMeta(meta);
    if (dup) {
      if(meta.previewPanSize)dup.previewPanSize=meta.previewPanSize;
      return dup.id;
    }
    const rec: ViewerRec = {
      id: nextId++,
      // 空 File：这条路的像素永远从服务端取（见 card），它只为满足类型存在，绝不被读。
      file: markRaw(new File([], meta.name)),
      probe: null, name: meta.name, size: row.size_bytes || 0,
      W: meta.W, H: meta.H,
      thumb: null, src: null, srcw: 0, srch: 0, nbands: 0, invert: false,
      stats: null, route: 'jpg', sceneId: meta.sceneId,
      lqPath: meta.lqPath, sceneDir: meta.sceneDir ?? null,
      layout: '', status: '待打开（已加载）', statusCls: '',
      paintedMode: null, maskRois: null, token: 0,
      // markRaw：里面是行对象与元数据，不需要（也不该）被深代理
      card: markRaw({ row, meta }),
    };
    rec.stageKind = meta.stageKind ?? 'input';
    rec.previewOnly = meta.previewOnly === true;
    if (meta.stageKind === 'mask') rec.tileDisplay = 'binary';
    rec.previewPanSize=meta.previewPanSize;
    rec.stageLabel = sceneImageLabel(rec.stageKind, meta.stageSuffix, rec.name, rec.sceneDir);
    rec.serverMaskPath = meta.serverMaskPath ?? null;
    // 一键解析：NOSR 卡紧跟本体卡；其余情况追加到末尾。不参与批量错峰（延迟 0），
    // 只占一次淡入，免得凭空一跳。
    const at = afterId == null ? -1 : recs.value.findIndex((r) => r.id === afterId);
    if (at >= 0) { rec.enterDelay = strictIdentity ? undefined : 0; recs.value.splice(at + 1, 0, rec); }
    else { rec.enterDelay = enterDelay; recs.value.push(rec); }
    if (meta.W && meta.H) noteSceneDir(rec);
    return rec.id;
  }

  const workspaceKey = 'sr.viewer.workspace.v1';
  type SavedCard = {
    id: number;
    meta?: SceneOpenMeta;
    size?: number;
    asset?: PreviewAsset;
    discovered?: boolean;
    role?: ViewerRec['viewerRole'];
    label?: string;
    favAt?: number;
  };
  let workspaceRestored = false;

  function savedCard(rec: ViewerRec): SavedCard | null {
    if (rec.pending) return null;
    const card: SavedCard = { id: rec.id, favAt: rec.fav ? (rec.favAt ?? 0) : undefined };
    if (rec.sceneId && rec.W > 0 && rec.H > 0) {
      // Business scenes may acquire a new revision while the tab is closed.
      // Discovered comparison inputs retain their existing pinned revision.
      const srcRev = rec.discoveredTiff ? rec.srcRev ?? rec.card?.row.srcRev ?? null : null;
      card.meta = {
        name: rec.name, W: rec.W, H: rec.H, sceneId: rec.sceneId,
        lqPath: rec.lqPath, sceneDir: rec.sceneDir, stageKind: rec.stageKind,
        stageSuffix: rec.resolvedSuffix ?? rec.card?.meta.stageSuffix, srcRev,
        previewOnly: rec.previewOnly, previewPanSize: rec.previewPanSize,
      };
      card.size = rec.size;
      card.discovered = rec.discoveredTiff;
      card.role = rec.viewerRole;
      card.label = rec.stageLabel;
      return card;
    }
    if (!rec.previewAsset) return null;
    card.asset = rec.previewAsset;
    return card;
  }

  watch(() => ({ active: activeId.value, cards: recs.value.map(savedCard).filter(Boolean) }), value => {
    if (workspaceRestored) writeTabState(workspaceKey, value);
  });

  async function restoreWorkspace(): Promise<void> {
    if (workspaceRestored) return;
    workspaceRestored = true;
    const saved = readTabState<{ active: number | null; cards: SavedCard[] }>(workspaceKey);
    if (!Array.isArray(saved?.cards)) return;
    let active: number | undefined;
    for (const card of saved.cards) {
      if (!card) continue;
      const { meta, asset } = card;
      let rec: ViewerRec | undefined;
      if (meta?.sceneId && meta.W > 0 && meta.H > 0) {
        const existing = recs.value.find(item => item.sceneId === meta.sceneId);
        if (existing) {
          if (card.id === saved.active) active = existing.id;
          continue;
        }
        const id = insertSceneCard(meta, {
          id: meta.sceneId, name: meta.name, W: meta.W, H: meta.H, srcRev: meta.srcRev,
          size_bytes: card.size ?? 0, lq_path: meta.lqPath, rel: null, jpgUrl: null, hasPreview: false,
          fake: false, satellite: null, sensor: null, date: null,
        }, undefined, true);
        rec = recs.value.find(item => item.id === id);
        if (rec) {
          rec.discoveredTiff = card.discovered;
          rec.viewerRole = card.role;
          rec.stageLabel = card.label;
          rec.srcRev = meta.srcRev;
          if (card.discovered) rec.stageKind = meta.stageKind;
        }
      } else if (asset?.id && asset.W > 0 && asset.H > 0) {
        const existing = recs.value.find(item => item.previewAsset?.id === asset.id);
        if (existing) {
          if (card.id === saved.active) active = existing.id;
          continue;
        }
        void openPreviewAsset(asset, true);
        rec = recs.value.at(-1);
      }
      if (!rec) continue;
      if (card.favAt !== undefined) { rec.fav = true; rec.favAt = card.favAt; }
      if (card.id === saved.active) active = rec.id;
    }
    if (active !== undefined && activeId.value === null && !busy.value) {
      try { await activate(active, undefined, 'follow'); }
      catch (error) {
        if (!isLoadAbort(error)) {
          const rec = recs.value.find(item => item.id === active);
          if (rec) failRec(rec, error);
        }
      }
    }
  }

  /* ---------------- 一键解析：占位卡 ----------------
     先按清单行把「排队中」的卡片排满，再随着后端进度原地补齐身份与状态 —— 卡片
     一张张冒出来会拖成几十秒的慢镜头，先排满则是一眼看到全貌，之后只有状态在动。
     占位期间没有 file/probe/route，**不可点、不可拖、不可删**（见各入口的 pending 判断）。 */

  /** 按清单行序排满占位卡（只有行名）；后续靠 `pendingRow` 找回它们。 */
  function insertPendingCards(names: readonly string[]): void {
    names.forEach((name, i) => {
      const rec: ViewerRec = {
        id: nextId++,
        file: markRaw(new File([], name)),
        probe: null, name, size: 0, W: 0, H: 0,
        thumb: null, src: null, srcw: 0, srch: 0, nbands: 0, invert: false,
        stats: null, route: null, sceneId: null, lqPath: null, sceneDir: null,
        layout: '', status: '排队中', statusCls: 'muted',
        paintedMode: null, maskRois: null, token: 0,
        pending: true, pendingRow: name, enterDelay: cascadeDelay(i, names.length),
      };
      recs.value.push(rec);
    });
  }

  /** 解析成功：占位卡原地补齐身份（名字改用权威解析结果），返回卡 id。 */
  function fillPendingCard(rowName: string, meta: SceneOpenMeta, row: SceneRow): number | null {
    const rec = recs.value.find((r) => r.pending && r.pendingRow === rowName);
    if (!rec) return null;
    rec.file = markRaw(new File([], meta.name));
    rec.name = meta.name;
    rec.size = row.size_bytes || 0;
    rec.W = meta.W; rec.H = meta.H;
    rec.route = 'jpg';
    rec.sceneId = meta.sceneId;
    rec.lqPath = meta.lqPath;
    rec.sceneDir = meta.sceneDir ?? null;
    rec.stageKind = meta.stageKind ?? 'input';
    rec.previewPanSize=meta.previewPanSize;
    rec.stageLabel = sceneImageLabel(rec.stageKind, meta.stageSuffix, rec.name, rec.sceneDir);
    rec.serverMaskPath = meta.serverMaskPath ?? null;
    rec.status = '正在生成预览…';
    rec.statusCls = '';
    rec.pending = false;
    rec.pendingRow = undefined;
    rec.pendingError = undefined;
    rec.card = markRaw({ row, meta });
    noteSceneDir(rec);
    return rec.id;
  }

  /** 占位卡的中间状态（解析中 / 生成预览中）。 */
  function setPendingStatus(rowName: string, status: string): void {
    const rec = recs.value.find((r) => r.pending && r.pendingRow === rowName);
    if (!rec) return;
    rec.status = status;
    rec.statusCls = '';
  }

  /** 占位卡失败：原地标红并留下原因，不再等整批跑完。 */
  function failPendingCard(rowName: string, stage: 'resolve' | 'body', reason: string): void {
    const rec = recs.value.find((r) => r.pending && r.pendingRow === rowName);
    if (!rec) return;
    rec.status = stage === 'resolve' ? '解析失败' : '生成预览失败';
    rec.statusCls = 'err';
    rec.pendingError = reason;
  }

  /** 整批收尾：没轮到的占位卡落成「未开始」。 */
  function finishPendingCards(): void {
    for (const rec of recs.value) {
      if (!rec.pending) continue;
      if (rec.status === '排队中' || rec.status === '解析中…') {
        rec.status = '未开始';
        rec.statusCls = 'muted';
      }
    }
  }

  /** Shared, awaitable pixel loads, keyed by record and preview tier. */
  const cardFetchInflight = new Map<string, { token: number; promise: Promise<void>; control?: LoadControl }>();

  /** 同一个场景、同一档位正在取的图。键是 `场景 id|档位` —— **档位不同就是两张不同的
   *  图**，不能合。
   *
   *  为什么两条路都要走它：用户完全可能正好在批量生成到第 5 景时点开第 5 景那张空卡，
   *  于是「批量生成」与「点开取图」同时要这一份。`fetchSceneJpg` 只缓存**结果**、不合并
   *  **在飞**的请求，而服务端的幂等判据是「落盘那份的 mtime ≥ 源」，第二次请求发出去时
   *  第一份还没写完 —— 结果就是同一景读两遍大图、生成两遍。汇合之后第二个调用等第一个。
   *
   *  失败也要摘掉表项：留一个已 reject 的 promise 在表里，后续每次调用都会立刻炸同一个错。 */
  const sceneJpgInflight = new Map<string, Promise<Blob>>();

  function fetchSceneJpgShared(row: SceneRow, div: number): Promise<Blob> {
    const key = row.id + '|' + div + '|' + (row.srcRev ?? '');
    const flying = sceneJpgInflight.get(key);
    if (flying) return flying;
    // fetchSceneJpg already generates on demand and returns those exact bytes.
    // A preceding ready-only call adds an unnecessary preparation round trip.
    const tracked = fetchSceneJpg(loadSrConfig(), row, div).finally(() => {
      if (sceneJpgInflight.get(key) === tracked) sceneJpgInflight.delete(key);
    });
    sceneJpgInflight.set(key, tracked);
    return tracked;
  }

  /** 取这张卡的像素并装回去（`insertSceneCard` 与 `activate` 的懒分支共用）。
   *
   *  装回失败（`applySceneJpgToRec` 返回 false）= 「期间有更新的写者接手 / 这张卡已经
   *  被移除了」，**那是被取消，不是失败** —— 静默返回，绝不写成取图失败。 */
  function fetchCardPixels(rec: ViewerRec, stillWanted:()=>boolean=()=>true, quiet = false): Promise<void> {
    const control = loadControlFor(rec);
    const card = rec.card;
    if (!card) return Promise.resolve();
    let div = effectivePreviewDiv(rec);
    const selected = previewDivOverride.value;
    const key = rec.id + '|' + div + '|' + (card.row.srcRev ?? '');
    const flying = cardFetchInflight.get(key);
    if (flying && (flying.token === rec.token || flying.token === rec.token+1) && !flying.control?.signal.aborted) return flying.promise;
    const intent = { token: ++rec.token, promise: Promise.resolve(), control:control??new LoadControl() };
    const phase=(text:string)=>{
      if(!recs.value.includes(rec)||rec.token!==intent.token||intent.control.signal.aborted)return;
      rec.status=text;
      if(!quiet && (!imageLoadOwner||imageLoadOwner.rec===rec))showMask('正在加载候选影像：'+rec.name,text,true);
    };
    const tracked = (async () => {
      try {
        await control?.checkpoint('获取盘阵预览');
        // Diff A/B preload owns independent controls. All candidate roles use
        // the same bounded cache; legacy fallback requires 404.
        const owner=intent.control;
        const mutableMask = rec.stageKind === 'mask' && rec.tileDisplay === 'binary' && rec.previewOnly;
        const wanted = () => stillWanted() && rec.token === intent.token
          && recs.value.includes(rec) && previewDivOverride.value === selected && !owner.signal.aborted;
        phase('正在准备服务端 JPG 缓存…');
        const loadOverview = async () => {
          let asset: PreviewAsset;
          try {
            asset = (!mutableMask ? rec.previewAsset : undefined) ?? await owner.request(
              signal => createPreviewAsset({
                sceneId: rec.sceneId!,
                ...(mutableMask ? { followMaskRevision: true }
                  : rec.discoveredTiff && card.row.srcRev ? { expectedSourceRev: card.row.srcRev } : {}),
              }, signal), '准备服务端概览');
          } catch (error) {
            if (owner.signal.aborted || rec.discoveredTiff || rec.tileDisplay === 'binary'
                || !(error instanceof ImageOpenError && error.status === 404)) throw error;
            return null;
          }
          if (!wanted()) return null;
          const fixedSize = !rec.discoveredTiff || (mutableMask && rec.W > 0 && rec.H > 0);
          if ((fixedSize && (asset.W !== rec.W || asset.H !== rec.H))
              || (!mutableMask && card.row.srcRev && asset.sourceRev !== card.row.srcRev)) {
            throw new Error('候选影像源版本或尺寸已变化，请刷新候选');
          }
          let source = rec.tileSource?.asset.id === asset.id ? rec.tileSource
            : await owner.request(signal => openTileSource(asset, signal), '检查影像窗口');
          if (rec.tileDisplay === 'binary') {
            if (!source?.info.displayProfiles) throw new Error('服务端黑白掩码预览不可用');
            source = withTileDisplay(source, 'binary');
          }
          const overview = source ? overviewDiv(asset.W, asset.H, div) : div;
          const requested = previewRequestDiv(rec, rec.stageKind, rec.previewPanSize);
          const result = await owner.request(signal => readAssetOverview(asset, source, overview, signal, phase, requested), '服务端影像概览');
          return { asset, source, result, overview };
        };

        let loaded: Awaited<ReturnType<typeof loadOverview>>;
        for (let attempt = 0; ; attempt++) {
          try {
            loaded = await loadOverview();
            break;
          } catch (error) {
            if (!wanted()) throw error;
            if (!mutableMask || !(error instanceof ImageOpenError) || error.status !== 409
                || !/(源文件.*变化|源 TIFF.*变化|Source changed)/i.test(error.message)) throw error;
            if (attempt >= 1) throw new Error('掩码仍在更新，请稍后重新打开');
            phase('掩码已更新，正在读取新版本…');
          }
        }
        if (!wanted()) return;
        if (loaded) {
          const { asset, source, result, overview } = loaded;
          div = overview;
          phase('正在解码并装载影像概览…');intent.token++;
          const note=previewResolutionNote(asset.W,asset.H,result.width,result.height,jpegPlans.get(result.blob)?.limits);
          const format = result.blob.type === 'image/png' ? '服务端 PNG' : '服务端缓存 JPG';
          const servedDiv=jpegPlans.get(result.blob)?.requestedDiv??div;
          const layout=`${format} · ${source ? '整图概览档位' : '概览请求'} ${previewDivLabel(servedDiv)}${note?' · '+note:''} · 缓存定期清理`;
          const meta = { ...card.meta, W: asset.W, H: asset.H, srcRev: asset.sourceRev };
          if (rec.discoveredTiff) {
            meta.lqPath = null;
            meta.serverMaskPath = null;
            meta.previewOnly = true;
          }
          const applied = await applySceneJpgToRec(rec, meta, result.blob, layout, true, stillWanted, owner, source);
          if(applied){rec.previewAsset=markRaw(asset);
            if (mutableMask) rec.card = markRaw({
              row: { ...card.row, srcRev: asset.sourceRev, size_bytes: asset.size }, meta,
            });
            rec.localPreviewJpeg=markRaw(result.blob);rec.detailDiv=div;renderTick.value++;
            if (rec.discoveredTiff) {
              rec.status = '已打开';
              delete rec.linkNote;
            }
          }
          return;
        }
        const pending = fetchSceneJpgShared(card.row, div);
        const blob = await (control ? control.wait(pending) : pending);
        if (!stillWanted() || rec.token !== intent.token || !recs.value.includes(rec) || effectivePreviewDiv(rec) !== div) return;
        intent.token++; // applySceneJpgToRec claims the next write token before decoding.
        const applied = await applySceneJpgToRec(rec, card.meta, blob, undefined, true, stillWanted);
        if (applied) rec.detailDiv = div;
      } catch (e) {
        if (rec.token === intent.token && recs.value.includes(rec) && previewDivOverride.value === selected) throw e;
      }
    })().finally(() => {
      if (cardFetchInflight.get(key) === intent) cardFetchInflight.delete(key);
    });
    intent.promise = tracked;
    cardFetchInflight.set(key, intent);
    return tracked;
  }

  // 每景串行，最多两景同时取图。每完成一张，把该景排回队尾。
  const sidebarAssets = new Map<number, Promise<void>>();
  const sidebarGroups = new Map<string, Array<{ id: number; done: () => void }>>();
  const runningGroups = new Set<string>();
  let sidebarDetectionBusy = false;
  function setSidebarDetectionBusy(busy: boolean) {
    sidebarDetectionBusy = busy;
    if (!busy) pumpSidebar();
  }
  function preloadSidebarCard(id: number) {
    const rec = recs.value.find(item => item.id === id);
    if (!rec || rec.thumb) return Promise.resolve();
    const key = imageGroupKey(rec.sceneDir || rec.lqPath) || String(id);
    return new Promise<void>(done => {
      const queue = sidebarGroups.get(key) ?? [];
      queue.push({ id, done });
      sidebarGroups.set(key, queue);
      pumpSidebar();
    });
  }

  function pumpSidebar() {
    if (sidebarDetectionBusy) return;
    for (const [key, queue] of sidebarGroups) {
      if (runningGroups.size >= 2) break;
      if (runningGroups.has(key)) continue;
      runningGroups.add(key);
      const { id, done } = queue.shift()!;
      void loadSidebarCard(id).finally(() => {
        runningGroups.delete(key);
        sidebarGroups.delete(key);
        if (queue.length) sidebarGroups.set(key, queue);
        done();
        pumpSidebar();
      });
    }
  }

  async function loadSidebarCard(id: number) {
      const rec = recs.value.find(item => item.id === id);
      if (!rec || rec.pending || rec.thumb || rec.statusCls === 'err' || loadControlFor(rec)) return;
      const token = rec.token;
      const status = rec.status;
      try {
        if (rec.card) await fetchCardPixels(rec, () => recs.value.includes(rec), true);
        else if (rec.previewAsset) {
          const loading = loadPreviewAsset(rec, rec.previewAsset, new LoadControl());
          sidebarAssets.set(id, loading);
          try { await loading; } finally { sidebarAssets.delete(id); }
        }
      } catch {
        if (!rec.thumb && rec.token === token + 1 && !rec.statusCls) rec.status = status;
      }
  }

  /** Complete metadata-only list preparation. The sidebar schedules pixel loading.
   * The legacy name is retained for qclist callers; this never bakes pixels. */
  async function bakeCardPixels(id: number): Promise<void> {
    const rec = recs.value.find((r) => r.id === id);
    if (!rec?.card || rec.thumb) return;
    rec.status = '待打开';
    rec.statusCls = '';
  }

  /** 点击路：取像素 + 上屏 + 预热缩放（遮罩盖着，把首次缩放那笔一次性付掉）。 */
  let cardLoadCount = 0;
  async function loadCardPixels(rec: ViewerRec): Promise<void> {
    const control = loadControlFor(rec);
    cardLoadCount++;
    busy.value = true;
    showMask('正在取盘阵场景的图…', rec.name + '（按需生成或读取预览，'
      + previewDivLabel(effectivePreviewDiv(rec)) + ' 尺度）', false);
    try {
      await fetchCardPixels(rec, () => recs.value.includes(rec) && !control?.signal.aborted);
      await warmZoom(rec);
    } catch (e) {
      if (isLoadAbort(e)) throw e;
      const t = e instanceof Error ? e.message : String(e);
      rec.status = rec.discoveredTiff ? '打开失败' : '取图失败'; rec.statusCls = 'err'; rec.linkNote = t;
      if (rec.discoveredTiff) return;
      showErr('「' + rec.name + '」取图失败：' + t);
    } finally {
      cardLoadCount--;
      if (cardLoadCount === 0 && !imageLoadOwner) { hideMask(); busy.value = false; }
      void maybePrefetchCompare();             // 对比模式里换了图 → 可能换了场景
    }
  }

  /** `side` 只在分屏下由调用方（场景快捷入口按活动侧 / 拖放位置）给出。
   *  `origin='follow'` = Batch 自动跟随打开，不算用户手动意图。
   *  `stillWanted` 由自动跟随传入：JPG 解码也要几百毫秒到数秒，用户可能在这段时间
   *  已经选图/缩放/退出跟随。解码完成后、激活之前再查一次，过期就不再改动视图。 */
  async function openSceneJpg(meta: SceneOpenMeta, blob: Blob,
                              side?: 'A' | 'B',
                              origin: 'user' | 'follow' = 'user',
                              stillWanted?: () => boolean,
                              tiled?: Awaited<ReturnType<typeof fetchTiledSceneOverview>>) {
    if (stillWanted && !stillWanted()) return;
    if (origin === 'user') noteUserIntent();
    const matching = findRecByMeta(meta);
    const dup = tiled && matching?.sceneId !== meta.sceneId ? undefined : matching;
    if (dup) {
      // 已经在列表里的场景：只需重新上屏。**仍要过一遍预热** —— 重复打开往往正是
      // 换过预览档位之后（画布换了），那份旧画布的缩放缓存不作数。
      if (stillWanted && !stillWanted()) return;
      if (tiled) {
        const srcRev = tiled.source.asset.sourceRev;
        if (dup.srcRev !== srcRev) {
          const applied = await applySceneJpgToRec(dup, { ...meta, srcRev }, blob, undefined,
            true, stillWanted, undefined, tiled.source);
          if (!applied) return;
          dup.detailDiv = tiled.div;
        }
        dup.previewAsset = markRaw(tiled.source.asset);
        dup.tileSource = markRaw(tiled.source);
        renderTick.value++;
      }
      await activate(dup.id, side, origin);
      await warmZoom(dup);
      return;
    }
    busy.value = true;
    showMask('正在加载盘阵场景…', meta.name + '（服务端生成的预览 JPG，元数据 ' + meta.W + '×' + meta.H + '）', false);
    const rec: ViewerRec = {
      id: nextId++,
      file: markRaw(new File([blob], meta.name + '.jpg', { type: 'image/jpeg' })),
      probe: null, name: meta.name, size: blob.size,
      W: meta.W, H: meta.H,
      thumb: null, src: null, srcw: 0, srch: 0, nbands: 0, invert: false,
      stats: null, route: null, sceneId: null, lqPath: null,
      layout: '', status: '正在加载盘阵场景…', statusCls: '',
      paintedMode: null, maskRois: null, token: 0,
    };
    recs.value.push(rec);
    try {
      const applied = await applySceneJpgToRec(rec, tiled ? { ...meta, srcRev: tiled.source.asset.sourceRev } : meta,
        blob, undefined, false, stillWanted, undefined, tiled?.source);
      // 解码期间用户可能已经放弃这次跟随：把刚入列的空壳撤掉，不激活、不抢视图。
      if (!applied || (stillWanted && !stillWanted())) {
        const i = recs.value.indexOf(rec);
        if (i >= 0) recs.value.splice(i, 1);
        hideMask();
        busy.value = false;
        return;
      }
      if (tiled) {
        rec.previewAsset = markRaw(tiled.source.asset);
        rec.detailDiv = tiled.div;
      }
      await activate(rec.id, side, origin);
      await warmZoom(rec);                 // 遮罩仍盖着：把首次缩放的代价在这里付掉
      hideMask(); busy.value = false;
      messages.showReceipt('已打开盘阵场景「' + meta.name + '」（掩码按元数据 ' + meta.W + '×' + meta.H + ' 换算）', 'open-scene');
    } catch (e) {
      // 解不开就整条撤掉：留一条空壳 rec 在列表里，点它只会再失败一次。
      const i = recs.value.indexOf(rec);
      if (i >= 0) recs.value.splice(i, 1);
      hideMask(); busy.value = false;
      // 就地抛出，不自己弹错：唯一调用方是 scenes.open（/scenes 页），它把原因写进
      // scenes.error 才显示得出来；viewer 的错误条挂在 /viewer，写进去等于没报。
      throw e;
    }
  }

  /** Keep the old image and its native tiles until the replacement is verified and decoded. */
  async function displayImageRefresh(id: number, meta: SceneOpenMeta, row: SceneRow,
      loadJpeg: (() => Promise<Blob>) | undefined, stillWanted: () => boolean): Promise<boolean> {
    const rec = recs.value.find(r => r.id === id);
    if (!rec || !row.srcRev || drawMode.value || !stillWanted()) return false;
    const expected = rec.token;
    const wanted = () => rec.token === expected && recs.value.includes(rec) && stillWanted() && !drawMode.value;
    let asset: PreviewAsset | undefined;
    let tiles: TileSource | null = null;
    try {
      asset = await createPreviewAsset({ sceneId: row.id, expectedSourceRev: row.srcRev });
      if (!wanted()) return false;
      if (asset.sourceRev !== row.srcRev || asset.W !== meta.W || asset.H !== meta.H) {
        throw new ImageOpenError('新成果的版本或尺寸已变化，请重新查看', 409);
      }
      tiles = await openTileSource(asset);
    } catch (error) {
      if (!unavailableTiles(error)) throw error;
    }
    if (!wanted()) return false;
    if (rec.tileSource && !tiles) throw new Error('新版本的原生瓦片尚不可读，请稍后重试');
    const requested = previewRequestDiv(meta);
    const div = tiles ? overviewDiv(meta.W, meta.H, requested) : requested;
    let blob: Blob | undefined;
    let loadedDiv = row.previewDiv ?? div;
    if (loadJpeg) {
      try { blob = await loadJpeg(); }
      catch (error) { if (!tiles) throw error; }
    }
    if (!wanted()) return false;
    if (!blob) {
      loadedDiv = div;
      if (tiles) blob = (await coarseAssetOverview(tiles, div, undefined, undefined, requested)).blob;
      else {
        blob = await fetchDropSceneJpg(loadSrConfig(), row.id, div);
        if (jpegPlans.get(blob)?.source.version !== row.srcRev) throw new Error('新成果版本已变化，请重新查看');
      }
    }
    if (!wanted()) return false;
    const wasShown = panes.value.some(p => p.rec?.id === id);
    const old = activeRec.value;
    const priorSize = old?.thumb ? { w: old.thumb.width, h: old.thumb.height } : null;
    const priorView = { ...(activeSide.value === 'B' ? viewB.value : viewA.value) };
    const sameGroup = !!old?.sceneDir && old.sceneDir === meta.sceneDir;
    const applied = await applySceneJpgToRec(rec, meta, blob, undefined, true, stillWanted, undefined, tiles);
    if (!applied || !stillWanted()) return false;
    rec.detailDiv = loadedDiv;
    if (asset) rec.previewAsset = markRaw(asset);
    rec.card = markRaw({ row: { ...row, thumbnail_url: null }, meta });
    const png = blob.type === 'image/png';
    rec.file = markRaw(new File([blob], meta.name + (png ? '.png' : '.jpg'), { type: png ? 'image/png' : 'image/jpeg' }));
    await activate(id, undefined, 'follow', loadedDiv);
    if (!wasShown && sameGroup && priorSize && rec.thumb && compareMode.value !== 'flicker') {
      const side = activeSide.value, rect = rectForSide(side);
      setSideView(side, remapViewForImage(priorView, priorSize, { w: rec.thumb.width, h: rec.thumb.height }, rect.w, rect.h));
    }
    renderTick.value++;
    await nextTick();
    if (typeof requestAnimationFrame === 'function') await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    return stillWanted() && canvasAttached.value && rec.srcRev === row.srcRev
      && panes.value.some(p => p.rec?.id === id);
  }

  function fineTuneImage(allowDrawing = false) {
    const rec = activeRec.value;
    if (!rec?.thumb || !rec.sceneId || !rec.srcRev || rec.previewOnly
        || rec.stageKind === 'nosr' || rec.stageKind === 'mask' || (!allowDrawing && drawMode.value)) return null;
    return { rec, thumb: rec.thumb, scene_id: rec.sceneId, revision: rec.srcRev };
  }

  function fineTuneMaskTarget(): FineTuneOpenTarget | null {
    const image = fineTuneImage();
    if (!image) return null;
    const { rec, thumb, scene_id, revision } = image;
    const area = currentViewRect();
    const middle: Pt = area ? [(area.x0 + area.x1) / 2, (area.y0 + area.y1) / 2]
      : [thumb.width / 2, thumb.height / 2];
    let anchor = thumbToDisplaySource(...middle, thumb.width, thumb.height, rec.W, rec.H);
    const selected = rec.maskRois?.[roiSelIndex()];
    if (selected?.length) {
      const points = maskExportPoints(rec, selected);
      const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
      anchor = [(Math.min(...xs) + Math.max(...xs)) / 2, (Math.min(...ys) + Math.max(...ys)) / 2];
    }
    return { id: rec.id, scene_id, revision, center: clampSourcePixel(anchor, rec.W, rec.H) };
  }

  function fineTuneTarget(allowDrawing = false): FineTuneTarget | null {
    const image = fineTuneImage(allowDrawing);
    if (!image) return null;
    const { rec, thumb, scene_id, revision } = image;
    const { w, h } = activePaneRect();
    const { scale, ox, oy } = view.value;
    if (!(scale > 0 && w > 0 && h > 0 && thumb.width > 0 && thumb.height > 0)) return null;
    const toSource = (x: number, y: number) =>
      thumbToDisplaySource((x - ox) / scale, (y - oy) / scale, thumb.width, thumb.height, rec.W, rec.H);
    const [left, top] = toSource(0, 0);
    const [right, bottom] = toSource(w, h);
    const x0 = Math.max(0, left), y0 = Math.max(0, top), x1 = Math.min(rec.W, right), y1 = Math.min(rec.H, bottom);
    if (x0 >= x1 || y0 >= y1) return null;
    const center = clampSourcePixel([(x0 + x1) / 2, (y0 + y1) / 2], rec.W, rec.H);
    const selected = rec.maskRois?.[roiSelIndex()];
    return { id: rec.id, scene_id, revision, center,
      viewport: [Math.floor(x0), Math.floor(y0), Math.ceil(x1), Math.ceil(y1)],
      polygon: selected?.length && !selected.water ? maskExportPoints(rec, selected) : undefined };
  }

  function compressionBlockSelection(detected: [number, number, number, number][] = []): {
    target?: FineTuneOpenTarget;
    blocks?: FineTuneBlock[];
    reason?: string;
  } {
    const rec = activeRec.value;
    if (!rec?.sceneId || !rec.srcRev || rec.previewOnly) return { reason: '请关联服务端可修复的 PAN 原图' };
    if ((rec.tourIdentity && rec.tourIdentity.role !== 'pan') || rec.stageKind === 'nosr' || rec.stageKind === 'mask') {
      return { reason: '请切换到 PAN 本体' };
    }
    if (pendingPts.value?.length || pendingRect.value || merging.value) return { reason: '请先完成当前掩码编辑' };
    if (!rec.maskRois?.length && !detected.length) return { reason: '请在当前 PAN 上检测压缩块或绘制局部掩码' };
    const target = fineTuneTarget(true);
    if (!target) return { reason: '请将 PAN 原图移入当前视野' };
    const polygons = (rec.maskRois ?? []).filter(roi => !roi.water && roi.length >= 3 && roi.length <= 512)
      .map(roi => maskExportPoints(rec, roi));
    for (const [left, top, w, h] of detected) {
      const right = left + w - 1, bottom = top + h - 1;
      polygons.push([[left, top], [right, top], [right, bottom], [left, bottom]]);
    }
    if (!polygons.length) return { reason: '请选择 3–512 个顶点的矩形或多边形掩码' };
    const visible = new Map<string, { block: FineTuneBlock; distance: number }>();
    for (const polygon of polygons) {
      const hit = nearestVisiblePolygonPoint(polygon, target.viewport, target.center);
      if (!hit) continue;
      const key = polygon.map(p => p.join(',')).sort().join(';');
      if (visible.has(key)) continue;
      visible.set(key, { block: { polygon, center: clampSourcePixel(hit.point, rec.W, rec.H) }, distance: hit.distance });
    }
    const blocks = [...visible.values()].sort((a, b) => a.distance - b.distance).map(item => item.block);
    if (!blocks.length) return { reason: '当前视野没有可修复的掩码，请移动视野' };
    return { target: { id: target.id, scene_id: target.scene_id, revision: target.revision,
      ...blocks[0], compression_block: true }, blocks };
  }

  const fineTunePublication = ref({ busy: false, refreshing: false, error: '' });
  const stagedBlocks = shallowRef<StagedBlock[]>([]);
  const requestedBlock = shallowRef<StagedBlock>();
  const activeBlocks = computed(() => stagedBlocks.value.filter(item =>
    item.scene_id === activeRec.value?.sceneId && item.revision === activeRec.value?.srcRev));

  function stageBlock(entry: StagedBlock, previous?: StagedBlock) {
    const [x,y,w,h] = entry.region;
    const keep = activeBlocks.value.filter(item => item !== previous && item.region.join() !== entry.region.join());
    if (keep.length >= 16) return '最多暂存 16 个块，请先应用或移除部分记录';
    if (keep.some(({ region: [a,b,c,d] }) => x < a+c && a < x+w && y < b+d && b < y+h))
      return '与暂存块重叠，请先移除冲突的记录';
    stagedBlocks.value = [entry, ...stagedBlocks.value.filter(item => !activeBlocks.value.includes(item) || keep.includes(item))];
    showToast('已暂存，可在消息中心查看和统一应用');
  }

  function applyStagedBlocks() {
    if (!activeRec.value || !activeBlocks.value.length) return;
    return publishFineTune(activeRec.value.id, '', undefined, undefined, activeBlocks.value);
  }

  const requestedFineTuneDraft = shallowRef<FineTuneDraft>();
  function canPreviewFineTuneDraft(draft: FineTuneDraft): boolean {
    const rec = activeRec.value;
    return !!rec?.thumb && !rec.previewOnly && !drawMode.value && !busy.value && !fineTunePublication.value.busy
      && rec.sceneId === draft.scene_id && rec.srcRev === draft.revision;
  }
  const lastFineTunePublication = shallowRef<{ id: number; revision: FineTuneRevision }>();
  async function publishFineTune(id: number, token: string, params?: FineTuneParams, blocks?: FineTuneBlock[], staged?: StagedBlock[]): Promise<boolean> {
    if (fineTunePublication.value.busy) return false;
    fineTunePublication.value = { busy: true, refreshing: false, error: '' };
    const label = staged ? '已应用 ' + staged.length + ' 个暂存块' : blocks ? '已应用选中块的微调' : params ? '微调已应用' : '已撤销微调';
    try {
      if (staged) {
        const batch = await prepareStagedBlocks(id, staged);
        if (activeRec.value?.id !== id || activeBlocks.value !== staged) throw new Error('当前影像或暂存记录已变化，请重新应用');
        token = batch.token;
        blocks = batch.blocks;
      }
      const result = blocks ? await writeFineTune(token, params, blocks) : await writeFineTune(token, params);
      if (staged) stagedBlocks.value = stagedBlocks.value.filter(item => !staged.includes(item));
      lastFineTunePublication.value = { id, revision: result };
      fineTunePublication.value.refreshing = true;
      let displayed = false;
      try { displayed = await refreshFineTunedPan(id, result); }
      catch { /* The write is committed even when display refresh fails. */ }
      showToast(displayed ? label : `${label}，请刷新 Viewer 影像`);
      return true;
    } catch (error) {
      fineTunePublication.value.error = error instanceof Error ? error.message : String(error);
      return false;
    } finally {
      fineTunePublication.value.busy = fineTunePublication.value.refreshing = false;
    }
  }

  async function refreshFineTunedPan(id: number, result: FineTuneRevision): Promise<boolean> {
    const rec = recs.value.find(row => row.id === id);
    if (!rec?.sceneId || rec.previewOnly) return false;
    if (activeId.value === id && rec.srcRev !== result.revision) {
      closeFineTuneCompare();
      fineTuneCompareAvailable.value = false;
    }
    const revisionBefore = rec.srcRev;
    const wanted = () => recs.value.includes(rec) && rec.srcRev === revisionBefore;
    const tilePreferred = !!rec.tileSource;
    forgetScenePreviewBlobs([rec.sceneId, result.scene_id]);
    const row: SceneRow = {
      satellite: null, sensor: null, date: null, size_bytes: rec.size, fake: false,
      rel: null, lq_path: rec.lqPath, ...rec.card?.row, id: rec.sceneId, name: rec.name, W: rec.W, H: rec.H,
      srcRev: result.revision, jpgUrl: null, hasPreview: false, thumbnail_url: null,
    };
    const div = effectivePreviewDiv(rec);
    const tiles = tilePreferred
      ? await fetchTiledSceneOverview({ ...row, id: result.scene_id }, div, undefined, wanted)
      : null;
    if (!wanted()) return false;
    const blob = tiles?.blob ?? await fetchDropSceneJpg(loadSrConfig(), result.scene_id, div);
    const plan = jpegPlans.get(blob);
    const fetchedRevision = tiles?.source.asset.sourceRev ?? plan?.source.version;
    if (!wanted() || fetchedRevision !== result.revision) return false;
    const meta: SceneOpenMeta = { ...rec.card?.meta, sceneId: rec.sceneId, srcRev: result.revision,
      name: rec.name, W: rec.W, H: rec.H, lqPath: rec.lqPath, sceneDir: rec.sceneDir,
      serverMaskPath: rec.serverMaskPath, stageKind: rec.stageKind, stageSuffix: rec.resolvedSuffix };
    if (!await applySceneJpgToRec(rec, meta, blob, undefined, true, wanted, undefined, tiles?.source ?? null)) return false;
    rec.card = markRaw({ row, meta });
    return rec.srcRev === result.revision;
  }

  /* ---------------- 左侧列表：收藏 / 多选 / 批量清理 / 撤回 ---------------- */

  const refreshingCards = ref(false);

  async function refreshCardLabels(canApply: () => boolean, report = showToast): Promise<string[]> {
    if (refreshingCards.value || !recs.value.length) return [];
    refreshingCards.value = true;
    try {
      const cfg = loadSrConfig();
      const workspace = workspaceVersion.value;
      const cards = recs.value.filter(rec => rec.sceneId && !rec.pending && !rec.resolvingSource);
      const requests = new Map<string, Awaited<ReturnType<typeof apiSceneCardStatus>> | null>();
      const targets = cards.map(rec => ({ rec, id: rec.sceneId!, revision: rec.srcRev }));
      const ids = [...new Set(targets.map(target => target.id))];
      let cursor = 0;
      await Promise.all([0, 1].map(async () => {
        while (cursor < ids.length && workspaceVersion.value === workspace && canApply()) {
          const id = ids[cursor++];
          try { requests.set(id, await apiSceneCardStatus(cfg, id, AbortSignal.timeout(5000))); }
          catch { requests.set(id, null); }
        }
      }));
      if (workspaceVersion.value !== workspace || !canApply()) return [];

      const live = new Set(recs.value);
      const missing = new Set<number>();
      const mtfc = new Map<string, boolean>();
      let checked = 0;
      let unavailable = 0;
      for (const { rec, id, revision } of targets) {
        if (!live.has(rec) || rec.sceneId !== id || rec.srcRev !== revision) continue;
        const status = requests.get(id);
        if (!status) { unavailable++; continue; }
        checked++;
        if (!status.exists) {
          if (rec.route === 'jpg' || !rec.file.size) missing.add(rec.id);
          continue;
        }
        const dir = rec.sceneDir || rec.lqPath;
        if (dir) {
          rec.stageLabel = sceneImageLabel(rec.stageKind, rec.resolvedSuffix ?? rec.card?.meta.stageSuffix,
            rec.verifiedFileName ?? status.name, dir, rec.viewerRole);
          if (typeof status.mtfcAdded === 'boolean') mtfc.set(normDir(dir), status.mtfcAdded);
        }
      }
      for (const rec of recs.value) {
        const added = mtfc.get(normDir(rec.sceneDir || rec.lqPath || ''));
        if (added !== undefined) rec.mtfcAdded = added;
      }
      if (missing.size) {
        pushUndo(`清除失效影像 ${missing.size} 张`);
        dropRecs(missing);
      }
      report(checked || unavailable
        ? `已核对 ${checked} 张影像，清除 ${missing.size} 张失效卡片${unavailable ? `，${unavailable} 张暂未核实` : ''}`
        : '当前没有可核对的服务端影像');
      return [...mtfc].filter(([, added]) => !added).map(([dir]) => dir);
    } finally {
      refreshingCards.value = false;
    }
  }

  function snapshot(label: string): ListSnapshot {
    const raw = toRaw(recs.value);
    return {
      label,
      recs: raw.slice(),
      fav: raw.map((r) => [r.id, r.fav ? (r.favAt ?? 0) : null] as const),
      activeId: activeId.value,
      paneA: paneA.value,
      paneB: paneB.value,
      activeSide: activeSide.value,
      compareList: [...compareList.value],
      viewA: { ...viewA.value },
      viewB: { ...viewB.value },
      viewFor: {
        A: viewFor.A ? { ...viewFor.A } : null,
        B: viewFor.B ? { ...viewFor.B } : null,
      },
    };
  }

  /** 动列表之前压一格。只收**结构操作**（增删、收藏）；打开/切换/拉伸/掩码不进来。 */
  function pushUndo(label: string): void {
    const next = [...undoStack.value, snapshot(label)];
    undoStack.value = next.length > UNDO_MAX ? next.slice(next.length - UNDO_MAX) : next;
  }

  /** 撤回一张：成员、顺序、收藏、活动侧与两格引用一起回退；像素不动。 */
  function undo(): string | null {
    const stack = undoStack.value;
    const s = stack[stack.length - 1];
    if (!s) return null;
    undoStack.value = stack.slice(0, -1);

    const fav = new Map(s.fav);
    for (const rec of s.recs) {
      const at = fav.get(rec.id);
      if (at == null) { rec.fav = false; rec.favAt = undefined; }
      else { rec.fav = true; rec.favAt = at; }
    }
    recs.value = s.recs.slice();
    activeId.value = s.activeId;
    paneA.value = s.paneA;
    paneB.value = s.paneB;
    activeSide.value = s.activeSide;
    compareList.value = s.compareList.slice();
    viewA.value = { ...s.viewA };
    viewB.value = { ...s.viewB };
    viewFor.A = s.viewFor.A ? { ...s.viewFor.A } : null;
    viewFor.B = s.viewFor.B ? { ...s.viewFor.B } : null;
    selectedIds.value = selectedIds.value.filter((id) => recs.value.some((r) => r.id === id));
    const a = activeRec.value;
    if (a?.thumb) repaintOnActivate(a);
    else if (a?.status === '预览已释放，点击重新加载' && !a.pending) {
      void activate(a.id, activeSide.value, 'follow');
    }
    renderTick.value++;
    return s.label;
  }

  /** 批量移除的共同底座：**不逐张走 removeRec** —— 那会在每次 splice 后激活「最后一张」，
   *  清理 20 张就取 20 次图，其中 19 次是白取。这里只在最后处理一次活动侧。
   *  活动图被清掉时也不自动打开下一张：批量清理不该顺手把一张没点过的卡拉起来取图。 */
  function dropRecs(ids: Set<number>): number {
    for(const id of ids)cancelAssetAssociation(id);
    for(const [key,job] of cardFetchInflight)if(ids.has(Number(key.split('|')[0])))job.control?.stop();
    if (imageLoadOwner && ids.has(imageLoadOwner.rec.id)) imageLoadOwner.control.stop();
    const before = recs.value.length;
    recs.value = recs.value.filter((r) => !ids.has(r.id));
    const n = before - recs.value.length;
    if (!n) return 0;
    pruneSpotlight();
    selectedIds.value = selectedIds.value.filter((id) => !ids.has(id));

    let paneCleared = false;
    if (paneA.value !== null && ids.has(paneA.value)) {
      paneA.value = null; viewFor.A = null; paneCleared = true;
    }
    if (paneB.value !== null && ids.has(paneB.value)) {
      paneB.value = null; viewFor.B = null; paneCleared = true;
    }
    compareList.value = pruneCompareList(compareList.value, recs.value.map((r) => r.id));

    if (activeId.value !== null && ids.has(activeId.value)) {
      // 分屏里另一格还在的话，活动侧交给它；否则画布回空白态。
      const otherSide = activeSide.value === 'A' ? 'B' : 'A';
      const otherId = otherSide === 'A' ? paneA.value : paneB.value;
      if (otherId !== null) {
        activeSide.value = otherSide;
        activeId.value = otherId;
        clearRoiSel();
        clearCloud();
        renderTick.value++;
      } else {
        activeId.value = null;
        blankCanvas();
      }
    } else if (paneCleared) {
      renderTick.value++;
    }
    // 多选也一并退出 —— 没卡可勾时顶栏那颗键是禁用的，留着多选态就退不出去了。
    if (!recs.value.length) {
      selectMode.value = false;
    }
    return n;
  }

  /** 列表清空后的画布空白态（与 removeRec 关掉最后一张时逐字同一套）。 */
  function blankCanvas(): void {
    activeSide.value = 'A';
    view.value = { scale: 1, ox: 0, oy: 0 };
    viewFor.A = null;
    viewFor.B = null;
    marker.value = null;
    exitDraw();
    clearRoiSel();
    clearCloud();
    renderTick.value++;
  }

  /** 收藏 / 取消收藏：全选中都收藏了 → 一起取消，否则把没收藏的都收上。
   *  返回动了几个（0 = 没有可动的，工具条那颗键对得上）。 */
  function toggleFavorite(ids: readonly number[] = selectedIds.value): number {
    const targets = ids
      .map((id) => recs.value.find((r) => r.id === id))
      .filter((r): r is ViewerRec => !!r && !r.pending);
    if (!targets.length) return 0;
    const allFav = targets.every((r) => r.fav);
    pushUndo(allFav ? '取消收藏' : '收藏');
    if (allFav) {
      for (const r of targets) { r.fav = false; r.favAt = undefined; }
    } else {
      // 同一批共用一个基准、按顺序 +1：置顶组内保持用户勾选的先后。
      const base = Date.now();
      targets.forEach((r, i) => {
        if (r.fav) return;
        r.fav = true;
        r.favAt = base + i;
      });
    }
    return targets.length;
  }

  /** 清理冗余 = 清掉所有失败的卡（含批量占位里标红那些）。
   *  收藏的即使失败也留着 —— 收藏的意思就是「别自动动它」。 */
  function removeRedundant(): number {
    const ids = new Set(
      recs.value.filter((r) => r.statusCls === 'err' && !r.fav).map((r) => r.id),
    );
    if (!ids.size) return 0;
    pushUndo('清理冗余 ' + ids.size + ' 张');
    return dropRecs(ids);
  }

  /** 清理全部 = 清掉所有**没收藏**的卡；收藏的一张不动。 */
  function removeAll(): number {
    const ids = new Set(recs.value.filter((r) => !r.fav).map((r) => r.id));
    if (!ids.size) return 0;
    pushUndo('清理全部 ' + ids.size + ' 张');
    return dropRecs(ids);
  }

  function removeImageGroup(key: string, neighborId?: number) {
    if (!key) return;
    const group = recs.value.filter(r => imageGroupKey(r.sceneDir || r.lqPath) === key);
    const ids = new Set(group.filter(r => !r.fav && !r.pending).map(r => r.id));
    if (!ids.size) return;
    const wasActive = activeId.value !== null && ids.has(activeId.value);
    const target = group.find(r => r.fav && !r.pending)?.id ?? neighborId;
    pushUndo(`移除影像组中的 ${ids.size} 张`);
    dropRecs(ids);
    if (wasActive && activeId.value === null && target != null) void activate(target);
    showToast(`已移除 ${ids.size} 张影像${group.some(r => r.fav) ? '，已保留收藏' : ''}，可撤回`);
  }

  /** 移除多选勾中的那些。 */
  function sortCollection(key: (r: ViewerRec) => string) {
    pushUndo('影像列表排序');
    recs.value = [...recs.value].sort((a,b) => key(a).localeCompare(key(b), 'en', {numeric:true}));
  }

  function removeSelected(): number {
    const ids = new Set(
      selectedIds.value.filter((id) => {
        const r = recs.value.find((x) => x.id === id);
        return !!r && !r.pending;
      }),
    );
    if (!ids.size) return 0;
    pushUndo('移除选中 ' + ids.size + ' 张');
    return dropRecs(ids);
  }

  function removeRec(id: number, recordUndo = true) {
    if (imageLoadOwner?.rec.id === id) imageLoadOwner.control.stop();
    const i = recs.value.findIndex((r) => r.id === id);
    if (i < 0 || recs.value[i].pending) return;
    cancelAssetAssociation(id);
    for(const [key,job] of cardFetchInflight)if(key.startsWith(id+'|'))job.control?.stop();
    if (recordUndo) pushUndo('移除 1 张');
    recs.value.splice(i, 1);
    pruneSpotlight();
    selectedIds.value = selectedIds.value.filter((x) => x !== id);
    // 分屏的两格与点选清单都可能还指着它
    let paneCleared = false;
    if (paneA.value === id) { paneA.value = null; paneCleared = true; viewFor.A = null; }
    if (paneB.value === id) { paneB.value = null; paneCleared = true; viewFor.B = null; }
    compareList.value = pruneCompareList(compareList.value, recs.value.map((r) => r.id));
    if (activeId.value === id) {
      activeId.value = null;
      clearRoiSel();
      const next = recs.value[recs.value.length - 1];
      // 走 activate → placeRec：活动侧那张被关掉后，格子与 activeId 的不变量自动恢复
      if (next) void activate(next.id);
      else blankCanvas();
    } else if (paneCleared) {
      // 关掉的是**非活动侧**那张：那一格当场空出来，得重画（活动侧什么都没变）
      renderTick.value++;
    }
  }

  /** 清空左侧暂存区（「一键解析」按键的第一件事：先清空，再看着它长出来）。
   *
   *  与逐张 removeRec 的差别有两处，都是刻意的：
   *  * **只清视图，不动盘上任何文件** —— 所以这颗按钮不弹二次确认：卡片随时能由
   *    那份 .txt 再跑一次长回来，它不是数据丢失；
   *  * 同时 `stopPrefetch()`：在飞的对比预取还指着已经不在列表里的 rec；
   *
   *  返回清掉几张（调用方报给用户）。 */
  function clearRecs(): number {
    imageLoadOwner?.control.stop();
    importRequest?.abort();
    finishImportPanel(false);
    workspaceVersion.value++;
    // 收藏的卡留下：一键解析是「换一批看」，而收藏是用户明确要留住的那几张。
    const keep = recs.value.filter((r) => r.fav);
    const retained = new Set(keep.map(r=>r.id));
    for(const id of assetAssociations.keys())if(!retained.has(id))cancelAssetAssociation(id);
    for(const [key,job] of cardFetchInflight)if(!retained.has(Number(key.split('|')[0])))job.control?.stop();
    const n = recs.value.length - keep.length;
    stopPrefetch();                      // 在飞的预取自己发现代次变了就收手
    if (markerTimer !== null) { clearTimeout(markerTimer); markerTimer = null; }
    recs.value = keep;
    pruneSpotlight();
    // 批量开跑是新的一章：上一批的增删不再可撤（否则撤回会把半批卡与占位卡混回一起）。
    undoStack.value = [];
    selectMode.value = false;
    selectedIds.value = [];
    const keepIds = new Set(keep.map((r) => r.id));
    if (paneA.value !== null && !keepIds.has(paneA.value)) { paneA.value = null; viewFor.A = null; }
    if (paneB.value !== null && !keepIds.has(paneB.value)) { paneB.value = null; viewFor.B = null; }
    compareList.value = pruneCompareList(compareList.value, [...keepIds]);
    marker.value = null;
    exitDraw();                          // 画了一半的框/多边形跟着这张图一起作废
    clearRoiSel();
    clearCloud();
    clearLights();
    if (activeId.value !== null && !keepIds.has(activeId.value)) {
      activeId.value = null;
      blankCanvas();
    } else {
      renderTick.value++;
    }
    return n;
  }

  /* ---------------- 拉伸 / 视图 ---------------- */
  /** 激活一张**已经解码过**的图：决定要不要重画。

      没画过（paintedMode 为 null）→ 按起手值画一次：盘阵场景 = 直方图均衡
      （见 lib/scene.startStretch），本地图 = 工具栏当前模式。

      画过 → 只有「本地图 + 工具栏模式变了」才跟一次。盘阵场景不跟随全局：用户在
      某张场景图上选过的模式是那张图的属性，不该被另一张图上的操作改掉。 */
  function repaintOnActivate(rec: ViewerRec) {
    if(rec.displayStretch){if(rec.stretchPreview&&!displayPaints.has(rec.id))renderDisplayStretch(rec,false);return;}
    if (rec.paintedMode === null) {
      paintStretch(rec, startStretch(rec.route, stretchMode.value));
    } else if (rec.route !== 'jpg' && rec.paintedMode !== stretchMode.value) {
      paintStretch(rec);
    }
  }

  /** 按 mode 重画 rec 的显示画布，并把「这张图现在是这个模式」记在它自己身上。
      盘阵场景同样走这条路：服务端生成的直方图均衡只是**底图**，显示层照常可二次
      拉伸（均衡是不可逆的，拉不回来 —— 这一点在工具栏 title 里说明）。 */
  function paintStretch(rec: ViewerRec, mode: StretchMode = stretchMode.value) {
    if (rec.tileDisplay === 'binary' || !rec.thumb) return;
    if(rec.displayStretch){renderDisplayStretch(rec,false);return;}
    if (!materializePreviewPixels(rec) || !rec.src) return;
    const ctx = rec.thumb.getContext('2d');
    if (!ctx) return;
    // 逐带拉伸/上屏：16384 档位整幅 RGBA 又是约 1GB，一次分配会把
    // 「画布 + Float32 + RGBA」叠到 3GB 以上。带高按约 16MB 输出反推，
    // 峰值只多这一条带；putImageData 每带落在自己的 y 偏移上。
    const w = rec.srcw, h = rec.srch, nb = rec.nbands;
    const bandRows = Math.max(1, Math.min(512, Math.floor((16 * 1024 * 1024) / (w * 4))));
    for (let y = 0; y < h; y += bandRows) {
      const rows = Math.min(bandRows, h - y);
      const baked = !!rec.tileSource && mode === 'equal';
      const rgba = stretchRgba(rec.src.subarray(y * w * nb, (y + rows) * w * nb),
        w, rows, nb, rec.stats, baked ? 'linear' : mode, rec.invert, undefined,
        baked ? { low: 0, high: 255 } : undefined);
      ctx.putImageData(browserKit.createImageData(rgba, w, rows), 0, y);
    }
    rec.paintedMode = mode;
  }

  /** 工具栏改拉伸：改的是**当前这张图**（记在 rec.paintedMode 上），同时把全局
      模式更新成同一个值，作为之后新打开的本地图的起手。

      盘阵场景不写回全局：那会让「看过一张场景图」默默改掉本地 TIF 的起手模式，
      而场景那条链路用户要的是本图独立。

      **对比模式下改一次刷两侧**：并排看的两张图若用着不同拉伸，看到的差异里混着
      拉伸差异，对比结论就是错的。关闭模式下仍是「每张图各自记」（e2e 盯着这条）。 */
  const histogramScope=ref<'whole'|'view'>('whole');
  const histogramTarget=ref<'active'|'A'|'B'>('active');
  const histogramRec=computed(()=>histogramTarget.value==='active'?activeRec.value:
    comparisonStretchPair()[histogramTarget.value==='A'?0:1]??activeRec.value);
  const stretchLink=ref<'independent'|'shared'>('independent');
  const displayJobs=new Map<number,number>();
  const tileHistograms=shallowRef(new Map<string,BandStats>());
  const displayPaints=new Map<number,number>();
  const displaySamples=new WeakMap<Float32Array|Uint8Array,PixelPlane>();
  let stretchVersion=0;
  function cachedPlane(rec:ViewerRec):PixelPlane|null {
    if(rec.progressivePreview)return rec.progressiveDN??null;
    return rec.src&&rec.srcw&&rec.srch?{src:rec.src,w:rec.srcw,h:rec.srch,nb:rec.nbands||1,stats:rec.stats,invert:rec.invert}:rec.progressiveDN??null;
  }
  function comparisonStretchPair() {
    return compareMode.value==='flicker'?[flickerRefRec.value,flickerAltRec.value]:split.value?[recForSide('A'),recForSide('B')]:[];
  }
  function stretchDomain(rec:ViewerRec) {
    if(rec.tileSource?.info.displayProfiles) {
      const {dtype,photometric,scale,offset,unit}=rec.tileSource.info;
      return JSON.stringify(['tile-dn',dtype,photometric??null,scale??1,offset??0,unit??'']);
    }
    if(!rec.progressiveDN&&(rec.route==='jpg'||rec.route==='img'))return 'display-gray';
    const d=rec.dnDomain??rec.probe;
    return d?`dn:${d.bits}:${d.sampleFormat}`:'dn:unknown';
  }

  const repairDisplayPair = computed(() => {
    const [a, b] = comparisonStretchPair();
    if (!a?.sceneDir || a.sceneDir !== b?.sceneDir || a.W !== b.W || a.H !== b.H) return null;
    const stem = (rec: ViewerRec) => (rec.tileSource?.asset.name || rec.name).replace(/\.(tiff?|jpe?g)$/i, '').toLowerCase();
    const backup = /^(.+)_old_(?:latest|2)$/;
    if (stem(a).match(backup)?.[1] === stem(b)) return { before: a, after: b };
    if (stem(b).match(backup)?.[1] === stem(a)) return { before: b, after: a };
    return null;
  });
  const repairTonePair = computed(() => {
    const pair = repairDisplayPair.value;
    if (!pair) return null;
    const { before, after } = pair;
    const a = before.tileSource, b = after.tileSource;
    if (!before.thumb || !after.thumb || !a?.info.displayProfiles || !b?.info.displayProfiles
      || a.info.categorical || b.info.categorical || a.info.stretchVersion !== b.info.stretchVersion
      || stretchDomain(before) !== stretchDomain(after)) return null;
    return { ...pair, key: JSON.stringify([before.id, a.key, after.id, b.key]) };
  });

  watch([()=>histogramRec.value?.tileSource,()=>repairTonePair.value?.before.tileSource], (sources,_,onCleanup)=>{
    const controller=new AbortController();
    onCleanup(()=>controller.abort());
    const unique = new Map(sources.filter((source): source is TileSource => !!source?.info.displayProfiles
      && source.display !== 'binary' && !tileHistograms.value.has(source.key)).map(source => [source.key, source]));
    for (const source of unique.values()) void fetchAssetTileStats(source.asset,source.info.band,controller.signal).then(s=>{
      if(controller.signal.aborted||s.rasterVersion!==source.info.rasterVersion)return;
      const hist=new Float64Array(s.hist),cdf=new Float64Array(hist.length);
      let sum=0;
      for(let i=0;i<hist.length;i++)cdf[i]=sum+=hist[i];
      const next=new Map(tileHistograms.value);
      next.set(source.key,{min:s.bounds[0],max:s.bounds[1],p2:s.p2,p98:s.p98,total:s.total,hist,cdf});
      if(next.size>32)next.delete(next.keys().next().value!);
      tileHistograms.value=next;
      renderTick.value++;
    }).catch(()=>{ /* The manual DN fields remain usable if source statistics are unavailable. */ });
  },{immediate:true});
  const sharedStretchReason=computed(()=>{
    const [a,b]=comparisonStretchPair();
    if(!a||!b||a.id===b.id)return '请先打开两张对比影像';
    if(a.tileDisplay==='binary'||b.tileDisplay==='binary')return '掩码使用固定黑白配色';
    if (repairDisplayPair.value && !repairTonePair.value) return '修复前后共享拉伸需要两张同 DN 数值域的源 TIFF';
    const native = a.tileSource?.info.displayProfiles && b.tileSource?.info.displayProfiles && a.thumb && b.thumb;
    const pa=cachedPlane(a),pb=cachedPlane(b);
    if(!native&&(!pa||!pb))return '等待两张影像的缓存像素';
    if((pa?.nb??a.nbands)!==1||(pb?.nb??b.nbands)!==1)return '共享暂仅支持单波段灰度影像';
    const da=stretchDomain(a),db=stretchDomain(b);
    if(da!==db||da==='dn:unknown'||(!native&&(pa?.invert??a.invert)!==(pb?.invert??b.invert)))return '数据来源、DN 类型或反相方式不同，不能共享映射';
    if(da!=='display-gray'&&(!a.sceneDir||a.sceneDir!==b.sceneDir))return '缺少同景身份，不能确认两图 DN 数值域可比';
    if(!native&&pa&&pb&&[planeStats(pa)[0],planeStats(pb)[0]].some(s=>!Number.isFinite(s.min)||!Number.isFinite(s.max)))return '当前范围没有有效采样值';
    return '';
  });
  function histogramForRec(rec:ViewerRec|null,scope=histogramScope.value) {
    if(!rec||rec.tileDisplay==='binary')return null;
    if(rec.thumb&&rec.tileSource?.info.displayProfiles){
      const {dtype}=rec.tileSource.info;
      const bounds=dtype==='uint16'?[0,65535]:dtype==='int16'?[-32768,32767]:dtype==='uint8'?[0,255]:[0,1];
      const stats=tileHistograms.value.get(rec.tileSource.key)??{
        min:bounds[0]!,max:bounds[1]!,p2:bounds[0]!,p98:bounds[1]!,total:0,
        hist:new Float64Array(1024),cdf:new Float64Array(1024),
      };
      const d=rec.displayStretch,mode=d?.mode??'equal';
      return {id:rec.id,stats:[stats],mode,custom:d?.custom??false,curve:d?.curve,
        ...(d?{low:d.low,high:d.high}:presetRange(stats,mode)),source:'源 TIFF DN · 全源分层采样'};
    }
    const p=cachedPlane(rec);
    if(!p)return null;
    let rect:ReturnType<typeof visibleThumbRect>=null;
    if(scope==='view'){
      const pane=panes.value.find(v=>v.rec?.id===rec.id)??panes.value[0];
      if(!pane)return null;
      const basis=pane.rec?.thumb??pane.rec?.progressivePreview;
      if(!basis)return null;
      const r=visibleThumbRect(pane.view,pane.rect.w,pane.rect.h,basis.width,basis.height);
      if(!r)return null;
      rect={x0:Math.floor(r.x0*p.w/basis.width),y0:Math.floor(r.y0*p.h/basis.height),
        x1:Math.min(p.w-1,Math.floor(r.x1*p.w/basis.width)),y1:Math.min(p.h-1,Math.floor(r.y1*p.h/basis.height))};
    }
    const stats=planeStats(p,rect??undefined),mode=rec.displayStretch?.mode??rec.paintedMode??startStretch(rec.route,stretchMode.value);
    if(!stats[0]||!Number.isFinite(stats[0].min)||!Number.isFinite(stats[0].max))return null;
    return {id:rec.id,stats,mode,custom:rec.displayStretch?.custom??false,curve:rec.displayStretch?.curve,
      ...(rec.displayStretch?{low:rec.displayStretch.low,high:rec.displayStretch.high}:presetRange(stats[0],mode)),
      source:stretchDomain(rec)==='display-gray'?(rec.route==='img'?'预览像素 · 显示灰度':'JPG 显示灰度 · 仅二次拉伸，不能恢复原始 DN'):
        rec.progressivePreview?'TIFF 采样 DN · 渐进概览':'TIFF 采样 DN · '+(p.nb===1?'单波段':'首波段直方图，RGB 共用范围')};
  }
  function histogramSnapshot(scope=histogramScope.value){return histogramForRec(histogramRec.value,scope);}
  type RepairTone = {
    automatic: boolean;
    saved: { rec: ViewerRec; key: string; display?: string; settings?: DisplayStretch;
      defaultMode?: StretchMode; paintedMode: ViewerRec['paintedMode'] }[];
  };
  let repairTone: RepairTone | null = null;

  type StretchPresetChange = {
    mode: StretchMode;
    before: ReturnType<typeof capturePresetDisplay>[];
    after: DisplayStretch[];
    linkBefore: typeof stretchLink.value;
    linkAfter: typeof stretchLink.value;
    repair: RepairTone | null;
    automatic?: boolean;
    globalBefore: StretchMode;
    previousGlobalVersion?: number;
    sharedPair?: string;
  };
  const stretchPresets = new WeakMap<DisplayStretch, StretchPresetChange>();
  let globalPresetVersion: number | undefined;

  function capturePresetDisplay(rec: ViewerRec) {
    return { id: rec.id, settings: rec.displayStretch, display: rec.tileDisplay, painted: rec.paintedMode,
      defaultMode: rec.stretchDefaultMode, sourceRev: rec.srcRev };
  }

  function currentStretchPreset() {
    const settings = histogramRec.value?.displayStretch;
    const change = settings && stretchPresets.get(settings);
    if (change?.linkAfter === stretchLink.value && change.repair === repairTone
      && change.before.every(({ id, sourceRev }, i) => {
        const rec = recs.value.find(target => target.id === id);
        return rec?.displayStretch === change.after[i] && rec.srcRev === sourceRev;
      })) return change;
  }
  const activeStretchPreset = computed(() => currentStretchPreset()?.mode);

  function restoreRepairTone() {
    if (!repairTone) return;
    for (const saved of repairTone.saved) {
      const { rec } = saved;
      if (!recs.value.includes(rec) || rec.tileSource?.key !== saved.key) continue;
      displayJobs.set(rec.id, (displayJobs.get(rec.id) ?? 0) + 1);
      rec.tileDisplay = saved.display;
      rec.displayStretch = saved.settings;
      rec.stretchDefaultMode = saved.defaultMode;
      rec.paintedMode = saved.paintedMode;
    }
    repairTone = null;
    renderTick.value++;
  }

  function applyRepairToneDefault(mode: 'linear' | 'linear2' = 'linear2') {
    const pair = repairTonePair.value;
    const stats = pair && histogramForRec(pair.before)?.stats;
    if (!pair || !stats) return;
    const reference = stats[0];
    const limits = presetRange(reference, mode);
    const range = limits.high > limits.low ? limits : presetRange(reference, 'linear');
    const padding = range.low === range.high ? Math.max(1, Math.abs(range.low) * 0.01) : 0;
    const version = ++stretchVersion;
    for (const rec of [pair.before, pair.after]) {
      rec.displayStretch = markRaw<DisplayStretch>({ low: range.low - padding, high: range.high + padding,
        mode: 'linear', custom: true, stats, version, domain: stretchDomain(rec), sourceRev: rec.srcRev });
      renderDisplayStretch(rec, false);
    }
  }

  function startRepairTone() {
    const pair = repairTonePair.value;
    if (!pair) return;
    repairTone = { automatic: true, saved: [pair.before, pair.after].map(rec => ({
      rec, key: rec.tileSource!.key, display: rec.tileDisplay, settings: rec.displayStretch,
      defaultMode: rec.stretchDefaultMode, paintedMode: rec.paintedMode,
    })) };
    stretchLink.value = 'shared';
    applyRepairToneDefault();
  }

  watch(()=>comparisonStretchPair().map(r=>r?`${r.id}:${r.srcRev??''}`:'').join('|'),()=>{
    if (!repairTonePair.value) stretchLink.value='independent';
    histogramTarget.value='active';
  });
  watch(()=>repairTonePair.value?.key, key => {
    restoreRepairTone();
    stretchLink.value = 'independent';
    if (key) startRepairTone();
  });
  watch(()=>tileHistograms.value.get(repairTonePair.value?.before.tileSource?.key ?? ''), stats => {
    if (stats && repairTone?.automatic) applyRepairToneDefault();
  });
  watch(sharedStretchReason,reason=>{if(reason)stretchLink.value='independent';});
  function renderDisplayStretch(rec:ViewerRec,lightOnly:boolean) {
    const settings=rec.displayStretch;
    if(!settings)return;
    const version=(displayJobs.get(rec.id)??0)+1;displayJobs.set(rec.id,version);
    if(rec.tileSource?.info.displayProfiles){
      const commit=()=>{
        if(!recs.value.includes(rec)||rec.displayStretch!==settings||displayJobs.get(rec.id)!==version)return;
        rec.tileDisplay=tileDisplayKey(settings);
        rec.paintedMode=settings.mode;
        delete rec.stretchPreview;
        renderTick.value++;
      };
      if(lightOnly)setTimeout(commit,100);else commit();
      return;
    }
    materializePreviewPixels(rec);
    const p=cachedPlane(rec);
    if(!p)return;
    let small=displaySamples.get(p.src);
    if(!small){small=samplePlane(p,undefined,512*512);displaySamples.set(p.src,small);}
    const cv=rec.stretchPreview?.width===small.w&&rec.stretchPreview?.height===small.h?rec.stretchPreview:browserKit.createCanvas(small.w,small.h);
    const rgba=stretchRgba(small.src,small.w,small.h,small.nb,settings.stats,settings.mode,p.invert,undefined,settings.custom?settings:undefined);
    cv.getContext('2d')!.putImageData(browserKit.createImageData(rgba,small.w,small.h),0,0);
    rec.stretchPreview=markRaw(cv);rec.paintedMode=settings.mode;renderTick.value++;
    if(lightOnly||!rec.src||!rec.thumb||p.src!==rec.src)return;
    const src=rec.src,thumb=rec.thumb;
    const wanted=()=>recs.value.includes(rec)&&rec.src===src&&rec.thumb===thumb&&rec.displayStretch===settings&&displayJobs.get(rec.id)===version;
    displayPaints.set(rec.id,version);
    void(async()=>{
      const ctx=thumb.getContext('2d')!;
      const rows=Math.max(1,Math.min(64,Math.floor(128*1024/Math.max(1,p.w))));
      for(let y=0;y<p.h;y+=rows){
        await new Promise(resolve=>setTimeout(resolve,0));if(!wanted())return;
        const n=Math.min(rows,p.h-y);
        const block=stretchRgba(src.subarray(y*p.w*p.nb,(y+n)*p.w*p.nb),p.w,n,p.nb,settings.stats,settings.mode,p.invert,undefined,settings.custom?settings:undefined);
        ctx.putImageData(browserKit.createImageData(block,p.w,n),0,y);
      }
      if(!wanted())return;
      delete rec.stretchPreview;renderTick.value++;refreshRoiStats();refreshCloudStats();
    })().catch(error=>{if(wanted())showErr('显示拉伸失败：'+String(error));})
      .finally(()=>{if(displayPaints.get(rec.id)===version)displayPaints.delete(rec.id);});
  }
  function applyHistogramStretch(mode:StretchMode,custom?:import('../lib/tifDecode').StretchRange,lightOnly=false,toneAdjustment?:ToneAdjustment) {
    const rec=histogramRec.value,snapshot=histogramSnapshot();
    if(!rec||!snapshot)return;
    noteUserIntent();
    if (repairTone) {
      if (!custom) {
        if (mode !== 'linear' && mode !== 'linear2') return;
        repairTone.automatic = false;
        applyRepairToneDefault(mode);
        return;
      }
    }
    let targets=[rec],stats=snapshot.stats;
    if(rec.tileSource?.info.displayProfiles&&!custom)stretchLink.value='independent';
    if(stretchLink.value==='shared'){
      if(sharedStretchReason.value){stretchLink.value='independent';showToast(sharedStretchReason.value);}
      else {
        targets=comparisonStretchPair().filter((r):r is ViewerRec=>!!r);
        const other=targets.find(r=>r.id!==rec.id)!;
        if(!rec.tileSource?.info.displayProfiles)
          stats=[sharedStats(stats[0],(histogramForRec(other)?.stats??planeStats(cachedPlane(other)!))[0])];
      }
    }
    const range=custom??presetRange(stats[0],mode);
    if(!Number.isFinite(range.low)||!Number.isFinite(range.high)||range.high<range.low)return;
    const mapping: DisplayStretch = {...range, mode:custom?'linear':mode, custom:!!custom, stats, version:stretchVersion+1, toneAdjustment};
    if (repairTone) {
      if (!tileDisplayKey(mapping).startsWith('window:')) return;
      repairTone.automatic = false;
    }
    stretchVersion = mapping.version;
    for(const target of targets){
      target.stretchDefaultMode??=target.paintedMode??startStretch(target.route,stretchMode.value);
      target.displayStretch=markRaw({...mapping,domain:stretchDomain(target),sourceRev:target.srcRev});
      renderDisplayStretch(target,lightOnly);
    }
  }
  function setStretch(mode:StretchMode){
    const rec=histogramRec.value;
    if(rec)rec.stretchDefaultMode??=rec.paintedMode??startStretch(rec.route,stretchMode.value);
    if(!rec||rec.route!=='jpg'){
      stretchMode.value=mode;
      globalPresetVersion=undefined;
    }
    applyHistogramStretch(mode);
  }
  function toggleStretchPreset(mode: StretchMode) {
    const rec = histogramRec.value;
    if (!rec) return;
    const current = currentStretchPreset();
    if (current?.mode === mode) {
      noteUserIntent();
      if (globalPresetVersion === current.after[0].version) {
        stretchMode.value = current.globalBefore;
        globalPresetVersion = current.previousGlobalVersion;
      }
      if (current.repair && current.automatic !== undefined) current.repair.automatic = current.automatic;
      if (current.linkBefore !== current.linkAfter && !sharedStretchReason.value
        && current.sharedPair === comparisonStretchPair().map(target => target?.id).join('/')) {
        stretchLink.value = current.linkBefore;
      }
      for (const saved of current.before) {
        const target = recs.value.find(rec => rec.id === saved.id)!;
        displayJobs.set(target.id, (displayJobs.get(target.id) ?? 0) + 1);
        delete target.stretchPreview;
        target.displayStretch = saved.settings;
        target.tileDisplay = saved.display;
        target.paintedMode = saved.painted;
        target.stretchDefaultMode = saved.defaultMode;
        if (saved.settings) renderDisplayStretch(target, false);
        else if (!target.tileSource?.info.displayProfiles && !target.progressivePreview) {
          paintStretch(target, saved.painted ?? startStretch(target.route, current.globalBefore));
        }
      }
      renderTick.value++;
      refreshRoiStats();
      refreshCloudStats();
      return;
    }

    const linkBefore = stretchLink.value;
    const targets = linkBefore === 'shared' ? comparisonStretchPair() : [rec];
    const before = targets.filter((target): target is ViewerRec => !!target)
      .map(target => ({ target, saved: capturePresetDisplay(target) }));
    const sharedPair = linkBefore === 'shared' ? targets.map(target => target?.id).join('/') : undefined;
    const automatic = repairTone?.automatic;
    const globalBefore = stretchMode.value;
    const previousGlobalVersion = globalPresetVersion;
    setStretch(mode);
    const changed = before.filter(({ target, saved }) => target.displayStretch && target.displayStretch !== saved.settings);
    if (!changed.length) return;
    const after = changed.map(({ target }) => target.displayStretch!);
    const change = { mode, before: changed.map(({ saved }) => saved), after, linkBefore, linkAfter: stretchLink.value,
      repair: repairTone, automatic, globalBefore, previousGlobalVersion, sharedPair };
    for (const settings of after) stretchPresets.set(settings, change);
    if (rec.route !== 'jpg') globalPresetVersion = after[0].version;
  }
  function setStretchBounds(low:number,high:number,preview=false){applyHistogramStretch('linear',{low,high,curve:histogramRec.value?.displayStretch?.curve},preview);}
  function setToneAdjustment(which: 'brightness' | 'contrast', value: number) {
    const rec = histogramRec.value;
    const snapshot = histogramSnapshot();
    if (!rec || !snapshot || !Number.isFinite(value)) return;
    const current = rec.displayStretch?.toneAdjustment;
    const { low, high, mode, custom, curve } = snapshot;
    const base = current?.base ?? { low, high, mode, custom, curve };
    const adjustment = { brightness: current?.brightness ?? 0, contrast: current?.contrast ?? 0,
      base, [which]: Math.max(-100, Math.min(100, value)) };
    const { brightness, contrast } = adjustment;
    if (!brightness && !contrast) {
      applyHistogramStretch(base.mode, base.custom ? base : undefined, true);
      return;
    }
    // A narrower input window increases contrast. Moving it toward lower DN
    // brightens non-inverted images. Both controls use the original window.
    const half = (base.high - base.low || 1) / 2 ** (1 + contrast / 100);
    const info = rec.tileSource?.info;
    const inverted = info?.displayProfiles ? info.photometric === 0 : rec.invert;
    const center = base.low + (base.high - base.low) / 2 - half * brightness / 100 * (inverted ? -1 : 1);
    applyHistogramStretch('linear', { low: center - half, high: center + half, curve: base.curve }, true, adjustment);
  }
  function setStretchCurve(points:readonly import('../lib/tifDecode').CurvePoint[],preview=false){
    if(histogramRec.value?.tileSource?.info.displayProfiles&&points.length>64){
      showToast('原生图块曲线最多支持 64 个控制点');return;
    }
    if(points.length<2||points.some((p,i)=>!Number.isFinite(p.x)||!Number.isFinite(p.y)||p.x<0||p.x>1||p.y<0||p.y>1||(i>0&&p.x<=points[i-1].x))||points[0].x!==0||points[points.length-1]?.x!==1)return;
    const s=histogramSnapshot();if(!s)return;
    applyHistogramStretch('linear',{low:s.low,high:s.high,curve:points.map(p=>({...p}))},preview);
  }
  function setStretchLink(value:'independent'|'shared') {
    if(value==='shared'&&sharedStretchReason.value){showToast(sharedStretchReason.value);return;}
    if (repairTonePair.value) {
      if (value === 'shared' && !repairTone) startRepairTone();
      if (value === 'independent') { restoreRepairTone(); stretchLink.value = 'independent'; }
      return;
    }
    stretchLink.value=value;if(value==='shared'){
      const s=histogramSnapshot();
      const native=histogramRec.value?.tileSource?.info.displayProfiles;
      applyHistogramStretch(s?.mode??activeStretch.value,s&&(s.custom||native)?{low:s.low,high:s.high,curve:s.curve}:undefined,
        false,histogramRec.value?.displayStretch?.toneAdjustment);
    }
  }
  function resetHistogramStretch() {
    if (repairTone) {
      repairTone.automatic = true;
      applyRepairToneDefault();
      return;
    }
    const targets=stretchLink.value==='shared'?comparisonStretchPair():[histogramRec.value];
    noteUserIntent();
    stretchLink.value='independent';
    for(const rec of targets){if(!rec||rec.tileDisplay==='binary')continue;const snapshot=histogramForRec(rec);if(!snapshot)continue;
      const stats=snapshot.stats,mode=rec.stretchDefaultMode??startStretch(rec.route,stretchMode.value);
      rec.displayStretch=markRaw({...presetRange(stats[0],mode),mode,custom:false,stats,version:++stretchVersion,domain:stretchDomain(rec),sourceRev:rec.srcRev});
      renderDisplayStretch(rec,false);}
    renderTick.value++;refreshRoiStats();refreshCloudStats();
  }
  function finishStretchInteraction(id:number) {
    const rec=recs.value.find(r=>r.id===id),version=rec?.displayStretch?.version;
    if(version===undefined)return;
    for(const target of recs.value)if(target.displayStretch?.version===version)renderDisplayStretch(target,false);
  }
  function validateDisplayDomain(rec:ViewerRec) {
    const d=rec.displayStretch;
    if(d&&((d.domain&&d.domain!==stretchDomain(rec))||(d.sourceRev&&rec.srcRev&&d.sourceRev!==rec.srcRev))){
      delete rec.displayStretch;delete rec.stretchPreview;delete rec.stretchDefaultMode;delete rec.tileDisplay;
      displayJobs.set(rec.id,(displayJobs.get(rec.id)??0)+1);
    }
  }

  /** Pin a preview tier for regression fixtures and refresh their visible images. */
  function setPreviewDiv(div: number) {
    if (!(SCENE_PREVIEW_DIVS as readonly number[]).includes(div) || div === previewDivOverride.value) return;
    previewDivOverride.value = div;
    stopImageLoad();
    // 交替对比的两张都在同一块画布上轮换，换档位时一起重取，不然翻到另一张还是旧档。
    const flickerIds = compareMode.value === 'flicker' && flickerPair.value
      ? [flickerPair.value.a, flickerPair.value.b] : [];
    const visible = new Set([paneA.value, ...(split.value ? [paneB.value] : []), ...flickerIds]);
    const rows = recs.value.filter(rec => visible.has(rec.id));
    void (async () => {
      for (const rec of rows) {
        if (previewDivOverride.value !== div) return;
        if (rec.route === 'jpg' && (rec.sceneId || rec.previewAsset) && rec.detailDiv!==effectivePreviewDiv(rec)) await reloadPreviewLevel(rec);
        else if (rec.route === 'sparse' || rec.route === 'chunked' || rec.route === 'utif') await decodeRec(rec, true);
      }
    })().catch(error => { if (!isLoadAbort(error)) showErr(error instanceof Error ? error.message : String(error)); });
  }

  async function reloadPreviewLevel(rec: ViewerRec): Promise<void> {
    if (!loadControlFor(rec) || loadControlFor(rec)!.signal.aborted) return withImageLoad(rec, () => reloadPreviewLevel(rec), undefined);
    const div=effectivePreviewDiv(rec);
    const control = loadControlFor(rec)!;
    if(rec.previewAsset){await loadPreviewAsset(rec,rec.previewAsset,control);return;}
    await control.checkpoint('切换服务端预览');
    const meta: SceneOpenMeta = rec.card?.meta ?? {
      name: rec.name, W: rec.W, H: rec.H, sceneId: rec.sceneId!,
      lqPath: rec.lqPath, sceneDir: rec.sceneDir,
      serverMaskPath: rec.serverMaskPath, stageKind: rec.stageKind,
      stageSuffix: rec.resolvedSuffix,
      previewOnly: rec.previewOnly,
      srcRev: rec.srcRev,
      previewPanSize:rec.previewPanSize,
    };
    const token = ++rec.token;
    rec.status = '正在切换预览 ' + previewDivLabel(div);
    try {
      if (rec.card) await fetchCardPixels(rec);
      else {
        // 仅预览源（盘阵外授权 TIFF）没有场景目录可写，必须走只读的 `/preview`；
        // `/preview-drop` 会把预览写回源所在目录并只认盘阵前缀，对这类源必然 404。
        // 用一条一次性行喂 `fetchSceneJpg` 的「库外」分支（jpgUrl=null → /preview），
        // 不碰任何真实的场景行状态。
        const blob = await control.request(signal => rec.previewOnly
          ? fetchSceneJpg(loadSrConfig(), {
              id: rec.sceneId!, name: rec.name, W: rec.W, H: rec.H,
              jpgUrl: null, hasPreview: true, previewDiv: div, lq_path: null,
              srcRev: rec.srcRev ?? null,
            } as SceneRow, div, undefined, signal)
          : fetchDropSceneJpg(loadSrConfig(), rec.sceneId!, div, undefined, signal), '切换服务端预览');
        await control.checkpoint('装载服务端预览');
        if (rec.token !== token || effectivePreviewDiv(rec) !== div || !recs.value.includes(rec)) return;
        if (await applySceneJpgToRec(rec, meta, blob, undefined, true)) rec.detailDiv = div;
      }
    } catch (error) {
      if (isLoadAbort(error)) throw error;
      if (effectivePreviewDiv(rec) !== div || !recs.value.includes(rec)) return;
      if (!rec.card && rec.token !== token && rec.token !== token + 1) return;
      rec.status = '预览切换失败'; rec.statusCls = 'err';
      showErr(error instanceof Error ? error.message : String(error));
    }
  }

  function setCanvasSize(w: number, h: number) {
    stopViewAnim();
    // The band picker can wrap the toolbar. Keep the same image point at
    // each pane centre when this changes the available canvas height.
    const keep = (pickingBand.value || bandTarget.value) && canvasSize.value.w && canvasSize.value.h
      ? panes.value.slice() : undefined;
    canvasSize.value = { w, h };
    if (keep && w && h) {
      if (split.value) splitRatio.value = clampSplitRatio(splitRatio.value, w);
      for (const pane of keep) {
        const rect = rectForSide(pane.side);
        const v = { ...pane.view, ox: pane.view.ox + (rect.w-pane.rect.w)/2,
          oy: pane.view.oy + (rect.h-pane.rect.h)/2 };
        if (compareMode.value === 'flicker') view.value = v;
        else setSideView(pane.side, v);
      }
      renderTick.value++;
      return;
    }
    if (compareMode.value === 'flicker') {
      fit();
      renderTick.value++;
      return;
    }
    if (split.value) {
      // 半幅宽度变了 → 比例先收进新界限，再两格各自适配
      splitRatio.value = clampSplitRatio(splitRatio.value, w);
      fitBoth();
      renderTick.value++;
      return;
    }
    const rec = activeRec.value;
    if (rec && rec.thumb) { fit(); renderTick.value++; }
  }

  /** 只适配**活动格**（看全幅）。单屏时活动格就是整块画布 → 与今天完全等价。
      **写 `viewFor`**：这就是「这格当前视图是按多大的一张图算的」这笔账。 */
  function fit() {
    stopViewAnim();
    if (compareMode.value === 'flicker') {
      // 交替对比只适配**参考图**：另一张的视图是它的换算结果，一起适配就是两套视口。
      const ref = flickerRefRec.value;
      if (!ref || !ref.thumb) return;
      flickerView.value = fitRaster(ref, ref.thumb.width, ref.thumb.height,
        canvasSize.value.w, canvasSize.value.h);
      return;
    }
    const rec = activeRec.value;
    const image = rec?.thumb ?? rec?.progressivePreview;
    if (!image) return;
    const rect = activePaneRect();
    view.value = fitRaster(rec, image.width, image.height, rect.w, rect.h);
    viewFor[activeSide.value] = { w: image.width, h: image.height };
  }

  /* ---------------- 大图缩放预热（2026-09-21） ----------------

     现象（真机实测：RTX 3060 + 16012×15422 显示画布）：一张图**头两次**滚轮手势里
     各有一两帧 ~600ms，而那一帧的 drawImage/clearRect/getImageData 耗时全都≈0；
     此后永久流畅（含空闲 1.5s 之后）。所以那不是主线程的活儿，是合成器/光栅线程
     头一回按某个缩略比给这张巨图做重采样的代价。三条实测结论定它的形状：
       · 与手势次数无关：第二次手势紧接第一次，照样 ~600ms（不是「每次手势都付」）；
       · 不随空闲失效：停 1.5s 再动，最大帧 16.8ms、零掉帧（不是「空闲被驱逐」）；
       · **按尺度分档**：只有走过某些缩略比的帧才贵 —— 于是「热一次就永久好」。

     对策：把这份代价挪到装载时、解码遮罩还盖着的时候付掉 —— 用**真视图画布**按
     几档缩略比各画一帧。为什么不能用离屏小画布顶替：这份代价记在（源画布 × 目标
     画布 × 缩略比）这一组上，离屏画布热出来的缓存对真画布不作数。

     档位取 [1/4, 1/2, 1, 2, 4]：覆盖实际会用的「缩到 1/4 … 放到 4 倍」这段重采样
     区制（真机手势范围 0.26–6.93，fit 约 0.06）。确切的分档边界未知，多热一档只
     多花一次全图重采样的装载时间、不影响正确性，所以宁可多热。 */
  /** 预热档位（缩略比）。 */
  const WARM_SCALES = [0.25, 0.5, 1, 2, 4] as const;
  /** 源画布面积低于这个数就不预热：本地 TIF 那条路 buildThumb 上限 2048，
      两万像素级的图首次缩放本来就不掉帧，热它纯属多等。 */
  const WARM_MIN_PX = 2048 * 2048;

  /** 让出**两帧**。drawImage 只是「提交」，重采样在光栅线程上、晚一帧才发生 ——
      不把这一帧让出去，几档会挤进同一帧、只热了最后一档（等于没热）。
      兜底 400ms：后台页/无合成帧时 rAF 不跑，绝不能把装载流程挂死。 */
  function twoFrames(): Promise<void> {
    return new Promise((res) => {
      if (typeof requestAnimationFrame !== 'function') { setTimeout(res, 0); return; }
      let done = false;
      const fin = () => { if (!done) { done = true; res(); } };
      const t = setTimeout(fin, 400);
      requestAnimationFrame(() => requestAnimationFrame(() => { clearTimeout(t); fin(); }));
    });
  }

  /** 把 rec 的显示画布按 WARM_SCALES 各重采样一帧，付掉首次缩放的那笔一次性开销。
   *
   *  只热**画面上真的摆着这张 rec 的格子**：单屏 = 那一格（铺满画布），分屏 = 它落
   *  的那半边。两格的视口矩形不同 → 分屏下另一格要等它自己那轮预热，不在这里重复付
   *  （多热一格 = 多花一倍装载时间，而实测里分屏只是「稍稍严重一些」）。
   *
   *  调用时机一律是「rec 已经上屏、遮罩还没收」——热完把 view 逐格还原再 `renderTick++`，
   *  用户看到的仍是适配好的那一帧，中间那几帧全在遮罩底下。遮罩本来不在（例如从
   *  位置文件升级盘阵场景那条路）就自己盖一个、热完再收，不改变调用方的编排。 */
  async function warmZoom(rec: ViewerRec | null): Promise<void> {
    if (!rec || rec.tileSource) return;
    // 入列之后一律用 recs 里那份**代理**：调用方可能递来入列前的原始对象
    // （openSceneJpg 那条正是如此），拿它去比 `p.rec === rec` 永远不等，
    // 预热会被静默跳过 —— 而「静默跳过」在这里等于「功能没上」。
    const live = recs.value.find((r) => r.id === rec.id) ?? rec;
    const thumb = live.thumb as unknown as HTMLCanvasElement | null;
    if (!thumb) return;
    if (thumb.width * thumb.height < WARM_MIN_PX) return;
    if (live.warmed === live.thumb) return;            // 这份像素热过了
    if (typeof document !== 'undefined' && document.hidden) return;   // 后台页：等激活时再说
    const targets = panes.value.filter((p) => p.rec === live);
    if (!targets.length) return;                       // 没在画面上：热了也没有意义
    // 已经在盖遮罩的（解码 / 取图那几条路）只把文案换成准确说明；没盖的（从位置文件
    // 升级盘阵场景那条路）自己盖一个、热完收回 —— 调用方不必重复编排这件事。
    const mine = overlay.value.visible;
    const control = loadControlFor(live);
    showMask('正在预热缩放…', live.name, false);
    const keep = targets.map((p) => ({ side: p.side, view: p.view, marked: viewFor[p.side] }));
    try {
      for (const s of WARM_SCALES) {
        await control?.checkpoint('预热缩放');
        for (const p of targets) {
          // 以该格中心为锚：与用户滚轮缩放的位置无关，只是要让整张图都进重采样路径
          setSideView(p.side, {
            scale: s,
            ox: p.rect.w / 2 - (thumb.width * s) / 2,
            oy: p.rect.h / 2 - (thumb.height * s) / 2,
          });
        }
        renderTick.value++;
        await nextTick();                              // Vue 刷新 → watcher → render() 提交 drawImage
        await twoFrames();                             // …再等它真的光栅化完
      }
    } finally {
      if (!control || imageLoadOwner?.control === control) {
        for (const k of keep) { setSideView(k.side, k.view); viewFor[k.side] = k.marked; }
        renderTick.value++;
        if (!control?.signal.aborted) live.warmed = live.thumb;
        if (!mine) hideMask();
      }
    }
  }

  function splitWheelTargets(mx: number, my: number, factor: number): { A?: ViewState; B?: ViewState } {
    if (!recForSide('A') && !recForSide('B')) return {};
    const { a, b } = splitRects(splitRatio.value, canvasSize.value.w, canvasSize.value.h);
    const side = paneAtX(mx, a.w);
    const pane = side === 'A' ? a : b;
    if (!splitSynchronized.value) {
      const rec = recForSide(side);
      if (!rec?.thumb && !rec?.progressivePreview) return {};
      const current = side === 'A' ? viewA.value : viewB.value;
      return { [side]: wheelZoom(current, mx - pane.x, my - pane.y, factor, .05, maxWheelScale(rec)) };
    }
    // Apply the same normalized anchor to the other pane.
    const out = wheelZoomBoth(viewA.value, viewB.value, pane, side === 'A' ? b : a,
      side, mx, my, factor, maxWheelScale(recForSide('A')), maxWheelScale(recForSide('B')));
    return { A: out.a, B: out.b };
  }

  function onWheel(mx: number, my: number, factor: number) {
    noteUserIntent();
    stopViewAnim();                       // 手势优先：缓动中的归位立即让位
    noteViewGesture();
    if (split.value) {
      const targets = splitWheelTargets(mx, my, factor);
      if (!targets.A && !targets.B) return;
      if (targets.A) viewA.value = targets.A;
      if (targets.B) viewB.value = targets.B;
      renderTick.value++;
      return;
    }
    const rec = activeRec.value;
    if (!rec?.thumb && !rec?.progressivePreview) return;
    // **单屏刻意保留这条字面表达式**：改走 normAnchor/anchorAt 会多一次除法与乘法，
    // IEEE double 下不保证往返（100/1314*1314 = 99.99999999999999），
    // 而 test-vue-viewer.js 的 D/E 段在采样画布中心像素。
    view.value = wheelZoom(view.value, mx, my, factor, .05, maxWheelScale(rec));
    renderTick.value++;
  }

  function maxWheelScale(rec: ViewerRec | null) {
    const t = rec?.thumb;
    const hasNative = rec?.tileSource || (rec?.id === fineTuneCompare.value?.id && fineTuneCompareSources.value);
    return rec && hasNative && t ? Math.max(64, nativePreviewScale(t.width, t.height, rec.W, rec.H, 1) * 4) : 64;
  }


  function zoomNative() {
    const pane = panes.value.find(p => p.active);
    const rec = pane?.rec;
    if (!pane || !rec?.thumb || (!rec.tileSource && !fineTuneCompareSources.value)) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const scale = nativePreviewScale(rec.thumb.width, rec.thumb.height, rec.W, rec.H, dpr);
    const x = pane.rect.x + pane.rect.w / 2;
    const y = pane.rect.y + pane.rect.h / 2;
    noteUserIntent();
    if (Math.abs(pane.view.scale / scale - 1) <= 1e-9) {
      stopViewAnim();
      renderTick.value++;
    } else {
      const factor = scale / pane.view.scale;
      // Interpolating scale and offsets together keeps the shared centre
      // anchor fixed. Clamp both bounds to the native scale for an exact endpoint.
      const target = wheelZoom(pane.view, pane.rect.w / 2, pane.rect.h / 2, factor, scale, scale);
      const targets = split.value ? splitWheelTargets(x, y, factor) : {};
      const duration = VIEW_FIT_MS * 2;
      // Smoothstep starts and ends with zero velocity.
      const ease = (t: number) => t * t * (3 - 2 * t);
      if (compareMode.value === 'flicker') animateViewsTo({ F: toFlickerReferenceView(target) }, duration, ease);
      else animateViewsTo({ ...targets, [pane.side]: target }, duration, ease);
    }
    nativeZoomCue.value = { x, y };
  }

  function onPan(dx: number, dy: number) {
    noteUserIntent();
    stopViewAnim();
    noteViewGesture();
    if (split.value) {
      if (!splitSynchronized.value) {
        view.value = { ...view.value, ox: view.value.ox + dx, oy: view.value.oy + dy };
        renderTick.value++;
        return;
      }
      const out = panBoth(viewA.value, viewB.value, dx, dy);
      viewA.value = out.a;
      viewB.value = out.b;
      renderTick.value++;
      return;
    }
    view.value = { ...view.value, ox: view.value.ox + dx, oy: view.value.oy + dy };
    renderTick.value++;
  }

  /** Display-only annotation focus; preserve ROI and the opposite pane. */
  function focusSourceBounds(side: 'A' | 'B', bounds: [number,number,number,number]) {
    if (drawMode.value) return;
    const pane=panes.value.find(p=>p.side===side), r=pane?.rec;
    if (!pane || !r?.thumb) return;
    const [x0,y0,x1,y1]=bounds;
    const sx=r.thumb.width/r.W, sy=r.thumb.height/r.H;
    const scale=Math.min(pane.view.scale, pane.rect.w*.8/Math.max(1,(x1-x0)*sx),pane.rect.h*.8/Math.max(1,(y1-y0)*sy));
    const target={scale,ox:pane.rect.w/2-(x0+x1)*.5*sx*scale,oy:pane.rect.h/2-(y0+y1)*.5*sy*scale};
    setActiveSide(side);
    animateViewsTo(side==='A'?{A:target}:{B:target});
  }

  /** 把某一格平滑定位到**缩略图坐标矩形**（差异候选区域用；不改变底层影像）。 */
  function focusPaneRect(side: 'A' | 'B', rect: [number, number, number, number], activatePane = true): boolean {
    if (drawMode.value) return false;
    const pane = panes.value.find((p) => p.side === side);
    const r = pane?.rec;
    if (!pane || !r?.thumb) return false;
    let [x, y, w, h] = rect;
    if (compareMode.value === 'flicker') {
      const ref = flickerRefRec.value;
      if (ref?.thumb && ref.id !== r.id) {
        // 区域来自另一张图：按同一归一化范围换到参考图缩略图坐标。
        const sx = ref.thumb.width / r.thumb.width;
        const sy = ref.thumb.height / r.thumb.height;
        x *= sx; y *= sy; w *= sx; h *= sy;
      }
      const scale = Math.max(0.02, Math.min(24, pane.rect.w * 0.78 / Math.max(1, w),
        pane.rect.h * 0.78 / Math.max(1, h)));
      const target = {
        scale,
        ox: pane.rect.w / 2 - (x + w / 2) * scale,
        oy: pane.rect.h / 2 - (y + h / 2) * scale,
      };
      pauseFlicker();
      flickerIndex.value = 0;
      animateViewsTo({ F: target });
      return true;
    }
    const scale = Math.max(0.02, Math.min(24, pane.rect.w * 0.78 / Math.max(1, w),
      pane.rect.h * 0.78 / Math.max(1, h)));
    const target = {
      scale,
      ox: pane.rect.w / 2 - (x + w / 2) * scale,
      oy: pane.rect.h / 2 - (y + h / 2) * scale,
    };
    if (activatePane) setActiveSide(side);
    animateViewsTo(side === 'A' ? { A: target } : { B: target });
    return true;
  }

  /** 把一段多边形加入指定影像的掩码 ROI（差异候选「加入掩码」用）。
   *  与分析结果分开：分析不会自动生成掩码，只有用户显式确认才落进来。 */
  function addMaskPolygon(recId: number, poly: Poly): boolean {
    const rec = recs.value.find((r) => r.id === recId);
    if (!rec || !rec.thumb || poly.length < 3) return false;
    if (poly.some(p => !p.every(Number.isFinite))) return false;
    changeMasks(rec, [...(rec.maskRois ?? []), poly]);
    if (activeId.value === recId) {
      selRoi.value = poly;
      roiStats.value = roiStatsOnCanvas(rec, poly);
    }
    renderTick.value++;
    return true;
  }

  // Mask history is separate from the existing file-list undo stack.
  const maskHistories = new WeakMap<ViewerRec, MaskHistory>();
  const maskHistoryTick = ref(0);
  const maskHistoryFor = (rec: ViewerRec) => {
    let h = maskHistories.get(rec);
    if (!h) { h = new MaskHistory(); maskHistories.set(rec, h); }
    return h;
  };
  const canRedoMask = computed(() => { void maskHistoryTick.value; return !!activeRec.value && maskHistoryFor(activeRec.value).canRedo; });
  // Keep committed geometry and undo snapshots in source pixels. Canvas tools
  // edit a projection, and only an edited projection is converted back.
  const maskGrids = new WeakMap<ViewerRec, { w: number; h: number }>();
  const sourceMasks = new WeakMap<Poly, { points: string; poly: OwnedPoly }>();

  function mapMask(poly: OwnedPoly, map: (x: number, y: number) => Pt): OwnedPoly {
    const mapped: OwnedPoly = poly.map(([x, y]) => map(x, y));
    if (poly.water) mapped.water = poly.water;
    if (poly.autoDiff) {
      const initial = JSON.parse(poly.autoDiff.initial_points) as Poly;
      mapped.autoDiff = { ...poly.autoDiff, initial_points: JSON.stringify(initial.map(([x, y]) => map(x, y))) };
    }
    return mapped;
  }

  function maskInSource(rec: ViewerRec, poly: OwnedPoly): OwnedPoly {
    const grid = maskGrids.get(toRaw(rec)) ?? { w: rec.thumb?.width ?? 0, h: rec.thumb?.height ?? 0 };
    const key = toRaw(poly);
    const points = JSON.stringify({ poly, origin: poly.autoDiff });
    const cached = sourceMasks.get(key);
    if (cached?.points === points) return cached.poly;
    const source = mapMask(poly, (x, y) => thumbToSource(x, y, rec.W, rec.H, grid.w, grid.h));
    sourceMasks.set(key, { points, poly: source });
    return source;
  }

  function maskOnPreview(rec: ViewerRec, poly: OwnedPoly): OwnedPoly {
    const { width, height } = rec.thumb!;
    const display = mapMask(poly, (x, y) => sourceToMaskThumb(x, y, rec.W, rec.H, width, height));
    sourceMasks.set(display, { points: JSON.stringify({ poly: display, origin: display.autoDiff }), poly });
    return display;
  }

  function updateMaskGrid(rec: ViewerRec) {
    if (!rec.thumb) return;
    const next = { w: rec.thumb.width, h: rec.thumb.height };
    const prior = maskGrids.get(toRaw(rec));
    if (prior && (prior.w !== next.w || prior.h !== next.h)) {
      if (rec.maskRois?.length) {
        const selected = rec.maskRois.findIndex(poly => toRaw(poly) === toRaw(selRoi.value));
        rec.maskRois = rec.maskRois.map(poly => maskOnPreview(rec, maskInSource(rec, poly)));
        if (activeId.value === rec.id && selected >= 0) selRoi.value = rec.maskRois[selected]!;
      }
      if (activeId.value === rec.id && marker.value) {
        const { tx, ty, until } = marker.value;
        const [x, y] = origToThumb(
          ...thumbToDisplaySource(tx, ty, prior.w, prior.h, rec.W, rec.H), next.w, next.h, rec.W, rec.H);
        marker.value = { tx: x, ty: y, until };
      }
    }
    maskGrids.set(toRaw(rec), next);
  }

  function maskExportPoints(rec: ViewerRec, poly: Poly): Poly {
    return mapMask(maskInSource(rec, poly), (x, y) => clampSourcePixel([x, y], rec.W, rec.H));
  }

  const preparingPan = new WeakMap<ViewerRec, { revision: string; retry: number }>();
  const panRetryDelays = [2000, 5000, 9000, 15000];

  async function preparePan(rec: ViewerRec, sceneId: string, revision: string,
                            attempt: { revision: string; retry: number }) {
    const key = toRaw(rec);
    const current = () => preparingPan.get(key) === attempt;
    const wanted = () => current() && recs.value.includes(rec)
      && rec.sceneId === sceneId && rec.srcRev === revision && !!rec.maskRois?.length;
    if (!wanted()) {
      if (current()) preparingPan.delete(key);
      return;
    }
    const status = await apiPreparePan(loadSrConfig(), sceneId, revision).catch(() => 'busy');
    if (!current() || status === 'ready' || status === 'unavailable') return;
    const delay = panRetryDelays[attempt.retry++];
    if (delay !== undefined && wanted()) {
      setTimeout(() => { void preparePan(rec, sceneId, revision, attempt); }, delay);
    } else {
      preparingPan.delete(key);
    }
  }

  function hasMaskArea(poly: Poly): boolean {
    const origin = poly[0];
    const edge = origin && poly.find(([x, y]) => x !== origin[0] || y !== origin[1]);
    if (!edge) return false;
    const dx = edge[0] - origin[0], dy = edge[1] - origin[1];
    return poly.some(([x, y]) => dx * (y - origin[1]) !== dy * (x - origin[0]));
  }

  function changeMasks(rec: ViewerRec, polys: Poly[]) {
    maskHistoryFor(rec).record((rec.maskRois ?? []).map(poly => maskInSource(rec, poly)),
      polys.map(poly => maskInSource(rec, poly)));
    rec.maskRois = polys;
    maskHistoryTick.value++;
    refreshRoiStats();
    renderTick.value++;
    if (rec.sceneId && rec.srcRev && rec.lqPath && !rec.previewOnly && canDrawOn(rec)
        && preparingPan.get(toRaw(rec))?.revision !== rec.srcRev
        && polys.some(poly => hasMaskArea(poly) && hasMaskArea(maskExportPoints(rec, poly)))) {
      const attempt = { revision: rec.srcRev, retry: 0 };
      preparingPan.set(toRaw(rec), attempt);
      void preparePan(rec, rec.sceneId, rec.srcRev, attempt);
    }
  }

  function setWaterSelection(recId: number, water: WaterSelection): boolean {
    const rec = activeRec.value;
    if (!rec || rec.id !== recId || !canDrawOn(rec) || merging.value || !rec.thumb
      || pendingPts.value?.length || pendingRect.value || water.sourceRevision !== rec.srcRev
      || water.width !== rec.W || water.height !== rec.H) return false;
    const [x0, y0, x1, y1] = water.bounds;
    const bounds: Poly = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
    bounds.water = markRaw(water);
    const selected = maskOnPreview(rec, bounds);
    changeMasks(rec, [...(rec.maskRois ?? []).filter(poly => !poly.water), selected]);
    selectRoi((rec.maskRois?.length ?? 1) - 1);
    return true;
  }
  async function addMaskPolygonBatch(
    recId: number, polys: OwnedPoly[], analysisId: string, canCommit: () => boolean = () => true,
  ): Promise<boolean> {
    const rec = recs.value.find(r => r.id === recId);
    if (!rec || activeId.value !== recId || !canDrawOn(rec) || merging.value
        || pendingPts.value?.length || pendingRect.value) return false;
    if (!polys.length || polys.some(p => p.length < 3 || p.length > 24 || p.some(v => !v.every(Number.isFinite)))) return false;
    if (!analysisId || new Set(polys.map(p => p.autoDiff?.region_id)).size !== polys.length
      || polys.some(p => p.autoDiff?.source !== 'auto_diff' || p.autoDiff.image_id !== recId
        || p.autoDiff.analysis_id !== analysisId || !p.autoDiff.group_id || !p.autoDiff.parameter_version
        || p.some(([x,y]) => x < 0 || y < 0 || x > rec.thumb!.width - 1 || y > rec.thumb!.height - 1))) return false;
    const before = rec.maskRois;
    const original = JSON.stringify(before);
    const thumb = rec.thumb!;
    const stillCurrent = () => canCommit() && activeId.value === recId && rec.thumb === thumb
      && rec.maskRois === before && JSON.stringify(rec.maskRois) === original
      && !merging.value && !pendingPts.value?.length && !pendingRect.value;
    const next = replaceAutoGroup(before ?? [], polys, analysisId);
    const water = next.filter(p => p.water);
    const vectors = next.filter(p => !p.water);
    const merged = vectors.length < 2 ? vectors : await mergeOverlappingMasks(vectors, thumb.width, thumb.height,
      (original, merged) => sameMaskCoverage(rec.W, rec.H, original.map(p => maskExportPoints(rec, p)),
        merged.map(p => maskExportPoints(rec, p)), adaptiveMaskIndices(original), stillCurrent), stillCurrent);
    // Commit once: even the merged result is one undo operation.
    if (!stillCurrent()) return false;
    changeMasks(rec, [...merged, ...water]);
    return true;
  }
  function redoRoi() {
    const rec = activeRec.value;
    if (!rec || pendingPts.value?.length || pendingRect.value) return;
    const restored = maskHistoryFor(rec).redo((rec.maskRois ?? []).map(poly => maskInSource(rec, poly)));
    if (!restored) return;
    rec.maskRois = restored.map(poly => maskOnPreview(rec, poly)); maskHistoryTick.value++;
    refreshRoiStats(); renderTick.value++;
  }

  function locatePixel(x: number | string, y: number | string) {
    stopViewAnim();
    // 坐标属于活动图：交替时必须显示那一张，红叉才不会落在另一张的像素上。
    if (compareMode.value === 'flicker') { pauseFlicker(); flickerIndex.value = 0; }
    const rec = activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return; }
    const W = rec.W, H = rec.H;
    if (!W || !H) { showErr('图像尺寸未知'); return; }
    const xi = Math.floor(+x), yi = Math.floor(+y);
    if (!isFinite(xi) || !isFinite(yi) || xi < 0 || yi < 0 || xi >= W || yi >= H) {
      showErr('坐标超出范围（0 ≤ X < ' + W + '，0 ≤ Y < ' + H + '）');
      return;
    }
    const t = rec.thumb;
    const [tx, ty] = origToThumb(xi, yi, t.width, t.height, W, H);
    // 居中到**活动格**的中心：分屏下把点定位到右半屏的中心，而不是整块画布的中心。
    const rect = activePaneRect();
    view.value = locateView(view.value.scale, tx, ty, rect.w, rect.h);
    showMarker(tx, ty);
    renderTick.value++;
  }

  function showMarker(tx: number, ty: number) {
    marker.value = { tx, ty, until: Date.now() + 7000 };
    if (markerTimer) clearTimeout(markerTimer);
    markerTimer = setTimeout(() => {
      if (marker.value && Date.now() >= marker.value.until) {
        marker.value = null;
        renderTick.value++;
      }
    }, 7000);
  }

  /* ---------------- 掩码绘制 ---------------- */
  function getRois(): Poly[] {
    const rec = activeRec.value;
    if (!rec) return [];
    if (!rec.maskRois) rec.maskRois = [];
    return rec.maskRois;
  }

  /* ---------------- 侧舱 ROI 选择 / 确定性统计（阶段6，纯前端 L1） ----------------
     选中 = 按对象身份引用 rec.maskRois 里的多边形（新增/删除其它 ROI 不破坏当前选择；
     切图 / 清空 / 合并 / 删除自身 → refresh 检测失效自动清空）。统计只认当前显示层
     thumb 画布像素（stretch 后），paintStretch/切图/选区变化触发 refreshRoiStats()。 */
  function roiSelIndex(): number {
    const rec = activeRec.value;
    const sel = selRoi.value;
    if (!rec || !sel) return -1;
    const rois = rec.maskRois || [];
    return rois.indexOf(sel);
  }

  /** 点 ROI 列表行 i（1-based 显示为 i+1）：锁定该对象并算一次确定性统计。 */
  function selectRoi(i: number) {
    const rec = activeRec.value;
    const rois = getRois();
    if (rec && i >= 0 && i < rois.length) {
      selRoi.value = rois[i];
      roiStats.value = rois[i].water ? null : roiStatsOnCanvas(rec, rois[i]);
    } else {
      selRoi.value = null;
      roiStats.value = null;
    }
    renderTick.value++;                 // 通知画布重绘选中高亮
  }

  function clearRoiSel() {
    selRoi.value = null;
    roiStats.value = null;
    renderTick.value++;
  }

  /** 重算选中 ROI 统计；选中对象已失效（删/合并/清空/切图）→ 清空选择。 */
  function refreshRoiStats() {
    const rec = activeRec.value;
    const sel = selRoi.value;
    if (!rec || !sel) { roiStats.value = null; return; }
    const rois = rec.maskRois || [];
    if (rois.indexOf(sel) < 0) { selRoi.value = null; roiStats.value = null; return; }
    roiStats.value = sel.water ? null : roiStatsOnCanvas(rec, sel);
  }

  /* ---------------- 云量估算卡（阶段6 启发，纯前端） ---------------- */
  /** 当前缩略图像素尺度下的可见视野矩形（thumb/view/canvas 就绪时）。
   *
   *  **分屏下必须用活动格而不是整块画布**：`visibleThumbRect` 假定「一个铺满画布的
   *  视口」，直接用整幅宽高会把分隔线另一边也当成可见区，云量数字就偏了。
   *  这是「单视口」假设在整个 store 里仅有的两个泄漏点之一（另一个见 computeCloudView）。 */
  function currentViewRect(): Rect | null {
    const rec = activeRec.value;
    if (!rec || !rec.thumb) return null;
    const rect = activePaneRect();
    return visibleThumbRect(
      view.value, rect.w, rect.h,
      rec.thumb.width, rec.thumb.height,
    );
  }

  /**
   * 当前视野云量：视野≈整景（scale<1 整体适配，或可见面积 ≥99.5%）→ 直接复用整景结果
   * （免对整幅再 getImageData）；否则按可见矩形局部统计（预算小，pan/zoom 停稳可反复算）。
   */
  function computeCloudView(scene: RoiStats | null): RoiStats | null {
    const rec = activeRec.value;
    if (!rec || !rec.thumb) return null;
    const tw = rec.thumb.width, th = rec.thumb.height;
    if (tw <= 0 || th <= 0) return null;
    const r = currentViewRect();
    if (view.value.scale < 1 || !r) return scene;
    const area = (r.x1 - r.x0 + 1) * (r.y1 - r.y0 + 1);
    if (area >= tw * th * 0.995) return scene;
    return statsOnRect(rec, r);
  }

  /** 清空视野统计和叠层，整景统计按缩略图身份回显。 */
  function clearCloud() {
    if (cloudStatsFrame) cancelAnimationFrame(cloudStatsFrame);
    cloudStatsFrame = 0;
    cloudView.value = null;
    cloudOverlay.value = null;
  }

  /** 开图/换拉伸后更新整景与视野，切回活动图时复用同一显示版本的结果。 */
  function refreshCloudStats(reuse = false) {
    const rec = activeRec.value;
    const thumb = rec?.thumb;
    if (!rec || !thumb) {
      clearCloud();
      return;
    }
    if (cloudStatsFrame) cancelAnimationFrame(cloudStatsFrame);
    cloudStatsFrame = 0;
    const cached = reuse && !cloudShow.value ? cachedSceneCloud(rec) : null;
    if (cached) {
      cloudView.value = computeCloudView(cached);
      return;
    }
    sceneCloudCache.delete(thumb);
    const update = () => {
      cloudStatsFrame = 0;
      if (activeRec.value?.id !== rec.id || rec.thumb !== thumb) return;
      const sc = buildSceneCloud(rec, cloudShow.value);
      if (sc.stats?.n && !rec.stretchPreview) {
        sceneCloudCache.set(thumb, {
          stats: sc.stats, mode: rec.paintedMode, version: rec.displayStretch?.version, revision: rec.srcRev,
        });
      }
      cloudOverlay.value = sc.overlay ? markRaw(sc.overlay) : null;
      cloudView.value = computeCloudView(sc.stats);
      if (cloudShow.value) renderTick.value++;
    };
    if (thumb.width * thumb.height >= LARGE_PREVIEW_PIXELS) {
      cloudStatsFrame = requestAnimationFrame(() => { cloudStatsFrame = requestAnimationFrame(update); });
    } else update();
  }

  /** 仅刷当前视野，不动整景/红叠。 */
  function refreshCloudView() {
    cloudView.value = computeCloudView(cloudScene.value);
  }

  /** 疑似云区红叠开关：开时补齐 overlay（此前关闭未算）；关时释放画布内存。 */
  function setCloudShow(v: boolean) {
    if (cloudShow.value === v) return;
    cloudShow.value = v;
    if (v) {
      refreshCloudStats();
    } else {
      cloudOverlay.value = null;                            // 释放
    }
    renderTick.value++;                                     // 通知画布加/减红叠
  }

  /** 掩码能画在谁身上：这张 rec 得有显示像素，且是**本体影像**。
   *
   *  中间产物（SR 放大结果 / NOSR）不能画：掩码是建在**本体影像**网格上的，在产物上
   *  画的坐标写到本体掩码文件上整片都是错的（工具栏那颗按钮同期置灰）。
   *  对比模式下这是**唯一**的判据 —— 见 enterDraw 的注释。 */
  function canDrawOn(rec: ViewerRec | null): boolean {
    return Boolean(rec && rec.thumb && !isIntermediateStage(rec.stageKind));
  }

  /** 进入绘制模式。**对比模式下也可以画（2026-09-22 改）**。
   *
   *  原来这里挡着「对比模式只读」，理由是「分屏里画掩码会画到哪一格、写进哪一张 rec
   *  都不明确」。那条理由已经不成立了：活动侧（`activeId`/`activeSide`）本来就是
   *  「掩码/ROI 统计/云量/任务状态跟随的那一张」，分屏里点哪半哪半就是活动侧 ——
   *  掩码画到活动侧那张 rec 上是**唯一**的结果，与其它几块数据同一条规则。
   *  剩下真正含糊的那件事（在本体影像上画、却在产物上落笔）由 canDrawOn 挡住：
   *  活动侧是产物时这里照旧拒绝，绘制期间也不让活动侧切到产物（setActiveSide）。
   *
   *  画布的坐标也要跟着改：分屏下每格的 ViewState 是**该格自己的局部坐标**，
   *  指针要先减去活动格左上角（TifCanvas.mousePos）。
   */
  function enterDraw() {
    const rec = activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return; }
    if (!canDrawOn(rec)) {
      showErr(stageRefusal(rec.stageLabel ?? '产物')); return;
    }
    // 掩码画在活动图（= 交替对比的参考图）上：停表并切回参考图，
    // 不然笔下的框会落在「另一张」的画面里（那张只换显示层，不是绘制对象）。
    if (compareMode.value === 'flicker') { pauseFlicker(); flickerIndex.value = 0; }
    drawMode.value = true;
    drawTool.value = 'polygon';
    pendingRect.value = null; pendingPts.value = null; hoverPt.value = null;
    hoverRoi.value = -1; flashRoi.value = -1;
    renderTick.value++;
  }

  const restoreTarget = shallowRef<FineTuneOpenTarget>();
  const pickingRestore = ref(false);
  const pickingBand = ref(false);
  const bandTarget = shallowRef<FineTuneOpenTarget>();
  function exitDraw() {
    pickingRestore.value = false;
    pickingBand.value = false;
    wandRead?.abort();
    drawMode.value = false;
    pendingRect.value = null; pendingPts.value = null; hoverPt.value = null;
    hoverRoi.value = -1; flashRoi.value = -1;
    renderTick.value++;
  }

  function setDrawTool(tool: DrawTool) {
    if (tool !== 'rect') pickingRestore.value = pickingBand.value = false;
    if (tool !== drawTool.value) wandRead?.abort();
    drawTool.value = tool;
    if (tool === 'rect') { pendingPts.value = null; pendingRect.value = null; }
    else if (tool === 'polygon') { pendingRect.value = null; }
    else { pendingRect.value = null; pendingPts.value = null; hoverRoi.value = -1; }
    renderTick.value++;
  }

  function commitManualMask(points: Poly) {
    const rec = activeRec.value;
    if (rec?.thumb && hasMaskArea(points)) addMaskPolygon(rec.id, maskOnPreview(rec, points));
  }

  function commitRect() {
    const r = pendingRect.value;
    pendingRect.value = null;
    if (!r) { renderTick.value++; return; }
    const x0 = Math.min(r.x0, r.x1), y0 = Math.min(r.y0, r.y1);
    const x1 = Math.max(r.x0, r.x1), y1 = Math.max(r.y0, r.y1);
    if (pickingBand.value || pickingRestore.value) {
      const destination = pickingRestore.value ? restoreTarget : bandTarget;
      const target = fineTuneTarget(true);
      exitDraw();
      if (target && x1 > x0 && y1 > y0) destination.value = {
        ...target, compression_block: true, center: [x0, y0],
        polygon: [[x0,y0],[x1,y0],[x1,y1],[x0,y1]],
      };
      return;
    }
    commitManualMask([[x0, y0], [x1, y0], [x1, y1], [x0, y1]]);
    renderTick.value++;
  }

  function polygonCanCloseAt(p: Pt): boolean {
    const pts = pendingPts.value;
    const rec = activeRec.value;
    if (!pts || pts.length < 3 || !rec?.thumb) return false;
    const t = paneRasterTransform(view.value, rec.thumb.width, rec.thumb.height, rec.W, rec.H,
      activePaneRect(), Math.min(window.devicePixelRatio || 1, 2));
    return Math.hypot((p[0] - pts[0][0]) * t.x, (p[1] - pts[0][1]) * t.y) <= 11;
  }

  function closePolygon(finalPoint?: Pt) {
    if (drawMode.value && drawTool.value === 'polygon' && canDrawOn(activeRec.value) && pendingPts.value) {
      const points = pendingPts.value.slice();
      if (finalPoint && [points[0], points[points.length - 1]].every(p =>
        !p || p[0] !== finalPoint[0] || p[1] !== finalPoint[1])) points.push(finalPoint);
      if (points.length >= 3) commitManualMask(points);
    }
    pendingPts.value = null; hoverPt.value = null;
    renderTick.value++;
  }

  function undoRoi() {
    const rec = activeRec.value;
    if (!rec) return;
    const h = maskHistoryFor(rec);
    if (h.canUndo) {
      const restored = h.undo((rec.maskRois ?? []).map(poly => maskInSource(rec, poly)));
      if (!restored) { showToast('区域已被编辑，无法覆盖这些修改'); return; }
      rec.maskRois = restored.map(poly => maskOnPreview(rec, poly)); maskHistoryTick.value++;
    } else changeMasks(rec, (rec.maskRois ?? []).slice(0, -1));
    pendingPts.value = null; pendingRect.value = null; hoverPt.value = null;
    refreshRoiStats();
    renderTick.value++;
  }

  function clearRois() {
    wandRead?.abort();
    const rec = activeRec.value;
    if (rec) changeMasks(rec, []);
    pendingPts.value = null; pendingRect.value = null; hoverPt.value = null;
    refreshRoiStats();
    renderTick.value++;
  }

  async function mergeRois() {
    if (merging.value) return;
    const rec = activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return; }
    const rois = getRois();
    const vectors = rois.filter(p => !p.water);
    if (vectors.length < 2) { showToast('少于 2 个多边形区域，无需合并'); return; }
    const before = rois.length;
    const owner = rec;   // 捕获：合并期间切图则丢弃结果（同步耗时大，防止写到别的图上）
    merging.value = true;
    showMask('正在合并重叠（' + before + ' 个区域）…', '正在核对原图像素覆盖…', true);
    const mergeOverlay = overlay.value;
    try {
      const revision = owner.srcRev;
      const current = () => activeId.value === owner.id && overlay.value === mergeOverlay
        && owner.maskRois === rois && owner.srcRev === revision;
      const sources = vectors.map(poly => maskExportPoints(owner, poly));
      const merged = await mergeOverlappingMasks(sources, owner.W, owner.H,
        (original, outlines) => sameMaskCoverage(owner.W, owner.H, original, outlines,
          adaptiveMaskIndices(original), current), current);
      if (!current()) return;
      if (merged.length === sources.length) { showToast('没有可保持原图像素覆盖的合并'); return; }
      const previews = new Map(sources.map((source, i) => [source, vectors[i]]));
      changeMasks(owner, [...merged.map(poly => previews.get(poly) ?? maskOnPreview(owner, poly)),
        ...rois.filter(p => p.water)]);
      refreshRoiStats();                          // 合并重建对象 → 旧选择失效即清
      pendingPts.value = null; pendingRect.value = null;
      hoverRoi.value = -1; flashRoi.value = -1;
      renderTick.value++;
      updateProgressUI(1, '合并完成');
      // Let the progress bar finish its 200 ms width transition before fading out.
      await new Promise(resolve => setTimeout(resolve, 240));
      if (activeId.value === owner.id && overlay.value === mergeOverlay) {
        showToast('合并重叠：' + before + ' 个区域 → ' + (owner.maskRois?.length ?? 0) + ' 个区域');
      }
    } catch (e) {
      if (activeId.value === owner.id) {
        showErr('合并失败：' + ((e instanceof Error ? e.message : e) as string));
      }
    } finally {
      if (overlay.value === mergeOverlay) hideMask();
      merging.value = false;
    }
  }

  /** delClick：捕获 owner，200ms 红闪后按对象身份再定位删除（闪烁期间切图/撤销不误删） */
  function delClick(tx: number, ty: number, sourcePoint?: Pt) {
    const rec = activeRec.value;
    if (!rec) return;
    const idx = hitMask(tx, ty, rec, sourcePoint);
    if (idx < 0) return;
    const rois = getRois();
    if (idx >= rois.length) return;
    const target = rois[idx];
    const owner = rec;
    flashRoi.value = idx;
    renderTick.value++;
    setTimeout(() => {
      if (activeId.value === owner.id) {
        const list = owner.maskRois;
        const k = list ? list.indexOf(target) : -1;
        if (k >= 0 && list) changeMasks(owner, list.filter(p => p !== target));
        refreshRoiStats();          // 删除的就是选中对象 → 选择自动失效
      }
      flashRoi.value = -1;
      renderTick.value++;
    }, 200);
  }

  function hitMask(tx: number, ty: number, rec: ViewerRec, sourcePoint?: Pt): number {
    if (!rec.thumb) return -1;
    const pixel = sourcePixelAt(sourcePoint ?? thumbToDisplaySource(tx, ty, rec.thumb.width, rec.thumb.height, rec.W, rec.H),
      rec.W, rec.H);
    if (!pixel) return -1;
    const [x, y] = pixel;
    return (rec.maskRois ?? []).findIndex(poly => {
      if (poly.water && poly.water.sourceRevision !== rec.srcRev) return false;
      return rowIntervals([poly.water ? poly : maskExportPoints(rec, poly)], y,
        adaptiveMaskIndices([poly])).some(([left, right]) => left <= x && x <= right);
    });
  }

  let wandRead: AbortController | undefined;
  watch(wandTol, () => { if (drawTool.value !== 'rectBlock') wandRead?.abort(); }, { flush: 'sync' });
  watch(activeRec, () => wandRead?.abort(), { flush: 'sync' });

  /** Segment a native pixel window and commit its verified geometry as one undo step. */
  async function wandSelect(tx: number, ty: number, sourcePoint?: Pt) {
    const rec = activeRec.value;
    const rectBlock = drawTool.value === 'rectBlock';
    const label = rectBlock ? '选择矩形块' : '魔棒';
    if (!rec?.thumb) { showErr(label + '不可用'); return; }
    const thumb = rec.thumb as unknown as HTMLCanvasElement;
    const { W, H } = rec;
    const sourceAtClick = sourcePoint ?? thumbToDisplaySource(tx, ty, thumb.width, thumb.height, W, H);
    const seed = sourcePixelAt(sourceAtClick, W, H);
    if (!seed) return;
    const [sx, sy] = seed;
    let w = Math.min(WAND_WIN, W), h = Math.min(WAND_WIN, H);
    let x0 = Math.max(0, Math.min(W - w, sx - (WAND_WIN >> 1)));
    let y0 = Math.max(0, Math.min(H - h, sy - (WAND_WIN >> 1)));
    const revision = rec.srcRev;
    const mode = drawMode.value, tool = drawTool.value;
    const tol = isFinite(wandTol.value) ? Math.max(0, Math.min(255, wandTol.value)) : 20;
    const edges = () => ({ left: x0 > 0, top: y0 > 0, right: x0 + w < W, bottom: y0 + h < H });
    let openEdges = edges();
    const viewport = {
      ...view.value, devicePixelRatio: window.devicePixelRatio || 1,
      backingDpr: Math.min(window.devicePixelRatio || 1, 2),
      pane: split.value ? activeSide.value : null,
      previewSize: [thumb.width, thumb.height], displayLod: renderedLod.value || null,
    };
    wandRead?.abort();
    const request = new AbortController();
    wandRead = request;
    const current = () => !request.signal.aborted && activeRec.value === rec && canDrawOn(rec)
      && rec.W === W && rec.H === H && rec.srcRev === revision
      && drawMode.value === mode && drawTool.value === tool;
    let dn: ArrayLike<number>;
    let reader: 'local-tiff' | 'raw-window' | 'native-raster';
    let noData: number | string | null | undefined;
    let result: Awaited<ReturnType<typeof runNativeWand>>;
    try {
      for (let attempt = 0; ; attempt++) {
        const localTiff = rec.route === 'utif' || rec.route === 'chunked' || rec.route === 'sparse';
        if (localTiff || rec.probe && !rec.tileSource) {
          // The worker-backed preview has pixels and metadata but no GeoTIFF reader.
          const probe = rec.probe ?? await probeImage(rec.file);
          if (!current()) return;
          if (probe.W !== W || probe.H !== H) throw new Error('原图尺寸与当前影像不一致');
          const { image } = probe;
          const window: [number, number, number, number] = [x0, y0, x0 + w, y0 + h];
          dn = await image.readRasters({ window, samples: [0], interleave: true });
          reader = 'local-tiff';
          noData = probe.noData ?? image.getGDALNoData?.();
        } else if (rec.tileSource || rec.previewAsset || rec.sceneId && (rec.route === 'jpg' || rec.serverSourceVerified)) {
          const asset = rec.tileSource?.asset ?? rec.previewAsset
            ?? await createPreviewAsset({ sceneId: rec.sceneId!, expectedSourceRev: revision ?? undefined }, request.signal);
          const source = rec.tileSource ?? await openTileSource(asset, request.signal);
          if (!current()) return;
          if (!source || source.info.width !== W || source.info.height !== H
              || (revision && source.asset.sourceRev !== revision)) throw new Error('当前影像没有可用的原生像素窗');
          dn = await readNativeDnWindow(source, x0, y0, w, h, request.signal);
          reader = 'raw-window';
          noData = source.info.nodata;
        } else if (rec.src && rec.srcw === W && rec.srch === H) {
          reader = 'native-raster';
          const { src, nbands } = rec;
          dn = Float32Array.from({ length: w * h }, (_, i) => {
            const offset = ((y0 + Math.floor(i / w)) * W + x0 + i % w) * nbands;
            return nbands >= 3 ? .299 * src[offset] + .587 * src[offset + 1] + .114 * src[offset + 2] : src[offset];
          });
        } else throw new Error('当前影像没有可用的原生像素窗');
        if (!current()) return;
        result = await runNativeWand({ dn, width: w, height: h, seed: [sx - x0, sy - y0],
          tolerance: tol, edge: WAND_EDGE, noData,
          openEdges, rectBlock,
        }, request.signal);
        if (!current() || attempt || result?.strategy !== 'rect-rejected' || result.reason !== 'window-edge') break;
        const { proposals, rejectedEdges } = result.diagnostics;
        const missing = (side: keyof typeof openEdges, index: number) => openEdges[side] &&
          (!proposals[index].length || rejectedEdges.some(e => e.side === side && e.reason === 'window-edge'));
        const left = missing('left', 0), top = missing('top', 1);
        const right = missing('right', 2), bottom = missing('bottom', 3);
        // Only extend a single uncertain axis. Preserve the transverse candidates
        // and their review margin within the original pixel budget.
        const horizontal = left || right;
        if (horizontal === (top || bottom)) break;
        const cross = horizontal ? sy - y0 : sx - x0;
        const a = horizontal ? 1 : 0;
        if (!proposals[a].length || !proposals[a + 2].length) break;
        const lo = Math.max(0, Math.min(cross, ...proposals[a]) - 96);
        const hi = Math.min(horizontal ? h : w, Math.max(cross, ...proposals[a + 2]) + 97);
        const length = Math.min(16384, horizontal ? W : H, Math.floor(WAND_WIN ** 2 / (hi - lo)));
        const extra = length - (horizontal ? w : h);
        if (extra <= 0) break;
        const shift = left || top ? (right || bottom ? Math.floor(extra / 2) : extra) : 0;
        if (horizontal) {
          x0 = Math.max(0, Math.min(W - length, x0 - shift));
          y0 += lo;
          w = length;
          h = hi - lo;
        } else {
          y0 = Math.max(0, Math.min(H - length, y0 - shift));
          x0 += lo;
          h = length;
          w = hi - lo;
        }
        openEdges = edges();
      }
    } catch (error) {
      if (current()) showErr(label + '处理失败：' + (error instanceof Error ? error.message : String(error)));
      return;
    } finally {
      if (wandRead === request) wandRead = undefined;
    }
    if (!current()) return;
    if (!result) { showErr('未选中区域'); return; }
    if (result.strategy === 'rect-rejected') {
      const reason = {
        weak: '未找到可靠的水平和垂直矩形边界',
        ambiguous: '矩形边界归属不明确或存在多个候选范围',
        nodata: '点击位置或候选矩形内存在无效像素',
        'window-edge': '读取范围内未确认完整边界',
      }[result.reason];
      messages.report(rectRejectedMessage({
        ...messageGroupFor(rec), reason, detail: {
          body: '原图种子 (' + sx + ', ' + sy + ')，已检查 ' + result.diagnostics.evaluated + ' 组候选',
          hint: '候选坐标相对读取窗口，四边依次为左、上、右、下。',
          raw: JSON.stringify({ seed, reader, viewport, window: { x:x0, y:y0, width:w, height:h, openEdges },
            reason: result.reason, ...result.diagnostics }, null, 2),
        },
      }));
      showErr(reason + (result.reason === 'window-edge' ? '，请点击块中央或手动框选' : '，请换点或使用手动矩形'));
      return;
    }
    if (result.strategy === 'incomplete') {
      showErr(result.reason === 'window-edge'
        ? '选区延伸到原图读取窗口之外。请分区选择'
        : '选区超过单次像素处理上限。请调低容差或分区选择');
      return;
    }
    if (result.strategy === 'too-complex') {
      const { initial, refined, fallback } = result.diagnostics;
      messages.report(wandTooComplexMessage({
        ...messageGroupFor(rec),
        limit: fallback.limit,
        detail: {
          body: [
            `原图种子 (${sx}, ${sy})，容差 ${tol}`,
            `初始选区 ${initial.area} px，${initial.components} 个连通块`,
            `精细化后 ${refined.area} px，${refined.components} 个连通块（增加 ${refined.added}，移除 ${refined.removed}）`,
            `原图第 ${y0 + fallback.row} 行触发精确回退上限 ${fallback.limit}`,
          ].join('\n'),
          hint: '诊断中的包围盒和回退行列相对 DN 窗口，坐标从 0 开始。',
          raw: JSON.stringify({
            version: 1, reason: result.strategy,
            source: { size: [W, H], reader, point: sourceAtClick, seed },
            window: { x: x0, y: y0, width: w, height: h, openEdges },
            viewport, tolerance: tol, edgeThreshold: WAND_EDGE, geometry: result.diagnostics,
          }, null, 2),
        },
      }));
      return;
    }
    const before = rec.maskRois ?? [];
    const polygons = result.polygons.map(poly => maskOnPreview(rec, mapMask(poly, (x, y) => [x + x0, y + y0])));
    changeMasks(rec, [...before, ...polygons]);
    selectRoi(before.length);
    if (result.strategy === 'rect-block') {
      messages.dismiss('rect-rejected:' + messageGroupFor(rec).groupKey);
      showToast('已选择矩形块（' + result.width + ' × ' + result.height + '，' + result.width * result.height + ' 像素）'
        + (result.diagnostics.estimatedRight ? '，右界按过渡带中点估计，请复核' : ''));
    } else showToast('魔棒已添加选区（' + polygons.length + ' 个区域，容差 ' + tol + '）');
  }

  function buildMaskJson() {
    const rec = activeRec.value;
    if (!rec) return null;
    const W = rec.W, H = rec.H;
    const rois = getRois();
    const polys = rois.filter(p => !p.water).map((pts, i) => ({
      label: 'roi_' + (i + 1),
      points: maskExportPoints(rec, pts),
    }));
    const water = rois.find(p => p.water)?.water;
    if (water && water.sourceRevision !== rec.srcRev) {
      showErr('PAN 源版本已变化，请重新生成水域选区');
      return null;
    }
    return { width: W, height: H, polygons: polys, ...(water ? { water_rows: water.rows } : {}) };
  }

  function exportMaskJson() {
    const rec = activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return; }
    const polys = getRois();
    if (!polys.length) { showErr('还没有绘制任何掩码区域（用矩形/多边形在图上绘制）'); return; }
    const json = buildMaskJson();
    if (!json) return;
    const blob = new Blob([JSON.stringify(json, null, 2)], { type: 'application/json' });
    downloadBlob(blob, rec.name.replace(/\.tiff?$/i, '') + '.mask.json');
    showToast('已导出掩码 JSON（' + polys.length + ' 个区域）。运行：python -m backend.services.mask <json文件> 掩码.tif 掩膜中心点坐标.txt');
  }

  function adaptiveMaskIndices(rois: Poly[]): Set<number> {
    const adaptivePolygons = new Set<number>();
    rois.forEach((poly, index) => {
      const origin = (poly as OwnedPoly).autoDiff;
      if (origin?.parameter_version === 'adaptive-4to6-v1'
        && origin.initial_points === JSON.stringify(poly)) adaptivePolygons.add(index);
    });
    return adaptivePolygons;
  }

  /** 浏览器直出掩码：全分辨率栅格化 → mask.tif + mask.txt 两次下载 */
  async function genMask() {
    const rec = activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return; }
    const rois = getRois();
    if (!rois.length) {
      messages.report(missingMaskMessage({
        ...messageGroupFor(rec), trigger: 'generate',
      }));
      showErr('还没有任何掩码区域：先「绘制掩码」，用矩形/多边形/魔棒画 ROI');
      return;
    }
    if (rois.some(p => p.water && p.water.sourceRevision !== rec.srcRev)) {
      showErr('PAN 源版本已变化，请重新生成水域选区'); return;
    }
    const W = rec.W, H = rec.H;
    const polys = rois.map(pts => maskExportPoints(rec, pts));
    const base = rec.name.replace(/\.tiff?$/i, '');
    showMask('正在生成掩码（全分辨率 ' + W + '×' + H + '，' + polys.length + ' 区域）…', '', true);
    try {
      const tif = await buildTiff(W, H, polys, {
        adaptivePolygons: adaptiveMaskIndices(rois),
        batch: 128,
        onProgress: (f) => {
          updateProgressUI(f);
          overlay.value.sub = '栅格化 + 压缩中：' + Math.round(f * 100) + '%（' + W + '×' + H + '，请稍候）';
        },
      });
      const txt = buildMaskTxt(W, H, polys);
      hideMask();
      downloadBlob(new Blob([tif as Uint8Array<ArrayBuffer>], { type: 'image/tiff' }), base + '_mask.tif');
      downloadBlob(new Blob([txt], { type: 'text/plain;charset=utf-8' }), base + '_mask.txt');
      messages.showReceipt('已生成 mask.tif + mask.txt（' + polys.length + ' 区域，分辨率 ' + W + '×' + H + '）', 'mask-generate');
    } catch (e) {
      hideMask();
      showErr('生成掩码失败：' + ((e instanceof Error ? e.message : e) as string));
    }
  }

  /**
   * 场景 → SR 提交（最小原型 §4.3）：不再生成掩码，也不再要求先画掩码。
   * 自动化开启时以默认参数直接提交；关闭时把原图目录填进队列表单。掩码由后端按
   * `<lq_path>/<输入影像 stem>_mask.tif` 推导并校验存在性 —— 前端不猜掩码
   * 文件名，那条规则只有一处实现（services/scene_search.derived_mask_path）。
   * 表单显示用的 mask_path 取后端已经回给这张图的权威值（resolve 响应或写掩码
   * 响应），而不是前端那份无 stat 的镜像 —— PAN.tif（RC）场景两者不同名。
   * 自动化默认开启；只有用户点击才发起提交，不在打开影像或更改设置时提交。
   * 仅 route='jpg'（盘阵场景）可用 —— 本地 TIF 没有盘阵路径，无从提交。
   */
  async function submitSr() {
    const rec = activeRec.value;
    // 中间产物不提交：SR 跑的是本体（RC 场景的 PAN.tif），从产物视图提交等于让
    // 用户以为「我在修这张产物」。与绘制掩码同一句话，先于 lqPath 那道判。
    if (rec && isIntermediateStage(rec.stageKind)) {
      showErr(stageRefusal(rec.stageLabel ?? '产物')); return;
    }
    // 判据是「这张图有没有盘阵目录」，不是「它是怎么打开的」：盘阵 JPG 场景与
    // 反推关联上的本地 TIF 都能提交；纯本地文件（没有 lqPath）不行。
    if (!rec || !rec.lqPath) {
      messages.report(missingSceneMessage({
        ...messageGroupFor(rec), trigger: 'submit', recId: rec?.id,
        canLink: !!rec && !rec.sceneId && /\.tiff?$/i.test(rec.file.name),
      }));
      return;
    }
    if (srBusy.value) return;
    srBusy.value = true;
    if (autoSubmission.value) {
      try {
        if (dnSweep.value) {
          const { useExperiments } = await import('./srExperiments');
          const experiments = useExperiments();
          const job = await experiments.submitSweep(rec.lqPath, singleSrModel.value, dnOutput.value);
          messages.showReceipt(job ? '已提交五档 DN 试验 #' + job.job + '，请在任务管理查看' : experiments.error || '正在提交', 'sr-draft');
          return;
        }
        // Capture this scene before awaiting; later selection changes cannot change this request.
        const body = formToSubmit({ ...defaultForm(), model: singleSrModel.value, normalize_uint16: singleSrUInt16.value, lq_path: rec.lqPath });
        if (rec.serverSourceVerified && rec.sceneId) body.scene_id = rec.sceneId;
        return await useQueueStore().submit(body);
      } finally {
        srBusy.value = false;
      }
    }
    useQueueStore().setSrDraft(rec.lqPath, rec.serverMaskPath ?? null);
    messages.showReceipt('已带入目录 ' + rec.lqPath + '，去「任务管理」确认后提交 SR', 'sr-draft');
    try { await router.push('/queue'); } finally { srBusy.value = false; }
  }

  /* ---------------- 手工盘阵场景（查看器侧入口） ---------------- */

  /** 关联成功后**后台静默**把 `<这份影像的 stem>_preview.jpg` 生成进场景目录。
   *
   *  用户口径（2026-09-21）：「后台静默生成」—— 不阻塞、不弹遮罩、不报进度，用户
   *  继续看他拖进来的原图（那张更清晰，不该被服务端缩图顶掉）。这条请求只为了
   *  **在盘阵上留下一个中间产物预览**，像素谁都不用。
   *
   *  失败也一声不吭：它不影响这次关联（rec 的像素、lqPath、掩码路径都已定下），
   *  报出来只会让用户以为关联有问题。真要暴露给用户的失败（盘阵不可写）会在
   *  用户主动「保存掩码到盘阵」时以他自己的动作报出来。
   *
   *  `rec.sceneId` 就是这条路径的权威文件（stage 自己的栅格），服务端据此落
   *  `<stem>_preview.jpg` —— 产物会落成 `<产物名>_preview.jpg`，正是这条路要的。 */
  function bakeDropPreview(rec: ViewerRec): void {
    if (!rec.sceneId) return;
    void fetchDropSceneJpg(loadSrConfig(), rec.sceneId, effectivePreviewDiv(rec))
      .catch(() => { /* 静默：见上 */ });
  }

  /** 同一景只预热一次「未超分那份」。键取**场景目录**（不是 sceneId）：本体与
   *  产物各有自己的 id，同一个目录的两次拖入不该问两遍。 */
  const nosrWarmed = new Set<string>();

  /** 拖进显示件时**一并把「未超分那份」生成为 jpg**（后台静默，与 `bakeDropPreview`
   *  同口径：不阻塞、不弹遮罩、不看结果，失败一声不吭）。
   *
   *  用户口径（2026-09-24）：拖入本体的显示件（`<目录名>.jpg`）或产物的显示件时，
   *  平台去**同一个场景目录**里找 `<输入 stem>_NOSR.tif`（用户说的「未超分那份」）
   *  并生成为它自己的 `<stem>_preview.jpg`。这样随后把那份 jpg 拖进来、或者在对比条上
   *  点「NOSR」都是现成的，不必等一次生成。盘上没有那份时什么都不做 —— 界面上也
   *  就不出现任何东西。
   *
   *  为什么先问 `/siblings` 再取图，而不是自己拼一个 URL 去打 `/preview`：名字的
   *  口径只在后端一处（`scene_search.nosr_candidates`），前端再拼一遍就是第二份口径，
   *  而这份口径恰恰刚刚改过（`PAN_NOSR` → 输入 stem 优先）。
   *
   *  与 `maybePrefetchCompare` 的预取**不是**一回事：那个只在对比模式下、且已有
   *  现成预览时才取（不触发生成预览），这条无论界面形态都触发一次生成预览。
   *
   *  像素谁都不用（`fetchSceneJpg` 的返回值丢掉），所以不 await、也不碰 rec。 */
  function warmNosrPreview(rec: ViewerRec): void {
    const sid = rec.sceneId;
    const key = rec.sceneDir || sid;
    if (!sid || !key || nosrWarmed.has(key)) return;
    nosrWarmed.add(key);                  // 先记上：连着拖几张别各起一轮
    void (async () => {
      const cfg = loadSrConfig();
      const res = await apiSceneSiblings(cfg, sid);
      const item = nosrItemOf(res);
      if (!item) return;                  // 盘上没有那份：什么都不做
      const div=previewRequestDiv(item,item.kind,siblingPanSize(res));
      if(!wholeJpegFits(item.W??0,item.H??0,div))return; // Do not bake an oversized hidden JPG.
      await fetchSceneJpg(cfg, siblingRow(res, item), div);
    })().catch(() => {
      // 静默（见上），但**把这一景从已试清单里放掉**：失败多半是「盘阵暂时写不进」
      // 这类可恢复的事，锁住的话再拖几次都悄无声息。盘上没有那份（`!item` 提前返回）
      // 不算失败 —— 那是盘上的事实，同一次会话里不会变。
      nosrWarmed.delete(key);
    });
  }

  /** 本地 TIF 打开后**试着**关联盘阵目录。返回是否**命中并已升级成盘阵 JPG** ——
   *  命中时调用方（`activate`）直接返回，不要再做本地解码。
   *
   *  浏览器拿不到本地文件的绝对路径（`File` 只有 name/size/type），所以只能把
   *  **裸文件名 + 字节数**交给后端，由它按生产命名规则 + SR_SCENE_PATH_TEMPLATE
   *  反推候选目录 —— 规则唯一真源在 backend/pathguard.py，前端不自拼路径。
   *
   *  两个指纹都得给：同一个场景目录里可能躺着不止一张图（RC 场景的输入影像是
   *  `PAN.tif`），光凭文件名反推有可能认到一张**不是用户拖进来**的图，那之后画的
   *  掩码坐标会整片落在别的图上。判定在服务端做（`_fingerprint_mismatch`），前端
   *  只负责把 name + size 原样递过去 —— 拖 jpg 时后端比的是「jpg 名 == 场景目录
   *  名」，不跟输入的 TIF 比（详见那里的注释）。
   *
   *  三种「没命中」的处理各不相同：
   *  * 服务端明确 4xx（盘阵上没这个目录 / 指纹不符）：写 `rec.linkNote` 原样留着
   *    给用户看，**不留 linkTried 之外的痕迹**，本地图照常能看。这是「这张图不在
   *    盘阵上」的正常答案，不是错误，所以不弹 showErr。
   *  * 网络失败 / 超时（20s）：**清掉 linkTried**，下次激活还能再试 —— 那不是服务端
   *    的答案，留着等于「问过了、没有」，用户永远拿不到第二次机会。超时要出提示：
   *    后端答不上来时用户看得见的只有「拖完什么都没发生」。
   *  * 已核对源但临时 JPG 装载失败：保留关联，回落本地解码。
   *
   *  **route='jpg' 一律不试**：那种 rec 的目录已经由 resolve 按绝对路径定过（就是
   *  权威值）。粘单个 .tif 且父目录不是场景目录时它的 lqPath 是 null —— 这时若按
   *  文件名去反推，可能命中**另一个**目录，用户点「提交 SR」就会拿着错的 lq_path
   *  去跑，而这正是「绝不静默提交」要防的事。父目录不是场景目录，就是不能提交。
   *
   *  请求里还带一串 `anchor` = 「用户当前打开的那几景」（见 `noteSceneDir`）。产物名
   *  里**没有场景身份**时（RC 场景的 `PAN_<suffix>.jpg`）后端只能靠它 —— 名字能反推
   *  时它一个字都不起作用，所以照旧先反推、失败才用到它。 */
  function rememberVerifiedSource(rec: ViewerRec, res: SceneResolveResult) {
    const { W, H } = res.row;
    if (!W || !H || (rec.W && rec.H && (rec.W !== W || rec.H !== H))) {
      throw new Error('源影像尺寸不符，不能关联');
    }
    rec.W = W; rec.H = H;
    rec.sceneId = res.row.id;
    rec.sceneDir = res.resolved.dir;
    rec.lqPath = res.resolved.sr_capable ? res.resolved.dir : null;
    rec.previewOnly = (res.resolved.preview_only || res.resolved.read_only);
    rec.srcRev = res.row.srcRev;
    rec.serverMaskPath = res.resolved.mask_path;
    rec.stageKind = (res.resolved.viewer_role === 'reference' && res.resolved.kind !== 'nosr') || res.resolved.viewer_role === 'other'
      ? undefined : res.resolved.kind;
    rec.resolvedSuffix=res.resolved.suffix;
    rec.verifiedFileName = res.resolved.input_name;
    rec.stageLabel = sceneImageLabel(rec.stageKind, res.resolved.suffix, rec.verifiedFileName ?? rec.name,
      rec.sceneDir, res.resolved.viewer_role);
    rec.serverSourceVerified = true;
    rec.viewerRole = res.resolved.viewer_role;
    const duplicate = recs.value.find(other => other !== rec && (
      other.sceneId === rec.sceneId || (rec.srcRev && other.sceneDir === rec.sceneDir && other.srcRev === rec.srcRev)
    ));
    if (duplicate) {
      rec.fav = duplicate.fav;
      rec.favAt = duplicate.favAt;
      if (duplicate.srcRev === rec.srcRev) {
        rec.maskRois = duplicate.maskRois;
        const grid = maskGrids.get(toRaw(duplicate));
        if (grid) maskGrids.set(toRaw(rec), grid);
        updateMaskGrid(rec);
      }
      if (activeId.value === duplicate.id) activeId.value = rec.id;
      if (paneA.value === duplicate.id && paneB.value !== rec.id) paneA.value = rec.id;
      if (paneB.value === duplicate.id && paneA.value !== rec.id) paneB.value = rec.id;
      removeRec(duplicate.id, false);
    }
    noteSceneDir(rec);
    void mergeSceneTiffs(rec, res);
  }

  const sceneTiffRequests = new Map<string, AbortController>();

  async function mergeSceneTiffs(rec: ViewerRec, result: SceneResolveResult) {
    if (!result.discovery) return;
    const { id } = result.row;
    const directory = result.resolved.dir;
    const workspace = workspaceVersion.value;
    sceneTiffRequests.get(directory)?.abort();
    const request = new AbortController();
    sceneTiffRequests.set(directory, request);
    try {
      const signal = AbortSignal.any([request.signal, AbortSignal.timeout(3000)]);
      const files = await apiSceneTiffFiles(loadSrConfig(), id, result.discovery, signal);
      if (signal.aborted || workspaceVersion.value !== workspace || !recs.value.includes(rec)
          || rec.sceneId !== id || rec.sceneDir !== directory) return;
      let after = rec.id;
      for (const file of files) {
        const existing = recs.value.find(other => other.sceneId === file.id
          || (other.sceneDir === directory && other.srcRev === file.srcRev));
        if (existing) {
          const label = gfProductionImageLabel(file.name, directory);
          if (label && existing.stageKind !== 'mask') existing.stageLabel = label;
          if (existing.discoveredTiff && !existing.thumb && !loadControlFor(existing) && existing.card) {
            if (existing.srcRev !== file.srcRev) delete existing.previewAsset;
            existing.srcRev = file.srcRev;
            existing.card.row.srcRev = file.srcRev;
            existing.card.meta.srcRev = file.srcRev;
          }
          continue;
        }
        const row: SceneRow = {
          ...file, satellite: null, sensor: null, date: null, fake: false,
          W: null, H: null, rel: null, jpgUrl: null, hasPreview: false, lq_path: null,
        };
        after = insertSceneCard({
          name: file.name, W: 0, H: 0, sceneId: file.id, sceneDir: directory,
          lqPath: null, stageKind: file.kind ?? undefined, stageSuffix: file.suffix,
          serverMaskPath: null, previewOnly: true, srcRev: file.srcRev,
        }, row, after, true);
        const card = recs.value.find(other => other.id === after)!;
        card.discoveredTiff = true;
        card.viewerRole = file.viewerRole;
        if (file.viewerRole !== 'stage' && file.kind !== 'nosr') {
          card.stageKind = undefined;
        }
        card.stageLabel = sceneImageLabel(card.stageKind, file.suffix, file.name, directory, file.viewerRole);
        card.previewOnly = true;
        card.status = '待打开';
        card.srcRev = file.srcRev;
      }
    } catch {
      // The foreground image remains available when directory discovery fails.
    } finally {
      if (sceneTiffRequests.get(directory) === request) sceneTiffRequests.delete(directory);
    }
  }

  function downloadLocalPreview(id: number) {
    const rec = recs.value.find(r => r.id === id);
    if (!rec?.localPreviewJpeg) return;
    const extension = rec.localPreviewJpeg.type === 'image/png' ? 'png' : 'jpg';
    downloadBlob(rec.localPreviewJpeg, `${rec.name.replace(/\.tiff?$/i, '')}_local_preview.${extension}`);
  }

  async function linkServerPath(id: number, path: string): Promise<void> {
    const rec = recs.value.find(r => r.id === id);
    if (!rec || rec.pending || rec.sceneId) throw new Error('影像已关闭或已关联');
    if (!loadControlFor(rec)) return withImageLoad(rec, () => linkServerPath(id, path), undefined);
    const control = loadControlFor(rec)!;
    const token = ++rec.token;
    const override = previewDivOverride.value;
    const cfg = loadSrConfig();
    await control.checkpoint('核对源文件');
    const fingerprint = rec.previewAsset?.fingerprint ?? await control.wait(sourceFingerprint(rec.file));
    const res = await control.request(signal => apiResolveScene(cfg, { path, source_fingerprint: fingerprint }, { signal }), '关联盘阵目录');
    if (rec.token !== token || !recs.value.includes(rec)) return;
    if (!res.row.W || !res.row.H) throw new Error('服务端源影像缺少有效尺寸');
    if (rec.W && rec.H && (rec.W !== res.row.W || rec.H !== res.row.H)) throw new Error('源影像尺寸不符，不能关联');
    rememberVerifiedSource(rec, res);
    try {
      const asset=await control.request(signal=>createPreviewAsset({sceneId:res.row.id},signal),'服务端临时 JPG');
      if (res.row.srcRev && asset.sourceRev !== res.row.srcRev) {
        await decodeRec(rec, true);
        return;
      }
      await loadPreviewAsset(rec,asset,control);return;
    }catch(error){if(isLoadAbort(error)||control.signal.aborted)throw error;if(error instanceof ImageOpenError&&error.status!==404){await decodeRec(rec,true);return;}}
    if (res.resolved.read_only) {
      await decodeRec(rec, true);
      return;
    }
    await control.checkpoint('获取服务端预览');
    const div = previewRequestDiv(res.row);
    let blob: Blob;
    try { blob = await control.request(signal => fetchSceneJpg(cfg, res.row, div, undefined, signal), '获取服务端预览'); }
    catch (error) {
      if (isLoadAbort(error)) throw error;
      rec.linkNote = '源文件已核对；服务端预览不可用，正在使用本地预览。';
      await decodeRec(rec, true); return;
    }
    if (rec.token !== token || !recs.value.includes(rec) || previewDivOverride.value !== override) throw new Error('影像已变化，请重新关联');
    try { await applySceneJpgToRec(rec, {
      name: rec.name, W: res.row.W, H: res.row.H, sceneId: res.row.id,
      lqPath: res.resolved.sr_capable ? res.resolved.dir : null,
      sceneDir: res.resolved.dir, serverMaskPath: res.resolved.mask_path,
      stageKind: res.resolved.kind, stageSuffix: res.resolved.suffix,
      previewOnly: (res.resolved.preview_only || res.resolved.read_only), srcRev: res.row.srcRev,
    }, blob, `服务端预览（${previewDivLabel(div)}，文件名、字节数与三段内容采样已核对）`, true); }
    catch (error) {
      if (isLoadAbort(error)) throw error;
      rec.linkNote = '源文件已核对；JPG 解码失败，改用本地 TIFF 预览。';
      await decodeRec(rec, true);
    }
  }

  async function tryLinkScenes(rec?: ViewerRec | null): Promise<boolean> {
    const r = rec ?? activeRec.value;
    const control = r ? loadControlFor(r) : undefined;
    await control?.checkpoint('关联盘阵目录');
    // 已是盘阵场景 / 走过 resolve / 已关联过 / 已试过 —— 都直接返回
    if (!r) return false;
    if (r.route === 'jpg') return true;             // 本来就是盘阵场景，无需本地解码
    if (r.lqPath || r.linkTried) return false;
    r.linkTried = true;
    r.status = '正在关联盘阵目录…';
    r.statusCls = '';
    let res: SceneResolveResult;
    // 当前打开的那几景（分屏两块格格子各自的那一景），最近的排在最前 —— 后端按这个
    // 顺序取第一个成立的。名字能自己反推时它完全用不上（后端连 stat 都不花）。
    const anchor = imageKindOf(r.file) === 'tif'
      ? sceneAnchors([r.dropAnchor === undefined ? lastSceneDir : r.dropAnchor])
      : sceneAnchors([lastSceneDir, sceneDirOf(recForSide('A')), sceneDirOf(recForSide('B'))]);
    r.resolvingSource = true;
    try {
      const fingerprint = /\.tiff?$/i.test(r.file.name)
        ? await (control ? control.wait(sourceFingerprint(r.file), '核对源文件') : sourceFingerprint(r.file)) : undefined;
      if (control && fingerprint && EXPERIMENT_TIFF.test(r.file.name)) {
        // Same name and size can occur across weights. Only use an unambiguous preview asset.
        try {
          const asset = await control.request(signal => createPreviewAsset(
            { experimentOutput: true, fingerprint }, signal), '核对超分试验结果');
          if (!recs.value.includes(r)) return false;
          await loadPreviewAsset(r, asset, control);
          return !!r.previewAsset;
        } catch (error) {
          if (control.signal.aborted || isLoadAbort(error)) throw error;
          r.preferLocalTiff = true;
          r.linkNote = '试验结果改用本地预览：' + (error instanceof Error ? error.message : String(error));
          return false;
        }
      }
      const request = (signal: AbortSignal) => apiResolveScene(loadSrConfig(),
        { name: r.name, size_bytes: r.file.size, anchor,
          ...(fingerprint ? { source_fingerprint: fingerprint } : {}) },
        { signal });
      res = await (control ? control.request(signal => request(AbortSignal.any([signal, AbortSignal.timeout(20000)])), '关联盘阵目录') : request(AbortSignal.timeout(20000)));
    } catch (e) {
      if (control?.signal.aborted) throw e;
      if (!recs.value.includes(r)) return false;
      const err = e as Error;
      if (err?.name === 'TimeoutError' || err?.name === 'AbortError') {
        r.linkTried = false;                        // 不是服务端的答案，下回还能试
        r.status = '等待解码…';
        // 超时以前是**一声不吭**的：用户拖完什么都不发生，也无从知道该不该重试。
        // resolve 里要读一次输入影像的头（盘阵冷缓存时慢），20 秒仍答不上来说明
        // 后端真出问题了，得说出来。
        showToast('关联盘阵目录超时（后端 20 秒没答）—— 可以再拖一次，或稍后重试');
        return false;
      }
      r.linkNote = err instanceof Error ? err.message : String(err);
      if (imageKindOf(r.file) === 'jpg') {
        // 拖 jpg 进来的人多半就是冲着这个场景目录来的。失败原因往往是后端那一长串
        // 「哪个目录、缺什么」，toast 六秒既看不完也留不住 —— 登记到消息中心，
        // 中央提示只放「未关联盘阵目录 / 影像名」，长文与原文留在「查看详情」里。
        const hint = '它仍按本地图片打开了，只是没有盘阵目录、不能提交 SR。能拖进来关联的 jpg 是'
          + '这一景的场景显示件（<目录名>.jpg）、它的中间产物（SC 场景是 '
          + '<目录名>_<suffix>.jpg），以及平台自己生成的那份预览'
          + '（<栅格 stem>_preview.jpg）—— 都在场景目录里，且同级要有同名栅格；'
          + '改过名、另存过、或叫 PAN.jpg 这类都不认，平台不猜目录。'
          + 'RC 场景（目录里的输入影像叫 PAN.tif）的产物叫 PAN_<suffix>.jpg，上次的产物'
          + '叫 <产物名>_NOSR —— 这两个名字里没有成像时刻，先打开那一景再拖进来才'
          + '认得出（平台照当前场景目录点同级栅格）。先到「场景库」页打开该场景，'
          + '再拖一次即可；也可以直接用同场景芯片切到产物。';
        messages.report(unlinkedImageMessage({
          ...messageGroupFor(r), name: r.name, reason: r.linkNote, hint,
        }));
      } else {
        r.preferLocalTiff = e instanceof HttpError && (e.status === 409
          || (e.detail as { code?: string } | undefined)?.code === 'tiff_unlinked');
        r.linkNote = '未关联场景：' + r.linkNote;
      }
      return false;
    } finally {
      r.resolvingSource = false;
    }
    if (!recs.value.includes(r)) return false;      // 期间已切图/关掉
    await control?.checkpoint('核对关联结果');
    if (/\.tiff?$/i.test(r.file.name)) rememberVerifiedSource(r, res);
    // 命中：把这张 rec 就地升级成盘阵场景。**不新建 rec** —— 用户拖进来的那个
    // 文件就是这张图，新建一条会多出第二份 maskRois。
    // 拖进来的本来就是 jpg（且是生产全名）→ 它就是这张图的原图，**默认不去服务端
    // 生成一份预览**：用户要看的就是自己拖的那张，拿服务端缩图顶掉反而降清，
    // 还多等一次解压采样。其余情况（无伴随件的 .tif 反推命中）仍走阶段4 那条老路。
    //
    // 默认之外的**例外**：盘阵上有同名栅格、且当前档位下服务端从栅格生成的比
    // 这张 jpg 更清晰 → 换成服务端那份（判据与场景库页同一条 rasterPreviewWins，
    // 尺寸全在 resolve 响应里，不多一次往返）。用**盘阵那张 jpg** 的尺寸判，
    // 不用用户拖进来这份的：指纹对 jpg 行只比名字，本地那份可能另存过，
    // 平台口径是「盘阵上的才是基准」。
    const localJpg = imageKindOf(r.file) === 'jpg';
    if(!localJpg&&control) {
      try {
        const asset=await control.request(signal=>createPreviewAsset({sceneId:res.row.id},signal),'服务端临时 JPG');
        if (res.row.srcRev && asset.sourceRev !== res.row.srcRev) return false;
        await loadPreviewAsset(r,asset,control);
        if(r.previewAsset)return true;
      }catch(error){if(isLoadAbort(error)||control.signal.aborted)throw error;if(error instanceof ImageOpenError&&error.status!==404){r.linkNote='服务端缓存 JPG 不可用，改用本地预览：'+error.message;return false;}}
    }
    if (!localJpg && res.resolved.read_only) return false;
    const rp = res.row.rasterPreview;
    const div = previewRequestDiv(res.row);
    const useServer = localJpg && !!rp && rasterPreviewWins(rp, div);
    try {
      await control?.checkpoint('获取服务端预览');
      let blob: Blob;
      if (localJpg && !useServer) {
        blob = r.file;                     // File 是 Blob 子类，直接喂解码
      } else {
        // 未走服务端时那句 layout 自报来源；走服务端时传 undefined，让
        // openSceneJpg 用默认的「服务端已生成」——那才准确。
        const pending = (signal?: AbortSignal) => fetchDropSceneJpg(loadSrConfig(), res.row.id, div,
                                       (text) => {
          if (r === activeRec.value && (!control || imageLoadOwner?.control === control)) showMask('正在关联盘阵场景…', text, false);
        }, signal);
        blob = await (control ? control.request(signal => pending(signal), '获取服务端预览') : pending());
      }
      await control?.checkpoint('解码预览');
      if (!control) hideMask();
      if (!recs.value.includes(r)) return false;
      const ok = await applySceneJpgToRec(r, {
        name: res.row.name, W: res.row.W as number, H: res.row.H as number,
        sceneId: res.row.id,
        lqPath: res.resolved.sr_capable ? res.resolved.dir : null,
        // 场景目录**照给**（与能否提交无关）：中间产物的 lqPath 是空的，但它仍
        // 属于这个目录 —— 卡片上那颗「同一景共用一个序号」的小标按它分组。
        sceneDir: res.resolved.dir,
        serverMaskPath: res.resolved.mask_path,
        stageKind: res.resolved.kind,
        stageSuffix: res.resolved.suffix, previewOnly: (res.resolved.preview_only || res.resolved.read_only), srcRev: res.row.srcRev,
      }, blob, localJpg && !useServer
        ? '盘阵场景 JPG（拖入的原图，本地解码）' : undefined);
      if (!ok) return false;
      // 就地升级：画布换了 → 旧的缩放缓存不作数。这条路上面已经把遮罩收了，
      // 由 warmZoom 自己再盖一个（见它的注释）。
      await warmZoom(r);
      // 后台静默生成一份 `<这份影像的 stem>_preview.jpg` 到场景目录（用户口径：
      // 不阻塞、不弹遮罩、不看结果）。只在**本地原图胜出**这条分支补 —— 服务端
      // 那份更清晰时上面那次 fetchDropSceneJpg 已经把同一份生成了，再发一次是
      // 无效生成一张图。它不碰 rec 的像素，所以不 await 也不会拖慢画面。
      if (localJpg && !useServer && r.sceneId) void bakeDropPreview(r);
      // 选择与拖入共用本入口：核对成功的 TIFF 同样预热 NOSR，供同景对比。
      // 仅预览授权的外部源不预热；已打开 NOSR 不重复生成。
      if ((localJpg || !res.discovery) && r.sceneId && !(res.resolved.preview_only || res.resolved.read_only) && r.stageKind !== 'nosr') void warmNosrPreview(r);
      if (!localJpg) return true;
      if (isIntermediateStage(r.stageKind)) {
        // 中间产物：如实说清它与本体的关系。此处**不能**说「可以提交 SR 了」——
        // 这一条的 lqPath 已被服务端置空（见 resolve 的 kind 分岔），提交按钮是
        // 灰的，说了就是空头支票。
        messages.showReceipt('已关联盘阵场景 ' + res.resolved.dir + '（' + r.stageLabel
          + ' 是中间产物，仅用于对比，不作修复；修复请打开本体）', 'link-scene');
      } else {
        messages.showReceipt('已关联盘阵目录 ' + res.resolved.dir + '，可以提交 SR 了', 'link-scene');
      }
      return true;
    } catch (e) {
      if (control?.signal.aborted || isLoadAbort(e)) throw e;
      if (!control) hideMask();
      if (!recs.value.includes(r)) return false;
      if (r.serverSourceVerified) r.linkNote = '源文件已核对；服务端 JPG 装载失败，改用本地 TIFF 预览。' + (e instanceof Error ? e.message : String(e));
      // 已核对的源身份独立保留；像素失败不提交半成品，交给本地解码。
      r.statusCls = 'err';
      // 措辞对三条来源都成立：无伴随件的 .tif 那条是生成预览失败；拖 jpg 那条要么是这份
      // 本地文件解不动（本地解码也失败，所以不说「改用本地解码」），要么是它被判
      // 「服务端那份更清晰」后服务端生成失败了 —— 两种情况都是「装载像素失败」。
      if (r.serverSourceVerified) messages.showReceipt('已保留盘阵关联，正在从本地 TIFF 生成预览', 'link-scene');
      else showErr('关联到盘阵目录 ' + res.resolved.dir + ' 了，但装载像素失败：'
        + (e instanceof Error ? e.message : String(e)) + ' —— 仍按本地文件查看');
      return false;
    }
  }

  /** 掩码写盘成功后，把场景里的 `<输入名>_mask.tif` 同步成左侧卡片。
   *
   *  卡片只在后台取像素（`fetchCardPixels` 的 quiet 分支），不 activate、不切主视图，
   *  所以绘制刚结束时视野不会跳走。卡片已存在时更新身份与源版本后重新取图 ——
   *  同一景反复保存，缩略图跟着最新掩码走。 */
  const maskCardRequests = new Map<string, Promise<number | null>>();
  function refreshMaskCard(rec: ViewerRec): Promise<number | null> {
    const sceneId = rec.sceneId;
    if (!sceneId) return Promise.resolve(null);
    const directory = rec.sceneDir ?? rec.lqPath;
    const flying = maskCardRequests.get(sceneId);
    if (flying) return flying;
    let task: Promise<number | null>;
    task = (async () => {
      const res = await apiSceneSiblings(loadSrConfig(), sceneId, undefined, false, [], undefined, true);
      const item = res?.mask;
      if (!item?.exists || !item.id || !item.W || !item.H) return null;
      const meta: SceneOpenMeta = {
        name: item.name ?? 'mask.tif', W: item.W, H: item.H,
        sceneId: item.id, lqPath: null, sceneDir: directory ?? null,
        previewOnly: true, stageKind: 'mask', stageSuffix: '', srcRev: item.srcRev ?? null,
      };
      const row = siblingRow(res, item);
      let card = recs.value.find(r => r.sceneId === item.id)
        ?? recs.value.find(r => r.stageKind === 'mask' && !!directory && r.sceneDir === directory);
      let id: number;
      if (card) {
        id = card.id;
        card.card = markRaw({ row, meta });
        card.name = meta.name;
        card.size = row.size_bytes || 0;
        card.W = meta.W; card.H = meta.H;
        card.sceneId = item.id;
        card.sceneDir = directory ?? null;
        card.srcRev = meta.srcRev ?? null;
        card.previewOnly = true;
        card.stageKind = 'mask';
        card.tileDisplay = 'binary';
        card.stageLabel = sceneImageLabel('mask', '', card.name, card.sceneDir);
        card.status = '待打开'; card.statusCls = '';
        delete card.previewAsset;
        card.tileSource = null;
        card.tileOverviewKey = undefined;
      } else {
        id = insertSceneCard(meta, row, rec.id, true);
        card = recs.value.find(r => r.id === id);
        if (card) card.srcRev = meta.srcRev ?? null;
      }
      const target = card;
      if (target) {
        try {
          await fetchCardPixels(target, () => recs.value.includes(target), true);
        } catch {
          target.status = '待打开'; target.statusCls = '';
        }
      }
      return id;
    })().catch(() => null).finally(() => {
      if (maskCardRequests.get(sceneId) === task) maskCardRequests.delete(sceneId);
    });
    maskCardRequests.set(sceneId, task);
    return task;
  }

  /** 把画好的掩码写进**服务端**场景目录（POST /api/masks）。
   *
   *  盘阵上大多数生产场景本来没有掩码，得现画。写出去的文件名由后端推导
   *  （`<输入名>_mask.tif`），与提交时去找的那份同源，所以写完成功就能直接提交。
   *  `genMask()` 的本地双下载保留不动：离线/纯本地 tif 仍然需要它。 */
  async function bakeMaskToServer(target?: ViewerRec): Promise<boolean> {
    const rec = target ?? activeRec.value;
    if (!rec || !rec.thumb) { showErr('请先打开一张图'); return false; }
    // 中间产物：**这一道必须排在 lqPath 那道前面**。产物也有 lqPath（任务区关联
    // 队列行要用），若先撞上 lqPath 空那条件就会说「这张图没有盘阵目录」—— 而它
    // 明明在场景目录里，用户按这句话去粘目录只会更糊涂。机制在 lib/stage.ts 顶部。
    if (isIntermediateStage(rec.stageKind)) {
      showErr(stageRefusal(rec.stageLabel ?? '产物')); return false;
    }
    if (!rec.lqPath) {
      messages.report(missingSceneMessage({
        ...messageGroupFor(rec), trigger: 'mask', recId: rec.id,
        canLink: !rec.sceneId && /\.tiff?$/i.test(rec.file.name),
      }));
      return false;
    }
    const rois = rec.maskRois ?? [];
    if (!rois.length) {
      messages.report(missingMaskMessage({
        ...messageGroupFor(rec), trigger: 'write',
      }));
      showErr('还没有任何掩码区域：先「绘制掩码」，用矩形/多边形/魔棒画 ROI');
      return false;
    }
    const W = rec.W, H = rec.H;
    const polys = rois.filter(p => !p.water).map(pts => maskExportPoints(rec, pts));
    const water = rois.find(p => p.water)?.water;
    if (srBusy.value) return false;
    srBusy.value = true;
    const t0 = Date.now();
    showMask('正在把掩码写入盘阵（' + W + '×' + H + '，' + polys.length + ' 区域）…',
      rec.lqPath, true);
    try {
      // 栅格化发生在服务端，前端拿不到真实进度：只让进度条走起来，文案写明是等待
      let f = 0;
      const tick = window.setInterval(() => {
        f = Math.min(f + 0.02, 0.95);
        updateProgressUI(f);
        overlay.value.sub = '服务端栅格化中，请稍候';
      }, 200);
      try {
        const res = await apiBakeMask(loadSrConfig(),
          { lq_path: rec.lqPath, W, H, polygons: polys,
            ...(water ? { water_rows: water.rows, water_source_revision: water.sourceRevision,
              water_revision: water.waterRevision } : {}),
            ...(rec.serverSourceVerified && rec.sceneId ? { scene_id: rec.sceneId } : {}) });
        rec.serverMaskPath = res.mask_path;
        hideMask();
        messages.showReceipt('掩码已写入盘阵：' + res.mask_path
          + '（' + ((Date.now() - t0) / 1000).toFixed(1) + 's）—— 现在可以提交 SR 了', 'mask-write');
        void refreshMaskCard(rec);
      } finally {
        window.clearInterval(tick);
      }
      return true;
    } catch (e) {
      hideMask();
      showErr('写入掩码失败：' + (e instanceof Error ? e.message : String(e)));
      return false;
    } finally {
      srBusy.value = false;
    }
  }

  /* ---------------- 画布事件路由（TifCanvas 绑定） ---------------- */
  /** 绘制模式分派：rect 起框 / polygon 加点 / wand 与 rectBlock 读取原图 / del 删除 */
  function onCanvasDownDraw(p: Pt, clickCount = 1, sourcePoint?: Pt): boolean {
    if (!drawMode.value) return false;
    // 兜底：绘制期间活动侧被换成了不可绘制的图（拖放落格、清单点选、盘阵栏都能换）。
    // 退出绘制并说明，而不是默默把 ROI 写到产物上 —— 那种错要等到掩码文件送进 SR
    // 才会暴露，且表现为「坐标整片偏了」，很难倒查回来。
    // （分屏里点另一半那条常见路径在 setActiveSide 就挡住了，这里管的是其余入口。）
    if (!canDrawOn(activeRec.value)) {
      const rec = activeRec.value;
      exitDraw();
      showErr(rec ? stageRefusal(rec.stageLabel ?? '产物') : '请先打开一张图');
      return true;
    }
    if (drawTool.value === 'rect') {
      pendingRect.value = { x0: p[0], y0: p[1], x1: p[0], y1: p[1] };
    } else if (drawTool.value === 'wand' || drawTool.value === 'rectBlock') {
      void wandSelect(p[0], p[1], sourcePoint);
      return true;
    } else if (drawTool.value === 'del') {
      delClick(p[0], p[1], sourcePoint);
      return true;
    } else {
      // 双击的第二次按下只用于闭合，不重复落点。
      if (clickCount > 1) return true;
      if (polygonCanCloseAt(p)) { closePolygon(); return true; }
      if (!pendingPts.value) pendingPts.value = [];
      const last = pendingPts.value[pendingPts.value.length - 1];
      if (last && p[0] === last[0] && p[1] === last[1]) return true;
      pendingPts.value.push(p);
      hoverPt.value = p;
    }
    renderTick.value++;
    return true;
  }

  function onCanvasMove(p: Pt, sourcePoint?: Pt) {
    if (drawMode.value && drawTool.value === 'del') {
      const rec = activeRec.value;
      const hit = rec ? hitMask(p[0], p[1], rec, sourcePoint) : -1;
      if (hit !== hoverRoi.value) { hoverRoi.value = hit; renderTick.value++; }
      return;
    }
    if (drawMode.value && (pendingRect.value || pendingPts.value)) {
      hoverPt.value = p;
      if (pendingRect.value) { pendingRect.value.x1 = p[0]; pendingRect.value.y1 = p[1]; }
      renderTick.value++;
      return;
    }
  }

  function onCanvasUp(p: Pt): boolean {
    if (drawMode.value && pendingRect.value) {
      pendingRect.value.x1 = p[0];
      pendingRect.value.y1 = p[1];
      commitRect();
      return true;
    }
    return false;
  }

  /** 双击 = 适配活动格。缓动 160ms；绘制模式下双击是「闭合多边形」，不走这里。 */
  function onDblClick() {
    if (drawMode.value) { closePolygon(); return; }
    // 交替对比：归位的是整个视口（flickerView），不是某一格；停表避免刚归位就被翻面。
    if (compareMode.value === 'flicker') {
      pauseFlicker();
      flickerIndex.value = 0;
      fit();
      renderTick.value++;
      return;
    }
    const side = activeSide.value;
    const target = fitTarget(side);
    if (!target) { renderTick.value++; return; }
    animateViewsTo(side === 'B' ? { B: target } : { A: target });
  }

  function onKeyDown(e: KeyboardEvent) {
    if (e.key === 'Escape' && imageLoad.value.active) { e.preventDefault(); stopImageLoad(); return; }
    if (!drawMode.value) return;
    if (e.target instanceof Element && e.target.closest('input, textarea, select, [contenteditable="true"]')) return;
    if ((e.ctrlKey || e.metaKey) && ['z', 'y'].includes(e.key.toLowerCase())) {
      e.preventDefault();
      if (e.shiftKey || e.key.toLowerCase() === 'y') redoRoi(); else undoRoi();
    } else if (e.key === 'Backspace' && pendingPts.value) {
      e.preventDefault();
      pendingPts.value.pop();
      if (!pendingPts.value.length) pendingPts.value = null;
      renderTick.value++;
    } else if (e.key === 'Escape') {
      if (pickingBand.value || pickingRestore.value) return exitDraw();
      pendingPts.value = null; pendingRect.value = null; hoverPt.value = null;
      hoverRoi.value = -1; flashRoi.value = -1;
      renderTick.value++;
    } else if (e.key === 'Enter' && pendingPts.value) {
      e.preventDefault();
      closePolygon();
    }
  }

  /* ---------------- 遮罩 / toast / 错误 ---------------- */
  function showMask(title: string, sub: string, bar: boolean) {
    overlay.value = { visible: true, title, sub: sub || '', bar, progress: 0, indeterminate:true };
  }
  function hideMask() {
    overlay.value.visible = false;
  }
  function updateProgressUI(f: number, label?: string) {
    if(!Number.isFinite(f))return;
    overlay.value.progress = Math.round(Math.max(0,Math.min(1,f)) * 100);
    overlay.value.indeterminate=false;
    overlay.value.sub = label ?? ('当前阶段进度：' + overlay.value.progress + '%');
  }
  function showToast(msg: string) {
    toast.value = msg;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.value = ''; }, 6000);
  }
  function showErr(msg: string) {
    error.value = msg;
    if (errTimer) clearTimeout(errTimer);
    errTimer = setTimeout(() => { error.value = ''; }, 6000);
  }
  /** 模态提示：没有计时器，只能由用户关掉（或切换/离开页面时 hideModal）。 */
  function showModal(title: string, body: string, hint = '', raw = '') {
    modal.value = { visible: true, title, body, hint, raw };
  }
  function hideModal() {
    modal.value.visible = false;
  }

  /* ---------------- 测试钩子 ---------------- */
  /** 改写稀疏路径判定阈值（默认 1e8 不动；浏览器回归用小 fixture 走稀疏路由时调用） */
  function setSparseMin(n: number) {
    setSparseMinLib(n);
  }

  registerViewerContext(count => snapshotViewer({ activeRec: activeRec.value,
    selectedIds: selectedIds.value, panes: panes.value,
    selRoi: roiSelIndex(), drawMode: drawMode.value, drawTool: drawTool.value, fineTuneTarget: fineTuneTarget(),
    pendingPts: pendingPts.value, pendingRect: pendingRect.value,
    // 工作区候选集：左侧列表（视觉顺序）里有盘阵场景身份的那些影像，供
    // search_scenes 默认限定检索范围；本地拖入图单列 local_only。
    recs: recsOrdered.value, workspaceVersion: workspaceVersion.value }, count));

  const questionRegion = ref<{recId:number; key:string; name:string; bounds:[number,number,number,number]} | null>(null);
  function bindQuestionRegion(bounds:[number,number,number,number]) {
    const r=activeRec.value; if(!r) return;
    questionRegion.value={recId:r.id,key:imageRef(r)!.image_key,name:r.name,bounds:[...bounds]};
    setCtxRailOpen(true); window.dispatchEvent(new Event('annotation-conversation'));
  }
  return {
    questionRegion, bindQuestionRegion,
    overlayMasterVisible, repairOverlaySelected, roiOverlaySelected,
    agentAnnotationsVisible, setAgentAnnotationsVisible, toggleAgentAnnotations,
    previewMemoryMB, previewMemoryOptions, setPreviewMemoryMB,
    mssWaterEntryEnabled, setMssWaterEntryEnabled,
    previewMaxEdge, previewMaxEdgeOptions, loadPlatformSettings, setPreviewMaxEdge,
    repairCompensation, repairCompensationBounds, repairCompensationSaving, setRepairCompensation,
    // 状态
    recs, workspaceVersion, activeId, activeRec, view, canvasSize, renderTick, marker,
    userIntentSeq, noteUserIntent, batchOverlayTarget, batchOverlayOff, repairLandTarget,
    viewAnimating,captureNavigationView,navigationViewAvailable,restoreNavigationView,
    cursor, setCursor,
    canvasAttached, setCanvasAttached,
    stretchMode, activeStretch, drawMode, drawTool, pendingRect, pendingPts, hoverPt, hoverRoi, flashRoi,
    histogramScope,histogramTarget,histogramRec,stretchLink,sharedStretchReason,histogramSnapshot,setStretchBounds,setStretchCurve,setToneAdjustment,setStretchLink,resetHistogramStretch,finishStretchInteraction,
    repairToneShared: computed(() => !!repairTonePair.value && stretchLink.value === 'shared'),
    previewDiv: computed(() => previewRequestDiv(activeRec.value ?? { W: 0, H: 0 })),
    previewRequestDiv, renderedLod, nativeZoomCue, nativeDetail,
    wandTol, merging, overlay, toast, error, modal,
    imageLoad, pauseImageLoad, resumeImageLoad, stopImageLoad, downloadLocalPreview,
    sidebarCollapsed, busy, srBusy,
    // 文件 / 解码
    addFiles, importPickerAssets, nativePicker, completeNativePicker, stopNativePicker, toggleNativePickerPause,
    importPanel, importSubmitting, importError, importPreference, importSelection, saveImportPreference,
    openImportPreferences, confirmImportPanel, cancelImportPanel,
    removeRec, activate, openSceneJpg, fetchTiledSceneOverview, openLocalImage, openPreviewAsset, displayImageRefresh, restoreWorkspace,
    stagedBlocks, requestedBlock, activeBlocks, stageBlock, applyStagedBlocks,
    pickingRestore, restoreTarget, pickingBand, bandTarget, fineTuneTarget, fineTuneMaskTarget, compressionBlockSelection, refreshFineTunedPan, fineTunePublication, lastFineTunePublication, publishFineTune,
    requestedFineTuneDraft, canPreviewFineTuneDraft,
    fineTuneCompare, fineTuneCompareSources, fineTuneCompareVersion,
    fineTuneCompareWanted, fineTuneCompareAvailable, fineTuneCompareOpening, toggleFineTuneCompare, closeFineTuneCompare, selectFineTuneCompare,
    // 左侧列表工具条：收藏（置顶）/ 多选 / 批量清理 / 撤回
    recsOrdered, favCount, selectMode, selectedIds, isSelected,
    toggleSelectMode, toggleSelected, clearSelection, sortCollection,
    toggleFavorite, removeImageGroup, removeRedundant, removeAll, removeSelected, refreshingCards, refreshCardLabels,
    canUndo, undoLabel, undo,
    // 一键解析：清空暂存区 + 批量入列的「空卡」 + 点亮联动
    clearRecs, insertSceneCard, bakeCardPixels, preloadSidebarCard, setSidebarDetectionBusy, litIds, litTick, lightCards, clearLights,
    // 场景聚焦遮罩：模式（持久化）+ 聚焦中的卡片
    canvasBackground, setCanvasBackground,
    spotlightMode, setSpotlightMode, spotlightIds, sceneCardIds, setSpotlight, clearSpotlight,
    // 交互绘制源（LOD）：手势用降采样副本，停手补全分辨率
    screenPreviewFor, gestureSourceFor,
    // 一键解析：先排满占位卡，再原地补齐 / 标红 / 收尾
    insertPendingCards, fillPendingCard, setPendingStatus, failPendingCard, finishPendingCards,
    // 拉伸 / 视图
    setStretch, toggleStretchPreset, activeStretchPreset, setPreviewDiv, setCanvasSize, fit, zoomNative, onWheel, onPan, locatePixel, focusSourceBounds,
    focusPaneRect, addMaskPolygon, addMaskPolygonBatch, setWaterSelection, redoRoi, canRedoMask,
    // 掩码
    enterDraw, exitDraw, setDrawTool, commitRect, closePolygon, polygonCanCloseAt, undoRoi, clearRois,
    mergeRois, delClick, wandSelect, maskExportPoints, buildMaskJson, exportMaskJson, genMask,
    getRois, submitSr, bakeMaskToServer,
    // 本地图反推关联（打开盘阵场景统一走「场景库」页）
    tryLinkScenes, linkServerPath,
    // 图像对比（关闭 / 点选对比 / 分屏对比）
    compareMode, compareOn, split, setCompareMode, withSilentIntent,
    cmpStripOpen, setCmpStripOpen,
    panes, hiddenFlickerPanes, splitX, splitRatio, setSplitRatio, resetSplit, splitLinked, splitSynchronized, splitPrecisionReason, openPreviewPair,
    activeSide, setActiveSide, paneA, paneB, recForSide, rectForSide, activePaneRect,
    setPaneView, stopViewAnim,
    captureForChat,
    fitBoth, fitSide,
    compareList, cmpListRecs, clearCompareEntry, selectClickCompareImage,
    // 交替对比（Flicker Comparison）：单画布、同视口、定时翻面
    flickerIntervalMs, setFlickerInterval, flickerIntervals: FLICKER_INTERVALS_MS,
    flickerPlaying, flickerStart: startFlicker, flickerPause: pauseFlicker,
    flickerToggle: toggleFlicker, flickerStop: stopFlicker,
    flickerReady, flickerReason, flickerPairName, flickerCurrentName, flickerNames,
    flickerShowingAlt, flickerIndex, displayRec, flickerRefRec, flickerAltRec, flickerView, setTourLayer, setTourCamera, selectTourPair, loadTourImage, ensureSceneImage, ensureCardPixels, openComparePair,
    dragHint, setDragHint,
    // 侧栏卡片拖进画布：载荷类型 + 起手/收尾 + 同景序号（卡片小标）
    appendAssociatedCards: (cards: readonly ImportCard[]) => commitImportBatch(cards, importSelection.value, false),
    REC_MIME, startRecDrag, endRecDrag, sceneOrdinalOf, imageGroupKey, serialOpenedGroup, serialSelection, openSerialCards,
    ctxRailOpen, ctxRailPrevOpen, setCtxRailOpen,
    activeSceneId, openSceneSibling,
    // 设置浮层（右上角）：对比模式后台预取开关 + 本地预览缓存
    settingsOpen, setSettingsOpen, loadingGif, gifDiv, gifX, gifY, dnSweep, dnOutput, singleSrUInt16, singleSrModel, autoSubmission, setAutoSubmission,
    cmpPrefetchOn, setCmpPrefetch, prefetchNote,
    previewCacheStats, clearPreviewCache, previewCacheRev,
    // 侧舱 ROI 选择 / 确定性统计
    selRoi, roiStats, roiSelIndex, selectRoi, clearRoiSel, refreshRoiStats,
    // 云量估算（整景/当前视野 + 疑似云区红叠）
    cloudScene, cloudView, cloudShow, cloudOverlay,
    refreshCloudStats, refreshCloudView, setCloudShow,
    // 画布事件
    onCanvasDownDraw, onCanvasMove, onCanvasUp, onDblClick, onKeyDown,
    // UI
    showMask, hideMask, showToast, showErr, showModal, hideModal,
    setSparseMin,
  };
});
