/** Pure presentation projection. No execution, timers, persistence or reasoning inference. */
import type { ChatMsg, ToolUse } from '../stores/chat';
import type { InspectionProgress } from './api';
import { itemStatusLabel } from './batchUi';
import { toolActionLabel, toolReceiptLabel, toolRunningLabel } from './chatActivity';
import { isRepairTraceTurn, repairPlanData, repairPlanId } from './repairPlan';
import { fineTuneDraftData } from './fineTune';

export type ActivityState = 'running' | 'success' | 'failed' | 'interrupted' | 'deferred';
export type BusinessKind = 'inspection' | 'plan' | 'scenes' | 'receipt' | 'annotation' | 'confirmation' | 'fine-tune' | 'blocker';
export interface ActivityStep {
  key: string; name: string; label: string; args: unknown; callId?: string;
  callIndex: number; resultIndex?: number; result?: ChatMsg;
  state: ActivityState; summary: string; summaryTitle?: string; business: BusinessKind | null;
  inspection?: Record<string, unknown>;
  inspectionProgress?: string;
  collection?: ToolUse['collection'];
  liveInspection?: InspectionProgress;
  startedAt?: number;
  attention?: string;
  target?: string;
}
export interface ActivityGroup { collection?: ToolUse['collection']; key: string; steps: ActivityStep[]; expandedByDefault?: boolean; hasIssue?: boolean }
export interface AgentActivityProjection {
  steps: ActivityStep[];
  groups: Map<number, ActivityGroup[]>;
  business: Map<number, ActivityStep[]>;
}
export function toolPayload(result?: ChatMsg): Record<string, unknown> | null {
  const raw = result?.data;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const object = raw as Record<string, unknown>;
  const nested = object.data;
  return typeof object.ok === 'boolean' && nested && typeof nested === 'object' && !Array.isArray(nested)
    ? nested as Record<string, unknown> : object;
}
export function toolOutcome(result?: ChatMsg): boolean | undefined {
  const envelope = result?.data as { ok?: boolean } | null;
  if (result?.ok === false || envelope?.ok === false) return false;
  if (result?.ok === true || envelope?.ok === true) return true;
  return undefined;
}
function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function sceneStatus(value: unknown): string | undefined {
  return typeof value === 'string' ? itemStatusLabel(value) : undefined;
}

function sceneLabel(data: Record<string, unknown>): string | undefined {
  if (typeof data.name === 'string' && data.name.trim()) return data.name;
  if (typeof data.ordinal === 'number') return `第 ${data.ordinal} 景`;
}

const scopeLabels: Record<string, string> = { workspace: '当前工作区', current: '当前影像', selection: '已选影像' };
const detectionLabels: Record<string, string> = { ssim: 'SSIM', smart: 'LTD', absdiff: '绝对差异' };
const gfStatuses: Record<string, string> = {
  ready_for_plan: '可准备修复计划', needs_image: '请先打开影像',
  needs_backend_binding: '需要绑定盘阵影像', needs_input: '缺少修复条件',
  blocked: '修复条件受阻', active_work: '已有修复任务进行中',
  needs_reconciliation: '需核对修复历史', not_applicable: '当前影像不适用 GF 体检',
};
const jobStatuses: Record<string, string> = {
  QUEUED: '排队中', PENDING: '等待执行', CONFIGURING: '正在准备执行资源', RUNNING: '执行中',
  COMPLETING: '正在收尾', SUSPENDED: '执行已暂停', COMPLETED: '作业已结束',
  FAILED: '作业失败', CANCELLED: '作业已取消', TIMEOUT: '作业超时',
  OUT_OF_MEMORY: '作业内存不足', NODE_FAIL: '执行节点故障', PREEMPTED: '作业被抢占',
  UNKNOWN: '作业状态未确认',
};
const jobIssues = new Set(['FAILED', 'CANCELLED', 'TIMEOUT', 'OUT_OF_MEMORY', 'NODE_FAIL', 'PREEMPTED', 'UNKNOWN']);

function executionCode(result?: ChatMsg) {
  return result?.errorClass ?? record(result?.data)?.error_class
    ?? (result?.detail === 'not executed: round budget; request again next round' ? 'not_executed' : undefined);
}

function failureDetail(result?: ChatMsg) {
  if (result?.viewerReceipt?.state === 'failed') return result.viewerReceipt.value;
  const error = record(result?.data)?.error;
  const detail = typeof error === 'string' ? error : result?.detail;
  return detail && !/^[\s]*[{[]/.test(detail) ? detail.replace(/\s+/g, ' ').trim() : '';
}
export function effectConclusionLabel(value: unknown): string | undefined {
  switch (value) {
    case 'improved': return '有改善';
    case 'regressed': return '有退化风险';
    case 'mixed': return '有改善也有退化风险';
    case 'inconclusive': return '证据不足';
  }
}

export function inspectionCoverage(data?: Record<string, unknown>) {
  const eligible = typeof data?.total === 'number' ? data.total : 0;
  const omitted: { name: string; reason: string; kind: string; count?: number }[] = Array.isArray(data?.not_inspected)
    ? data.not_inspected
    : (Array.isArray(data?.diagnostics) ? data.diagnostics : [])
        .filter(row => row?.code === 'completed_scene_skipped' || row?.severity === 'error')
        .map(row => ({ name: row.name || '未命名影像', reason: row.message || '影像未进入检测',
          kind: row.code === 'completed_scene_skipped' ? 'skipped' : row.code === 'duplicate_scene' ? 'excluded' : 'unresolved' }));
  const knownOmissions = omitted.reduce((sum, row) => sum + (row.count ?? 1), 0);
  const requested = typeof data?.requested_total === 'number' ? data.requested_total : eligible + knownOmissions;
  const notInspected = Math.max(knownOmissions, requested - eligible);
  return { requested, omitted, notInspected };
}

const viewerActions: Record<string,string> = {
  select:'勾选影像', keep:'仅保留匹配影像', remove:'移除影像', sample:'随机抽样', invert:'反选影像',
  deduplicate:'集合去重', sort:'列表排序', undo:'撤销列表操作', export:'导出生产清单',
  open:'打开影像', next:'下一张', previous:'上一张', fit:'适配全图', native:'原生分辨率',
  center:'定位图像中心', pixel:'定位像素', show_mask:'显示 ROI 掩码', hide_mask:'隐藏 ROI 掩码',
};
function viewerStep(step: ActivityStep) {
  return ['manage_collection','control_viewer','production_report'].includes(step.name);
}
function callTarget(step: ActivityStep): string | undefined {
  const args = record(step.args);
  if (viewerStep(step)) {
    if (step.name === 'production_report') return [args?.satellite, args?.product !== 'ALL' && args?.product,
      args?.days && `${args.days} 天`].filter(Boolean).join(' · ');
    if (args?.action === 'pixel') return `(${args.x}, ${args.y})`;
    if (args?.position) return `第 ${args.position} 张`;
    return [args?.satellite,args?.product,args?.selected_only && '已选影像',args?.count && `${args.count} 张`].filter(Boolean).join(' · ');
  }
  if (step.name === 'inspect_repair_workspace') {
    const data = toolPayload(step.result);
    const scope = scopeLabels[String(data?.scope ?? args?.scope ?? 'workspace')];
    const method = detectionLabels[String(data?.detection_method ?? step.liveInspection?.method)];
    if (step.state === 'running' && step.liveInspection?.phase === 'detecting_scene') {
      const { position, total, scene } = step.liveInspection;
      return [`第 ${position}/${total} 景`, scene, method].filter(Boolean).join(' · ');
    }
    const cursor = typeof args?.cursor === 'number' ? args.cursor : 0;
    const limit = typeof args?.limit === 'number' ? args.limit : 5;
    return [scope, method, step.state === 'running' && `从第 ${cursor + 1} 景起，最多 ${limit} 景`].filter(Boolean).join(' · ');
  }
  if (step.name === 'inspect_gf_repair_context') return '当前影像';
  if (step.name === 'prepare_repair') return scopeLabels[String(args?.scope ?? 'workspace')];
  if (step.name === 'query_batch_repair') return '修复批次';
  if (step.name === 'run_sr' && typeof args?.lq_path === 'string') return args.lq_path.split(/[\\/]/).filter(Boolean).at(-1);
  if (step.name === 'sr_job_status' && step.state === 'running' && args?.job_id != null) return `Job ${args.job_id}`;
  if (step.name === 'get_repair_item' && step.state === 'running' && typeof args?.ordinal === 'number') return `第 ${args.ordinal} 景`;
  if (step.name === 'fix_bad_lines' && step.state === 'running' && typeof args?.input_path === 'string') {
    return args.input_path.split(/[\\/]/).filter(Boolean).at(-1);
  }
  if (step.name === 'search_scenes') {
    const criteria = [args?.query ?? args?.q, args?.satellite, args?.sensor, args?.production_date, args?.product, args?.visual_criterion].filter(value => typeof value === 'string' && value);
    return criteria.length ? criteria.join(' · ') : undefined;
  }
}

function resultAttention(step: ActivityStep): string | undefined {
  if (step.state !== 'success') return;
  const data = toolPayload(step.result);
  if (step.name === 'production_report' && (data?.unchecked || data?.unknown ||
      Array.isArray(data?.missing_days) && data.missing_days.length)) return '部分日期或影像未覆盖';
  if (step.name === 'restore_repair' && typeof data?.available === 'boolean') {
    return data.available ? '待用户确认恢复' : '恢复条件需关注';
  }
  if (step.name === 'auto_tune_sr_result' && data?.improved === false) return '调参收益不足';
  if (step.name === 'inspect_gf_repair_context' && Array.isArray(data?.blocking) && data.blocking.length) return '修复条件需关注';
  if (step.name === 'get_repair_item' && record(data?.effect_summary)?.current_binding_verified === false) return '回检记录已失效';
  if (step.name === 'prepare_repair') {
    const plan = repairPlanData(step.result?.data);
    if (plan?.status === 'BLOCKED' || plan?.execution?.allowed === false && plan.status === 'READY') return '计划受阻';
  }
  if (step.name === 'sr_job_status' && (jobIssues.has(String(data?.state).toUpperCase()) || data?.active === null)) return '作业状态需关注';
  if (step.name === 'query_batch_repair') {
    const counts = record(data?.counts);
    const waiting = record(data?.quality)?.waiting_scenes ?? counts?.awaiting_review;
    if ([counts?.failed, counts?.blocked, waiting, record(data?.quality)?.rejected_scenes]
      .some(count => typeof count === 'number' && count > 0)) return '批次状态需关注';
  }
  if (step.name === 'get_repair_workspace') {
    const batch = record(data?.batch);
    if (Array.isArray(batch?.exceptions) && batch.exceptions.length || Number(batch?.waiting_review) > 0) {
      return '工作区批次需关注';
    }
  }
  if (step.name === 'get_repair_item' && ['FAILED', 'BLOCKED', 'AWAITING_REVIEW', 'REVIEW_REJECTED'].includes(String(data?.status))) return '本景状态需关注';
  if (step.name === 'request_clarification') return '需要用户确认';
}

function querySummary(data: Record<string, unknown> | null): string {
  const counts = record(data?.counts);
  const quality = record(data?.quality);
  const values = [
    [counts?.failed, '景失败'], [counts?.blocked, '景受阻'],
    [quality?.waiting_scenes ?? counts?.awaiting_review, '景待人工验收'], [quality?.rejected_scenes, '景验收驳回'],
    [data?.active_jobs_total, '个作业进行中'],
  ] as const;
  const active = values.flatMap(([count, label]) => typeof count === 'number' && count > 0 ? [`${count} ${label}`] : []);
  if (active.length) return active.join(' · ');
  if (Number(counts?.no_issue) || Number(counts?.skipped_runtime) || Number(counts?.excluded)) {
    return [[counts?.verified, '景已验证'], [counts?.no_issue, '景无需修复'],
      [counts?.skipped_runtime, '景已跳过'], [counts?.excluded, '景已排除']]
      .filter(([count]) => Number(count) > 0).map(([count, label]) => `${count} ${label}`).join(' · ');
  }
  if (typeof counts?.total === 'number') return typeof counts.verified === 'number'
    ? `${counts.total} 景 · ${counts.verified} 景已验证` : `共 ${counts.total} 景`;
  return '已读取批次状态';
}

export function toolDetails(step: ActivityStep): { label: string; value: string }[] {
  const args = record(step.args);
  const data = toolPayload(step.result);
  const rows: { label: string; value: string }[] = [];
  const add = (label: string, value: unknown) => {
    if (typeof value === 'number' || typeof value === 'string' && value.trim()) rows.push({ label, value: String(value) });
  };
  const scope = data?.scope ?? args?.scope;
  if (viewerStep(step)) {
    add('浏览器回执', step.result?.viewerReceipt?.value);
    if (Array.isArray(args?.positions)) add('列表位置', args.positions.join('、'));
    add('筛选条件', args?.query);
    add('生产日期', args?.production_date);
    if (args?.balanced) add('抽样方式','按卫星型号均衡抽取');
    if (args?.action === 'sort') add('排序依据', args.sort_by === 'date' ? '生产日期' : args.sort_by === 'satellite' ? '卫星型号' : '生产序列号');
    if (step.name === 'production_report') {
      if (data?.start && data.end) add('生产日期', `${data.start} 至 ${data.end}`);
      else add('截止日期', args?.end_date);
      add('可见总数', data?.total);
      for (const [key,n] of Object.entries(record(data?.counts) ?? {})) add(key, `${n} 景`);
      for (const [day,n] of Object.entries(record(data?.daily) ?? {})) add(day, `${n} 景`);
      if (Array.isArray(data?.missing_days)) add('缺少目录', data.missing_days.join('、'));
      add('地物条件', args?.visual_criterion);
      if (args?.visual_criterion) add('视觉检查', data?.visual_checked);
      if (data?.unknown) add('无法判断',data.unknown);
      if (data?.unchecked) add('未筛选',data.unchecked);
      if (data?.action === 'export') add('清单条数',data.exported);
    }
  }
  if (typeof scope === 'string') add('范围', scopeLabels[scope]);
  const method = data?.detection_method;
  if (typeof method === 'string') add('检测方法', detectionLabels[method]);
  if (typeof data?.tone_weight === 'boolean') add('亮度归因', data.tone_weight ? '开启' : '关闭');
  if (step.name === 'inspect_repair_workspace' && typeof data?.cursor === 'number' && Array.isArray(data.items) && data.items.length) {
    add('本次返回', `第 ${data.cursor + 1}–${data.cursor + data.items.length} 景`);
  }
  if (step.name === 'list_repair_items') add('状态筛选', args?.status);
  if (step.state === 'deferred' && !step.result?.viewerReceipt) add('原因', '本轮执行预算已用完');
  if (step.state === 'failed' || step.state === 'interrupted' && executionCode(step.result) === 'external_unknown') {
    add('原因', failureDetail(step.result).slice(0, 500));
  }
  if (step.name === 'restore_repair') {
    add('当前本体', data?.body);
    add('修复前备份', data?.backup);
    add('恢复条件', data?.reason);
  }
  if (step.name === 'read_skill' || step.name === 'read_skill_resource') {
    add('操作指引', data?.name ?? args?.name);
    if (step.name === 'read_skill_resource') add('附件', data?.resource ?? args?.resource);
  }
  if (step.name === 'auto_tune_sr_result') add('样本窗口', data?.windows);
  if (step.name === 'sr_job_status') add('退出码', data?.exit_code);
  if (step.name === 'inspect_gf_repair_context') {
    const scene = record(data?.scene);
    add('当前影像', scene?.name);
    add('生产阶段', scene?.production_stage);
    const pan = record(data?.repair_target), nosr = record(data?.nosr);
    if (pan?.available === true) add('修复本体', pan.name);
    if (nosr?.available === true) add('NOSR', nosr.name);
    if (Array.isArray(data?.blocking)) {
      for (const entry of data.blocking) add('阻塞原因', record(entry)?.message);
    }
    if (Array.isArray(data?.warnings)) {
      for (const warning of data.warnings) add('注意事项', warning);
    }
  }
  if (step.name === 'get_repair_item' && typeof data?.review_valid === 'boolean') {
    add('复核记录校验', data.review_valid ? '有效' : '失效');
    if (!data.review_valid) add('原因', data.review_invalid_reason);
  }
  if (step.name === 'get_repair_item') {
    const effect = record(data?.effect_summary);
    if (effect?.current_binding_verified !== false) {
      add('效果回检', effectConclusionLabel(effect?.conclusion));
      if (typeof effect?.evaluated_regions === 'number') add('已评价区域', effect.evaluated_regions);
    }
  }
  add('作业编号', data?.job_id);
  if (step.name === 'repair_quality_unresolved' && data?.recheck) {
    add('复检结果', '微调后复检未通过');
  }
  const items = step.name === 'query_batch_repair' ? record(data?.quality)?.items : data?.items;
  if (Array.isArray(items)) for (const value of items) {
    const item = record(value);
    const scene = item && sceneLabel(item);
    if (item && scene) add(scene, item.status === 'failed' ? item.reason ?? '检测失败'
      : typeof item.candidate_count === 'number' ? [`${item.candidate_count} 处候选`, item.reason].filter(Boolean).join(' · ') : sceneStatus(item.status));
  }
  if (data?.has_more === true && step.name === 'list_repair_items') add('分页', '还有更多修复项');
  return rows;
}
function businessKind(step: ActivityStep): BusinessKind | null {
  if (step.state !== 'success') return null;
  const data = toolPayload(step.result);
  if (data?.kind === 'repair_inspection.v1') return 'inspection';
  if (step.name === 'inspect_gf_repair_context' && record(data?.repair_target)?.scene_id &&
      ['active_work', 'needs_reconciliation', 'blocked'].includes(String(data?.status))) return 'blocker';
  if (repairPlanId(step.result?.data)) return 'plan';
  if ((step.name === 'prepare_sr_fine_tune' || step.name === 'auto_tune_sr_result')
      && fineTuneDraftData(data)) return 'fine-tune';
  if (step.name === 'search_scenes' && data?.source === 'production') return null;
  if (step.name === 'search_scenes' && data && (Array.isArray(data.results) || data.count === 0)) return 'scenes';
  if (data?.kind === 'batch_repair_draft.v1' && Array.isArray(data.candidates) && data.candidates.length) return 'receipt';
  if (step.name === 'present_spatial_annotations') return 'annotation';
  if (step.name === 'request_clarification') return 'confirmation';
  return null;
}
function stepSummary(step: ActivityStep): string {
  const data = toolPayload(step.result);
  if (viewerStep(step)) {
    const receipt = step.result?.viewerReceipt;
    if (step.name === 'production_report' && typeof data?.total === 'number') {
      return [`共 ${data.total} 景`, data.action === 'export' && `清单 ${data.exported} 条`,
        receipt?.value, step.state === 'interrupted' && !receipt && '下载未确认', step.attention].filter(Boolean).join(' · ');
    }
    if (receipt) return receipt.value;
    if (step.state === 'interrupted' && step.result?.ok) return '未收到浏览器回执';
  }
  if (step.state === 'running') {
    if (step.liveInspection?.phase === 'resolving_inspection') return '正在核对影像与 NOSR 配对';
    if (step.liveInspection?.phase === 'detecting_scene') return '正在读取 PAN / NOSR 并检测';
    if (step.name === 'inspect_gf_repair_context') return '正在核对 PAN / NOSR、掩码和修复历史';
    if (step.name === 'get_repair_item') return '正在读取本景状态与回检记录';
    return toolRunningLabel(step.name);
  }
  if (step.state === 'deferred') return '本轮未执行';
  if (step.state === 'interrupted') return executionCode(step.result) === 'external_unknown'
    ? '作业提交状态未确认，待外部对账' : '结果未确认';
  if (step.state === 'failed') {
    const detail = failureDetail(step.result);
    const readable = detail.length > 96 ? `${detail.slice(0, 96)}…` : detail;
    if (step.name === 'read_tool_result') {
      return readable
        ? `结果读取失败：${readable}` : '结果读取失败';
    }
    return readable || '工具调用失败';
  }
  if (step.name === 'restore_repair' && typeof data?.available === 'boolean') {
    return data.available ? '已有可恢复备份，待用户确认'
      : '当前不可恢复';
  }
  if (step.name === 'fix_bad_lines' && typeof data?.count === 'number') {
    if (!data.count) return '未检出坏线';
    const unit = data.axis === 'column' ? '列' : '行';
    return data.output_path || data.output_written
      ? `已处理 ${data.count} ${unit}坏线 · 结果已写出`
      : `检出 ${data.count} ${unit}坏线`;
  }
  if (step.name === 'auto_tune_sr_result' && data?.improved === false) return '未找到更优参数，待预览确认';
  if (step.name === 'read_tool_result') return typeof data?.shown === 'number'
    ? `本次返回 ${data.shown} 项${data.has_more ? ' · 还有更多' : ''}` : '已读取保存结果';
  if (step.name === 'query_batch_repair') return querySummary(data);
  if (step.name === 'get_repair_workspace' && typeof data?.total === 'number') {
    const batch = record(data.batch);
    return [`共 ${data.total} 景`, batch && querySummary({
      counts: batch.counts, quality: { waiting_scenes: batch.waiting_review, rejected_scenes: batch.rejected },
    })].filter(Boolean).join(' · ');
  }
  if (step.name === 'list_repair_items' && Array.isArray(data?.items)) {
    return `本次读取 ${data.items.length} 景${data.has_more ? ' · 还有更多' : ''}`;
  }
  if (step.name === 'get_repair_item' && data) {
    const effect = record(data.effect_summary);
    const conclusion = effect?.current_binding_verified === false ? '回检记录已失效'
      : effectConclusionLabel(effect?.conclusion);
    return [sceneLabel(data), sceneStatus(data.status), conclusion].filter(Boolean).join(' · ') || '已读取本景状态';
  }
  if (step.name === 'inspect_gf_repair_context') {
    const action = record(data?.execution)?.next_action;
    if (action === 'query_existing_plan') return '已有可核对的修复计划';
    if (data?.status === 'ready_for_plan' && action === 'check_automatic_mask_prerequisites') {
      return '自动掩码条件待核对';
    }
    return gfStatuses[String(data?.status)] ?? '已返回 GF 体检结果';
  }
  if (step.name === 'get_current_image_info') {
    const image = record(data?.image);
    const name = image && sceneLabel(image);
    return name ? `已读取 ${name} 的影像信息` : '已读取当前影像信息';
  }
  if (step.name === 'prepare_repair') {
    const plan = repairPlanData(step.result?.data);
    if (plan?.status === 'BLOCKED') return '计划受阻';
    if (plan?.status === 'SKIPPED') return '无待修复影像';
    const count = plan?.targets?.applicable;
    const state = plan?.status === 'READY' && plan.execution?.allowed === false ? '计划暂不可执行' : '计划已就绪';
    return typeof count === 'number' ? `${state} · ${count} 景` : '计划已返回';
  }
  if (step.name === 'search_scenes' && typeof data?.count === 'number') return `找到 ${data.count} 个匹配场景`;
  if (step.name === 'start_repair') return typeof data?.targets === 'number'
    ? `已收到 ${data.targets} 景的启动回执` : '已收到启动回执';
  if (step.name === 'run_sr' || step.name === 'sr_job_status') {
    const job = typeof data?.job_id === 'number' || typeof data?.job_id === 'string' ? `Job ${data.job_id}` : '';
    if (step.name === 'run_sr') {
      const reused = data?.reused === true || data?.idempotent === true || String(data?.status).startsWith('RESUMED_');
      return [reused ? '已复用作业' : '已返回提交回执', job].filter(Boolean).join(' · ');
    }
    const status = typeof data?.state === 'string' ? jobStatuses[data.state.toUpperCase()] : undefined;
    if (!status && data?.active === null) return [job, jobStatuses.UNKNOWN].filter(Boolean).join(' · ');
    return [job, status || '已读取作业状态'].filter(Boolean).join(' · ');
  }
  if (step.name === 'present_spatial_annotations') return '已返回影像批注';
  if (typeof data?.draft_count === 'number' && step.name === 'prepare_batch_repair') return `草稿包含 ${data.draft_count} 景`;
  if (data?.kind === 'batch_repair_draft.v1' && Array.isArray(data.candidates)) return `草稿包含 ${data.candidates.length} 景`;
  // 质检分页：total 是整批景数，不是本页条数。每页只报“已到第几景”，
  // 末页不带省略号；27 景按 5 景一页即显示 5/27 景…
  if (data?.kind === 'repair_inspection.v1' && Array.isArray(data.items)
      && typeof data.total === 'number') {
    const shown = data.items.length;
    const end = typeof data.cursor === 'number' ? data.cursor + shown
      : typeof data.next_cursor === 'number' ? data.next_cursor : data.total;
    const failed = data.items.filter(row => row?.status === 'failed').length;
    const candidates = data.items.filter(row => row?.status === 'candidates').length;
    return [`${end}/${data.total} 景${data.has_more ? '…' : ''}`,
      candidates ? `${candidates} 景有候选` : '', failed ? `${failed} 景检测失败` : ''].filter(Boolean).join(' · ');
  }
  if (typeof data?.total === 'number') return `已读取 ${data.total} 项`;
  return toolReceiptLabel(step.name);
}

function collectInspectionReports(segment: ActivityStep[], active: boolean) {
  interface InspectionRun {
    key: string;
    pages: ActivityStep[];
    rows: Map<number, unknown>;
    final: boolean;
    data: Record<string, unknown>;
    total: number;
  }
  const current = new Map<string, InspectionRun>();
  const runs: InspectionRun[] = [];
  for (const step of segment) {
    if (step.business !== 'inspection') continue;
    step.business = null;
    const page = toolPayload(step.result)!;
    const args = step.args as { scope?: string; cursor?: number } | null;
    const { total, items } = page;
    if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0 || !Array.isArray(items)) continue;
    const cursor = page.cursor ?? args?.cursor ?? (typeof page.next_cursor === 'number'
      ? page.next_cursor - items.length : total - items.length);
    if (typeof cursor !== 'number' || !Number.isSafeInteger(cursor) || cursor < 0 || cursor + items.length > total) continue;
    const key = JSON.stringify([page.scope ?? args?.scope ?? 'workspace', page.detection_method, page.tone_weight, page.classify_ssim, total]);
    let run = current.get(key);
    if (!run || cursor === 0 && (run.rows.has(0) || run.total === 0)) {
      run = { key, pages: [], rows: new Map(), final: false, data: page, total };
      current.set(key, run);
      runs.push(run);
    }
    run.pages.push(step);
    if (run.final && run.rows.size === total) continue;
    items.forEach((row, index) => run.rows.set(cursor + index, row));
    run.final ||= page.has_more === false && cursor + items.length === total;
  }
  for (const run of runs) {
    const anchor = run.pages[0];
    const complete = run.final && run.rows.size === run.total;
    const progress = `已返回 ${run.rows.size}/${run.total} 景`;
    const failed = [...run.rows.values()].filter(row => record(row)?.status === 'failed').length;
    const { notInspected } = inspectionCoverage(run.data);
    for (const page of run.pages) page.inspectionProgress = [progress, failed && `${failed} 景检测失败`,
      notInspected && `${notInspected} 景未检测`].filter(Boolean).join(' · ');
    if (!complete && active && current.get(run.key) === run) continue;
    anchor.business = 'inspection';
    if (failed || notInspected) anchor.attention = '质检有未完成项';
    anchor.inspection = {
      ...run.data, partial: !complete,
      items: [...run.rows].sort(([a], [b]) => a - b).map(([, row]) => row),
    };
  }
}

function collectionGroup(step: ActivityStep): ActivityGroup | undefined {
  if (step.name !== 'search_scenes') return;
  const data = toolPayload(step.result);
  const trace = step.collection ?? data?.collection_trace as ToolUse['collection'];
  const receipt = step.result?.collectionReceipt;
  if (!trace && !receipt) return;
  const steps: ActivityStep[] = [];
  const add = (id: string, label: string, summary: string, state: ActivityState = 'success') => {
    steps.push({ ...step, key: step.key + ':' + id, label, summary, state, target: undefined,
      attention: undefined, business: null, result: undefined, collection: undefined,
      startedAt: state === 'running' ? step.startedAt : undefined });
  };
  if (trace) {
    const args = record(step.args);
    const busy = step.state === 'running' && !trace.done;
    const status = trace.state;
    const invalid = step.state === 'failed' || status === 'failed';
    const active = busy ? 'running' : invalid ? 'failed' : step.state;
    const applied = trace.filters ?? args;
    const filters = [applied?.satellite, applied?.sensor, trace.product ?? args?.product ?? (args?.scope === 'repair' ? '' : 'PAN'),
      applied?.date_from && '成像自 ' + applied.date_from, applied?.date_to && '成像至 ' + applied.date_to,
      applied?.query, trace.criterion ?? args?.visual_criterion, '目标 ' + trace.target + ' 景'].filter(Boolean);
    add('criteria', '检索条件', filters.join(' · '));
    if (trace.workspace) add('workspace', '核对已有影像', trace.workspace + ' 张关联卡片',
      status === 'deduplicating' ? active : 'success');
    const located = !['searching','deduplicating','locating'].includes(status);
    const feedback = args?.scope === 'repair';
    if (status !== 'deduplicating') add('location', feedback ? '定位修复清单' : '定位生产目录',
      [trace.day, feedback && trace.feedback != null ? trace.feedback + ' 条需求' : ''].filter(Boolean).join(' · '),
      located ? 'success' : active);
    if (located) {
      const scanning = status === 'scanning' || (!trace.visual && busy) || (busy && status === 'missing');
      const scan = [trace.satellites && trace.satellites + ' 个卫星目录', trace.segments && trace.segments + ' 段',
        trace.filtered && '条件排除 ' + trace.filtered + ' 景', trace.incomplete && '文件不完整 ' + trace.incomplete + ' 景',
        '已查 ' + trace.checked + ' 景', busy && trace.satellite].filter(Boolean).join(' · ');
      add('scan', feedback ? '关联需求影像' : '扫描分景目录', scan, scanning ? active : 'success');
      if (trace.excluded) add('exclude', '排除重复或隐藏影像', trace.excluded + ' 景');
      if (trace.visual && trace.checked) {
        const missing = trace.rows.filter(r => r.state === 'missing').length;
        add('thumb', '读取缩略图', '已读 ' + (trace.loaded ?? 0) + ' 景' + (missing ? ' · 缺图 ' + missing + ' 景' : ''),
          status === 'loading_thumbnail' ? active : 'success');
        if (trace.fallback) add('fallback', '切换单图分析', '多图请求未取得有效结果');
        if (trace.batches || trace.loaded || status === 'waiting_model') {
          const pending = trace.rows.filter(r => r.state === 'analyzing').length;
          const uncertain = trace.rows.filter(r => r.state === 'uncertain').length;
          const summary = ['命中 ' + trace.matched + '/' + trace.target, pending && busy && pending + ' 景待判',
            uncertain && uncertain + ' 景待确认', trace.batches && trace.batches + ' 次请求'].filter(Boolean);
          add('vision', status === 'waiting_model' ? '等待视觉模型' : '视觉筛选', summary.join(' · '),
            busy && !scanning && status !== 'loading_thumbnail' ? 'running' : invalid ? 'failed' : 'success');
        }
      }
    }
    if (!busy) {
      const reasons: Record<string,string> = { target_reached:'达到目标', exhausted:'候选已查完',
        paused:'已暂停，可继续找', cancelled:'已停止', budget_reached:'达到候选上限', failed:'筛选失败' };
      const label = invalid ? (status === 'failed' ? '筛选失败' : '检索失败') : reasons[status] ?? (step.state === 'interrupted' ? '检索中断' : '筛选结束');
      const elapsed = trace.elapsed_ms != null ? (trace.elapsed_ms / 1000).toFixed(1) + ' 秒' : '';
      add('result', label, ['命中 ' + trace.matched + ' 景', elapsed, trace.note].filter(Boolean).join(' · '),
        invalid ? 'failed' : step.state);
      if (trace.note || status === 'paused' || status === 'cancelled' || status === 'budget_reached') steps[steps.length - 1].attention = trace.note || label;
    }
  }
  if (receipt) {
    add('cards', !trace ? '更新工作区' : step.result?.collectionUpdating ? '添加至左侧' : '卡片回执', receipt,
      step.result?.collectionUpdating ? 'running' : 'success');
    if (step.result?.collectionFailed) steps[steps.length - 1].attention = receipt;
    if (step.result?.collectionUpdating) steps[steps.length - 1].startedAt = undefined;
  }
  return { key: step.key, steps, collection: trace };
}

export function projectAgentActivity(messages: ChatMsg[], sending: boolean): AgentActivityProjection {
  const steps: ActivityStep[] = [];
  const segments: ActivityStep[][] = [];
  let turn = -1, current: ActivityStep[] = [];
  let legacyOrdinal = 0;
  let byId = new Map<string, ActivityStep>();
  let seenResults = new Set<string>();
  let seenDeclarations = new Set<string>();
  const finishTurn = () => { if (current.length) segments.push(current); current = []; };
  messages.forEach((message, index) => {
    if (message.role === 'user') {
      finishTurn(); turn++; legacyOrdinal = 0; byId = new Map(); seenResults = new Set(); seenDeclarations = new Set(); return;
    }
    if (message.role === 'assistant') {
      (message.toolCalls ?? []).forEach((call, ordinal) => {
        const identity = call.id ? `id:${call.id}` : `legacy:${message.seq ?? index}:${ordinal}`;
        if (seenDeclarations.has(identity)) return;
        seenDeclarations.add(identity);
        const existing = call.id ? byId.get(call.id) : undefined;
        if (existing) { existing.args = call.args; existing.name = call.name; existing.label = toolActionLabel(call.name); return; }
        const stableIdentity = call.id ? identity : `legacy:${legacyOrdinal++}`;
        const step: ActivityStep = {key:`turn:${turn}:${stableIdentity}`,name:call.name,label:toolActionLabel(call.name),
          startedAt:call.startedAt,collection:call.collection,liveInspection:call.inspectionProgress,
          args:call.args,callId:call.id,callIndex:index,state:'interrupted',summary:'',business:null};
        current.push(step); steps.push(step);
        if (call.id) byId.set(call.id,step);
      });
    }
    if (message.role !== 'tool') return;
    const resultIdentity = message.toolCallId ? `id:${message.toolCallId}` : message.seq != null ? `seq:${message.seq}` : '';
    if (resultIdentity && seenResults.has(resultIdentity)) return;
    if (resultIdentity) seenResults.add(resultIdentity);
    let step = message.toolCallId ? byId.get(message.toolCallId) : undefined;
    // A result with a different explicit ID never attaches to another ID.
    if (!step) step = current.find(s => !s.result && s.name === message.toolName && (!message.toolCallId || !s.callId));
    if (!step) {
      const name = message.toolName ?? 'unknown';
      step = {key:`turn:${turn}:result:${resultIdentity || index}`,name,label:toolActionLabel(name),args:null,
        callId:message.toolCallId,callIndex:index,state:'interrupted',summary:'',business:null};
      current.push(step); steps.push(step);
    }
    step.result = message; step.resultIndex = index;
    if (message.toolCallId) byId.set(message.toolCallId,step);
  });
  finishTurn();
  const latestUser = messages.map(m => m.role).lastIndexOf('user');
  const groups = new Map<number, ActivityGroup[]>(), business = new Map<number, ActivityStep[]>();
  const plans = new Map<string, { anchor: ActivityStep; latest: ActivityStep; autoStart: boolean }>();
  for (const step of steps) {
    const outcome = toolOutcome(step.result);
    const code = executionCode(step.result);
    // Only unresolved calls in the active assistant phase are still running.
    const endedAfterCall = messages.slice(step.callIndex + 1).some(m => m.role === 'user' || m.isError
      || m.role === 'assistant' && !!m.content && !m.streaming);
    step.state = code === 'not_executed' ? 'deferred' : code === 'external_unknown' ? 'interrupted'
      : outcome === false ? 'failed' : outcome === true ? 'success'
      : !step.result && sending && step.callIndex > latestUser && !endedAfterCall ? 'running' : 'interrupted';
    if (viewerStep(step)) {
      const action = record(step.args)?.action ?? toolPayload(step.result)?.action;
      if (step.name !== 'production_report') step.label = viewerActions[String(action)] ?? step.label;
      else if (action === 'export') step.label = '生产统计与导出';
      if (outcome === true && (step.name !== 'production_report' || action === 'export')) {
        const state = step.result?.viewerReceipt?.state;
        step.state = state === 'cancelled' ? 'deferred' : state ?? 'interrupted';
      }
    }
    step.attention = resultAttention(step);
    step.business = businessKind(step); step.summary = stepSummary(step);
    step.target = callTarget(step);
    if (step.business === 'plan') {
      const plan = repairPlanData(step.result?.data)!;
      const previous = plans.get(plan.plan_id);
      const sameRevision = typeof plan.version === 'number'
        && repairPlanData(previous?.latest.result?.data)?.version === plan.version;
      const autoStart = step.result?.autoStartRepair === true
        || (step.name === 'read_tool_result' && sameRevision && previous?.autoStart === true);
      plans.set(plan.plan_id, { anchor: previous?.anchor ?? step, latest: step, autoStart });
    }
  }
  for (const segment of segments) {
    collectInspectionReports(segment, sending && segment[0].callIndex > latestUser);
    let pending: ActivityGroup | null = null, anchor = -1;
    const flush = () => { if (pending) groups.set(anchor,[...(groups.get(anchor) ?? []),pending]); pending = null; };
    let previousIndex = -1;
    const repairTurn = isRepairTraceTurn(messages, segment[0].callIndex);
    for (const step of segment) {
      const collection = collectionGroup(step);
      if (collection) {
        flush();
        groups.set(step.callIndex, [...(groups.get(step.callIndex) ?? []), collection]);
        previousIndex = step.callIndex;
        continue;
      }
      const proseBoundary = messages.slice(previousIndex + 1,step.callIndex).some(m => m.role === 'assistant' && !!m.content)
        || previousIndex >= 0 && previousIndex !== step.callIndex && messages[step.callIndex].role === 'assistant' && !!messages[step.callIndex].content;
      const thinkingBoundary = repairTurn && step.callIndex > previousIndex
        && messages.slice(previousIndex + 1, step.callIndex + 1).some(m => !!m.reasoning);
      if (proseBoundary || thinkingBoundary) flush();
      previousIndex = step.callIndex;
      if (!pending) { anchor = step.callIndex; pending = {key:step.key,steps:[],expandedByDefault:repairTurn}; }
      pending.steps.push(step);
      if (step.business) {
        const plan = step.business === 'plan' ? plans.get(repairPlanId(step.result?.data)!) : undefined;
        if (!plan || plan.anchor === step) {
          const at = step.resultIndex!;
          const presented = plan ? { ...plan.latest, key: step.key } : step;
          if (plan?.autoStart && presented.result && !presented.result.autoStartRepair) {
            presented.result = { ...presented.result, autoStartRepair: true };
          }
          business.set(at,[...(business.get(at) ?? []),presented]);
        }
      }
    }
    flush();
  }
  return {steps,groups,business};
}
