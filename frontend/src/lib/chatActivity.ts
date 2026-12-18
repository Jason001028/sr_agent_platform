import type { PlatformSseEvent } from './api';

/** Ephemeral execution facts only. Never inspect reasoning or infer progress from elapsed time. */
export interface ChatActivity {
  label: string;
  analysis: string;
  pending: { id: string; name: string }[];
  terminal: boolean;
}
// Action, running, receipt, and the next model phase share one vocabulary.
const tools: Record<string, readonly [string, string, string, string?]> = {
  search_scenes: ['检索场景', '正在检索匹配场景', '已返回场景检索结果', '正在结合检索结果分析'],
  manage_collection: ['管理影像集合', '正在整理左侧影像', '已发送集合操作', '正在核对集合操作'],
  control_viewer: ['控制视图', '正在调整影像视图', '已发送视图操作', '正在核对视图操作'],
  production_report: ['生产统计', '正在统计生产影像', '已返回生产统计', '正在汇总生产结果'],
  get_current_image_info: ['读取影像信息', '正在读取当前影像信息', '已读取当前影像信息'],
  run_sr: ['提交超分任务', '正在向执行器提交作业', '已返回提交回执', '正在检查超分提交结果'],
  sr_job_status: ['查询任务状态', '正在查询超分任务状态', '已读取作业状态', '正在结合任务状态分析'],
  fix_bad_lines: ['处理影像坏线', '正在扫描异常行列', '已返回坏线处理结果'],
  present_spatial_annotations: ['生成空间批注', '正在生成空间批注', '已返回影像批注'],
  read_tool_result: ['读取工具结果', '正在读取工具结果', '已读取保存结果'],
  read_skill: ['读取操作指引', '正在读取任务操作指引', '已读取操作指引'],
  read_skill_resource: ['读取指引附件', '正在读取操作指引附件', '已读取指引附件'],
  prepare_batch_repair: ['整理修复清单', '正在汇总候选影像与修复依据', '已整理修复清单草稿'],
  prepare_repair: ['准备修复计划', '正在准备修复计划', '计划已返回', '正在核对修复计划'],
  prepare_sr_fine_tune: ['准备超分结果微调', '正在核对微调范围', '微调草稿已就绪，待预览确认', '正在准备微调草稿'],
  auto_tune_sr_result: ['一键智能调参', '正在计算智能调参建议', '调参建议已就绪，待预览确认', '正在整理微调草稿'],
  restore_repair: ['检查恢复现场', '正在核对当前影像与修复前备份', '已返回恢复条件'],
  start_repair: ['启动修复任务', '正在启动修复任务', '已收到启动回执', '正在核对启动回执'],
  inspect_repair_workspace: ['质检工作区', '正在质检工作区', '已返回本次质检结果', '正在整理质检结果'],
  inspect_gf_repair_context: ['GF 修复前体检', '正在核对 GF 修复条件', '已返回 GF 体检结果', '正在整理 GF 体检结果'],
  get_repair_item: ['读取修复项', '正在读取修复项与回检记录', '已读取本景状态', '正在整理本景修复结果'],
  get_repair_workspace: ['读取修复工作区', '正在核对工作区影像与关联任务', '已读取工作区修复状态'],
  list_repair_items: ['读取修复清单', '正在获取当前页', '已读取本页修复清单'],
  query_batch_repair: ['查询修复进度', '正在查询修复进度', '已读取批次状态', '正在整理修复进度'],
  request_clarification: ['请求用户确认', '正在准备确认问题', '等待用户确认'],
  detect_repair_item: ['检测差异', '正在检测 PAN 与 NOSR 的差异', '已返回差异检测结果'],
  build_repair_mask: ['生成掩码', '正在按差异区域生成掩码', '掩码已生成'],
  submit_repair_item: ['提交 SR', '正在提交本景超分作业', '已收到作业回执'],
  verify_repair_output: ['验证 SR 产物', '正在核对产物及文件版本', '产物校验通过'],
  assess_repair_effect: ['回检修复效果', '正在比较修复前后的原生 DN', '回检已完成'],
};
export function toolActionLabel(name: string): string { return tools[name]?.[0] ?? '执行工具操作'; }
export function toolRunningLabel(name: string): string { return tools[name]?.[1] ?? '正在执行工具操作'; }
export function toolReceiptLabel(name: string): string { return tools[name]?.[2] ?? '执行完成'; }
export function startActivity(hasImages = false, hasRegion = false): ChatActivity {
  const analysis = hasRegion ? '正在分析选中区域' : hasImages ? '正在分析影像内容' : '正在分析任务';
  return { label: analysis, analysis, pending: [], terminal: false };
}
function running(pending: ChatActivity['pending']): string {
  return pending.length > 1 ? `正在执行 ${pending.length} 项工具操作`
    : toolRunningLabel(pending[0].name);
}
export function advanceActivity(state: ChatActivity, event: PlatformSseEvent): ChatActivity {
  if (state.terminal) return state;
  let label = state.label, analysis = state.analysis, pending = state.pending, terminal = false;
  switch (event.type) {
    case 'model_wait':
      label = event.phase === 'queued' ? '等待模型资源' : '等待模型响应';
      break;
    case 'llm_phase':
      label = event.phase === 'answering' ? '正在整理回答'
        : event.phase === 'tool_call' ? '正在组织工具调用' : analysis;
      if (pending.length) label = running(pending);
      break;
    case 'tool_call': {
      const id = event.id ?? event.name;
      if (pending.some(p => p.id === id)) return state;
      pending = [...pending, { id, name: event.name }];
      label = running(pending);
      break;
    }
    case 'tool_result':
      pending = pending.filter(p => p.id !== (event.id ?? event.name));
      analysis = event.error_class === 'not_executed' ? '本轮有工具尚未执行'
        : event.error_class === 'external_unknown' ? '正在核对外部作业回执'
        : event.ok ? tools[event.name]?.[3] ?? '正在结合工具结果分析' : '正在分析工具失败原因';
      label = pending.length ? running(pending) : analysis;
      break;
    case 'token':
      if (event.delta) label = pending.length ? running(pending) : '正在整理回答';
      break;
    case 'reasoning':
      if (event.delta) label = pending.length ? running(pending) : analysis;
      break;
    case 'error': label = '本次处理异常中止'; terminal = true; pending = []; break;
    case 'turn_done': label = event.error ? '本次处理异常中止' : ''; terminal = true; pending = []; break;
    default: return state;
  }
  return label === state.label && analysis === state.analysis && pending === state.pending && terminal === state.terminal
    ? state : { label, analysis, pending, terminal };
}
