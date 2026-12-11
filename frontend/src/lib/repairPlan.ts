import type { RepairPlan } from './api';
import type { ChatMsg } from '../stores/chat';

/** Extract the plan object from a tool result's data (live or model-view). */
export function repairPlanData(data: unknown): RepairPlan | null {
  const raw = data as { data?: unknown } | undefined;
  const value = (raw?.data ?? data) as RepairPlan | undefined;
  return value && value.kind === 'repair_plan.v1' && value.plan_id ? value : null;
}

export function repairPlanId(data: unknown): string | null {
  return repairPlanData(data)?.plan_id ?? null;
}

export const isCompactRepairTool = (name?: string | null) => name === 'prepare_repair' || name === 'read_tool_result';
export function compactRepairTools(message: ChatMsg, messages: ChatMsg[] = [], index = -1) {
  const later = messages.slice(index + 1);
  const nextUser = later.findIndex(row => row.role === 'user');
  const rest = nextUser < 0 ? later : later.slice(0, nextUser);
  return (message.toolCalls ?? []).filter((tool, i, all) => isCompactRepairTool(tool.name)
    && !all.slice(i + 1).some(other => other.name === tool.name)
    && !rest.some(row => row.toolCalls?.some(other => other.name === tool.name)));
}
/** Scope narrative folding to a turn with a real structured plan, never parse prose. */
export function hasRepairPlanInTurn(messages: readonly ChatMsg[], index: number): boolean {
  let start = index, end = index + 1;
  while (start > 0 && messages[start - 1].role !== 'user') start--;
  while (end < messages.length && messages[end].role !== 'user') end++;
  return messages.slice(start, end).some(m => m.role === 'tool' && !!repairPlanId(m.data));
}

const repairTraceTools = new Set(['prepare_repair', 'start_repair', 'query_batch_repair']);

export function isRepairTraceTurn(messages: readonly ChatMsg[], index: number): boolean {
  let start = index, end = index + 1;
  while (start > 0 && messages[start].role !== 'user') start--;
  while (end < messages.length && messages[end].role !== 'user') end++;
  return messages.slice(start, end).some(message => {
    if (message.role === 'user') return !!message.repairTrace;
    if (message.role === 'assistant') return message.toolCalls?.some(call => repairTraceTools.has(call.name));
    if (message.role !== 'tool') return false;
    const result = message.data as { kind?: string; data?: { kind?: string } } | undefined;
    return repairTraceTools.has(message.toolName ?? '') || !!repairPlanId(result)
      || (result?.data ?? result)?.kind === 'repair_start_receipt.v1';
  });
}

/** Plan states whose explanation carries information the card does not show. */
const UNFOLDED_PLAN_STATUSES = new Set(['BLOCKED', 'EXPIRED', 'SUPERSEDED', 'SKIPPED']);

/** Latest structured plan status in the same user turn; prose is never parsed. */
function turnPlanStatus(messages: readonly ChatMsg[], index: number): string | null {
  let start = index, end = index + 1;
  while (start > 0 && messages[start - 1].role !== 'user') start--;
  while (end < messages.length && messages[end].role !== 'user') end++;
  let status: string | null = null;
  for (const message of messages.slice(start, end)) {
    if (message.role !== 'tool') continue;
    const plan = repairPlanData(message.data);
    if (plan?.status) status = plan.status;
  }
  return status;
}

export function isRepairPlanCommentary(messages: ChatMsg[], index: number): boolean {
  const message = messages[index];
  if (!message || message.role !== 'assistant' || message.isError) return false;
  const planning = message.toolCalls?.some(call => call.name === 'prepare_repair')
    || /^\s*(?:[*#]+\s*)?(?:自动)?修复计划(?:已就绪|已准备|已生成|准备就绪)/.test(message.content ?? '');
  if (!planning || !hasRepairPlanInTurn(messages, index)) return false;
  // A blocked / expired / superseded / skipped plan needs its explanation in
  // the transcript: the card alone cannot say why there is no way forward.
  return !UNFOLDED_PLAN_STATUSES.has(turnPlanStatus(messages, index) ?? '');
}
