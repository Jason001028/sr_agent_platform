/**
 * lib/messageCenter.ts — 「消息中心」的纯逻辑
 * ------------------------------------------------------------------
 * 面板与中央提示共享同一条记录：事件发生（业务明确拒绝）→ 登记一条待处理
 * 消息 → 中央提示引用它的 id。关闭中央提示只收提示，× 才删记录。
 *
 * 当前接入：
 *  * water-profile  仅修复水面时水面裁剪明确回报缺少 MSS 执行 Profile；
 *  * auto-draw      自动绘制的五种前置条件（差异定位 / 原图精检 / 勾选区域 / 重分析 / 影像不匹配）；
 *  * unlinked-image 拖入 JPG 未关联到盘阵目录（长文与原文进详情弹窗）；
 *  * missing-scene  提交 SR / 写掩码时没有盘阵目录；
 *  * missing-mask   生成 / 写入掩码时还没有任何掩码区域（只记记录，不弹中央提示）；
 *  * morphology-stages 开发者模式下的形态学阶段计数（只记记录，不弹中央提示）。
 *
 * 判定只认业务明确报出的缺项；其余失败仍走原来的 toast，不在这里猜。
 * 本模块不碰 pinia、不碰 DOM，组件只消费这里的类型与工厂函数。
 */
import type { MorphologyStages } from './diffLocate';

export type MessageKind =
  | 'sr-experiment'
  | 'water-profile'
  | 'auto-draw-blocked'
  | 'unlinked-image'
  | 'missing-scene'
  | 'missing-mask'
  | 'wand-too-complex'
  | 'rect-rejected'
  | 'morphology-stages';

/** 卡堆顺序：越小越优先（默认露出的那张）。同类型内按最近更新排序。 */
export const MESSAGE_PRIORITY: Record<MessageKind, number> = {
  'sr-experiment': 1,
  'water-profile': 0,
  'auto-draw-blocked': 1,
  'unlinked-image': 2,
  'missing-scene': 3,
  'missing-mask': 4,
  'wand-too-complex': 4,
  'rect-rejected': 4,
  'morphology-stages': 5,
};

/** 临时回执默认停留时长（毫秒）；悬浮或键盘焦点在回执内时暂停计时。 */
export const RECEIPT_LINGER_MS = 4000;

/** 展开区里可执行的下一步入口；由面板按现有组件能力分发。 */
export type MessageActionKind =
  | 'diff-panel'        // 打开差异定位面板
  | 'diff-candidates'   // 打开候选清单并定位到精检 / 勾选
  | 'scene-library'     // 去「场景库」页
  | 'link-source'       // 打开左侧「关联服务端影像」对话框（value = rec id）
  | 'draw-mask'         // 进入绘制掩码模式
  | 'copy-detail';      // 复制当前卡片的诊断

export interface MessageAction {
  kind: MessageActionKind;
  label: string;
  value?: string;
}

/** 「查看详情」用的正文、说明和可复制的结构化数据。 */
export interface MessageDetail {
  body: string;
  hint: string;
  raw: string;
}

/** 右侧消息中心里的一条记录（中央提示按 id 引用同一条）。 */
export interface MessageRecord {
  /** 去重身份：同一影像组 + 同一缺项只有一条。 */
  id: string;
  kind: MessageKind;
  /** 短标题，例如「缺少水面修复 Profile」。 */
  title: string;
  /** 第二层短影像组名，例如「影像组 02」；未关联 JPG 用影像名。 */
  groupLabel: string;
  /** 展开后的原因。 */
  reason: string;
  /** 展开后的下一步。 */
  nextStep: string;
  /** 中央提示正文（空串 = 正文只显示 groupLabel）。 */
  promptText: string;
  /** 事件发生时是否同时弹中央提示；false = 只记记录。 */
  prompt: boolean;
  actions: MessageAction[];
  detail?: MessageDetail;
  createdAt: number;
  updatedAt: number;
  /** 重复触发的次数，用于「更新原记录」而不新增条目。 */
  occurrences: number;
}

export type MessageDraft = Pick<MessageRecord,
  'id' | 'kind' | 'title' | 'groupLabel' | 'reason' | 'nextStep' | 'promptText' | 'prompt' | 'actions' | 'detail'>;

export const MISSING_WATER_PROFILE_TITLE = '缺少水面修复 Profile';
export const MESSAGE_PROMPT_NOT_STARTED = '本次绘制未开始';

/** 同一影像组、同一缺项的稳定 id。 */
export function waterProfileMessageId(groupKey: string): string {
  return 'water-profile:' + groupKey;
}

/** 影像组显示名：优先用左侧列表的组序号，拿不到时退回目录末段。 */
export function messageGroupLabel(groupKey: string, ordinal: number): string {
  if (ordinal > 0) return `影像组 ${String(ordinal).padStart(2, '0')}`;
  const leaf = groupKey.replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean).pop() || '';
  return leaf || '当前影像';
}

/** 从任意错误里取出「Profile 缺项」的业务明细；不是这一类返回 null。 */
export function missingProfileDetail(error: unknown): string | null {
  const reason = (error as { reason?: unknown } | null | undefined)?.reason;
  const text = error instanceof Error ? error.message
    : typeof error === 'string' ? error : String(error ?? '');
  if (reason === 'execution_profile') return text || '缺少适用且经验证的 MSS 执行 Profile';
  if (/profile/i.test(text) && /缺少|不可用|未配置|未提供|missing/i.test(text)) return text;
  return null;
}

/** 组装水面修复 Profile 缺项的消息草稿。 */
export function missingWaterProfileMessage(input: {
  groupKey: string;
  groupLabel: string;
  detail?: string | null;
}): MessageDraft {
  return {
    id: waterProfileMessageId(input.groupKey),
    kind: 'water-profile',
    title: MISSING_WATER_PROFILE_TITLE,
    groupLabel: input.groupLabel,
    reason: input.detail?.trim() || '服务端未返回可用的水面修复 Profile。',
    nextStep: '请先在服务端配置水面修复 Profile，再重新触发自动绘制。',
    promptText: MESSAGE_PROMPT_NOT_STARTED,
    prompt: true,
    actions: [],
  };
}

/** 自动绘制被五种前置条件之一挡住；文案与副作用由入口组件给。 */
export function autoDrawBlockedMessage(input: {
  groupKey: string;
  groupLabel: string;
  title: string;
  reason: string;
  nextStep: string;
  action: MessageAction;
}): MessageDraft {
  return {
    id: `auto-draw:${input.groupKey}:${input.title}`,
    kind: 'auto-draw-blocked',
    title: input.title,
    groupLabel: input.groupLabel,
    reason: input.reason,
    nextStep: input.nextStep,
    promptText: MESSAGE_PROMPT_NOT_STARTED,
    prompt: true,
    actions: [input.action],
  };
}

/** 拖入 JPG 未关联到盘阵目录。 */
export function unlinkedImageMessage(input: {
  groupKey: string;
  name: string;
  reason: string;
  hint: string;
  raw?: string;
}): MessageDraft {
  return {
    id: `unlinked:${input.groupKey}`,
    kind: 'unlinked-image',
    title: '未关联盘阵目录',
    groupLabel: input.name,
    reason: input.reason,
    nextStep: '到「场景库」页打开该场景，再拖一次即可；也可以直接用同场景芯片切到产物。',
    promptText: '',
    prompt: true,
    actions: [{ kind: 'scene-library', label: '去场景库' }],
    detail: { body: input.reason, hint: input.hint, raw: input.raw ?? '' },
  };
}

/** 提交 SR / 写掩码时没有盘阵目录；两种触发按同一影像组合并。 */
export function missingSceneMessage(input: {
  groupKey: string;
  groupLabel: string;
  trigger: 'submit' | 'mask';
  recId?: number | null;
  canLink?: boolean;
}): MessageDraft {
  const actions: MessageAction[] = [{ kind: 'scene-library', label: '去场景库' }];
  if (input.canLink && input.recId != null) {
    actions.push({ kind: 'link-source', label: '关联盘阵目录', value: String(input.recId) });
  }
  return {
    id: `missing-scene:${input.groupKey}`,
    kind: 'missing-scene',
    title: '缺少盘阵目录',
    groupLabel: input.groupLabel,
    reason: input.trigger === 'submit'
      ? '提交 SR 需要盘阵目录。'
      : '掩码无处可写：这张图没有盘阵目录。',
    nextStep: '到「场景库」页打开该场景，或按文件名反推关联（文件名需含成像时间戳）。',
    promptText: input.trigger === 'submit' ? '未提交 SR' : '掩码未写入',
    prompt: true,
    actions,
  };
}

export function missingMaskMessageId(groupKey: string): string {
  return 'missing-mask:' + groupKey;
}

/** 生成 / 写入掩码时还没有任何掩码区域；只记记录，不弹中央提示。 */
export function missingMaskMessage(input: {
  groupKey: string;
  groupLabel: string;
  trigger: 'generate' | 'write';
}): MessageDraft {
  return {
    id: missingMaskMessageId(input.groupKey),
    kind: 'missing-mask',
    title: '缺少掩码区域',
    groupLabel: input.groupLabel,
    reason: input.trigger === 'generate'
      ? '生成掩码需要至少一个掩码区域。'
      : '写入掩码需要至少一个掩码区域。',
    nextStep: '先「绘制掩码」，用矩形、多边形或魔棒画选区。',
    promptText: '',
    prompt: false,
    actions: [{ kind: 'draw-mask', label: '开始绘制' }],
  };
}

export function rectRejectedMessage(input: {
  groupKey: string;
  groupLabel: string;
  reason: string;
  detail: MessageDetail;
}): MessageDraft {
  return {
    id: 'rect-rejected:' + input.groupKey, kind: 'rect-rejected', title: '未添加矩形块',
    groupLabel: input.groupLabel, reason: input.reason,
    nextStep: '请在矩形内部重新点击，或使用手动矩形。',
    prompt: false, promptText: '',
    actions: [{ kind: 'copy-detail', label: '复制诊断' }], detail: input.detail,
  };
}

export function wandTooComplexMessage(input: {
  groupKey: string;
  groupLabel: string;
  limit: number;
  detail: MessageDetail;
}): MessageDraft {
  return {
    id: 'wand-too-complex:' + input.groupKey,
    kind: 'wand-too-complex',
    title: '魔棒选区过于破碎',
    groupLabel: input.groupLabel,
    reason: `完整保留选区需要超过 ${input.limit} 个多边形，本次选区未添加。`,
    nextStep: '可分区选择，或复制诊断以排查这次失败。',
    promptText: '选区未添加，诊断已留在消息中心',
    prompt: true,
    actions: [{ kind: 'copy-detail', label: '复制诊断' }],
    detail: input.detail,
  };
}

function componentDelta(before: number, after: number): string {
  const delta = after - before;
  return delta === 0 ? '±0' : `${delta > 0 ? '+' : '−'}${Math.abs(delta)}`;
}

/** 开发者模式的形态学阶段计数；走消息中心卡片，不弹中央提示。 */
export function morphologyStagesMessage(input: {
  groupKey: string;
  groupLabel: string;
  stages: MorphologyStages;
}): MessageDraft {
  const { parameters: p, raw, opened, closed, final } = input.stages;
  const reason = `阈值 ${p.threshold.toFixed(2)} · 开 ${p.openKernel}×${p.openKernel} · 闭 ${p.closeKernel}×${p.closeKernel}`
    + ` · 最小面积 ${p.minAreaPx} px²；${raw.components} 块 → 开 ${opened.components} 块`
    + ` → 闭 ${closed.components} 块 → 最终 ${final.components} 块。`;
  const body = [
    `参数：阈值 ${p.threshold.toFixed(2)}，开 ${p.openKernel}×${p.openKernel}，闭 ${p.closeKernel}×${p.closeKernel}，最小面积 ${p.minAreaPx} px²`,
    `阈值后：${raw.components} 块 · ${raw.pixels} px`,
    `开运算后：${opened.components} 块 · ${opened.pixels} px（块 ${componentDelta(raw.components, opened.components)}）`,
    `闭运算后：${closed.components} 块 · ${closed.pixels} px（块 ${componentDelta(opened.components, closed.components)}）`,
    `最小面积后：${final.components} 块 · ${final.pixels} px（块 ${componentDelta(closed.components, final.components)}）`,
  ].join('\n');
  return {
    id: `morphology:${input.groupKey}`,
    kind: 'morphology-stages',
    title: '形态学阶段',
    groupLabel: input.groupLabel,
    reason,
    nextStep: '块数在哪一步下降最快，就先调那一步：开运算后下降→降低开核；闭运算后下降→降低闭核；最小面积后下降→降低面积阈值。',
    promptText: '',
    prompt: false,
    actions: [],
    detail: {
      body,
      hint: '这里的块数是面积筛选和最小面积过滤前后的连通域数量；最终掩码数量还会受几何分组影响。',
      raw: JSON.stringify(input.stages, null, 2),
    },
  };
}
