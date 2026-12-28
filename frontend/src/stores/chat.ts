import { startActivity, advanceActivity } from '../lib/chatActivity';
/**
 * stores/chat.ts — Agent 聊天（阶段5：SSE 流式 Agent 过程）
 * ------------------------------------------------------------------
 * 会话模型（api-contract.md §3.2）：单会话 + 新建；服务端 store 为事实源。
 * SSE 事件经 reduceChatSse 逐帧归并成展示消息（与 GET messages 投影同一形状，
 * 刷新/切会话可无缝换源）。消息 timeline 复用 role=user/assistant/tool：
 *   工具回合渲染成  user ─ assistant(推理+声明工具) ─ tool(结果) ─ assistant(最终回复)。
 * 流式（2026-10-21）：llm_phase/reasoning/token 归并到队尾那条 streaming assistant；
 * reasoning 只在本回合展示、不落库，token/reasoning 按 50ms 批量 flush。
 * 并发回合由服务端 409 兜底；UI 发送中禁按钮。
 */
import type { CollectionProgress, CollectionRow, CollectionResult } from '../lib/api';
import type { useQcListStore } from './qclist.js';
import { captureViewerContext } from '../lib/viewerContext.js';
import { agentRepairSettings, agentRepairSettingsForAgent, type AgentRepairSettings } from '../lib/agentRepairSettings';
import { defineStore } from 'pinia';
import { computed, ref, onScopeDispose, watch } from 'vue';
import { readTabState, writeTabState } from '../lib/tabState';
import { sessionMessagesUrl } from '../lib/api';
import { loadSrConfig } from '../lib/scene.js';
import {
  apiCreateSession, apiListSessions, apiSessionMessages, apiSessionUsage,
  apiChatSend, apiSubmitTrajectoryFeedback,
  apiDeleteSession, apiSetSessionPinned, apiRenameSession, chatImageUrl, HttpError,
} from '../lib/api.js';
import type {
  ChatImage, ChatPhase, ChatSession, ChatUploadImage, ChatUsage, HistoryMsg,
  HistoryResponse, InspectionProgress, PlatformSseEvent, TrajectoryFeedbackRating,
} from '../lib/api.js';
import { SHOT_MAX_COUNT } from '../lib/chatShot.js';
import type { ChatShot } from '../lib/chatShot.js';
import { isStreamingEnabled } from '../lib/streaming.js';

/** 单条工具声明（wire tool_calls[].function → {name, arguments}）。 */
export interface ToolUse {
  collection?: CollectionProgress & { rows: CollectionRow[]; done?: boolean; note?: string };
  id?: string;
  name: string;
  args: Record<string, unknown>;
  startedAt?: number;
  inspectionProgress?: InspectionProgress;
}

/** 展示消息：SSE 与历史投影的统一形状。seq=null 表示仍在流（未落库）。 */
export interface ChatMsg {
  collectionReceipt?: string;
  viewerReceipt?: {value: string; state: 'running' | 'success' | 'failed' | 'cancelled'};
  collectionUpdating?: boolean;
  collectionFailed?: boolean;
  /** Live Viewer handoff requesting full repair, available before the first tool call. */
  repairTrace?: boolean;
  /** Local launch intent attached only to a fresh prepare_repair response. */
  autoStartRepair?: true;
  toolCallId?: string;
  progress?: ChatPhase[];
  seq: number | null;
  role: 'user' | 'assistant' | 'tool';
  content: string;
  toolCalls?: ToolUse[] | null;   // assistant 声明调用（content 常空）
  toolName?: string | null;        // tool 行：工具名
  ok?: boolean;                    // tool 行：成功/失败
  errorClass?: string;
  detail?: string;                 // tool 行：结果摘要 / 失败原因
  data?: unknown;                  // tool 原始结构化返回（实时 SSE）
  durationMs?: number;
  isError?: boolean;               // 回合级 error（LLM 失败/循环超限）
  images?: ChatImage[] | null;     // user 行：截图附件（已带可用 src，渲染层不再换算）
  /** 本回合的 Qwen 推理内容（reasoning_content）。**不入库**：刷新后不再出现。 */
  reasoning?: string;
  /** 仍在流式接收；false/缺省 = 已定稿（历史投影没有这个字段）。 */
  streaming?: boolean;
  /** 当前模型阶段：推理 / 写回答 / 组织工具调用（仅流式期间有意义）。 */
  phase?: ChatPhase | null;
}

/** 输入区里待发的截图。`dataUrl` 同时当预览源和上传体，发送后即从托盘移除。 */
export interface PendingImage {
  spatial?: import('../lib/spatial').VisualInput;
  id: number;
  dataUrl: string;
  name: string;
}

/* ================= 纯函数（vitest 可测） ================= */

/** 同名工具可连续调用；只按调用 ID 匹配参数，旧记录缺 ID 时不猜。 */
export function toolResultArguments(messages: ChatMsg[], result: ChatMsg): unknown {
  if (!result.toolCallId) return null;
  for (const message of messages) {
    const call = message.toolCalls?.find(tc => tc.id === result.toolCallId);
    if (call) return call.args;
  }
  return null;
}

/** GET messages 一行 → 展示消息（tool 行含 detail，无则显 ok/失败）。 */
export function msgFromHistory(h: HistoryMsg): ChatMsg {
  if (h.role === 'user') {
    const images: ChatImage[] | null = h.images && h.images.length
      ? h.images.map((im) => ({ url: im.url, name: im.name ?? null }))
      : null;
    return { seq: h.seq, role: 'user', content: h.content ?? '', images };
  }
  if (h.role === 'assistant') {
    const tcs = h.tool_calls
      ? h.tool_calls.map((tc) => ({ ...(tc.id ? { id: tc.id } : {}), name: tc.name, args: tc.arguments ?? {} }))
      : null;
    return { seq: h.seq, role: 'assistant', content: h.content ?? '', toolCalls: tcs };
  }
  let data: unknown = h.data;
  if (data === undefined && h.content) {
    try { data = JSON.parse(h.content); } catch { /* legacy summarized tool rows */ }
  }
  return {
    seq: h.seq, role: 'tool', content: '',
    toolName: h.tool_name ?? null, toolCallId: h.tool_call_id, ok: h.ok, errorClass: h.error_class,
    ...(h.duration_ms != null ? {durationMs:h.duration_ms} : {}),
    detail: h.content || (h.ok === true ? '调用成功' : h.ok === false ? '调用失败' : '结果未确认'),
    data,
  };
}

/** 收一条 SSE 事件，归并进展示消息副本（不可变，返回新数组）。
 *
 * 流式事件（llm_phase / reasoning / token）都归并到「队尾那条仍在流的 assistant」；
 * 定稿事件（assistant / turn_done）把它收尾。工具回合仍是
 * user ─ assistant(推理+可选文本+工具声明) ─ tool ─ assistant(最终回复)，
 * 与 GET messages 的投影形状一致。 */
export function reduceChatSse(
  msgs: ChatMsg[], ev: PlatformSseEvent,
): ChatMsg[] {
  switch (ev.type) {
    case 'model_wait':
      return msgs.map(m => !m.toolCalls?.some(c => c.collection && !c.collection.done) ? m : {
        ...m, toolCalls: m.toolCalls.map(c => !c.collection || c.collection.done ? c : {
          ...c, collection: { ...c.collection, state: ev.phase === 'queued' ? 'waiting_model' : 'classifying' },
        }),
      });
    case 'turn_start':
    case 'job_update':
    case 'ping':
      return msgs;                       // 无渲染载体：sending 灯已是状态

    case 'llm_phase': {
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.streaming) {
        if (last.phase === ev.phase) return msgs;
        return [...msgs.slice(0, -1), { ...last, phase: ev.phase, progress: [...new Set([...(last.progress ?? []), ev.phase])] }];
      }
      return [...msgs, {
        seq: null, role: 'assistant', content: '', reasoning: '', toolCalls: null,
        streaming: true, phase: ev.phase, progress: [ev.phase],
      }];
    }

    case 'reasoning': {
      if (!ev.delta) return msgs;
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.streaming) {
        return [...msgs.slice(0, -1), {
          ...last,
          reasoning: (last.reasoning ?? '') + ev.delta,
          phase: last.phase ?? 'thinking',
        }];
      }
      return [...msgs, {
        seq: null, role: 'assistant', content: '', reasoning: ev.delta,
        toolCalls: null, streaming: true, phase: 'thinking',
      }];
    }

    case 'token': {
      if (!ev.delta) return msgs;
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.streaming) {
        return [...msgs.slice(0, -1), {
          ...last, content: last.content + ev.delta, phase: 'answering',
        }];
      }
      return [...msgs, {
        seq: null, role: 'assistant', content: ev.delta, toolCalls: null,
        streaming: true, phase: 'answering',
      }];
    }

    case 'tool_call': {
      if (ev.id && msgs.some(m => m.toolCalls?.some(t => t.id === ev.id))) return msgs;
      const use: ToolUse = { id: ev.id, name: ev.name, args: ev.args, startedAt: Date.now() };
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant') {
        // 同回合连续多次工具声明 → 并入同一个 assistant 气泡
        if (last.toolCalls && last.toolCalls.length) {
          return [...msgs.slice(0, -1), {
            ...last, toolCalls: [...last.toolCalls, use],
          }];
        }
        // 流式已落下推理/正文：这是同一条 assistant 消息的工具声明，
        // 不能再开一个气泡（刷新后 history 里它们本来就是一条）。
        if (last.streaming || last.content || last.reasoning) {
          return [...msgs.slice(0, -1), {
            ...last, toolCalls: [use], streaming: false, phase: null,
          }];
        }
      }
      return [...msgs, {
        seq: null, role: 'assistant', content: '', toolCalls: [use],
        streaming: false, phase: null,
      }];
    }

    case 'tool_progress':
      if (ev.phase === 'collection') {
        return msgs.map(m => !m.toolCalls?.some(c => c.id === ev.id) ? m : {
          ...m, toolCalls: m.toolCalls.map(c => {
            if (c.id !== ev.id) return c;
            const rows = [...(c.collection?.rows ?? [])];
            if (ev.row) {
              const index = rows.findIndex(r => r.scene_id === ev.row?.scene_id);
              if (index < 0) rows.push(ev.row);
              else rows[index] = ev.row;
            }
            return { ...c, collection: { ...ev, rows } };
          }),
        });
      }
      return msgs.map(message => message.toolCalls?.some(call => call.id === ev.id)
        ? { ...message, toolCalls: message.toolCalls.map(call =>
            call.id === ev.id ? { ...call, inspectionProgress: ev } : call) }
        : message);

    case 'tool_result': {
      if (ev.id && msgs.some(m => m.role === 'tool' && m.toolCallId === ev.id)) return msgs;
      if (ev.name === 'search_scenes') {
        const result = ev.data as CollectionResult | null;
        const note = !ev.ok ? ev.error : result?.source === 'production'
          ? result.warning || (result.status === 'paused' ? '已暂停，可继续找' : result.stopped ? '已停止，保留已匹配结果' : result.budget_reached ? '达到候选上限' : '') : '';
        msgs = msgs.map(m => !m.toolCalls?.some(c => c.id === ev.id && c.collection) ? m : {
          ...m, toolCalls: m.toolCalls.map(c => c.id !== ev.id || !c.collection ? c : {
            ...c, collection: { ...c.collection, done: true, note: note || undefined },
          }),
        });
      }
      const ok = Boolean(ev.ok);
      const detail = ok
        ? summarizeData(ev.name, ev.data)
        : (ev.error ?? '调用失败');
      return [...msgs, {
        seq: null, role: 'tool', content: '', toolName: ev.name, toolCallId: ev.id,
        ok, detail, data: ev.data, durationMs: ev.duration_ms ?? undefined, errorClass: ev.error_class,
      }];
    }

    case 'assistant': {
      const content = ev.content ?? '';
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.streaming) {
        // 以服务端最终文本为准（与已拼出的 token 通常逐字相同）
        return [...msgs.slice(0, -1), {
          ...last, content, streaming: false, phase: null,
        }];
      }
      if (!content.trim()) return msgs;
      return [...msgs, {
        seq: null, role: 'assistant', content, streaming: false, phase: null,
      }];
    }

    case 'turn_done': {
      // assistant 文本事件 + turn_done 都带最终回复 → 去重；占位气泡补文
      const content = (ev.content ?? '').trim();
      const last = msgs[msgs.length - 1];
      if (last && last.role === 'assistant' && last.streaming) {
        return [...msgs.slice(0, -1), {
          ...last,
          content: content || last.content,
          streaming: false, phase: null,
        }];
      }
      if (last && last.role === 'assistant') {
        if (last.content === content) return msgs;          // 已就位
        if (!content) return msgs;
      }
      if (!content) return msgs;
      return [...msgs, {
        seq: null, role: 'assistant', content, streaming: false, phase: null,
      }];
    }

    case 'error': {
      // 半截流式消息也要收尾，否则指示灯会一直转
      const last = msgs[msgs.length - 1];
      const base = last && last.role === 'assistant' && last.streaming
        ? [...msgs.slice(0, -1), { ...last, streaming: false, phase: null }]
        : msgs;
      return [...base, {
        seq: null, role: 'assistant', content: '⚠ ' + (ev.error ?? '回合异常中止'),
        isError: true,
      }];
    }

    default:
      return msgs;
  }
}

/** 会话排序：置顶优先，其余按最近活动倒序（与服务端 list_sessions 一致）。 */
export function sortSessions(list: ChatSession[]): ChatSession[] {
  return [...list].sort((a, b) =>
    Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))
    || b.updated_at - a.updated_at);
}

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** 工具结果 → 一行摘要（search_scenes 解包 source/count，其它截断原样）。 */
function summarizeData(name: string, data: unknown): string {
  if (name === 'read_tool_result' && data && typeof data === 'object') {
    const d = data as { path?: string; shown?: number; total?: number; has_more?: boolean };
    if (d.shown === undefined) return `已读取结果 ${d.path || '根对象'} 的值`;
    return `已读取结果 ${d.path || '根对象'}：本页 ${d.shown ?? '?'} 项，共 ${d.total ?? '?'} 项${d.has_more ? '，还有下一页' : ''}`;
  }
  if (name === 'search_scenes' && data && typeof data === 'object') {
    const d = data as { source?: string; count?: number; results?: unknown[] };
    return `已检索 ${d.count ?? (d.results ? d.results.length : '?')} 个场景`;
  }
  const s = (() => {
    try { return JSON.stringify(data) ?? '调用成功'; } catch { return String(data); }
  })();
  return s.length > 90 ? s.slice(0, 90) + '…' : s;
}

/* ================= store ================= */

export const useChatStore = defineStore('chat', () => {
  const sessionKey = 'sr.chat.activeSession';
  const turnKey = 'sr.chat.pendingTurn';
  const sessions = ref<ChatSession[]>([]);
  const sessionId = ref<string | null>(null);
  const messages = ref<ChatMsg[]>([]);
  const sending = ref(false);
  const stopping = ref(false);
  const associationHits = ref<CollectionRow[]>([]);
  watch(sessionId, () => { associationHits.value = []; }, { flush: 'sync' });
  let activeTurn: { sid: string; id: string; controller: AbortController; finished: boolean } | null = null;
  async function stopTurn() {
    const turn = activeTurn;
    if (!turn || stopping.value) return;
    stopping.value = true;
    turn.controller.abort();
    try {
      const url = sessionMessagesUrl(loadSrConfig(), turn.sid) + '/' + turn.id + '/stop';
      for (let i = 0; i < 4 && activeTurn === turn && !turn.finished; i++) {
        const response = await fetch(url, { method: 'POST', signal: AbortSignal.timeout(4000) });
        if (response.ok && (await response.json()).stopped) return;
        await new Promise(resolve => setTimeout(resolve, 250));
      }
      if (!turn.finished) throw new Error();
    } catch {
      if (activeTurn === turn && !turn.finished) {
        stopping.value = false;
        error.value = '未收到服务端停止回执，请重试';
      }
    }
  }
  const recoveries = ref(new Map<string, { requestId: string; checking: boolean; message: string;
    resolved: boolean; waiting?: boolean; running?: boolean }>());
  const recovery = computed(() => sessionId.value ? recoveries.value.get(sessionId.value) : undefined);
  const activity = ref(startActivity());
  const thinkingStatus = ref('');
  const thinkingProfile = ref<'fast' | 'low' | 'balanced' | 'deep'>('fast');
  const agentStatus = ref<'idle' | 'thinking' | 'responding'>('idle');
  /** 流式增量批次号：token/reasoning 批量合并后 +1，供滚动跟随用。 */
  const streamTick = ref(0);
  const error = ref('');
  const loading = ref(false);
  const usage = ref<ChatUsage | null>(null);
  const lastRunId = ref<string | null>(null);
  const feedbackRating = ref<TrajectoryFeedbackRating | null>(null);
  /** 待发截图（≤2）：从查看器加进来的，发送即清。 */
  const pendingImages = ref<PendingImage[]>([]);
  let pendingSeq = 0;
  let agentStatusTimer: ReturnType<typeof setTimeout> | null = null;
  let sessionTimer: ReturnType<typeof setInterval> | null = null;
  let sessionEpoch = 0;
  let refreshSerial = 0;
  let restoring: Promise<void> | undefined;
  let historySerial = 0;
  let recoveryTimer: ReturnType<typeof setTimeout> | undefined;
  watch(sessionId, sid => writeTabState(sessionKey, sid), { flush: 'sync' });
  onScopeDispose(() => {
    if (sessionTimer) clearInterval(sessionTimer);
    clearTimeout(recoveryTimer);
  });

  function storedTurn(sid: string) { return readTabState<string>(`${turnKey}:${sid}`); }
  function clearStoredTurn(sid: string, requestId: string) {
    if (storedTurn(sid) === requestId) writeTabState(`${turnKey}:${sid}`, null);
  }

  function restorePendingTurn(sid: string) {
    const requestId = storedTurn(sid);
    if (typeof requestId !== 'string' || !/^[a-f0-9]{32}$/.test(requestId)) return;
    const existing = recoveries.value.get(sid);
    if (!existing) {
      recoveries.value.set(sid, { requestId, checking: false, resolved: false,
        waiting: true, message: '刷新前的回复待继续查看' });
    } else if (existing.running && !existing.checking) {
      existing.running = false;
      existing.waiting = true;
      existing.message = '上一轮回复待继续查看';
    }
  }

  async function renameSession(sid: string, title: string): Promise<void> {
    try {
      const updated = await apiRenameSession(loadSrConfig(), sid, title);
      sessionEpoch++;
      sessions.value = sessions.value.map(s => s.session_id === sid ? updated : s);
    } catch (e) { error.value = '重命名失败：' + errText(e); }
  }

  function hasSession(): boolean { return sessionId.value !== null; }

  /** 加一张待发截图；已满 → 返回 false（由调用方提示，不静默丢弃）。 */
  function addPendingImage(shot: ChatShot): boolean {
    if (pendingImages.value.length >= SHOT_MAX_COUNT) return false;
    pendingImages.value = [
      ...pendingImages.value,
      { id: ++pendingSeq, dataUrl: shot.dataUrl, name: shot.name, spatial: shot.spatial },
    ];
    return true;
  }

  function removePendingImage(id: number): void {
    pendingImages.value = pendingImages.value.filter((p) => p.id !== id);
  }

  function clearPendingImages(): void {
    pendingImages.value = [];
  }

  async function refreshSessions(): Promise<void> {
    const cfg = loadSrConfig();
    const epoch = sessionEpoch;
    const serial = ++refreshSerial;
    const rows = await apiListSessions(cfg);
    if (epoch === sessionEpoch && serial === refreshSerial) sessions.value = sortSessions(rows);
  }

  const collectionKey = (sid: string, id: string) => 'sr.collection.' + sid + '.' + id;
  function historyMessages(body: HistoryResponse, cfg: ReturnType<typeof loadSrConfig>): ChatMsg[] {
    return body.messages.map((h) => {
      const msg = msgFromHistory(h);
      if (msg.role === 'tool' && msg.toolCallId && ['manage_collection','control_viewer','production_report'].includes(msg.toolName ?? '')) {
        msg.viewerReceipt = readTabState<ChatMsg['viewerReceipt']>('sr.viewer.' + body.session_id + '.' + msg.toolCallId) ?? undefined;
      }
      if (msg.toolName === 'search_scenes' && msg.toolCallId) {
        const saved = readTabState<{value: string; failed: boolean}>(collectionKey(body.session_id, msg.toolCallId));
        msg.collectionReceipt = saved?.value;
        msg.collectionFailed = saved?.failed;
      }
      if (msg.images) {
        msg.images = msg.images.map((im) => ({ ...im, url: chatImageUrl(cfg, im.url) }));
      }
      return msg;
    });
  }

  async function loadHistory(sid: string): Promise<void> {
    const cfg = loadSrConfig();
    const serial = ++historySerial;
    const selected = sessionId.value;
    const current = () => sessionId.value === selected && (!selected || selected === sid)
      && serial === historySerial && !sending.value;
    const body = await apiSessionMessages(cfg, sid);
    if (!current()) return;
    messages.value = historyMessages(body, cfg);
    lastRunId.value = null;
    feedbackRating.value = null;
    error.value = '';
    const aggregate = await apiSessionUsage(cfg, sid).catch(() => null);
    if (current()) usage.value = aggregate;
  }

  function restoreSession(): Promise<void> {
    if (restoring) return restoring;
    if (sessionId.value) return Promise.resolve();
    const sid = readTabState<string>(sessionKey);
    if (typeof sid !== 'string' || !sid) return Promise.resolve();
    sessionId.value = sid;
    restorePendingTurn(sid);
    loading.value = true;
    restoring = loadHistory(sid).catch(e => {
      if (sessionId.value !== sid) return;
      if (e instanceof HttpError && e.status === 404) {
        sessionId.value = null;
        writeTabState(`${turnKey}:${sid}`, null);
      } else error.value = '恢复会话失败：' + errText(e);
    }).finally(() => { loading.value = false; restoring = undefined; });
    return restoring;
  }

  async function reconcileTurn(sid = sessionId.value, attempts = 1): Promise<void> {
    const entry = sid ? recoveries.value.get(sid) : undefined;
    if (!sid || !entry || entry.checking || entry.resolved) return;
    entry.waiting = false;
    entry.checking = true;
    const checking = '正在同步本轮服务端结果';
    entry.message = checking;
    const cfg = loadSrConfig();
    try {
      for (let attempt = 0; attempt < attempts && sessionId.value === sid; attempt++) {
        if (attempt) await new Promise(resolve => setTimeout(resolve, 1500));
        if (sessionId.value !== sid) return;
        try {
          const body = await apiSessionMessages(cfg, sid, entry.requestId, AbortSignal.timeout(3000));
          if (sessionId.value !== sid || recoveries.value.get(sid) !== entry) return;
          const run = body.run;
          entry.running = run?.status === 'running';
          if (run && ['succeeded', 'failed', 'interrupted', 'yielded'].includes(run.status)) {
            ++historySerial;
            const liveResults = new Map(messages.value.filter(m => m.role === 'tool' && m.toolCallId)
              .map(m => [m.toolCallId, m]));
            messages.value = historyMessages(body, cfg).map(m => {
              const live = m.role === 'tool' ? liveResults.get(m.toolCallId) : undefined;
              return live ? { ...m, data: m.data ?? live.data, durationMs: m.durationMs ?? live.durationMs,
                errorClass: m.errorClass ?? live.errorClass } : m;
            });
            entry.resolved = true;
            clearStoredTurn(sid, entry.requestId);
            entry.message = run.status === 'succeeded' ? '已恢复本轮结果，请查看下方回执'
              : run.status === 'yielded' ? '已同步本轮结果，后续状态请查看关联任务'
              : `已同步本轮记录 · ${run.error || '本轮未完成'}`;
            lastRunId.value = run.status === 'succeeded' ? run.run_id : null;
            feedbackRating.value = null;
            return;
          }
          if (entry.running) messages.value = historyMessages(body, cfg);
          entry.message = run?.status === 'running' ? '服务端仍在处理本轮，可继续查询状态'
            : '暂未核对到本轮结果，可再次查询状态';
        } catch {
          entry.message = '暂时无法读取本轮结果，请重新查询状态';
        }
      }
    } finally {
      entry.checking = false;
      if (entry.message === checking) entry.message = '尚未核对本轮结果，可继续查询状态';
      if (entry.running && sessionId.value === sid && !entry.resolved) {
        clearTimeout(recoveryTimer);
        recoveryTimer = setTimeout(() => {
          if (sid === sessionId.value) void reconcileTurn(sid);
        }, 3000);
      }
    }
  }

  /** 首挂载：取最近会话；无则新建一个。 */
  async function init(): Promise<void> {
    if (!sessionTimer) sessionTimer = setInterval(() => { void refreshSessions().catch(() => {}); }, 3000);
    const resumeSession = !sessionId.value && Boolean(readTabState<string>(sessionKey));
    if (resumeSession) await restoreSession();
    loading.value = true;
    error.value = '';
    try {
      await refreshSessions();
      if (sessionId.value) {
        if (!resumeSession && !sending.value && !recovery.value?.checking) await loadHistory(sessionId.value);
        return;
      }
      const first = sessions.value[0];
      if (first) {
        sessionId.value = first.session_id;
        await loadHistory(first.session_id);
      } else {
        await newSession();
      }
    } catch (e) {
      error.value = '加载失败：' + (e instanceof Error ? e.message : String(e));
    } finally {
      loading.value = false;
    }
  }

  async function newSession(): Promise<void> {
    try {
      const cfg = loadSrConfig();
      const sid = await apiCreateSession(cfg);
      const now = Date.now() / 1000;
      sessions.value = sortSessions([
        { session_id: sid, created_at: now, updated_at: now,
          status: 'active', pinned: false },
        ...sessions.value,
      ]);
      sessionId.value = sid;
      messages.value = [];
      usage.value = null;
      lastRunId.value = null;
      feedbackRating.value = null;
      error.value = '';
    } catch (e) {
      error.value = '新建会话失败：' + (e instanceof Error ? e.message : String(e));
    }
  }

  async function selectSession(sid: string): Promise<void> {
    if (sending.value) return;            // 流式回合中不切会话
    // 只有真的换了会话才清待发图：登录后首次进页 / init 复用同一会话时不能误清
    if (sid !== sessionId.value) clearPendingImages();
    sessionId.value = sid;
    restorePendingTurn(sid);
    await loadHistory(sid);
  }

  async function send(content: string, options?: { repairSettings: AgentRepairSettings }): Promise<void> {
    const sid = sessionId.value;
    const text = content.trim();
    if (!sid || (!text && !pendingImages.value.length)) return;
    if (sending.value || recovery.value?.checking || recovery.value?.waiting || recovery.value?.running) {
      error.value = '请先继续查看上一回合'; return;
    }
    const requestId = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    writeTabState(`${turnKey}:${sid}`, requestId);
    recoveries.value.delete(sid);
    error.value = '';
    const controller = new AbortController();
    const turn = { sid, id: requestId, controller, finished: false };
    activeTurn = turn;
    associationHits.value = [];
    const matched = new Map<string, CollectionRow>();
    sending.value = true;
    const requestThinkingProfile = thinkingProfile.value;
    thinkingStatus.value = '';
    if (agentStatusTimer !== null) { clearTimeout(agentStatusTimer); agentStatusTimer = null; }
    agentStatus.value = 'thinking';
    // 发送即取走托盘：失败也不回填，避免重试时同一张图发两遍
    const pending = options ? [] : pendingImages.value;
    const viewerContext = {
      ...captureViewerContext(pending.length),
      ...(options ? { roi: null } : {}),
      agent_repair_settings: agentRepairSettingsForAgent(options?.repairSettings ?? agentRepairSettings.value),
    };
    if (!options) pendingImages.value = [];
    activity.value = startActivity(pending.length > 0, /User source ROI|Source Pixel ROI/.test(text));
    const upload: ChatUploadImage[] = pending.map((p) => ({ data: p.dataUrl, name: p.name, spatial: p.spatial }));
    const optimistic: ChatImage[] = pending.map((p) => ({ url: p.dataUrl, name: p.name }));
    // 乐观上屏用户消息；SSE 事件逐帧归并在其后
    messages.value = [...messages.value, {
      seq: null, role: 'user', content: text,
      ...(options?.repairSettings && !options.repairSettings.inspection_only ? { repairTrace: true } : {}),
      images: optimistic.length ? optimistic : null,
    }];
    try {
      const cfg = loadSrConfig();
      // token/reasoning 每帧都可能到：先攒 50ms 再合并，避免每个 token 都
      // 触发一次 Markdown 全量解析。其它事件到达前先 flush，timeline 顺序不变。
      let work = Promise.resolve();
      let buf: PlatformSseEvent[] = [];
      let timer: ReturnType<typeof setTimeout> | null = null;
      const apply = (ev: PlatformSseEvent): void => {
        if (ev.type === 'session_update') {
          sessionEpoch++;
          sessions.value = sortSessions(sessions.value.map(s => s.session_id === ev.session.session_id
            && s.metadata?.title_source !== 'manual' ? ev.session : s));
        }
        if (ev.type === 'thinking_status') thinkingStatus.value = ev.status === 'unavailable' ? '推理控制不可用（未启用或已降级）' : '参数已发送，模型效果待验收';
        if (ev.type === 'usage') usage.value = ev.aggregate;
        if (ev.type === 'turn_done' && ev.usage) usage.value = ev.usage;
        if (ev.type === 'turn_done' && ev.run_id) {
          lastRunId.value = ev.run_id;
          feedbackRating.value = null;
        }
        // Preserve confirmed hits even when a stop prevents the final tool result.
        if (ev.type === 'tool_progress' && ev.phase === 'collection' && ev.row?.state === 'matched') {
          matched.set(ev.row.scene_id, ev.row);
        }
        if (ev.type === 'tool_result' && ev.name === 'search_scenes' && ev.ok) {
          const result = ev.data as CollectionResult | null;
          if (result?.source === 'production') {
            for (const row of result.results) if (row.state === 'matched') matched.set(row.scene_id, row);
          }
        }
        const previous = messages.value;
        const next = reduceChatSse(previous, ev);
        if (ev.type === 'tool_result' && ev.ok && next.length > previous.length
            && (['manage_collection','control_viewer'].includes(ev.name)
                || (ev.name === 'production_report' && (ev.data as {action?:string})?.action === 'export'))
            && !viewerContext.agent_repair_settings.inspection_only) {
          next[next.length-1].viewerReceipt = {state:'running', value:'等待浏览器执行'};
          work = work.then(async () => {
            let receipt: NonNullable<ChatMsg['viewerReceipt']>;
            try {
              const { applyViewerAction } = await import('./viewerActions');
              receipt = controller.signal.aborted || sessionId.value !== sid || !viewerContext.workspace
                ? {state:'cancelled', value:'操作已停止'}
                : await applyViewerAction(ev.name, ev.data, viewerContext.workspace);
            } catch {
              receipt = {state:'failed', value:'浏览器操作失败'};
            }
            if (ev.id) writeTabState('sr.viewer.' + sid + '.' + ev.id, receipt);
            if (sessionId.value !== sid) return;
            const tool = messages.value.find(m => m.role === 'tool' && m.toolCallId === ev.id);
            if (tool) tool.viewerReceipt = receipt;
          });
        }
        if (ev.type === 'tool_result' && ev.name === 'search_scenes' && ev.ok
            && next.length > previous.length && !controller.signal.aborted && !viewerContext.agent_repair_settings.inspection_only) {
          const result = ev.data as CollectionResult | null;
          if (result?.source === 'production' || result?.source === 'remove_cards') {
            const current = () => sessionId.value === sid && !controller.signal.aborted;
            const receipt = (value: string, updating = false, failed = false) => {
              if (sessionId.value !== sid) return;
              const tool = messages.value.find(m => m.role === 'tool' && m.toolCallId === ev.id);
              if (tool) {
                tool.collectionReceipt = value;
                tool.collectionUpdating = updating;
                tool.collectionFailed = failed;
              }
              if (!updating && ev.id) writeTabState(collectionKey(sid, ev.id), {value, failed});
            };
            if (result.source === 'remove_cards' && viewerContext.workspace?.local_only) {
              next[next.length - 1].collectionFailed = true;
              next[next.length - 1].collectionReceipt = '工作区包含本地卡片，序号可能不一致，未移除';
            } else if ((result.source === 'production' && result.import_cards && result.results.length)
                || (result.source === 'remove_cards' && /移除|删除|删掉|去掉|remove/i.test(text)
                    && !/(不要|别|禁止|无需|不必|不能|不用|不想|勿|do not|don't).{0,12}(移除|删|去掉|remove)/i.test(text))) {
              next[next.length - 1].collectionUpdating = true;
              next[next.length - 1].collectionReceipt = '正在更新左侧影像…';
              work = work.then(async () => {
                const { applyCollection } = await import('./sceneCollection');
                await applyCollection(result, current, receipt, controller.signal);
              })
                .catch(() => receipt('工作区更新失败', false, true));
            }
          }
          const data = ev.data as { scope?: string; import_cards?: boolean; date: string;
            results: Parameters<ReturnType<typeof useQcListStore>['importDaily']>[1] } | null;
          if (data?.scope === 'repair' && data.import_cards && Array.isArray(data.results)) {
            void import('./qclist.js').then(({ useQcListStore }) =>
              useQcListStore().importDaily(data.date, data.results));
          }
        }
        if (ev.type === 'tool_result' && ev.name === 'prepare_repair' && ev.ok
            && next.length > previous.length && !controller.signal.aborted && !viewerContext.agent_repair_settings.confirm_before_start
            && !viewerContext.agent_repair_settings.inspection_only) {
          next[next.length - 1].autoStartRepair = true;
        }
        messages.value = next;
      };
      const flush = (): void => {
        if (timer !== null) { clearTimeout(timer); timer = null; }
        if (!buf.length) return;
        const batch = buf;
        buf = [];
        let next = messages.value;
        for (const ev of batch) next = reduceChatSse(next, ev);
        messages.value = next;
        streamTick.value += 1;
      };
      const onEvent = (ev: PlatformSseEvent): void => {
        const nextActivity = advanceActivity(activity.value, ev);
        if (nextActivity !== activity.value) activity.value = nextActivity;
        if (ev.type === 'token' && ev.delta) agentStatus.value = 'responding';
        if ((ev.type === 'assistant' || ev.type === 'turn_done') && 'content' in ev && ev.content?.trim()) {
          agentStatus.value = 'responding';
        }
        if (ev.type === 'token' || ev.type === 'reasoning') {
          buf.push(ev);
          if (timer === null) timer = setTimeout(flush, 50);
          return;
        }
        flush();
        apply(ev);
      };
      try {
        // 开（默认）就不带 stream 字段，请求体保持老形状；只有关掉时才显式发 false。
        await apiChatSend(cfg, sid, text, onEvent,
                          upload.length ? upload : undefined,
                           isStreamingEnabled() ? undefined : false, viewerContext, requestThinkingProfile, requestId);
        turn.finished = true;
        await work;
        clearStoredTurn(sid, requestId);
      } finally {
        flush();                          // 失败时也别丢掉已到的半截文本
      }
    } catch (e) {
      if (e instanceof HttpError && e.status < 500) {
        clearStoredTurn(sid, requestId);
        error.value = '发送失败：' + e.message;
        messages.value = reduceChatSse(messages.value, { type: 'error', error: '请求未被接收' });
      } else {
        finalizeStreaming();
        activity.value = { ...activity.value, label: '', pending: [], terminal: true };
        recoveries.value.set(sid, { requestId, checking: false, message: '', resolved: false });
        await reconcileTurn(sid, 3);
      }
    } finally {
      finalizeStreaming();                // 没有 turn_done 的异常路径也要熄灯
      activity.value = { ...activity.value, label: '', pending: [], terminal: true };
      if (sessionId.value === sid && !viewerContext.agent_repair_settings.inspection_only && matched.size) {
        associationHits.value = [...matched.values()];
      }
      activeTurn = null;
      stopping.value = false;
      sending.value = false;
      agentStatusTimer = setTimeout(() => {
        agentStatus.value = 'idle';
        agentStatusTimer = null;
      }, 320);
    }
  }

  /** 把所有仍在流式的消息定稿（异常/客户端断流兜底）。 */
  function finalizeStreaming(): void {
    if (!messages.value.some((m) => m.streaming)) return;
    messages.value = messages.value.map((m) =>
      (m.streaming ? { ...m, streaming: false, phase: null } : m));
  }

  async function submitFeedback(rating: TrajectoryFeedbackRating, reason?: string): Promise<void> {
    const sid = sessionId.value;
    const runId = lastRunId.value;
    if (!sid || !runId || feedbackRating.value) return;
    try {
      await apiSubmitTrajectoryFeedback(loadSrConfig(), sid, runId, rating, reason);
      feedbackRating.value = rating;
    } catch (e) {
      error.value = '反馈提交失败：' + (e instanceof Error ? e.message : String(e));
    }
  }

  /** 删除后维持「总有当前会话」：优先切到列表第一个，列表空了就新建。 */
  async function afterDelete(removed: string[]): Promise<void> {
    for (const sid of removed) {
      recoveries.value.delete(sid);
      writeTabState(`${turnKey}:${sid}`, null);
    }
    sessions.value = sessions.value.filter((s) => !removed.includes(s.session_id));
    if (!sessionId.value || !removed.includes(sessionId.value)) return;
    clearPendingImages();                  // 当前会话没了，托盘里的图也没了归处
    const next = sessions.value[0];
    if (next) {
      sessionId.value = next.session_id;
      restorePendingTurn(next.session_id);
      await loadHistory(next.session_id);
      return;
    }
    sessionId.value = null;
    messages.value = [];
    usage.value = null;
    lastRunId.value = null;
    feedbackRating.value = null;
    await newSession();
  }

  async function deleteSession(sid: string): Promise<void> {
    error.value = '';
    try {
      await apiDeleteSession(loadSrConfig(), sid);
      await afterDelete([sid]);
    } catch (e) {
      error.value = '删除会话失败：' + errText(e);
    }
  }

  /** 批量删除：逐个提交，失败的不从列表移除，并汇总提示。 */
  async function deleteSessions(ids: string[]): Promise<void> {
    if (!ids.length) return;
    error.value = '';
    const cfg = loadSrConfig();
    const removed: string[] = [];
    const failures: string[] = [];
    for (const sid of ids) {
      try {
        await apiDeleteSession(cfg, sid);
        removed.push(sid);
      } catch (e) {
        failures.push(errText(e));
      }
    }
    await afterDelete(removed);
    if (failures.length) {
      error.value = `部分会话删除失败（${failures.length}/${ids.length}）：${failures[0]}`;
    }
  }

  async function pinSession(sid: string, pinned: boolean): Promise<void> {
    error.value = '';
    try {
      const updated = await apiSetSessionPinned(loadSrConfig(), sid, pinned);
      sessions.value = sortSessions(sessions.value.map((s) =>
        s.session_id === sid ? { ...s, ...updated } : s));
    } catch (e) {
      error.value = '置顶操作失败：' + errText(e);
    }
  }

  /** 批量置顶：逐个提交，成功的合并回列表，失败汇总提示。 */
  async function pinSessions(ids: string[], pinned: boolean): Promise<void> {
    if (!ids.length) return;
    error.value = '';
    const cfg = loadSrConfig();
    const updatedRows: ChatSession[] = [];
    const failures: string[] = [];
    for (const sid of ids) {
      try {
        updatedRows.push(await apiSetSessionPinned(cfg, sid, pinned));
      } catch (e) {
        failures.push(errText(e));
      }
    }
    const byId = new Map(updatedRows.map((r) => [r.session_id, r]));
    sessions.value = sortSessions(sessions.value.map((s) => {
      const updated = byId.get(s.session_id);
      return updated ? { ...s, ...updated } : s;
    }));
    if (failures.length) {
      error.value = `部分会话置顶失败（${failures.length}/${ids.length}）：${failures[0]}`;
    }
  }

  return {
    sessions, sessionId, messages, sending, stopping, stopTurn, associationHits, agentStatus, streamTick, error, loading,
    activity, usage, lastRunId, feedbackRating, thinkingProfile, thinkingStatus, recovery, reconcileTurn,
    pendingImages, addPendingImage, removePendingImage, clearPendingImages,
    hasSession, init, restoreSession, refreshSessions, loadHistory, newSession, selectSession, send,
    submitFeedback, deleteSession, deleteSessions, pinSession, pinSessions, renameSession,
  };
});
