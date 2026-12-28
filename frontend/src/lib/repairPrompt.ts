import { REPAIR_EXECUTION_MODE } from './repairExecution';
import { agentRepairSettings, MASK_DRAW_LABELS, type AgentRepairSettings } from './agentRepairSettings';

/** Stable full instruction: sent and persisted verbatim; only the bubble is summarized. */
export const AGENT_REPAIR_PROMPT =
  '请对当前 Viewer 工作区发起自动修复：先调用 prepare_repair'
  + `（scope=workspace，mode=${REPAIR_EXECUTION_MODE}；当前工作区为空时改用 current）准备真实自动修复计划并展示计划卡，`
  + '与「自动修复」使用同一执行链路；执行条件不满足时说明受阻，不切换模拟。'
  + '不要直接提交 SR。请说明目标景数、检测方法与掩码策略。';
export const AGENT_REPAIR_DISPLAY_TEXT = '对当前工作区准备自动修复计划。';
export const AGENT_REPAIR_ALL_PROMPT =
  '请逐景修复当前 Viewer 左侧影像列表的全部场景。'
  + `先调用 prepare_repair（scope=workspace，mode=${REPAIR_EXECUTION_MODE}），为整个列表准备一个真实自动修复计划并展示计划卡。`
  + '范围包含列表中未选中或未上屏的影像，按场景去重。请说明无法解析、排除或受阻的场景。'
  + '列表为空时停止，不改用当前影像或检索其他场景。由计划卡按本轮设置启动，不直接提交 SR。';
export const AGENT_INSPECTION_PROMPT = '请仅对当前 Viewer 工作区进行质检，调用 inspect_repair_workspace，使用 limit=5 从 cursor=0 按返回的 next_cursor 分页检测。界面在全部分页收齐后自动展示总表，请在检测结束后汇总候选、跳过项与未完成项；没有工作区时使用 current。不生成掩码、不准备修复计划、不启动或提交 SR。候选不等于已确认缺陷，缺少视觉证据时说明限制。';
export function buildAgentRepairPrompt(settings: AgentRepairSettings = agentRepairSettings.value, all = false): string {
  const launch = settings.inspection_only ? ''
    : `；计划启动=${settings.confirm_before_start?'等待我在计划卡确认':'准备完成后由界面自动启动，回复只给计划要点或已知阻断原因，执行状态以工具结果为准'}；自动绘制免复核=${settings.auto_approve_mask?'开启':'关闭'}`;
  const instruction = settings.inspection_only ? AGENT_INSPECTION_PROMPT
    : all ? AGENT_REPAIR_ALL_PROMPT : AGENT_REPAIR_PROMPT;
  return instruction
    + `\n本条消息设置：检测方法=结构差异 SSIM；掩码绘制策略=${MASK_DRAW_LABELS[settings.mask_draw_strategy]}（${settings.mask_draw_strategy}）；${settings.classify_ssim?'原始 DN 模糊筛选=开启；':''}非线性归因权重=${settings.tone_weight?'开启':'关闭'}；自动跳过已有 PAN 备份的景=${settings.skip_completed?'开启':'关闭'}${launch}。`;
}
