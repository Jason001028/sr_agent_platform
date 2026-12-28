import { previewResponseBlob } from './previewPlan';
import { withRequestDeadline } from './signals';
/**
 * api.ts — 阶段5 平台 REST/SSE 客户端（纯函数 + fetch 封装）
 * ------------------------------------------------------------------
 * 契约基准：docs/planning/api-contract.md。
 * 纯函数可单测（SSE 帧切分/解析、状态映射）；fetch 封装读 loadSrConfig()
 * 的运行期 apiBase（默认同源 nginx 反代；e2e/异源注入 window.__SR_CFG__）。
 * 聊天走 POST + fetch ReadableStream 手工切 SSE（EventSource 只支持 GET）。
 */
import {
  loadSrConfig, joinBase, sceneResolveUrl, scenePreviewUrl, sceneImageUrl,
  dropPreviewUrl, isBakedPreviewUrl, previewDivLabel, previewNeedsBake,
  rasterPreviewWins, sceneClearPreviewUrl, sceneSiblingsUrl,
  sceneHideUrl, sceneRestoreHiddenUrl,
  previewCacheKey, isDiskArrayUrl,
} from './scene.js';
import type { SceneRow, SrConfig, RasterPreview } from './scene.js';
import { createBlobCache } from './blobCache.js';
import type { BlobCacheStats } from './blobCache.js';
import {
  automaticPreviewDiv, DEFAULT_PREVIEW_DIV, getPreviewTrueMaxEdge, isPreviewMaxEdgeSynced,
} from './previewLevel.js';
import type { ClearResponse } from './scene.js';
import type { ViewerContextSnapshot } from './agentContext.js';
import type { DiffRequest, DiffResult } from './diffLocate.js';

export { loadSrConfig } from './scene.js';

/* ---------------- 类型（对齐 api-contract.md） ---------------- */
export interface GoalClarification {
  clarification_id: string;
  goal_id: string;
  question: string;
  options: { id: string; label: string }[];
  recommended_option: string | null;
  allow_free_text: boolean;
  status: 'PENDING' | 'ANSWERED' | 'CANCELLED';
  answer: { selected_option_id: string | null; answer_text: string } | null;
}

export interface DurableGoal {
  goal_id: string;
  session_id: string | null;
  status: string;
  phase?: string | null;
  title?: string;
  kind?: 'chat' | 'batch' | string;
  execution_owner?: string;
  version: number;
  checkpoint?: Record<string, unknown>;
  updated_at?: number;
  clarifications?: GoalClarification[];
}

/* ---------------- PR F: Batch Snapshot / events / control ---------------- */

/** One progress track from `batch_snapshot.v1`.
 *  `applicable=false` → denominator is 0 (「不适用」).
 *  `known=false` → detection is still running; a 0 numerator means
 *  「暂无需修复项·统计中」, never a settled 0%. */
export interface BatchProgressTrack {
  done: number;
  total: number;
  applicable: boolean;
  known: boolean;
}

export interface BatchCounts {
  total: number;
  eligible: number;
  detected: number;
  detection_pending: number;
  needs_repair: number;
  submitted: number;
  verified: number;
  verified_demo: number;
  verified_production: number;
  verified_other: number;
  converged: number;
  no_issue: number;
  failed: number;
  blocked: number;
  excluded: number;
  skipped_runtime: number;
  cancelled: number;
  capacity_skipped: number;
  unknown_jobs: number;
  detecting: number;
  submitting: number;
  waiting_sr: number;
  verifying: number;
  in_flight_sr: number;
}

export interface BatchItemSummary {
  item_id: string;
  ordinal: number;
  name: string;
  status: string;
  item_version: number;
  attempt: number;
  updated_at: number | null;
  scene_ref?: unknown;
  image_path?: string | null;
  has_mask: boolean;
  overlay_ready: boolean;
  candidate_count: number;
  job_id: number | null;
  sr_status?: string | null;
  error?: string | null;
}

export interface BatchJobSummary {
  item_id: string;
  ordinal: number;
  name: string;
  status: string;
  item_version: number;
  attempt: number;
  job_id: number | null;
  sr_status?: string | null;
  task_status?: string | null;
  unknown: boolean;
  submitted_at?: number | null;
  updated_at?: number | null;
  error?: string | null;
  image_path?: string | null;
  has_mask?: boolean;
  overlay_ready?: boolean;
  verification_ok?: boolean | null;
}

export interface BatchSnapshotGoal {
  pipeline?: string;
  goal_id: string;
  session_id: string | null;
  title: string;
  kind: string;
  status: string;
  phase: string | null;
  mode: 'demo' | 'production' | string;
  version: number;
  control_revision: number;
  monitoring_done: boolean;
  monitor_state: string | null;
  last_seq: number;
  created_at: number;
  updated_at: number;
  finished_at: number | null;
  batch_control: Record<string, unknown>;
}

export interface BatchTodo {
  phase?: string | null;
  inspection?: { candidate_count: number } | null;
  todo_id: string;
  item_id: string;
  ordinal: number;
  name: string;
  status: string;
  job_id?: number | string | null;
  error?: string | null;
  effect_review?: {
    status: string;
    evidence_gap?: string;
    regions?: {
      region_id: string;
      bbox?: number[];
      conclusion?: string;
      findings?: string[];
      radiometry?: { median_bias_dn: number };
      evidence_gap?: string;
      metrics?: Record<string, { before: number; after: number; delta: number }>;
      gradient_p98?: { before: number; after: number; delta: number };
    }[];
  } | null;
}

export interface BatchSnapshot {
  todos?: BatchTodo[];
  quality?: { waiting_scenes: number; rejected_scenes: number; items: {review_id:string;item_id:string;item_version:number;status:string}[] };
  contract_version: string;
  goal: BatchSnapshotGoal;
  counts: BatchCounts;
  progress: {
    detection: BatchProgressTrack;
    submission: BatchProgressTrack;
    verification: BatchProgressTrack;
  };
  producer: {
    current: BatchItemSummary | null;
    detecting_count: number;
    preparing_count: number;
    prepared_count: number;
  };
  active_jobs: BatchJobSummary[];
  /** Active first, then attention, then the recent completion tail. */
  recent_jobs?: BatchJobSummary[];
  report: { available: boolean; updated_at: number | null; repair_quality?: boolean };
  server_time: number;
}

/** A persisted Goal event.  Pagination keys come from the server:
 *  `next_after` for catch-up, `next_before` for history. */
export interface BatchEvent {
  goal_id: string;
  seq: number;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: number;
  run_id?: string | null;
  step_id?: string | null;
  step_ordinal?: number | null;
  step_name?: string | null;
}

export interface BatchEventPage {
  goal_id: string;
  events: BatchEvent[];
  last_seq: number;
  next_after: number | null;
  has_more: boolean;
  next_before: number | null;
  has_earlier: boolean;
}

export type BatchControlAction = 'pause' | 'resume' | 'cancel';

export interface BatchControlResult {
  goal: DurableGoal;
  changed: boolean;
  control_revision: number;
  monitoring_done: boolean;
}

export async function apiSessionGoals(cfg: SrConfig, sid: string, signal?: AbortSignal): Promise<DurableGoal[]> {
  const r = await http(apiUrl(cfg, `/api/goals?session_id=${encodeURIComponent(sid)}&limit=500&include_clarifications=true`), { signal });
  return await r.json();
}

export async function apiGoalClarifications(cfg: SrConfig, goal: string, signal?: AbortSignal): Promise<GoalClarification[]> {
  const r = await http(apiUrl(cfg, `/api/goals/${encodeURIComponent(goal)}/clarifications`), { signal });
  return await r.json();
}

/* ---------------- PR F: batch endpoints ---------------- */

export const batchSnapshotUrl = (cfg: SrConfig, goalId: string): string =>
  apiUrl(cfg, `/api/goals/${encodeURIComponent(goalId)}/batch-snapshot`);
export interface RepairBlockerOwner {
  plan_id?: string | null;
  session_title?: string | null;
  goal_id: string | null;
  session_id: string;
  title: string;
  status: string;
}
export function apiRepairBlockers(sceneId: string, goalId?: string) {
  return timedJson<RepairBlockerOwner[]>(apiUrl(loadSrConfig(), '/api/repairs/scene-blockers'), {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ scene_id: sceneId, goal_id: goalId }),
  });
}
export const batchEventsUrl = (cfg: SrConfig, goalId: string): string =>
  apiUrl(cfg, `/api/goals/${encodeURIComponent(goalId)}/events`);
export const batchReportUrl = (cfg: SrConfig, goalId: string): string =>
  apiUrl(cfg, `/api/goals/${encodeURIComponent(goalId)}/batch-report`);
export async function apiRepairQualityReport(cfg: SrConfig, goalId: string, signal: AbortSignal) {
  const report = await timedJson<{
    kind: 'repair_quality';
    totals: Record<'total' | 'qualified' | 'manual' | 'processing', number> & { no_repair?: number };
    items: { scene_thumbnail?: string; images?: Partial<Record<'pan' | 'nosr', string>> }[];
  }>(batchReportUrl(cfg, goalId), { signal });
  for (const row of report.items) {
    if (row.scene_thumbnail) row.scene_thumbnail = apiUrl(cfg, row.scene_thumbnail);
    for (const role of ['pan', 'nosr'] as const) {
      const url = row.images?.[role];
      if (row.images && url) row.images[role] = apiUrl(cfg, url);
    }
  }
  return report;
}
export const batchControlUrl = (cfg: SrConfig, goalId: string,
  action: BatchControlAction): string =>
  apiUrl(cfg, `/api/goals/${encodeURIComponent(goalId)}/${action}`);
export const goalEventsStreamUrl = (cfg: SrConfig, goalId: string,
  after: number): string =>
  apiUrl(cfg, `/api/goals/${encodeURIComponent(goalId)}/events/stream?after=${after}`);

/** Batch Goals only (server filters by kind before LIMIT). */
export async function apiBatchGoals(cfg: SrConfig, limit = 20, sessionId?: string | null): Promise<DurableGoal[]> {
  const session = sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : '';
  return timedJson(apiUrl(cfg, `/api/goals?kind=batch&limit=${Math.max(1, limit)}${session}`));
}

export async function apiBatchSnapshot(
  cfg: SrConfig, goalId: string, signal?: AbortSignal,
): Promise<BatchSnapshot> {
  const r = await http(batchSnapshotUrl(cfg, goalId), { signal });
  return await r.json() as BatchSnapshot;
}

export async function apiBatchEvents(
  cfg: SrConfig, goalId: string,
  opts: { after?: number; before?: number; limit?: number; signal?: AbortSignal } = {},
): Promise<BatchEventPage> {
  const q = new URLSearchParams();
  if (opts.after != null) q.set('after', String(opts.after));
  if (opts.before != null) q.set('before', String(opts.before));
  q.set('limit', String(opts.limit ?? 20));
  const r = await http(`${batchEventsUrl(cfg, goalId)}?${q.toString()}`,
    { signal: opts.signal });
  return await r.json() as BatchEventPage;
}

/** Full report through the controlled endpoint; the client never builds a
 *  server filesystem path. */
export async function apiBatchReport(cfg: SrConfig, goalId: string): Promise<unknown> {
  const r = await http(batchReportUrl(cfg, goalId));
  return await r.json();
}

/** Pause/resume/cancel with the independent control revision.
 *  A 409 (`stale_revision`) means the caller must re-read the snapshot. */
export async function apiBatchControl(
  cfg: SrConfig, goalId: string, action: BatchControlAction,
  expectedVersion: number,
): Promise<BatchControlResult> {
  const r = await http(batchControlUrl(cfg, goalId, action), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ expected_version: expectedVersion }),
  });
  return await r.json() as BatchControlResult;
}

/** Subscribe to the persisted Goal SSE stream.  `after` is the client's
 *  consumed cursor, never a snapshot watermark it has not replayed. */
export function subscribeGoalEvents(
  cfg: SrConfig, goalId: string, after: number,
  onEvent: (event: BatchEvent) => void,
  onError?: (err: Error) => void,
  onOpen?: () => void,
  onClose?: (err: Error | null) => void,
): () => void {
  const ctrl = new AbortController();
  void (async () => {
    try {
      const r = await fetch(goalEventsStreamUrl(cfg, goalId, after),
        { signal: ctrl.signal });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      if (onOpen) onOpen();
      await readSseJsonStream(r.body, (value) => {
        if (value && typeof value === 'object'
            && typeof (value as BatchEvent).seq === 'number') {
          onEvent(value as BatchEvent);
        }
      });
      if (onClose) onClose(null);
    } catch (e) {
      if ((e as Error).name === 'AbortError') return;
      if (onError) onError(e as Error);
      if (onClose) onClose(e as Error);
    }
  })();
  return () => ctrl.abort();
}

export async function apiRespondClarification(cfg: SrConfig, item: GoalClarification,
  answer: { selected_option_id?: string; answer_text?: string; idempotency_key: string }): Promise<{ goal: DurableGoal; clarification: GoalClarification }> {
  const r = await http(apiUrl(cfg, `/api/goals/${encodeURIComponent(item.goal_id)}/clarifications/${encodeURIComponent(item.clarification_id)}/respond`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(answer),
  });
  return await r.json();
}

export type QueueState =
  | 'SUBMITTING' | 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'UNKNOWN';

export interface ChatSession {
  metadata?: { title?: string; title_source?: string; title_status?: string };
  session_id: string;
  created_at: number;
  updated_at: number;
  status: string;
  /** 置顶（服务端持久化；老后端无此字段时按未置顶处理）。 */
  pinned?: boolean;
}

export interface TokenUsageEvent {
  usage_id?: number;
  session_id?: string;
  turn: number;
  call_index: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  source: 'provider' | 'estimate' | string;
  created_at?: number;
}

export interface ChatUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  calls: number;
  source: 'provider' | 'estimate' | 'unavailable' | string;
  events: TokenUsageEvent[];
}

export interface ManagedMachine {
  machine_id: string;
  name: string;
  status: string;
  metadata: Record<string, unknown>;
  last_seen: number | null;
  created_at: number;
  updated_at: number;
}

export interface MachineDirectory {
  current_machine_id: string;
  machines: ManagedMachine[];
}

export type PluginDesiredState = 'enabled' | 'disabled' | 'uninstalled';
export type PluginActualState = PluginDesiredState | 'unknown';

export interface ManagedPlugin {
  plugin_id: string;
  name: string;
  version: string;
  description: string;
  entrypoint: string;
  machine_id: string;
  desired_state: PluginDesiredState;
  actual_state: PluginActualState;
  last_error: string | null;
  updated_at: number | null;
}

export interface PluginOperation {
  operation_id: number;
  machine_id: string;
  plugin_id: string;
  action: 'install' | 'enable' | 'disable' | 'uninstall';
  target_state: PluginDesiredState;
  status: 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED';
  version: string | null;
  error: string | null;
  created_at: number;
  updated_at: number;
  finished_at: number | null;
}

/** 已落库的一张聊天截图（相对 URL；`name` 是原文件名）。 */
export interface ChatImage {
  url: string;
  name?: string | null;
}

/** 上传用的一张截图：`data` 是 data URL（后端也接受裸 base64）。 */
export interface ChatUploadImage {
  spatial?: import('./spatial').VisualInput;
  data: string;
  name: string;
}

/** GET /api/chat/sessions/{id}/messages 单条投影（role ∈ user/assistant/tool）。 */
export interface HistoryMsg {
  data?: unknown;
  seq: number;
  role: 'user' | 'assistant' | 'tool';
  content?: string | null;
  /** 只有带截图的 user 消息才有；纯文字老消息不出现该字段。 */
  images?: ChatImage[] | null;
  tool_calls?: { id?: string; name: string; arguments: Record<string, unknown> }[] | null;
  tool_name?: string | null;
  tool_call_id?: string;
  duration_ms?: number;
  ok?: boolean;
  error_class?: string;
}

export interface HistoryResponse {
  session_id: string;
  status: string;
  messages: HistoryMsg[];
  run?: { run_id: string; status: string; error: string | null } | null;
}

/** 聊天 SSE 事件（§3.2 schema；字段即事件字段，逐一对齐）。 */
export type ChatPhase = 'thinking' | 'answering' | 'tool_call';
export type InspectionProgress =
  | { phase: 'resolving_inspection'; method?: string }
  | { phase: 'detecting_scene'; position: number; total: number; scene: string; method?: string };

export type CollectionRow = {
  scene_id: string; name: string; thumbnail_url?: string; reason?: string;
  landcover?: string;
  state: 'loading' | 'analyzing' | 'matched' | 'rejected' | 'missing' | 'uncertain';
};
export type CollectionProgress = {
  phase: 'collection'; state: string; token: string; row?: CollectionRow;
  checked: number; matched: number; target: number;
  filters?: { satellite?: string; sensor?: string; date_from?: string; date_to?: string; query?: string }; product?: string;
  resume_id?: string; discovered?: number; remaining?: number; judged?: number;
  missing?: number; filtered?: number; incomplete?: number; budget?: number; criterion?: string;
  day?: string; workspace?: number; satellites?: number; satellite?: string; segments?: number; feedback?: number;
  excluded?: number; visual?: boolean; loaded?: number; batches?: number; fallback?: boolean;
  elapsed_ms?: number;
};
export type CollectionResult =
  | { source: 'production'; results: CollectionRow[]; import_cards: boolean; criterion: string;
      warning?: string; status?: string; stopped?: boolean; budget_reached?: boolean }
  | { source: 'remove_cards'; scene_ids: string[] };

export type ChatSseEvent =
  | { type: 'session_update'; session: ChatSession }
  | { type: 'turn_start'; run_id: string; session_id: string }
  | { type: 'thinking_status'; profile: string; status: string; rejections: string[] }
  | { type: 'llm_phase'; phase: ChatPhase; name?: string }
  | { type: 'model_wait'; phase: 'queued' | 'response' }
  | { type: 'reasoning'; delta: string }
  | { type: 'token'; delta: string }
  | { type: 'tool_call'; id?: string; name: string; args: Record<string, unknown> }
  | ({ type: 'tool_progress'; id: string } & (InspectionProgress | CollectionProgress))
  | { type: 'tool_result'; id?: string; name: string; ok: boolean; data: unknown; error: string | null; error_class?: string; duration_ms?: number | null }
  | { type: 'assistant'; content: string }
  | { type: 'usage'; usage: TokenUsageEvent; aggregate: ChatUsage }
  | { type: 'turn_done'; content: string; error: string | null; usage?: ChatUsage; run_id?: string }
  | { type: 'error'; error: string };

/** 队列 SSE 事件（§3.3 job_update）。
    `updated_at` / `started_at` / `finished_at` = 后端这次写回 sr_tasks 的值，
    与 GET /api/queue 同名字段同源（耗时 = finished_at − started_at）。都是可选：
    老后端不发，写库失败时也不发 —— 缺省时前端保留本地快照。 */
export interface JobUpdateEvent {
  type: 'job_update';
  sc_reminder?: boolean;
  task_id: number;
  job_id: number;
  state: string;
  prev_state: string | null;
  ok: boolean;
  error: string | null;
  updated_at?: number;
  started_at?: number | null;
  finished_at?: number | null;
}

/** 队列 SSE 事件（§4.x preview_update）：**服务端主动生成产物预览**的结局。
    刻意与 job_update 分开 —— 那是「作业状态变了」，这是「预览生成好了」，两者无关
    （作业 COMPLETED 了预览也可能因为沙箱/产物缺失/目录不可写而没生成）。收到它只需
    改这一行的预览字段，不必重取整行。 */
export interface PreviewUpdateEvent {
  type: 'preview_update';
  task_id: number;
  /** null = 从没生成过；running 是认领后的中间态（只在重取时可能看到）。 */
  state: 'running' | 'done' | 'skipped' | 'failed' | null;
  note: string | null;
}

export type PlatformSseEvent =
  | { type: 'sr_elapsed'; task_id: number; job_id: number; seconds: number }
  | ChatSseEvent | JobUpdateEvent | PreviewUpdateEvent | { type: 'ping' };

/** 队列任务（GET /api/queue 行；params 已按契约投影子集）。 */
export interface QueueTask {
  sr_elapsed_seconds?: number | null;
  task_id: number;
  fingerprint: string;
  session_id: string | null;
  job_id: number | null;
  state: QueueState | string;
  failure_reason?: string | null;
  params: {
    lq_path: string;
    mask_path: string | null;
    sr_scale: number;
    suffix: string;
    gpu: number;
    cloud_limit: number;
    delete_ori: boolean;
    normalize_uint16?: boolean;
    model?: string;
    grid_align: boolean;
  };
  config_xml: string | null;
  batch_script: string | null;
  log_dir: string | null;
  /** 行的时间戳：created_at = 这一行**第一次**提交的时刻（同一指纹重交复用同一行，
   *  它不会刷新），updated_at = 最后一次写回。队列排序与「创建时间」列用它们。 */
  created_at: number;
  updated_at: number;
  /** **本次运行**的时间窗：首次被观测到 RUNNING → 终态落库。耗时列的唯一来源
   *  （不派生自 created_at —— 那是行的生日，复用行会退化成行龄）。NULL = 没观测到
   *  开始（整段运行期间后端不在）或升级前建的老行 → 界面显示「—」。 */
  started_at: number | null;
  finished_at: number | null;
  /** **产物预览的服务端主动生成**进度（与 state 无关）：null = 没生成过，running = 正在生成，
   *  done = 盘上已有当前档位的产物预览，skipped / failed 见 preview_note 里那句说明。
   *  作业跑完不一定生成成功 —— 沙箱私有副本、产物缺失（云限额跳过的作业是合法 COMPLETED
   *  但没有产物）、场景目录不可写都会如实记为 skipped。 */
  preview_state?: 'running' | 'done' | 'skipped' | 'failed' | 'cleared' | null;
  /** 主动生成结局的说明，形如 `<slug>: …`（slug 固定为 sandbox / product_missing /
   *  unwritable / source_changed / no_suffix / failed / cleared）。
   *
   *  `cleared` 那一条是**人工**结局：场景库的「清除缓存」把盘上那份删掉后标上它，
   *  让这一行不再被主动生成认领 —— 不标的话几秒后文件就被重新生成。 */
  preview_note?: string | null;
}

/** POST /api/queue 请求体（run_sr 参数，lq_path 必填）。 */
export interface QueueSubmitBody {
  scene_id?: string;
  lq_path: string;
  mask_path?: string | null;
  sr_scale?: number;
  /** 输出文件名后缀。省略或留空 → 后端读 SR 团队配置文件里的 <Suffix>
   *  （services/run_sr.py::default_suffix，如 260318），前端不预填、也猜不到。 */
  suffix?: string;
  gpu?: number;
  cloud_limit?: number;
  delete_ori?: boolean;
  grid_align?: boolean;
  normalize_uint16?: boolean;
  model?: string;
  options_yml?: string | null;
}

export interface QueueSubmitResult {
  task_id: number;
  job_id: number | null;
  status: string;
  state: string;
  previous_state?: string;
  previous_exit_code?: string;
  previous_job_id?: number;
  config_xml: string | null;
  log_dir: string | null;
  /** 无沙箱就地跑（本地执行器恒如此）：结果按 <输入名>_<suffix>.tif 落进场景目录，
   *  输入 tif 不改名也不删除；同名旧输出先被改名为 <同名>_NOSR.tif 再覆盖。 */
  in_place?: boolean;
  /** 上一条的人话版本，提交成功后原样展示给操作者。 */
  notice?: string;
}

/* 注：掩码仍是「目录里已有的 <输入名>_mask.tif」，提交时只带 lq_path、由后端
   推导（services/scene_search.derived_mask_path）。apiBakeMask 是**手工场景**的
   补充出口：盘阵上那 90% 本来没有掩码的场景，画完直接写进服务端场景目录，
   之后提交就走同一条推导。两条路写出去的必须是同一个文件名（后端同源保证）。 */

/** POST /api/scenes/resolve 响应（打开盘阵任意合法场景目录）。 */
export interface SceneResolveResult {
  source: 'manual';
  discovery?: string;
  row: SceneRow;
  resolved: {
    /** 场景目录（盘阵 POSIX） */
    dir: string;
    /** 输入影像绝对路径（提交 SR 时 lq_path 指向的就是它的父目录） */
    input: string;
    input_name: string;
    /** 平台推导的掩码路径：与提交侧去找的那份逐字节相同。
     *  无伴随件的 .tif 且父目录不是场景目录时为 null（那种情况没有可提交的场景）。 */
    mask_path: string | null;
    mask_exists: boolean;
    /** 服务账号对该目录有写权限（meta.xml 回写 / Debug 日志 / 掩码 / 预览缓存） */
    writable: boolean;
    /** 这个目录能不能提交 SR。目录形态恒为 true；**粘单个 .tif 时可能为 false**
     *  —— 随手贴的一张图不该拿到提交入口，否则 SR 在盘阵上根本跑不起来。
     *  `row.lq_path` 与它同源同真假（场景库入口直接读的是 row.lq_path）。
     *  **拖进来的中间产物（`kind != 'input'`）也是 false**：那一类的 `row.lq_path`
     *  被服务端置空，前端别指望能提交（见 kind）。 */
    sr_capable: boolean;
    /** 仅预览源（`SR_PREVIEW_ROOTS`）：只读预览，换档位走 `/preview`。 */
    preview_only?: boolean;
    read_only?: boolean;
    viewer_role?: SceneTiffFile['viewerRole'];
    /** 拖进来的这份影像属于场景里的哪个环节（2026-09-21 起中间产物也能关联）。
     *  `'input'` = 本体（显示件 / 输入影像，可修复可提交）；`'product'` = 本次
     *  SR 产物；`'nosr'` = 上一次的产物；`'mask'` = 掩码。**只有 kind='input' 才是可修复对象** ——
     *  掩码与 SR 建在本体影像的网格上，产物的尺寸是它的倍数。 */
    kind: import('./stage').StageKind;
    /** 本轮超分产物的 suffix（从**文件名本身**切出来的那一段，不是查任务库来的）。
     *  kind='input' 时是空串。标签与提示用。 */
    suffix: string;
  };
}

/** POST /api/masks 响应（画好的掩码写进服务端场景目录）。 */
export interface MaskBakeResult {
  mask_path: string;
  mask_txt: string;
  lq_path: string;
  /** 预填到提交表单的草稿（suffix 已按 SR 团队配置取默认值，不为空） */
  task_draft: QueueSubmitBody & { lq_path: string; mask_path: string };
}

/* ---------------- URL 拼接 ---------------- */
export const apiUrl = (cfg: SrConfig, path: string): string =>
  joinBase(cfg.apiBase, path);

export const sessionsUrl = (cfg: SrConfig): string => apiUrl(cfg, '/api/chat/sessions');
export const sessionMessagesUrl = (cfg: SrConfig, sid: string): string =>
  apiUrl(cfg, `/api/chat/sessions/${encodeURIComponent(sid)}/messages`);
export const queueUrl = (cfg: SrConfig): string => apiUrl(cfg, '/api/queue');
export const queueEventsUrl = (cfg: SrConfig): string => apiUrl(cfg, '/api/queue/events');
export const diffAnalyzeUrl = (cfg: SrConfig): string => apiUrl(cfg, '/api/diff/analyze');

/** 智能差异定位（只读）。请求体见 `lib/diffLocate.ts::DiffRequest`。 */
export async function apiStructuredCorruption(
  cfg: SrConfig, body: import('./structuredCorruption').CorruptionRequest, signal?: AbortSignal,
): Promise<import('./structuredCorruption').CorruptionResponse> {
  const response = await http(diffAnalyzeUrl(cfg), {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body), signal,
  });
  return response.json();
}

export async function apiStructuredResult(cfg: SrConfig, id: string, signal?: AbortSignal): Promise<import('./structuredCorruption').CorruptionResponse> {
  const response = await http(apiUrl(cfg, `/api/diff/structured/${encodeURIComponent(id)}`), { signal });
  return response.json();
}

export async function cancelStructuredCorruption(cfg: SrConfig, id: string): Promise<void> {
  await http(apiUrl(cfg, `/api/diff/structured/${encodeURIComponent(id)}`), { method: 'DELETE' });
}

export async function apiDiffAnalyze(cfg: SrConfig, body: DiffRequest, signal?: AbortSignal): Promise<DiffResult> {
  const r = await http(diffAnalyzeUrl(cfg), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });
  return (await r.json()) as DiffResult;
}

/** 聊天截图 → `<img src>` 用的地址。
 *
 *  历史消息里存的是平台相对 URL（`/api/chat/...`），要按 `cfg.apiBase` 补前缀；
 *  刚上屏的乐观消息是本地 data URL，原样用。绝对 URL 也原样（可能是另一台机器）。 */
export function chatImageUrl(cfg: SrConfig, url: string): string {
  if (!url) return '';
  if (/^(?:data|blob|https?):/i.test(url)) return url;
  return apiUrl(cfg, url);
}

/* ---------------- SSE 帧切分 / 解析（纯函数） ---------------- */
/** 切一段 SSE 文本成完整帧的 data 行；残片（无收尾空行）留在 rest。 */
export function stepSse(buf: string): { frames: string[]; rest: string } {
  const frames: string[] = [];
  let rest = buf;
  for (;;) {
    const end = rest.indexOf('\n\n');
    if (end < 0) break;
    const block = rest.slice(0, end);
    rest = rest.slice(end + 2);
    const data = block
      .split('\n')
      .map((l) => (l.startsWith('data:') ? l.slice(5).trimStart() : ''))
      .filter((l) => l !== '')
      .join('\n');
    if (data) frames.push(data);
  }
  return { frames, rest };
}

/** 解析整段 SSE（每帧一行 JSON）成事件；无法解析的帧丢弃。 */
export function parseSseEvents(text: string): PlatformSseEvent[] {
  const { frames } = stepSse(text);
  const events: PlatformSseEvent[] = [];
  for (const data of frames) {
    try {
      const ev = JSON.parse(data) as PlatformSseEvent;
      if (ev && typeof ev.type === 'string') events.push(ev);
    } catch {
      /* 跳过非 JSON 帧（心跳注释/空行等） */
    }
  }
  return events;
}

/** 读一个 fetch Response body（ReadableStream），按 SSE 帧边界回调。 */
export async function readSseStream(
  body: ReadableStream<Uint8Array> | null,
  onEvent: (e: PlatformSseEvent) => void,
): Promise<void> {
  if (!body) return;
  const reader = body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const { frames, rest } = stepSse(buf);
    buf = rest;
    for (const data of frames) {
      try {
        const ev = JSON.parse(data) as PlatformSseEvent;
        if (ev && typeof ev.type === 'string') onEvent(ev);
      } catch {
        /* 忽略坏帧 */
      }
    }
  }
  buf += dec.decode();
  const { frames } = stepSse(buf);
  for (const data of frames) {
    try {
      const ev = JSON.parse(data) as PlatformSseEvent;
      if (ev && typeof ev.type === 'string') onEvent(ev);
    } catch {
      /* ignore */
    }
  }
}

/** Like `readSseStream`, but for streams whose frames are bare JSON objects
 *  without a `type` discriminator (Goal events).  A frame that is not JSON is
 *  ignored, not fatal. */
export async function readSseJsonStream(
  body: ReadableStream<Uint8Array> | null,
  onEvent: (value: unknown) => void,
): Promise<void> {
  if (!body) return;
  const reader = body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  const deliver = (frames: string[]) => {
    for (const data of frames) {
      try { onEvent(JSON.parse(data)); } catch { /* ignore bad frame */ }
    }
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const { frames, rest } = stepSse(buf);
    buf = rest;
    deliver(frames);
  }
  buf += dec.decode();
  deliver(stepSse(buf).frames);
}

/* ---------------- fetch 封装（读运行期 apiBase） ---------------- */

/** HTTP 层的失败，**带状态码**。`message` 仍是给人看的那份文案（JSON 错误体里
 *  后端给的 detail 优先；非 JSON 体 —— nginx 直出的静态文件就是这种 —— 退回裸的
 *  `HTTP <status>`），`status` 留给调用方按码分派（见 isSceneGone）。
 *
 *  `url` 与 `jsonBody` 是**给分派用的**：同一个 404，打的是 `/disk-array/…` 还是
 *  `/api/…`、响应是不是后端给的 JSON，能得出的结论完全相反（见下面两个判据）。
 *
 *  `apiChatSend` 也用该类型区分 HTTP 拒绝与接收结果时断流。 */
export class HttpError extends Error {
  readonly status: number;
  /** 请求的 URL（原样，含查询串）。 */
  readonly url: string;
  /** 错误体是不是 JSON。后端 HTTPException 一律是（`{"detail": …}`），
   *  nginx 的静态/错误页不是。 */
  readonly jsonBody: boolean;
  /** Parsed `detail` when it is an object (batch control 409 carries
   *  `{reason, control_revision}`).  String details stay in `message`. */
  readonly detail?: unknown;
  constructor(status: number, message: string, url = '', jsonBody = false,
    detail?: unknown) {
    super(message);
    this.name = 'HttpError';
    this.status = status;
    this.url = url;
    this.jsonBody = jsonBody;
    this.detail = detail;
  }
}

/** 这次失败是不是「盘阵上已经没有这个文件」——**静态链**上撞的 404。
 *
 *  两个条件缺一不可，2026-09-24 起第二条是新增的：
 *
 *  1. **404**。刻意不认 422：那是「源还在、但生成不出预览」（档位非法 / 不是单波段 /
 *     条带读失败 / 文件过小…），把它也说成「已自动清除」就是拿一个猜的原因盖住真实
 *     故障，用户会照着一个假的结论去等它自己好。
 *  2. **打的是 nginx 直出的 `/disk-array/…`**（`isDiskArrayUrl`）。只有这条链上的
 *     404 才是「这棵树里没有这个文件」——由 nginx 在 root/alias 下真找过。`/api/…`
 *     上的 404 是别人给的答复（后端对解不到授权根之内的 id 回 404，路径不对也会），
 *     它说明不了盘上的文件在不在。
 *
 *  第二条件是 09-23「老景打不开」那次事故的直接产物：当时 nginx 在 `location /api/`
 *  下套了一个只有 `add_header` 的嵌套 location，`/preview` 被当静态文件在 root 下找，
 *  回的是 nginx 自己的 404 HTML —— 只看状态码就把**能打开的场景**标成了「盘阵上已没有
 *  这个文件」。见 deploy/nginx.conf 与 isProxyMiss。 */
export function isSceneGone(e: unknown): boolean {
  return e instanceof HttpError && e.status === 404 && isDiskArrayUrl(e.url);
}

/** 这次失败是不是「打后端的请求拿到了非 JSON 的响应」——请求多半**没走到后端**。
 *
 *  能落到这一支的：nginx 反代没配好（`location /api/` 下的嵌套 location 漏了
 *  `proxy_pass`、`alias`/`root` 指错）、上游没起、中间还有一层不认识 `/api` 的东西。
 *  共同点是状态码来自别人，**说明不了盘上的情况** —— 所以既不当「文件没了」（它可能
 *  好好地在盘上，只是后端没收到这次请求），也不当普通错误悄悄放过：调用方该把这件事
 *  如实说出来，否则用户看到的就是一个没有解释的 `HTTP 404`。
 *
 *  `!/disk-array/` 那条排除是必须的：静态链上的 404 也非 JSON，但那是**正常结局**
 *  （文件真不在），归 isSceneGone 管。 */
export function isProxyMiss(e: unknown): boolean {
  return e instanceof HttpError && !e.jsonBody && !isDiskArrayUrl(e.url);
}

export async function experimentRequest<T>(job: string, body?: object): Promise<T> {
  const path = job ? '/' + encodeURIComponent(job) + (body ? '/cancel' : '') : '';
  const url = apiUrl(loadSrConfig(), '/api/sr-experiments' + path);
  const control = new AbortController();
  const timer = window.setTimeout(() => control.abort(), body ? 30000 : 12000);
  try {
    const response = await http(url, body ? {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      signal: control.signal,
    } : { signal: control.signal });
    return await response.json();
  } catch (e) {
    if (control.signal.aborted) throw new Error(body ? '请求超时，执行结果未确认，请核实后再操作' : '进度查询超时');
    throw e;
  } finally { window.clearTimeout(timer); }
}

async function http(url: string, init?: RequestInit): Promise<Response> {
  const resp = await fetch(url, init);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    let jsonBody = false;
    let raw: unknown;
    try {
      const body = (await resp.json()) as { detail?: unknown };
      jsonBody = true;
      raw = body.detail;
      if (typeof body.detail === 'string') detail = body.detail;
      else if (body.detail && typeof body.detail === 'object'
               && typeof (body.detail as { message?: unknown }).message === 'string') {
        detail = (body.detail as { message: string }).message;
      }
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new HttpError(resp.status, detail, url, jsonBody, raw);
  }
  return resp;
}

async function timedJson<T>(url: string, init?: RequestInit): Promise<T> {
  return withRequestDeadline(10_000, async signal => {
    const response = await http(url, { ...init, signal });
    return await response.json() as T;
  }, init?.signal ?? undefined);
}

export async function apiCreateSession(cfg: SrConfig): Promise<string> {
  const r = await http(sessionsUrl(cfg), { method: 'POST' });
  return ((await r.json()) as { session_id: string }).session_id;
}

export async function apiListSessions(cfg: SrConfig): Promise<ChatSession[]> {
  const r = await http(sessionsUrl(cfg));
  return ((await r.json()) as { sessions: ChatSession[] }).sessions;
}

/** 置顶/取消置顶，返回更新后的会话行。 */
export async function apiSetSessionPinned(
  cfg: SrConfig, sid: string, pinned: boolean,
): Promise<ChatSession> {
  const r = await http(apiUrl(cfg,
    `/api/chat/sessions/${encodeURIComponent(sid)}`), {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ pinned }),
  });
  return (await r.json()) as ChatSession;
}

export async function apiRenameSession(cfg: SrConfig, sid: string, title: string): Promise<ChatSession> {
  const r = await http(apiUrl(cfg, `/api/chat/sessions/${encodeURIComponent(sid)}`), {
    method: 'PATCH', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ title }),
  });
  return await r.json() as ChatSession;
}

/** 删除会话（消息/用量/轨迹由服务端一并删除）。 */
export async function apiDeleteSession(cfg: SrConfig, sid: string): Promise<void> {
  await http(apiUrl(cfg,
    `/api/chat/sessions/${encodeURIComponent(sid)}`), { method: 'DELETE' });
}

export async function apiListMachines(
  cfg: SrConfig, developerMode = false,
): Promise<MachineDirectory> {
  // The header is a UI capability hint; production deployments should pair it
  // with authenticated developer role checks on the server.
  const url = apiUrl(cfg, '/api/machines');
  const response = await http(url, {
    headers: developerMode ? { 'X-Developer-Mode': '1' } : undefined,
  });
  return (await response.json()) as MachineDirectory;
}

export async function apiListPlugins(
  cfg: SrConfig, machineId: string, developerMode = false,
): Promise<ManagedPlugin[]> {
  const url = apiUrl(cfg, `/api/plugins?machine_id=${encodeURIComponent(machineId)}`);
  const r = await http(url, {
    headers: developerMode ? { 'X-Developer-Mode': '1' } : undefined,
  });
  return ((await r.json()) as { plugins: ManagedPlugin[] }).plugins;
}

export async function apiPluginAction(
  cfg: SrConfig, machineId: string, pluginId: string,
  action: PluginOperation['action'], developerMode = false,
): Promise<PluginOperation> {
  const url = apiUrl(cfg,
    `/api/machines/${encodeURIComponent(machineId)}/plugins/`
    + `${encodeURIComponent(pluginId)}/actions`);
  const r = await http(url, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      ...(developerMode ? { 'X-Developer-Mode': '1' } : {}),
    },
    body: JSON.stringify({ action }),
  });
  return (await r.json()) as PluginOperation;
}

export async function apiListPluginOperations(
  cfg: SrConfig, machineId?: string,
): Promise<PluginOperation[]> {
  const suffix = machineId ? `?machine_id=${encodeURIComponent(machineId)}` : '';
  const r = await http(apiUrl(cfg, `/api/plugin-operations${suffix}`));
  return ((await r.json()) as { operations: PluginOperation[] }).operations;
}

export async function apiSessionMessages(
  cfg: SrConfig, sid: string, requestId?: string, signal?: AbortSignal,
): Promise<HistoryResponse> {
  const url = sessionMessagesUrl(cfg, sid);
  const r = await http(requestId ? `${url}?request_id=${encodeURIComponent(requestId)}` : url, { signal });
  return (await r.json()) as HistoryResponse;
}

export async function apiSessionUsage(
  cfg: SrConfig, sid: string,
): Promise<ChatUsage> {
  const r = await http(apiUrl(cfg,
    `/api/chat/sessions/${encodeURIComponent(sid)}/usage`));
  return ((await r.json()) as { usage: ChatUsage }).usage;
}

export type TrajectoryFeedbackRating = 'positive' | 'negative';

export async function apiSubmitTrajectoryFeedback(
  cfg: SrConfig, sid: string, runId: string,
  rating: TrajectoryFeedbackRating, reason?: string,
): Promise<{ feedback_id: number; run_id: string; rating: TrajectoryFeedbackRating }> {
  const r = await http(apiUrl(cfg,
    `/api/chat/sessions/${encodeURIComponent(sid)}/trajectory-feedback`), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ run_id: runId, rating, ...(reason ? { reason } : {}) }),
  });
  return (await r.json()) as { feedback_id: number; run_id: string; rating: TrajectoryFeedbackRating };
}

/** 发一条消息：POST 即流，SSE 逐事件回调；Promise 在流结束（turn_done/error）时完成。
 *  `images` 非空时随消息一起发（≤2 张，§3.2.1）。`stream` 只在调用方明确要改
 *  默认值时出现（服务端 SR_LLM_STREAM 是总开关，请求只能再关、不能强开）。 */
export async function apiChatSend(
  cfg: SrConfig, sid: string, content: string,
  onEvent: (e: PlatformSseEvent) => void,
  images?: ChatUploadImage[],
  stream?: boolean,
  viewerContext?: unknown,
  thinkingProfile?: 'fast' | 'low' | 'balanced' | 'deep',
  requestId?: string,
): Promise<void> {
  const body: Record<string, unknown> = { content };
  if (images && images.length) body.images = images;
  if (stream !== undefined) body.stream = stream;
  if (viewerContext !== undefined) body.viewer_context = viewerContext;
  if (thinkingProfile !== undefined) body.thinking_profile = thinkingProfile;
  if (requestId !== undefined) body.request_id = requestId;
  const r = await fetch(sessionMessagesUrl(cfg, sid), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    let detail = `HTTP ${r.status}`;
    try {
      const body = (await r.json()) as { detail?: string };
      if (body.detail) detail = body.detail;
    } catch {
      /* ignore */
    }
    throw new HttpError(r.status, detail);
  }
  let terminal = false;
  await readSseStream(r.body, event => {
    terminal ||= event.type === 'turn_done' || event.type === 'error';
    onEvent(event);
  });
  if (!terminal) throw new Error('聊天连接在回合结束前关闭');
}

export async function apiListQueue(cfg: SrConfig): Promise<{ tasks: QueueTask[]; server_now?: number }> {
  return timedJson(queueUrl(cfg), { cache: 'no-store' });
}

export async function apiQueueTimingReport(cfg: SrConfig, taskId: number, jobId: number): Promise<Blob> {
  const r = await http(apiUrl(cfg, `/api/queue/${taskId}/timing-report?job_id=${jobId}`));
  return r.blob();
}

export async function apiSubmitQueue(
  cfg: SrConfig, body: QueueSubmitBody,
): Promise<QueueSubmitResult> {
  const r = await http(queueUrl(cfg), {
    method: 'POST',
    signal: AbortSignal.timeout(30_000),
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return (await r.json()) as QueueSubmitResult;
}

export async function apiCancelQueue(
  cfg: SrConfig, taskId: number,
): Promise<{ task_id: number; cancelled: boolean; state: string }> {
  const r = await http(apiUrl(cfg, `/api/queue/${taskId}/cancel`), {
    method: 'POST',
  });
  return (await r.json()) as { task_id: number; cancelled: boolean; state: string };
}

/** 订阅队列 SSE：连接后在 onEvent 收到 job_update。返回断开函数。 */
/** 订阅队列 SSE。
 *
 *  `onOpen` 在响应头到手（HTTP 200，流还没读）时回调一次 —— 这是**唯一**能确认
 *  「连上了」的时刻：后端这条流没有心跳帧（`api/platform.queue_events` 只转发
 *  broadcast 的 job_update，忙时可能几分钟一个字都没有），所以「最近没报错」推不出
 *  「还连着」。应用级常驻订阅靠它把 `connected` 置真、把重连退避重置。
 *
 *  `onClose` 在**流结束时**回调：正常读完（对端关连接）给 `null`，异常给那个 Error
 *  （`onError` 之后）。**主动 abort 两个都不给** —— 那是调用方自己关的，回调回去只会
 *  让它把自己关掉的连接当成掉线、反复重连。返回的退订函数就是这次 abort。 */
export function subscribeQueueEvents(
  cfg: SrConfig,
  onEvent: (e: PlatformSseEvent) => void,
  onError?: (err: Error) => void,
  onOpen?: () => void,
  onClose?: (err: Error | null) => void,
): () => void {
  const ctrl = new AbortController();
  void (async () => {
    try {
      const r = await fetch(queueEventsUrl(cfg), { signal: ctrl.signal });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      if (onOpen) onOpen();
      await readSseStream(r.body, onEvent);
      if (onClose) onClose(null);
    } catch (e) {
      if ((e as Error).name === 'AbortError') return;
      if (onError) onError(e as Error);
      if (onClose) onClose(e as Error);
    }
  })();
  return () => ctrl.abort();
}

/* ---------------- 预览 JPG 的本地 blob 缓存（2026-09-20 新增） ----------------

   同一张图来回切（对比模式）不该每次都走一遍网络与读盘：磁盘上那份服务端早就生成好
   了，前端再取就是纯重复。缓存的是**压缩 blob** 而不是解码后的位图 —— 理由见
   lib/blobCache.ts 的文件头（一句话：rec 的像素本来就常驻，位图缓存只会翻倍）。

   按字节封顶，不按条数：÷2 档一张通常几 MB～几十 MB，128MB 约合十来张；条数在大图上
   完全不代表内存。超上限的条目由 LRU 淘汰，超过上限的单条干脆不进。 */
export const PREVIEW_BLOB_CACHE_MAX = 128 * 1024 * 1024;

/** 「缓存内容变了」的订阅者（见 `watchPreviewCache`）。 */
const previewCacheWatchers = new Set<() => void>();
export const previewBlobs = createBlobCache(PREVIEW_BLOB_CACHE_MAX, () => {
  for (const cb of previewCacheWatchers) cb();
});

/** 订阅本地预览缓存的内容变化，返回退订函数。
 *
 *  **为什么需要**：设置浮层那一行「本地预览缓存 N 项 / X MB」如果只在打开浮层时读
 *  一次快照，那么**改它的人就在同一个浮层里**（预取开关）也看不到变化 —— 用户点开
 *  开关、盯着紧挨着的那行数字，数字永远停在打开时的值（多半是 0），只能得出「预取
 *  没生效」。所以那一行必须是实时的；缓存自己通知，而不是让浮层去轮询或把 stats
 *  挂成响应式（后者会给每次取图都加一次渲染，这个只在一进一出时各响一次）。 */
export function watchPreviewCache(cb: () => void): () => void {
  previewCacheWatchers.add(cb);
  return () => { previewCacheWatchers.delete(cb); };
}

/** 缓存占用（设置浮层里那一行「本地预览缓存 N 项 / X MB」）。 */
export function previewCacheStats(): BlobCacheStats {
  return previewBlobs.stats();
}

/** 清空（设置浮层的「清空」按钮）。 */
export function clearPreviewCache(): void {
  previewBlobs.clear();
}

/** 丢弃并重建缓存。**只给单测用**：模块级单例会在用例之间串味。 */
export function resetPreviewCache(): void {
  previewBlobs.clear();
}

/** 丢掉这些场景在本地的预览字节（场景库「清除缓存」的另一半）。
 *
 *  **不丢会怎样**：服务端文件没了，但 `fetchSceneJpg` 命中本地那份就直接返回旧
 *  字节 —— 同一会话里再打开既不重新生成预览也不显示新图，用户只会看到「清了没用」。
 *  用户选的是「清服务端预览 JPG」，这里不是多清一层，而是让那件事真的成立。
 *
 *  一个场景可能有多档 / 栅格两份条目，键都以 `${id}|` 开头（见 previewCacheKey），
 *  所以按前缀丢。返回丢掉的条数（调用方一般不看，单测看）。 */
export function forgetScenePreviewBlobs(ids: string[]): number {
  let n = 0;
  for (const id of ids) {
    if (id) n += previewBlobs.deletePrefix(`${id}|`);
  }
  return n;
}

/** 清除服务端预览缓存并**同时**丢掉本地对应的那份。
 *
 *  两件事必须一起做，所以包在一个函数里：调用方（scenes store）只调这一个。 */
export async function apiClearScenePreviews(
  cfg: SrConfig, ids: string[],
): Promise<ClearResponse> {
  const r = await http(sceneClearPreviewUrl(cfg), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ids }),
  });
  const body = (await r.json()) as ClearResponse;
  // 丢在**请求成功之后**：请求失败（网络 / 400）时盘上什么都没变，本地这份还是
  // 有效的，先丢等于浪费一次缓存（下次还得重新生成预览几十秒）。
  forgetScenePreviewBlobs(ids);
  return body;
}

/** 平台级设置：服务端持久化，所有客户端机器共用一份（不是 localStorage 本机偏好）。 */
export interface RepairCompensationSettings {
  repair_brightness_dn: number;
  repair_sharpness_pct: number;
  repair_contrast_pct: number;
}
export type RepairCompensationKey = keyof RepairCompensationSettings;
export type RepairCompensationBounds = Partial<Record<RepairCompensationKey, { min: number; max: number }>>;
export interface PlatformSettings extends RepairCompensationSettings { preview_max_edge: number }
export interface PlatformSettingsResponse {
  settings: PlatformSettings;
  options: { preview_max_edge: number[] } & RepairCompensationBounds;
}

export async function apiGetSettings(cfg: SrConfig): Promise<PlatformSettingsResponse> {
  const r = await http(joinBase(cfg.apiBase, '/api/settings'));
  return (await r.json()) as PlatformSettingsResponse;
}

/** 只提交要改的项；返回写入后的全量设置。 */
export async function apiSaveSettings(
  cfg: SrConfig, patch: Partial<PlatformSettings>,
): Promise<PlatformSettingsResponse> {
  const r = await http(joinBase(cfg.apiBase, '/api/settings'), {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return (await r.json()) as PlatformSettingsResponse;
}

/** 只把场景加入服务端隐藏集合（不删盘上任何文件）。
 *
 *  隐藏按**场景目录**记：同一目录的 `<目录名>.tif` 与 `PAN.tif` 一起隐藏。集合由
 *  后端持久化，`/api/scenes`、`/api/scene-library` 与 Agent 的 `search_scenes`
 *  共用，所以刷新页面、换浏览器都不会把它们找回来。 */
export async function apiHideScenes(
  cfg: SrConfig, ids: string[],
): Promise<{ hidden: number; hidden_total: number; hidden_ids: string[];
            skipped: { id: string; reason: string }[] }> {
  const r = await http(sceneHideUrl(cfg), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ids }),
  });
  return (await r.json()) as { hidden: number; hidden_total: number;
    hidden_ids: string[]; skipped: { id: string; reason: string }[] };
}

/** 恢复服务端隐藏集合：省略 `keys` = 全部恢复。 */
export async function apiRestoreHidden(
  cfg: SrConfig, keys?: string[],
): Promise<{ restored: number; hidden_total: number }> {
  const r = await http(sceneRestoreHiddenUrl(cfg), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(keys ? { keys } : {}),
  });
  return (await r.json()) as { restored: number; hidden_total: number };
}

/** 存进缓存并原样返回（三处 return 都走它，免得漏存或存了不返）。 */
function cacheBlob(key: string, blob: Blob): Blob {
  previewBlobs.set(key, blob);
  return blob;
}

/** 预览 JPEG 规则签名的要点（见后端 `preview_jpg.rule_stamp`）。
 *  `max` 是生成时的真分辨率长边上限；升级前的老戳没有这一段。 */
interface PreviewStamp { div: number; src: string | null; max: number | null }

/** 老戳（没有 `;max=`）生成时的固定长边上限。平台默认值已调高，不能用
 *  `PREVIEW_TRUE_MAX_EDGE` 代替这个历史值。 */
const LEGACY_STAMP_MAX_EDGE = 16384;

/** 从 JPEG 的 COM 段里读出预览规则签名（只看文件头，不解码像素）。
 *
 *  返回 `null` = 不是 JPEG；`false` = 是 JPEG 但没有可解析的本平台规则签名。
 *
 *  静态 URL 由 nginx 直出，`?div=N` 只决定浏览器缓存键，**不约束盘上文件内容**：
 *  另一客户端可能在两次请求之间换了档位（或同名不同源撞进了同一落点）。取到
 *  字节后必须复核，缓存键说的档位 / 源才与实际字节一致。 */
async function jpegPreviewStamp(blob: Blob): Promise<PreviewStamp | false | null> {
  let buf: Uint8Array;
  try {
    // 只看文件头：预览的 COM 段由本平台写在 SOI / APP0 之后，64 KiB 足够。
    // 缩略图路径也要复核签名，整份读进来白白多一份几 MB 的瞬时副本。
    buf = new Uint8Array(await blob.slice(0, 65536).arrayBuffer());
  } catch {
    return null;
  }
  if (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8) return null;
  let i = 2;
  while (i + 4 <= buf.length) {
    if (buf[i] !== 0xff) { i++; continue; }
    const marker = buf[i + 1];
    if (marker === 0xff) { i++; continue; }                    // 填充字节
    if (marker === 0xd8 || marker === 0x01
        || (marker >= 0xd0 && marker <= 0xd7)) { i += 2; continue; }
    if (marker === 0xda || marker === 0xd9) break;             // SOS / EOI
    const len = (buf[i + 2] << 8) | buf[i + 3];
    if (len < 2 || i + 2 + len > buf.length) break;
    if (marker === 0xfe) {                                     // COM
      const text = new TextDecoder().decode(buf.subarray(i + 4, i + 2 + len));
      const m = /^srprev:[^:]+:div(\d+)\+equal:q(\d+)(?:;max=(\d+))?(?:;src=([0-9a-f]+-\d+-\d+))?$/
        .exec(text.trim());
      if (!m) return false;
      return { div: Number(m[1]), src: m[4] ?? null, max: m[3] ? Number(m[3]) : null };
    }
    i += 2 + len;
  }
  return false;
}

/** 静态落点取到的字节是否**确实**是「请求档位、请求源」的那张预览。
 *
 *  * 不是 JPEG（正常链路不会发生；真发生时下游解码自会报错）→ 放行；
 *  * JPEG 但没有本平台规则签名（旧缓存 / 别人的同名文件）→ 不认；
 *  * 档位对不上，或行上给了源身份而戳里的对不上 → 不认；
 *  * 生成时的长边上限与当前平台设置对不上 → 不认。nginx 静态链有 `max-age=3600`，
 *    在设置里改完上限后，同一 `?div=` 的 URL 可能还是旧口径的那张；这里不放行，
 *    下游会退回 `/preview`（`no-store`）让服务端按新上限重生成。
 *    老戳没有 `max`：它生成于上限固定 16384 的版本，只有当前上限仍是 16384 时
 *    才可信。本页还没同步过服务端设置（`isPreviewMaxEdgeSynced()` 为假）时不做
 *    这条判断：同一后端的别处可能已把上限调低，用未同步的默认值去判只会把有效
 *    缩略图全判废。 */
async function blobMatchesPreview(
  blob: Blob, div: number, srcRev?: string | null,
): Promise<boolean> {
  const stamp = await jpegPreviewStamp(blob);
  if (stamp === null) return true;
  if (!stamp) return false;
  if (stamp.div !== div) return false;
  if (isPreviewMaxEdgeSynced()) {
    if (stamp.max == null) {
      // 老戳生成于上限固定 16384 的版本，与当前默认值无关。
      if (getPreviewTrueMaxEdge() !== LEGACY_STAMP_MAX_EDGE) return false;
    } else if (stamp.max !== getPreviewTrueMaxEdge()) return false;
  }
  return !srcRev || stamp.src === srcRev;
}

/** Result thumbnails reuse ready JPEGs only; never trigger TIFF preview baking. */
export async function fetchExistingSceneJpg(cfg: SrConfig, row: SceneRow): Promise<Blob | null> {
  const div = row.previewDiv ?? DEFAULT_PREVIEW_DIV;
  const key = previewCacheKey(row, div);
  const cached = previewBlobs.get(key);
  if (cached) return cached;
  if (!row.hasPreview || !row.jpgUrl) return null;
  // An old preview with no known scale must not masquerade as the viewer's
  // current-scale cache entry, which would suppress a later required rebake.
  const readyKey = isBakedPreviewUrl(row.jpgUrl) && row.previewDiv == null
    ? `${row.id}|thumbnail|${row.jpgUrl}` : key;
  const ready = previewBlobs.get(readyKey);
  if (ready) return ready;
  const response = await http(sceneImageUrl(cfg, row.jpgUrl, div));
  const blob = await response.blob();
  // 已知档位的缩略图同样复核签名：它的缓存键与查看器共用，放错字节进来会
  // 让查看器把别的档位当成本档位命中。未知档位（旧缓存）维持原样，不在此判。
  if (isBakedPreviewUrl(row.jpgUrl) && row.previewDiv != null
      && !(await blobMatchesPreview(blob, div, row.srcRev))) {
    return null;
  }
  return cacheBlob(readyKey, blob);
}

/** 取一条场景行的显示 JPG 字节。两条来源，调用方不必区分：
 *
 *  * 库行（jpgUrl 非空）：缓存没生成过、或**盘上那份不是当前档位**，就打一次
 *    `/preview?div=N` 懒生成并**直接用它回的那份字节**（服务端快照已核对档位与
 *    源身份）；档位已对上则走静态 URL（nginx 直出，大图不经过 API 进程），取到
 *    字节后仍要核对戳里的档位 / 源，对不上退回 `/preview` 的响应体。
 *  * 库外的场景（手工 resolve 的盘阵目录，jpgUrl 为空）：没有静态 URL，
 *    /api/scenes/{id}/preview 的**响应体本身**就是那张 JPEG。
 *
 *  两条路都必须真正取到字节 —— 库外那条早期版本把响应取到手又丢掉，结果手工
 *  场景一律打不开。首次要解压采样整幅大图，可能较慢。
 *
 *  为什么「需要生成」时不再转去静态 URL 取：静态 URL 的 `?div=N` 只改变浏览器
 *  缓存键，**不约束盘上内容**。A 拿到 ÷4 的响应后再去静态落点取图，另一客户端
 *  可能在这中间把同一落点换成了 ÷2 —— A 最终缓存的是那张 ÷2，键却写着 ÷4
 *  （档位与源都在键里，错一次就一直错）。`/preview` 的响应是端点内读定的字节
 *  快照，直接用它才是与请求档位 / 源一致的唯一保证；稳态（档位已对上）仍走
 *  静态直出，并复核签名。
 *
 *  **重新生成判据不能只看 `hasPreview`**：它不认档位，换完档位盘上那份旧图仍在，
 *  只看它就会跳过重新生成、把旧档位的图端上来（而且是每次换档都这样）。
 *  `row.previewDiv` 是后端从 JPEG 注释里的规则签名解出来的实际档位，`null` 表示
 *  「不知道是哪一档」（旧格式签名 / 源本身是显示件）—— 前者要重新生成，后者不能重新生成，
 *  所以还要用 `isBakedPreviewUrl` 把「源本身就是 JPG」那一类摘出去（见
 *  `previewNeedsBake`）。
 *
 *  `onPhase` 在「本次会触发生成预览」时被调用一次（只有这一次，没有百分比）：
 *  首次生成预览要读一遍源图，2.4 万像素级的场景在盘阵上要几秒到几十秒，调用方拿它
 *  更新遮罩文案，别让界面看起来像卡死了。 */
export async function ensureScenePreviewReady(cfg: SrConfig, row: SceneRow, div: number): Promise<void> {
  if (!previewNeedsBake(row, div) && !(row.rasterPreview && rasterPreviewWins(row.rasterPreview, div))) return;
  await requestPreview(cfg, row.id, div, undefined, scenePreviewUrl(cfg, row.id, div) + '&ready_only=true');
  row.hasPreview = true;
  if (row.jpgUrl) row.previewDiv = div;
}

/** Buffer the complete body under pagehide cancellation, then return a local
 * Response. Status reads never start another generation. */
export async function requestPreview(
  cfg: SrConfig, id: string, div: number, onPhase?: (text: string) => void, requestUrl?: string,
  signal?: AbortSignal,
): Promise<Response> {
  const statusAbort = new AbortController();
  const imageAbort = new AbortController();
  let finished = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const stop = () => {
    finished = true;
    clearTimeout(timer);
    statusAbort.abort();
    imageAbort.abort();
  };
  if (typeof window !== 'undefined') window.addEventListener('pagehide', stop, { once: true });
  signal?.addEventListener('abort', stop, { once: true });
  if (signal?.aborted) stop();
  const poll = async () => {
    try {
      const r = await fetch(joinBase(cfg.apiBase,
        `/api/scenes/${encodeURIComponent(id)}/preview-status?div=${div}&progress_only=true`),
      { signal: statusAbort.signal, cache: 'no-store' });
      if (r.ok && !finished) {
        const status = await r.json() as { state: string };
        if (!finished && status.state === 'queued') onPhase?.('预览正在排队，其他页面可继续使用…');
        if (!finished && status.state === 'running') onPhase?.(`正在服务端生成 ${previewDivLabel(div)} 预览图…`);
      }
    } catch { /* Status is advisory; the image request carries the real error. */ }
    if (!finished) timer = setTimeout(() => { void poll(); }, 1500);
  };
  if (onPhase && !requestUrl) timer = setTimeout(() => { void poll(); }, 1000);
  try {
    const response = await http(requestUrl ?? scenePreviewUrl(cfg, id, div), { cache: 'no-store', signal: imageAbort.signal });
    // Fetch resolves at headers; ownership must last until the body completes.
    const body = await response.blob();
    return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
  } finally {
    finished = true;
    clearTimeout(timer);
    statusAbort.abort();
    if (typeof window !== 'undefined') window.removeEventListener('pagehide', stop);
    signal?.removeEventListener('abort', stop);
  }
}

export async function fetchSceneJpg(
  cfg: SrConfig,
  row: SceneRow,
  div: number = automaticPreviewDiv(row),
  onPhase?: (text: string) => void,
  signal?: AbortSignal,
): Promise<Blob> {
  const rp = row.rasterPreview;
  if (rp && rasterPreviewWins(rp, div)) {
    return await fetchRasterPreview(cfg, row, rp, div, onPhase, signal);
  }
  const baked = isBakedPreviewUrl(row.jpgUrl);
  const needBake = previewNeedsBake(row, div);
  // 本地已有一份（同一场景 + 同一档位，见 previewCacheKey）→ 直接用。
  // **命中也要照做网络路径那两行副作用**：下一同会话语义（previewNeedsBake）靠它们，
  // 少了就会出现「盘上明明有这一档的预览，却每次都判成要重新生成」。
  const cached = previewBlobs.get(previewCacheKey(row, div));
  if (cached) {
    row.hasPreview = true;
    if (row.jpgUrl) row.previewDiv = div;
    return cached;
  }
  // 会不会**真的**触发生成预览（onPhase 的判据）。与 previewNeedsBake 的差别只在
  // 库外那一支：库外每次都走 /preview，但缓存已在时它是命中、不是生成预览，别吓人。
  const willBake = !row.jpgUrl ? !row.hasPreview
    : (!row.hasPreview || (baked && row.previewDiv !== div));
  if (willBake) {
    onPhase?.(`首次打开：正在服务端生成预览 ${previewDivLabel(div)} 预览图`
      + '（直方图均衡），要读一遍大图，可能要等几十秒…');
  }
  if (!row.jpgUrl) {
    // 库外：没有静态 URL，这次请求的**响应体本身**就是那张 JPEG。
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    row.hasPreview = true;
    return cacheBlob(previewCacheKey(row, div), await previewResponseBlob(p));
  }
  if (needBake) {
    // `/preview` 的响应体就是权威字节（端点内读定并核对过档位 / 源身份）。
    // `no-store`：URL 按 id+div 稳定，内容却会随源重写 —— 不能被浏览器缓存糊弄。
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    row.hasPreview = true;
    row.previewDiv = div;      // 记上实际档位：同一会话内再打开不必重新生成
    return cacheBlob(previewCacheKey(row, div), await previewResponseBlob(p));
  }
  // 档位已对上 → 静态直出。取到字节后仍要复核：`?div=N` 只击穿浏览器缓存，
  // 不锁定盘上内容；另一客户端可能在这次请求之前把落点换成了别的档位 / 别的源。
  const img = await http(sceneImageUrl(cfg, row.jpgUrl, div), { signal });
  const blob = await img.blob();
  if (baked && !(await blobMatchesPreview(blob, div, row.srcRev))) {
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    row.hasPreview = true;
    row.previewDiv = div;
    return cacheBlob(previewCacheKey(row, div), await previewResponseBlob(p));
  }
  return cacheBlob(previewCacheKey(row, div), blob);
}

/** 显示件 jpg 的「同名栅格赢」那一支：取**栅格那份**预览（见 rasterPreviewWins）。
 *
 * 请求的还是**这条行自己的 id** —— 后端在 `/preview` 那一层把 jpg 换成同名栅格
 * （落点 `<源 stem>_preview.jpg`，名字只由源 stem 拼，对 jpg 与 tif 是同一个文件名，
 * 也就是栅格行用的那一份），所以前端不必知道换没换，也不必先取一次栅格的 id、
 * 更不必多一次往返。
 *
 * 写回的是 `row.rasterPreview` 自己的 `hasPreview` / `previewDiv`（就地改，下一同
 * 会话语义与栅格行一致），**绝不碰** `row.hasPreview / row.jpgUrl / row.previewDiv`
 * —— 那三个字段说的是源 jpg 自己。碰了会让「源是显示件」这一判定漂移：用户再从
 * 场景库打开这个场景就会跳过懒生成、去打一个 404 的静态 URL（fetchDropSceneJpg
 * 那段注释记的就是同一个坑）。 */
async function fetchRasterPreview(
  cfg: SrConfig,
  row: SceneRow,
  rp: RasterPreview,
  div: number,
  onPhase?: (text: string) => void,
  signal?: AbortSignal,
): Promise<Blob> {
  const needBake = !rp.hasPreview || rp.previewDiv !== div;
  // 键里带 `rp.name`：这一支端上来的是**栅格**那份预览，与源 jpg 那份不是同一串字节
  // （见 previewCacheKey）。
  const key = previewCacheKey(row, div, rp);
  const cached = previewBlobs.get(key);
  if (cached) {
    rp.hasPreview = true;
    rp.previewDiv = div;
    return cached;
  }
  if (needBake) {
    onPhase?.(`首次打开：正在服务端从同名栅格 ${rp.name} 生成预览 `
      + `${previewDivLabel(div)} 预览图（直方图均衡），要读一遍大图，`
      + '可能要等几十秒…');
  }
  if (!rp.jpgUrl) {
    // 库外栅格：没有静态 URL，这次请求的**响应体本身**就是那张 JPEG。
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    rp.hasPreview = true;
    rp.previewDiv = div;
    return cacheBlob(key, await previewResponseBlob(p));
  }
  if (needBake) {
    // 同 fetchSceneJpg：需要生成时，`/preview` 的响应体就是与档位 / 源一致的
    // 那份字节；转去静态落点取，可能被另一客户端换过档位。
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    rp.hasPreview = true;
    rp.previewDiv = div;
    return cacheBlob(key, await previewResponseBlob(p));
  }
  // 档位已对上 → 静态直出，但取到字节后复核签名（理由同 fetchSceneJpg）。
  const img = await http(sceneImageUrl(cfg, rp.jpgUrl, div), { signal });
  const blob = await img.blob();
  if (isBakedPreviewUrl(rp.jpgUrl)
      && !(await blobMatchesPreview(blob, div, rp.srcRev))) {
    const p = await requestPreview(cfg, row.id, div, onPhase, undefined, signal);
    rp.hasPreview = true;
    rp.previewDiv = div;
    return cacheBlob(key, await previewResponseBlob(p));
  }
  return cacheBlob(key, blob);
}

/** 拖入链取预览 JPG：GET /api/scenes/{id}/preview-drop?div=N。
 *
 * 产物落**源所在的盘阵场景目录**（`<stem>_preview.jpg`），场景目录不可写时才退回
 * 临时缓存 —— 那时响应带 `X-SR-Preview-Fallback: tmp`，这里据此在 `onPhase` 里
 * 如实带一句，用户就不会以为「明明能打开，怎么说没落盘阵」。
 *
 * 为什么不复用 `fetchSceneJpg`：那个函数会写 `row.previewDiv` / `hasPreview`，而
 * 那些字段的语义锚在**平台自己那份 `<stem>_preview.jpg`** 上（探的就是它）。
 * 被这条链的产物置真之后，用户再从场景库打开同一个场景就会跳过懒生成、直接打一个
 * 404 的静态 URL，图再也出不来。这里一个 SceneRow 字段都不碰。
 *
 * 也不走静态 URL（产物名不在 nginx 的 /disk-array 映射语义里，兜底更是落在临时根），
 * 响应体本身就是那张 JPEG。 */
export async function fetchDropSceneJpg(
  cfg: SrConfig,
  id: string,
  div: number = DEFAULT_PREVIEW_DIV,
  onPhase?: (text: string) => void,
  signal?: AbortSignal,
): Promise<Blob> {
  onPhase?.(`已关联到盘阵场景：正在服务端生成预览 ${previewDivLabel(div)} 预览图，`
    + '首次要读一遍大图…');
  const r = await requestPreview(cfg, id, div, onPhase, dropPreviewUrl(cfg, id, div), signal);
  if (r.headers.get('X-SR-Preview-Fallback') === 'tmp') {
    onPhase?.('该场景目录不可写，预览暂时落在服务端临时缓存，次日会清掉。');
  }
  return previewResponseBlob(r);
}

/** 打开盘阵上任意一个合法场景目录：POST /api/scenes/resolve。
 *
 * 二选一：`{path}`（`W:\...` 或 `/DiskArray/...`，服务端归一）或
 * `{name}`（裸文件名，+ 可选 `date`；不给日期就由后端从文件名里的成像时间戳
 * 取，前端不再自解析 —— 命名规则与模板的唯一真源在 backend/pathguard.py）。
 * **没找到就抛**（4xx），`Error.message` 是后端给的候选与原因清单，调用方原样
 * 展示即可 —— 反推不准时必须让用户看见为什么、然后手粘目录，绝不静默换一条
 * 路径。
 *
 * 拖拽入口在 `{name}` 上再带一个 `size_bytes`（浏览器 File.size）：服务端要求
 * 盘阵上的输入影像**同名且字节数一致**才认（backend/api/app.py 的
 * `_fingerprint_mismatch`）。只看名字不够 —— 同目录里可能存在另一张图（RC 场景
 * 的输入影像是 PAN.tif），关联错了掩码坐标就整片落在别的图上；只看字节数也不够。
 * 不符时后端回 404 并把原因写进 detail，调用方应当**退回本地解码**而不是报死错。
 *
 * `anchor` 也只在拖拽入口给：一个或几个**当前打开着的**盘阵场景目录。名字里没有
 * 场景身份的 jpg（RC 场景的产物 `PAN_<suffix>.jpg`、裸 `PAN.jpg`）反推不出目录，
 * 后端就照这几个目录 stat 环节自己的栅格。它是**提示不是断言**：名字自己能反推时
 * 后端一个字都不用它，给了坏值也只是跳过。分屏时按「离落点近的那一景在前」排序 ——
 * 后端取第一个成立的（见 backend/api/app.py 的 `_anchor_stage_hit`）。
 *
 * `product` 只在《待修复清单》面板给：那一行写着的**影像类型**（`PAN` / `pan` /
 * `MSS`）。清单第一列的名字**约定俗成省掉产品段**（写 `…_001_L1`，盘阵上却是
 * `…_001_L1_PAN`），少一段会连段级目录名一起拼错、整批打不开；后端按这个提示补
 * `_PAN` / `_MSS`，没给或认不出就 `_PAN` 在先。补出来的名字**排在原样那个之后**，
 * 所以名字自带产品段时（真机形态）行为一个字不变。
 *
 * 这里只定位源并核对元数据/有界采样，不生成预览；生成 JPG 由预览接口负责。 */
export async function apiResolveScene(
  cfg: SrConfig,
  body: { path: string; source_fingerprint?: { name: string; size: number; samples: string[] } }
      | { name: string; date?: string; size_bytes?: number; anchor?: string[];
          product?: string; source_fingerprint?: { name: string; size: number; samples: string[] } },
  opts?: { signal?: AbortSignal },
): Promise<SceneResolveResult> {
  const r = await http(sceneResolveUrl(cfg), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: opts?.signal,
  });
  return (await r.json()) as SceneResolveResult;
}

export interface SceneTiffFile {
  id: string;
  name: string;
  size_bytes: number;
  mtime_ms: number;
  srcRev: string;
  kind: SceneResolveResult['resolved']['kind'] | null;
  suffix: string;
  readOnly: true;
  viewerRole: 'reference' | 'stage' | 'other';
}

export async function apiSceneTiffFiles(cfg: SrConfig, id: string, grant: string, signal: AbortSignal): Promise<SceneTiffFile[]> {
  const url = joinBase(cfg.apiBase, `/api/scenes/${encodeURIComponent(id)}/tiff-files`);
  const response = await http(`${url}?${new URLSearchParams({ grant })}`, { signal });
  return (await response.json()).files;
}

/* ---------------- 场景内三类图（GET /api/scenes/{id}/siblings） ---------------- */

/** 一类图。字段与 backend/api/app.py 里 `scene_siblings.item()` 一一对应，
 *  **名字也一样**（后端就是这么取的）——两边一起改的时候不容易漏。 */
export interface SceneSibling {
  aliases?: string[];
  tourIdentity?: Omit<import('./tourCompare').TourImage,'id'>;
  kind: 'input' | 'product' | 'nosr';
  /** 这一类自己的不透明 id（供 /api/scenes/{id}/preview）。拼不出名字时为 null。 */
  id: string | null;
  name: string | null;
  rel: string | null;
  exists: boolean;
  sizeBytes: number | null;
  mtime: number | null;
  W: number | null;
  H: number | null;
  hasPreview: boolean;
  previewDiv: number | null;
  /** 这一类栅格的源身份（后端按实际源核对预览缓存时给出）。 */
  srcRev?: string | null;
  thumbnail_url?: string | null;
  jpgUrl: string | null;
}

export interface SceneSiblings {
  mask?: SceneSibling | null;
  tourItems?: SceneSibling[];
  tourDiagnostics?: string[];
  sceneId: string;
  /** 场景目录绝对路径（= 提交 SR 的 lq_path 语义）。产物的 rec 靠它拿到盘阵关联。 */
  lqPath: string;
  suffix: string | null;
  /** 用到的 suffix 是哪来的：用户断言 / 最近跑过的任务 / 配置缺省。
   *  「按配置猜的名字」与「真跑过的名字」长得一样，不标出来就分不清。 */
  suffixFrom: 'query' | 'task' | 'default' | null;
  /** 服务端主动生成用的档位，仅供界面标注；**不参与任何前端决策**。 */
  div: number;
  items: SceneSibling[];
  /** product 那一类试过哪些文件名（一个都没命中时用它说明「试过什么」）。 */
  productCandidates: string[];
  /** nosr 那一类试过哪些文件名。它的名字**与 suffix 无关**（由输入影像的 stem
   *  拼），所以拼不出 suffix 时这一类照样在，照样有候选清单。 */
  nosrCandidates: string[];
}

/** 场景内三类图。**纯只读端点**：永不生成预览、永不写盘、永不列目录。
 *  找不到也是答案（`exists:false` + `productCandidates`），不抛。 */
export async function apiSceneSiblings(
  cfg: SrConfig, sceneId: string, suffix?: string, tour = false, known: readonly string[] = [],
  signal?: AbortSignal, includeMask = false,
): Promise<SceneSiblings> {
  const url=sceneSiblingsUrl(cfg, sceneId, suffix);
  const query=[tour ? 'tour=true'+known.slice(0,32).map(id=>'&known='+encodeURIComponent(id)).join('') : '',
    includeMask ? 'includeMask=true' : ''].filter(Boolean).join('&');
  const r = await http(url+(query?(url.includes('?')?'&':'?')+query:''), { signal });
  return (await r.json()) as SceneSiblings;
}

export async function apiSceneCardStatus(cfg: SrConfig, id: string, signal: AbortSignal): Promise<
  { exists: false } | { exists: true; name: string; mtfcAdded?: boolean }
> {
  const response = await http(apiUrl(cfg, `/api/scenes/${encodeURIComponent(id)}/card-status`), { signal, cache: 'no-store' });
  const status = await response.json();
  if (status?.exists === false || (status?.exists === true && typeof status.name === 'string')) return status;
  throw new Error('无法核对影像卡片状态');
}

/** 把一类图装成 `fetchSceneJpg` 认的**库行**，好复用现有的取图路径。
 *
 *  `fetchSceneJpg` 只读 `id / name / W / H / hasPreview / previewDiv / jpgUrl /
 *  rasterPreview` 这几个字段（生成预览触发、`onPhase` 文案、`previewNeedsBake`、
 *  「栅格更清晰时优先」判定全在里面），所以补上的 `satellite/sensor/date/size_bytes/fake/
 *  lq_path` 只是为了满足类型，在这条路上不参与任何判断。
 *
 *  `rasterPreview` 恒 null：那是「源是显示件 jpg 且同目录配着同名栅格」才有的东西，
 *  三类图（tif/jpg）都不适用 —— 不看它就走「按自己 id 生成自己那份预览」的正路。
 *
 *  `jpgUrl` 为空（场景不在 SR_SCENES_ROOT 之下，取不到静态 URL）时，
 *  `fetchSceneJpg` 走「响应体本身就是 JPEG」那条支，与手工场景同一条路。 */
export function siblingRow(res: SceneSiblings, item: SceneSibling): SceneRow {
  return {
    id: item.id ?? '',
    name: item.name ?? '',
    satellite: null, sensor: null, date: null,
    size_bytes: item.sizeBytes ?? 0,
    fake: false,
    W: item.W, H: item.H,
    rel: item.rel,
    jpgUrl: item.jpgUrl,
    thumbnail_url: item.thumbnail_url,
    hasPreview: item.hasPreview,
    previewDiv: item.previewDiv,
    srcRev: item.srcRev ?? null,
    lq_path: res.lqPath,
    rasterPreview: null,
  };
}

/** 「未超分那份」能不能用：`nosr` 那一类**且盘上真有**时给出它，否则 null。
 *
 *  两种落空都返回 null，且**调用方一律什么都不显示**（用户口径 2026-09-24）：
 *  盘上没有那份栅格、或这一类压根拼不出名字 —— 「找不到」不是要展示的答案，
 *  它只是这条背景预热不必再往下走。
 *
 *  名字口径全在后端一处（`scene_search.nosr_candidates`：先 `<输入 stem>_NOSR`，
 *  RC 目录里的 `PAN_NOSR` 次之，`writeTiff` 改名那套垫底），前端只认类别与存在性。 */
export function nosrItemOf(res: SceneSiblings): SceneSibling | null {
  const it = res.items.find((i) => i.kind === 'nosr');
  return it && it.exists ? it : null;
}

/** 把浏览器里画好的掩码写进服务端场景目录：POST /api/masks。
 *
 * `polygons` 是**全分辨率**坐标（缩略图坐标先经 thumbPolysToOrig 换算）。
 * W/H 必须是源影像的真实尺寸 —— 栅格化按它建画布。 */
export async function apiPreparePan(cfg: SrConfig, sceneId: string, revision: string): Promise<'ready' | 'busy' | 'unavailable'> {
  const query = new URLSearchParams({ revision });
  const response = await http(apiUrl(cfg, `/api/scenes/${encodeURIComponent(sceneId)}/prepare-pan?${query}`), { method: 'POST' });
  return ((await response.json()) as { status: 'ready' | 'busy' | 'unavailable' }).status;
}

export async function apiBakeMask(
  cfg: SrConfig,
  body: { lq_path: string; scene_id?: string; W: number; H: number; polygons: unknown;
    water_rows?: readonly (readonly number[])[]; water_source_revision?: string; water_revision?: string },
): Promise<MaskBakeResult> {
  const r = await http(apiUrl(cfg, '/api/masks'), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return (await r.json()) as MaskBakeResult;
}

/** 把《待修复清单》整份原地写回盘阵：POST /api/qclist/write。
 *
 * 写盘**走后端**（契约见 docs/planning/api-contract.md §3.7）。原先走浏览器的
 * File System Access API，可那个 API 在规范里是 `[SecureContext]` 标的，而真机页面
 * 是 `http://内网IP` —— 在真机上这功能永远点不通，不是偶发。顺带修好编码：
 * 浏览器只有 UTF-8 编码器，GBK 清单以前只能降级成 UTF-8+BOM 写回，现在由后端编。
 *
 * `mtime` 是导入那一刻的 `File.lastModified / 1000`。路径是用户粘的、文件是盘子上的，
 * 两者只有这一处能对上；后端拿它对护栏，盘阵上的清单在导入之后被人改过就拒写。 */
export async function apiWriteQcList(
  cfg: SrConfig,
  body: { path: string; text: string; encoding: 'utf-8' | 'gbk'; mtime?: number },
): Promise<{ path: string; bytes: number; encoding: string }> {
  const r = await http(apiUrl(cfg, '/api/qclist/write'), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return (await r.json()) as { path: string; bytes: number; encoding: string };
}

/** 新会话随手一张（ChatPage 顶部用）。 */
export const freshApi = () => loadSrConfig();

export interface ImageRefreshResult {
  task_id: number;
  mtfc_added?: boolean;
  aliases?: string[];
  state: 'preparing' | 'ready' | 'unavailable';
  note: string;
  version?: string;
  row?: SceneRow;
  group?: string;
  kind?: 'input' | 'product';
  source?: string;
  finished_at?: number;
}
export async function apiImageRefresh(taskId: number): Promise<ImageRefreshResult> {
  return timedJson(apiUrl(loadSrConfig(), `/api/queue/${taskId}/image-refresh`));
}
/** Only reads already generated JPEGs. Shares the versioned Viewer Blob LRU. */
export async function fetchImageRefreshPreview(result: ImageRefreshResult, signal?: AbortSignal, maxBytes = 128 * 1024 * 1024): Promise<Blob> {
  const row = result.row;
  if (!row?.srcRev || !row.previewDiv || !result.version) throw new Error('成果身份或预览档位缺失');
  const key = previewCacheKey(row, row.previewDiv);
  const hit = previewBlobs.get(key);
  if (hit) return hit;
  const r = await http(apiUrl(loadSrConfig(), `/api/queue/${result.task_id}/image-refresh/preview?version=${encodeURIComponent(result.version)}`), { signal });
  if (Number(r.headers.get('Content-Length')) > maxBytes) { await r.body?.cancel(); throw new Error('预览超过后台预热容量，点击时按需加载'); }
  const reader = r.body?.getReader();
  if (!reader) throw new Error('预览响应体为空');
  const chunks: Uint8Array[] = []; let bytes = 0;
  try {
    while (true) {
      const chunk = await reader.read(); if (chunk.done) break;
      bytes += chunk.value.byteLength;
      if (bytes > maxBytes) { await reader.cancel(); throw new Error('预览超过缓存读取上限'); }
      chunks.push(chunk.value);
    }
  } finally { reader.releaseLock(); }
  const blob = new Blob(chunks as BlobPart[], { type: 'image/jpeg' });
  const stamp = await jpegPreviewStamp(blob);
  if (!stamp || stamp.div !== row.previewDiv || stamp.src !== row.srcRev) throw new Error('预览源版本或档位已变化，请重试');
  return cacheBlob(key, blob);
}


/** 校验插件使用的只读查看器上下文契约。 */
export async function apiValidateViewerContext(
  cfg: SrConfig, context: ViewerContextSnapshot,
): Promise<{ ok: boolean; schema_version: number; context: ViewerContextSnapshot }> {
  const r = await http(apiUrl(cfg, '/api/context/validate'), {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(context),
  });
  return (await r.json()) as { ok: boolean; schema_version: number; context: ViewerContextSnapshot };
}


/** Batch preparation uses the existing frozen import contract. */
export interface BatchImportResult {
  manifest_ref: string;
  rejected: boolean;
  counts: { items: number; errors: number; warnings: number };
  diagnostics: { line: number; severity: string; message: string }[];
  items: { item_id: string; ordinal: number; name: string; scene_ref: string; source_lines: number[] }[];
}
export async function apiBatchImport(text: string, mode: 'demo' | 'production', sources: { path: string; name: string; evidence: string }[] = [], strategy: 'automatic' | 'review' = 'automatic', detectionMethod: 'absdiff' | 'ssim' | 'smart' = 'ssim'): Promise<BatchImportResult> {
  const r = await http(apiUrl(loadSrConfig(), '/api/goals/batch-imports'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text, mode, sources, strategy, detection_method: detectionMethod }),
  });
  return r.json();
}
/** Legacy batch create.  It now requires a confirmed repair plan_id. */
export async function apiCreateBatch(body: { plan_id: string; session_id: string; manifest_ref?: string; plan_version?: number }): Promise<DurableGoal> {
  const r = await http(apiUrl(loadSrConfig(), '/api/goals'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}

/* ---------------- Unified repair plan (tool panel + Agent) ---------------- */

export interface RepairPlanTargetItem {
  item_id: string; ordinal: number; name: string; scene_ref?: string;
  source_lines?: number[];
  status?: string;
}
export interface RepairLandCounts {
  candidates: number;
  excluded: number;
  clipped: number;
  executable: number;
}
export interface RepairLandItem extends RepairLandCounts {
  item_id: string;
  scene_id?: string;
  image_path?: string;
  preview_url?: string;
  preview_revision?: string;
  width?: number;
  height?: number;
}
export interface RepairPlan {
  reused_results?: { goal_id: string; item_id: string; pending_review: boolean }[];
  kind?: string;
  contract_version: string;
  plan_id: string;
  version: number;
  scope: 'single' | 'batch';
  status: 'READY' | 'BLOCKED' | 'CONFIRMED' | 'STARTED' | 'EXPIRED' | 'SUPERSEDED' | string;
  confirmation_required: boolean;
  targets: {
    total: number; excluded: number; applicable: number;
    items: RepairPlanTargetItem[];
    unresolved?: { name: string; reason: string }[];
  };
  strategy: { detection: string; detection_method: string; mask: string; mask_draw?: string; execution: string };
  mode: 'demo' | 'production' | string;
  execution: { allowed: boolean; mode: string; reason: string | null };
  manifest_ref: string;
  manifest_sha256?: string;
  land_constraint?: RepairLandCounts & { items: RepairLandItem[] };
  mask_policy?: 'auto' | 'auto_diff' | 'existing';
  auto_approve_mask?: boolean;
  title?: string;
  session_id?: string | null;
  mask?: { policy: string; path: string; revision?: string; width: number; height: number } | null;
  goal_id?: string | null;
  blocking?: { message?: string; code?: string; reason?: string; line?: number; name?: string; scene_ref?: string; conflict_path?: string; filename?: string }[];
  exclusions?: { line: number; reason: string }[];
  strategy_policy?: "automatic" | "review";
  tone_weight?: boolean; skip_completed?: boolean; skipped_completed?: {name?: string;scene_ref?: string}[];
  diagnostics?: { severity?: string; message?: string }[];
  expires_at?: number;
  confirmation?: unknown;
}
export interface RepairStartResult {
  plan: RepairPlan;
  goal: DurableGoal;
  reused: boolean;
}
export async function apiPrepareRepair(body: {
  manifest_ref?: string;
  exclusions?: { line: number; reason: string }[];
  session_id: string | null;
  sources?: { path: string; name: string; evidence: string }[];
  workspace?: unknown;
  current?: unknown;
  selected_images?: unknown;
  scope?: 'current' | 'selection' | 'workspace' | 'draft';
  mode: 'demo' | 'production';
  strategy?: 'automatic' | 'review';
  detection_method?: 'absdiff' | 'ssim' | 'smart';
  mask_draw_strategy?: 'fine' | 'balanced' | 'efficient';
  classify_ssim?: boolean;
  tone_weight?: boolean;
  smart_options?: unknown;
  mask_policy?: 'auto' | 'auto_diff' | 'existing';
  auto_approve_mask?: boolean;
  mask_path?: string | null;
  title?: string;
  created_by?: string;
}): Promise<RepairPlan> {
  const r = await http(apiUrl(loadSrConfig(), '/api/repairs/prepare'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}
export async function apiConfirmRepair(planId: string, body: { session_id: string | null; confirmed_by?: string }): Promise<RepairPlan> {
  const r = await http(apiUrl(loadSrConfig(), `/api/repairs/${encodeURIComponent(planId)}/confirm`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}

export async function apiRepairTargets(planId: string, sessionId: string, version: number, offset = 0): Promise<{
  plan_id: string; version: number; items: RepairPlanTargetItem[]; total: number; next_offset: number; has_more: boolean;
}> {
  const query = new URLSearchParams({ session_id: sessionId, version: String(version), offset: String(offset), limit: '100' });
  return (await http(apiUrl(loadSrConfig(), `/api/repairs/${encodeURIComponent(planId)}/targets?${query}`))).json();
}
export async function apiStartRepair(planId: string, body: { session_id: string | null; plan_version?: number; workspace_version?: number; workspace?: unknown; local_agent?: boolean }): Promise<RepairStartResult> {
  const r = await http(apiUrl(loadSrConfig(), `/api/repairs/${encodeURIComponent(planId)}/start`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}
export interface RepairStatusItem {
  blocker_scene_id?: string | null;
  item_id: string; ordinal: number; name: string; status: string;
  attempt: number; error?: string | null;
  review?: { decision?: string; mask_sha256?: string; reviewed_at?: number } | null;
  review_required?: boolean;
  review_decision?: string | null;
  /** Current human quality review bound to this Item (absent before enqueue). */
  quality_review_id?: string | null;
  verification_ok?: boolean | null;
  job_id?: number | string | null;
  sr_status?: string | null;
  /** Frozen target image; after a production repair it is the new output. */
  image_path?: string | null;
  /** The SR output actually named by the passed artifacts layer; never in demo. */
  output_path?: string | null;
  overlay_ready?: boolean;
  phase?: string | null;
  candidate_count?: number;
}
export interface RepairAcceptance {
  mode: string;
  computed: boolean;
  quality_required: number;
  quality_approved: number;
  quality_rejected: number;
  quality_pending: number;
  quality_passed: boolean;
}
export interface RepairStatus {
  plan: RepairPlan;
  goal: (DurableGoal & {
    monitoring_done?: boolean | null;
    monitor_done?: boolean;
    control_revision?: number;
  }) | null;
  counts: BatchCounts | null;
  progress?: BatchSnapshot['progress'];
  items: RepairStatusItem[];
  active_jobs?: BatchJobSummary[];
  quality?: BatchSnapshot['quality'];
  quality_reviews?: { approved: number; rejected: number; pending: number };
  /** Review decisions that actually produced an SR artifact (excludes no-candidate). */
  quality_products?: { approved: number; rejected: number; pending: number };
  quality_regions?: { approved: number; rejected: number; pending: number; total: number };
  acceptance?: RepairAcceptance;
  report: BatchSnapshot['report'];
}
export async function apiRepairStatus(planId: string, sessionId: string): Promise<RepairStatus> {
  const query = new URLSearchParams({ session_id: sessionId });
  const r = await http(apiUrl(loadSrConfig(), `/api/repairs/${encodeURIComponent(planId)}?${query}`));
  return r.json();
}

export interface BatchItemRecord {
  item_id: string; ordinal: number; name: string; status: string; version: number;
  external_job_id?: number | string | null;
  checkpoint: {
    job_id?: number | string | null;
    target_image?: { path?: string; image_key?: string; revision?: string; width?: number; height?: number };
    reference_image?: { path?: string; revision?: string }; scene_ref?: string; attempt?: number;
    phase?: string;
    review_required?: boolean; review?: { decision: string };
    detection?: { candidates?: unknown[]; provenance?: string; analysis?: { differenceMap?: string; weightedDifferenceMap?: string; validityMap?: string } };
    region_reviews?: Record<string, 'approve' | 'exclude'>;
    mask?: { sha256?: string; overlay?: { path?: string } }; config?: unknown;
  };
  error?: string;
}
export async function apiBatchItems(goal: string, after = 0, status = '', signal?: AbortSignal, limit = 20): Promise<{ items: BatchItemRecord[]; next_after_ordinal: number }> {
  const r = await http(apiUrl(loadSrConfig(), `/api/goals/${encodeURIComponent(goal)}/items?after_ordinal=${after}&limit=${limit}&status=${encodeURIComponent(status)}`), { signal });
  return r.json();
}
export async function apiBatchReview(goal: string, item: BatchItemRecord, decision: 'approve' | 'exclude', regionId?: string): Promise<BatchItemRecord> {
  const r = await http(apiUrl(loadSrConfig(), `/api/goals/${encodeURIComponent(goal)}/items/${encodeURIComponent(item.item_id)}/review`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_version: item.version, decision, region_id: regionId }),
  });
  return r.json();
}
