// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';
import type { App } from 'vue';
import { createPinia } from 'pinia';

const state = vi.hoisted(() => ({
  chat: {} as any, batch: {} as any, viewer: {} as any, playback: {} as any, diff: {} as any,
}));
vi.mock('../../stores/chat', () => ({ useChatStore: () => state.chat }));
vi.mock('../../stores/batchGoal', () => ({ useBatchGoalStore: () => state.batch }));
vi.mock('../../stores/batchPlayback', () => ({ useBatchPlaybackStore: () => state.playback }));
vi.mock('../../stores/diff', () => ({ useDiffStore: () => state.diff }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../stores/scenes', () => ({ useScenesStore: () => ({ openQuiet: vi.fn() }) }));
vi.mock('../../lib/viewerContext', () => ({
  snapshotWorkspace: () => ({
    version: 0, items: [], total: 0, local_only: 0, truncated: false,
  }),
}));
vi.mock('../../lib/api', () => {
  class HttpError extends Error {
    status: number;
    constructor(status: number, message = '') { super(message); this.status = status; }
  }
  return {
    HttpError,
    apiConfirmRepair: vi.fn(),
    apiPrepareRepair: vi.fn(),
    apiStartRepair: vi.fn(),
    apiRepairStatus: vi.fn(), apiRepairTargets: vi.fn(), apiBatchEvents: vi.fn(),
    apiRepairQualityReport: vi.fn(), loadSrConfig: vi.fn(),
  };
});
vi.mock('../../lib/batchDock', () => ({ requestQualityReview: vi.fn(), requestMaskReview: vi.fn() }));
vi.mock('../../router', () => ({ default: { push: vi.fn().mockResolvedValue(undefined) } }));

import AgentRepairPlanCard from '../AgentRepairPlanCard.vue';
import { apiPrepareRepair, apiConfirmRepair, apiRepairStatus, apiStartRepair, apiRepairTargets, apiBatchEvents, apiRepairQualityReport, HttpError } from '../../lib/api';
import { requestQualityReview, requestMaskReview } from '../../lib/batchDock';
import router from '../../router';

const PLAN_ID = 'plan_' + 'a'.repeat(24);
const plan = (over: Record<string, unknown> = {}) => ({
  kind: 'repair_plan.v1', contract_version: 'repair_plan.v1', plan_id: PLAN_ID,
  version: 1, scope: 'batch', status: 'READY', confirmation_required: true,
  targets: { total: 2, excluded: 0, applicable: 2, items: [] },
  strategy: {
    detection: '现有差异检测管线', detection_method: 'absdiff',
    mask: 'auto_or_existing', execution: 'existing_batch_runtime',
  },
  mode: 'production', execution: { allowed: true, mode: 'production', reason: null },
  manifest_ref: 'manifest:test', ...over,
});
const counts = (over: Record<string, unknown> = {}) => ({
  total: 2, eligible: 2, detected: 2, detection_pending: 0, needs_repair: 2,
  submitted: 2, verified: 2, verified_demo: 2, verified_production: 0,
  verified_other: 0, converged: 2, no_issue: 0, failed: 0, blocked: 0,
  excluded: 0, skipped_runtime: 0, cancelled: 0, capacity_skipped: 0,
  unknown_jobs: 0, detecting: 0, submitting: 0, waiting_sr: 0,
  verifying: 0, in_flight_sr: 0, ...over,
});
const progress = (n: number) => ({
  detection: { done: n, total: n, applicable: true, known: true },
  submission: { done: n, total: n, applicable: true, known: true },
  verification: { done: n, total: n, applicable: true, known: true },
});
const status = (over: Record<string, unknown> = {}) => ({
  plan: plan(), goal: null, counts: null, items: [],
  quality: null, quality_reviews: { approved: 0, rejected: 0, pending: 0 },
  report: { available: false, updated_at: null }, ...over,
});

let app: App | undefined;
let card: InstanceType<typeof AgentRepairPlanCard>;
let root: HTMLDivElement;
async function flush() {
  for (let i = 0; i < 20; i++) { await Promise.resolve(); await nextTick(); }
  await new Promise(resolve => setTimeout(resolve, 70));
  await nextTick();
}
async function mount(data: unknown, props: Record<string, unknown> = {}) {
  root = document.createElement('div');
  document.body.append(root);
  app = createApp({ render: () => [
    h(AgentRepairPlanCard, { data, ...props, ref: (value: unknown) => {
      if (value) card = value as InstanceType<typeof AgentRepairPlanCard>;
    } }),
    h('p', { class: 'test-plan-reply' }, '计划正文'),
  ] });
  app.use(createPinia()).mount(root);
  await flush();
}
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(apiBatchEvents).mockImplementation(async (_cfg, goal_id) => ({
    goal_id, events: [], last_seq: 0, next_after: null, next_before: null, has_more: false, has_earlier: false,
  }));
  state.chat = reactive({ sessionId: 's', newSession: vi.fn(), error: '' });
  state.playback = reactive({ presentation: null });
  state.diff = { openPanel: vi.fn() };
  state.batch = {
    goalId: null, snapshot: null,
    attach: vi.fn().mockResolvedValue(true),
    selectGoal: vi.fn().mockResolvedValue(true),
    openItem: vi.fn().mockResolvedValue(''),
  };
  state.viewer = reactive({ workspaceVersion: 0, recsOrdered: [], sceneOrdinalOf: (r: {id: number}) => r.id });
  vi.mocked(apiConfirmRepair).mockImplementation(async () => plan({ status: 'CONFIRMED' }) as never);
  vi.mocked(apiRepairStatus).mockResolvedValue(status() as never);
});
afterEach(() => { app?.unmount(); app = undefined; root?.remove(); document.querySelectorAll('.repair-drawer-backdrop').forEach(el => el.remove()); });

it('shows land clipping counts and opens the matching frozen PAN in Viewer', async () => {
  const item = { item_id: 'target', scene_id: 'pan', preview_revision: 'r1',
    preview_url: '/api/repairs/p/land-preview/target', candidates: 3, excluded: 1, clipped: 1, executable: 2 };
  const current = plan({ land_constraint: { ...item, items: [item] } });
  state.viewer.recsOrdered = [{ id: 9, sceneId: 'pan', srcRev: 'r1', route: 'jpg' }];
  state.viewer.noteUserIntent = vi.fn();
  state.viewer.activate = vi.fn().mockResolvedValue(undefined);
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current }) as never);
  await mount(current);
  const summary = root.querySelector('[data-e2e=repair-land-counts]');
  expect(summary?.textContent).toContain('完全排除 1');
  expect(summary?.textContent).toContain('部分裁剪 1');
  expect(summary?.closest('details')).toBeNull();
  const button = [...root.querySelectorAll('button')].find(b => b.textContent === '在 Viewer 核对')!;
  button.click();
  await flush();
  expect(state.viewer.activate).toHaveBeenCalledWith(9, undefined, 'follow');
  expect(state.viewer.repairLandTarget).toEqual(item);
  expect(router.push).toHaveBeenCalledWith('/viewer');
});

it('shows conflict paths inline and prepares a new manifest plan without starting SR', async () => {
  const blocking = [1, 2].map(line => ({ code: 'pan_backup_exists', line, name: `PMS0${line}`,
    scene_ref: `/DiskArray/PMS0${line}`, filename: 'PAN_old_latest.tif',
    conflict_path: `/DiskArray/PMS0${line}/PAN_old_latest.tif`, message: `raw backup error ${line}` }));
  const p = plan({ status: 'BLOCKED', blocking, exclusions: [{line: 3, reason: '原有排除'}] });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:p}) as never);
  await mount(p);
  expect(root.textContent).toContain('2 项冲突');
  expect(root.textContent).toContain('raw backup error');
  expect(root.textContent).toContain('PMS02');
  expect(root.querySelector('.conflict-name')?.getAttribute('title')).toBe('PMS01 · PAN_old_latest.tif');
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
  expect(root.querySelector('.conflict-section details, .conflict-section [aria-expanded]')).toBeNull();
  expect(root.querySelector('.conflict-details .conflict-name')?.getAttribute('title')).toBe('PMS02 · PAN_old_latest.tif');
  const next = plan({plan_id:'plan_' + 'b'.repeat(24)});
  vi.mocked(apiPrepareRepair).mockResolvedValue(next as never);
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:next}) as never);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-exclude]')!.click();
  await flush();
  await new Promise(resolve => setTimeout(resolve, 450));
  expect(apiPrepareRepair).toHaveBeenCalledWith(expect.objectContaining({manifest_ref:p.manifest_ref,
    exclusions: [{line:3,reason:'原有排除'}, {line:1,reason:'已有 PAN 备份'}, {line:2,reason:'已有 PAN 备份'}]}));
  expect(p.status).toBe('BLOCKED');
  expect(apiStartRepair).not.toHaveBeenCalled();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).not.toBeNull();
});

it('keeps 27 long names out of the card and opens a sorted Viewer-labelled drawer', async () => {
  const rows = Array.from({length:27}, (_, n) => ({item_id:`i${n}`, ordinal:n+1, scene_ref:`/scenes/${n}`, name:`SCENE_${n}_` + 'LONG_FILENAME_'.repeat(30)}));
  const p = plan({targets:{total:27,applicable:27,excluded:0,items:rows.slice().reverse()}});
  state.viewer.recsOrdered = rows.map((r, n) => ({id:n+101,sceneDir:r.scene_ref}));
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:p}) as never);
  await mount(p);
  expect(root.textContent).not.toContain(rows[0].name);
  expect(root.querySelectorAll('.plan-actions button')).toHaveLength(1);
  expect(root.textContent).toContain('确认并启动');
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-targets-open]')!.click();
  await flush();
  const drawer = document.querySelector('[role=dialog]')!;
  expect(drawer.querySelectorAll('li')).toHaveLength(27);
  expect(drawer.querySelector('.tag')?.textContent).toBe('101');
  expect(drawer.querySelector('.filename')?.getAttribute('title')).toBe(rows[0].name);
  drawer.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape',bubbles:true}));
  await new Promise(resolve => setTimeout(resolve, 260));
  expect(document.querySelector('[role=dialog]')).toBeNull();
});

it('loads the full server list when the model view omits targets', async () => {
  const total = 501;
  const p = plan({targets:{total,applicable:total,excluded:0,items:[]}});
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:p}) as never);
  vi.mocked(apiRepairTargets).mockImplementation(async (_, __, ___, offset = 0) => {
    const next = Math.min(total, offset + 100);
    return {plan_id:PLAN_ID,version:1,total,has_more:next < total,next_offset:next,
      items:Array.from({length:next-offset}, (_, n) => ({item_id:`i${n+offset}`,ordinal:n+offset+1,name:`Scene ${n+offset}`}))};
  });
  await mount(p);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-targets-open]')!.click();
  await flush();
  expect(apiRepairTargets).toHaveBeenCalledWith(PLAN_ID,'s',1,0);
  expect(apiRepairTargets).toHaveBeenCalledWith(PLAN_ID,'s',1,500);
  expect(document.querySelectorAll('.target-list li')).toHaveLength(total);
});

it('deduplicates rapid clicks and confirms before starting production', async () => {
  const p = plan({mode:'production'});
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:p}) as never);
  let finish!: (value: never) => void;
  vi.mocked(apiConfirmRepair).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  vi.mocked(apiStartRepair).mockResolvedValue({plan:plan({status:'STARTED',mode:'production'}),goal:{goal_id:'g'},reused:false} as never);
  await mount(p);
  const button = root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-start]')!;
  expect(button.textContent).toContain('确认并启动');
  button.click(); button.click();
  await flush();
  expect(apiConfirmRepair).toHaveBeenCalledTimes(1);
  expect(apiStartRepair).not.toHaveBeenCalled();
  finish(plan({status:'CONFIRMED',mode:'production'}) as never);
  await flush();
  expect(apiStartRepair).toHaveBeenCalledTimes(1);
  expect(apiStartRepair).toHaveBeenCalledWith(PLAN_ID,expect.objectContaining({plan_version:1}));
});

it('starts once and selects the batch when its card unmounts during confirmation', async () => {
  const p = plan({ mode: 'production' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: p }) as never);
  let confirm!: (value: never) => void;
  vi.mocked(apiConfirmRepair).mockImplementation(() => new Promise(resolve => { confirm = resolve; }));
  vi.mocked(apiStartRepair).mockResolvedValue({ plan: plan({ status: 'STARTED' }), goal: { goal_id: 'away' }, reused: false } as never);
  await mount(p);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-start]')!.click();
  await flush();
  app?.unmount();
  app = undefined;
  expect(apiStartRepair).not.toHaveBeenCalled();
  confirm(plan({ status: 'CONFIRMED' }) as never);
  await flush();
  expect(apiStartRepair).toHaveBeenCalledOnce();
  expect(state.batch.selectGoal).toHaveBeenCalledWith('away', expect.any(Object));
});

it('starts a live ready plan without a second click', async () => {
  const p = plan({ mode: 'production' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: p }) as never);
  vi.mocked(apiStartRepair).mockResolvedValue({ plan: plan({ status: 'STARTED', mode: 'production' }), goal: { goal_id: 'g' }, reused: false } as never);
  await mount(p, { autoStart: true });
  expect(apiConfirmRepair).toHaveBeenCalledTimes(1);
  expect(apiStartRepair).toHaveBeenCalledTimes(1);
  expect(apiStartRepair).toHaveBeenCalledWith(PLAN_ID, expect.objectContaining({ plan_version: 1 }));
});

it('waits for the Start button when the live card asks for confirmation', async () => {
  const p = plan({ mode: 'production' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: p }) as never);
  vi.mocked(apiStartRepair).mockResolvedValue({ plan: plan({ status: 'STARTED', mode: 'production' }), goal: { goal_id: 'g' }, reused: false } as never);
  await mount(p, { autoStart: false });
  expect(apiConfirmRepair).not.toHaveBeenCalled();
  expect(apiStartRepair).not.toHaveBeenCalled();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).not.toBeNull();
});

it('never auto-starts a replayed plan from history', async () => {
  const p = plan({ mode: 'production' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: p }) as never);
  vi.mocked(apiStartRepair).mockResolvedValue({ plan: plan({ status: 'STARTED', mode: 'production' }), goal: { goal_id: 'g' }, reused: false } as never);
  await mount(p);
  expect(apiConfirmRepair).not.toHaveBeenCalled();
  expect(apiStartRepair).not.toHaveBeenCalled();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).not.toBeNull();
});

it('shows version conflicts without retrying or submitting a new plan', async () => {
  vi.mocked(apiStartRepair).mockRejectedValue(new HttpError(409,'version conflict'));
  await mount(plan());
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:plan({version:2})}) as never);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-start]')!.click();
  await flush();
  expect(root.textContent).toContain('计划状态已变化');
  expect(apiStartRepair).toHaveBeenCalledTimes(1);
});

it('restores an already-started server plan without presenting a start button', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:plan({status:'STARTED',goal_id:'g'}),
    goal:{goal_id:'g',status:'RUNNING',phase:'dispatching',monitoring_done:false}, counts: counts()}) as never);
  await mount(plan());
  expect(root.textContent).toContain('已启动');
  expect(root.textContent).not.toContain('查看进度');
  expect(root.querySelector('section.execution-details')).not.toBeNull();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
  expect(apiConfirmRepair).not.toHaveBeenCalled();
});

it('shows real repair calls next to the task card using the regular tool record component', async () => {
  const goal = { goal_id: 'trace-goal', status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  const current = plan({ status: 'STARTED', goal_id: goal.goal_id });
  state.batch.goalId = goal.goal_id;
  state.batch = reactive({ ...state.batch, events: [], syncState: 'live' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current, goal, counts: counts() }) as never);
  await mount(current);
  const card = root.querySelector('[data-e2e=agent-repair-task]')!;
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  expect(trace.nextElementSibling).toBe(root.querySelector('.test-plan-reply'));
  expect(trace.querySelector('.activity-timeline')).toBeNull();
  expect(card.querySelector('section.execution-details')).not.toBeNull();
  state.batch.events = [
    { goal_id: 'other', seq: 1, event_type: 'agent_action_selected', payload: { item_id: 'wrong', action: 'build_repair_mask' } },
    { goal_id: goal.goal_id, seq: 2, event_type: 'agent_action_selected', step_ordinal: 4,
      payload: { item_id: 'a', action: 'detect_repair_item' } },
  ];
  await nextTick();
  expect(trace.querySelector(':scope > .activity-timeline')?.getAttribute('aria-label')).toBe('工具调用记录');
  expect(trace.textContent).not.toContain('轨迹');
  expect(trace.querySelector('[data-state=running]')?.textContent).toContain('检测差异 · 第 4 景');
  const detectionRow = trace.querySelector('[data-state=running]');
  expect(trace.textContent).not.toContain('生成掩码');
  expect(card.textContent).not.toContain('等待执行结果');
  state.batch.events.push({ goal_id: goal.goal_id, seq: 3, event_type: 'repair_detection_ready',
    payload: { item_id: 'a', candidate_count: 2 } });
  await nextTick();
  expect(trace.querySelector('[data-state=success]')?.textContent).toContain('检出 2 个候选区域');
  expect(trace.querySelector('[data-state=success]')).toBe(detectionRow);
  expect(trace.querySelector('[data-state=running]')).toBeNull();
  state.batch.events.push(
    { goal_id: goal.goal_id, seq: 4, event_type: 'agent_action_selected', payload: { item_id: 'a', action: 'submit_repair_item' } },
    { goal_id: goal.goal_id, seq: 5, event_type: 'sr_receipt_recorded', payload: { item_id: 'a', job_id: 15, status: 'QUEUED' } },
    { goal_id: goal.goal_id, seq: 6, event_type: 'external_job_terminal', payload: { item_id: 'a', job_id: 15, state: 'COMPLETED' } },
    { goal_id: goal.goal_id, seq: 7, event_type: 'agent_decision_failed', payload: { error_type: 'ValueError' } },
  );
  await nextTick();
  const groupToggle = trace.querySelector<HTMLButtonElement>('.group-toggle');
  if (groupToggle?.getAttribute('aria-expanded') === 'false') groupToggle.click();
  await nextTick();
  expect(trace.textContent).toContain('提交 SR · 已收到作业回执 · Job 15 · 排队中');
  const viewJob = [...trace.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '查看作业');
  expect(viewJob).toBeUndefined();
  expect(trace.querySelectorAll('a, button:not(.group-toggle), [role="link"]')).toHaveLength(0);
  expect(trace.querySelectorAll('.activity-step')).toHaveLength(2);
});

it('follows the displayed scene and phase even when backend tool events lead or lag playback', async () => {
  const goal = { goal_id: 'trace-goal', status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  const current = plan({ status: 'STARTED', goal_id: goal.goal_id });
  state.batch = reactive({ ...state.batch, goalId: goal.goal_id, events: [], syncState: 'live' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current, goal, counts: counts(),
    items: [{ item_id: 'b', name: '后台场景二', status: 'DETECTING' }],
  }) as never);
  const shown = { goalId: goal.goal_id, itemId: 'a', name: '场景一', ordinal: 1,
    phase: 'detecting', label: '识别区域', detectionOnly: false };
  state.playback.presentation = shown;
  await mount(current);
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  const visibleTool = () => trace.querySelector(':scope > .activity-timeline');
  const call = (seq: number, item_id: string, step_ordinal: number, action: string) => ({
    goal_id: goal.goal_id, seq, step_ordinal, event_type: 'agent_action_selected', payload: { item_id, action },
  });
  expect(root.querySelector('.current')?.textContent).toContain('场景一 · 识别区域');
  expect(visibleTool()).toBeNull();

  state.batch.events = [
    call(1, 'a', 1, 'detect_repair_item'), {
      goal_id: goal.goal_id, seq: 2, event_type: 'repair_detection_ready', payload: { item_id: 'a', candidate_count: 2 },
    }, call(3, 'a', 1, 'build_repair_mask'), call(4, 'b', 2, 'detect_repair_item'),
  ];
  await nextTick();
  expect(visibleTool()?.textContent).toContain('检测差异 · 第 1 景');
  expect(visibleTool()?.textContent).toContain('检测差异 · 第 2 景');
  expect(visibleTool()?.textContent).toContain('生成掩码 · 第 1 景');

  state.playback.presentation = { ...shown, phase: 'drawing', label: '绘制掩码' };
  await nextTick();
  expect(root.querySelector('.current')?.textContent).toContain('场景一 · 绘制掩码');
  expect(visibleTool()?.textContent).toContain('生成掩码 · 第 1 景');

  state.playback.presentation = { ...shown, itemId: 'b', name: '场景二', ordinal: 2, phase: 'loading', label: '加载影像' };
  await nextTick();
  expect(root.querySelector('.current')?.textContent).toContain('场景二 · 加载影像');
  expect(visibleTool()?.textContent).toContain('检测差异 · 第 1 景');
  state.playback.presentation.phase = 'detecting';
  state.playback.presentation.label = '识别区域';
  await nextTick();
  expect(visibleTool()?.textContent).toContain('检测差异 · 第 2 景');

  state.playback.presentation = { ...shown, goalId: 'other' };
  await nextTick();
  expect(root.querySelector('.current')?.textContent).toContain('后台处理');
  expect(root.querySelector('.current')?.textContent).toContain('检测中');
  expect(trace.querySelector('details.tool-record-history')).toBeNull();
});

it('shows calls before status hydration and updates the same row without a detection location action', async () => {
  const gid = 'early-goal';
  const current = plan({ status: 'STARTED', goal_id: gid });
  let finishStatus!: (value: never) => void;
  vi.mocked(apiRepairStatus).mockImplementation(() => new Promise(resolve => { finishStatus = resolve; }));
  state.batch = reactive({ ...state.batch, goalId: gid, syncState: 'live', events: [
    { goal_id: gid, seq: 1, event_type: 'agent_action_selected', step_ordinal: 1,
      payload: { item_id: 'scene-a', action: 'detect_repair_item' } },
  ] });
  await mount(current);
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  const row = trace.querySelector('[data-state=running]')!;
  expect(row.textContent).toContain('检测差异 · 第 1 景');
  state.batch.events.push({ goal_id: gid, seq: 2, event_type: 'repair_detection_ready',
    payload: { item_id: 'scene-a', candidate_count: 2 } });
  finishStatus(status({ plan: current, counts: counts(),
    goal: { goal_id: gid, status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' },
    items: [{ item_id: 'scene-a', ordinal: 1, status: 'DETECTING', image_path: '/test/input.tif' }],
  }) as never);
  await flush();
  expect(trace.querySelector('[data-state=success]')).toBe(row);
  expect(row.textContent).toContain('检出 2 个候选区域');
  expect(row.querySelector('a, button, [role="link"]')).toBeNull();
});

it('clears recovered timeline alerts and keeps the original failed steps visible', async () => {
  const gid = 'recovery-goal';
  const current = plan({ status: 'STARTED', goal_id: gid });
  const goal = { goal_id: gid, status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  state.batch = reactive({ ...state.batch, goalId: gid, syncState: 'live', events: [] });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current, goal, counts: counts() }) as never);
  await mount(current);
  const event = (seq: number, event_type: string, payload: Record<string, unknown>) =>
    ({ goal_id: gid, seq, event_type, payload });
  const call = (seq: number, item_id: string) =>
    event(seq, 'agent_action_selected', { item_id, action: 'detect_repair_item' });
  const dot = () => root.querySelector('.repair-tool-record .group-toggle .trace-node');
  state.batch.events = [
    call(1, 'a'),
    event(2, 'item_state_changed', { item_id: 'a', to: 'RETRY_WAIT' }),
    call(3, 'a'),
  ];
  await nextTick();
  expect(dot()?.classList.contains('issue')).toBe(true);
  state.batch.events.push(event(4, 'repair_detection_ready', { item_id: 'a', candidate_count: 2 }));
  await nextTick();
  expect(dot()?.classList.contains('issue')).toBe(false);
  expect(root.querySelector('.repair-tool-record [data-state=failed]')?.textContent).toContain('等待重试');

  state.batch.events.push(
    event(5, 'repair_quality_unresolved', { item_id: 'b', job_id: 12, recheck: true }),
    event(6, 'repair_quality_rechecked', { item_id: 'a', job_id: 12 }),
    event(7, 'repair_quality_rechecked', { item_id: 'b', job_id: 13 }),
  );
  await nextTick();
  expect(dot()?.classList.contains('issue')).toBe(true);
  state.batch.events.push(event(8, 'repair_quality_rechecked', { item_id: 'b', job_id: 12 }));
  await nextTick();
  expect(dot()?.classList.contains('issue')).toBe(false);

  state.batch.events.push(call(9, 'b'), call(10, 'b'));
  await nextTick();
  expect(dot()?.classList.contains('issue')).toBe(true);
  expect(root.querySelector('.repair-tool-record [data-state=interrupted]')?.textContent).toContain('结果未确认');
});

it('lists every Agent tool step instead of keeping only the latest five', async () => {
  const goal = { goal_id: 'trace-goal', status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  state.batch.goalId = goal.goal_id;
  state.batch = reactive({ ...state.batch, events: [], syncState: 'live' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: plan({ status: 'STARTED', goal_id: goal.goal_id }), goal, counts: counts() }) as never);
  await mount(plan({ status: 'STARTED', goal_id: goal.goal_id }));
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  state.batch.events = Array.from({ length: 7 }, (_, index) => ({
    goal_id: goal.goal_id, seq: index + 1, event_type: 'agent_action_selected',
    payload: { item_id: `item-${index}`, action: 'detect_repair_item' },
  }));
  await nextTick();
  expect(trace.querySelectorAll('[data-state=running]')).toHaveLength(7);
});

it('loads earlier event pages so the first Agent tool step stays visible', async () => {
  const goal = { goal_id: 'trace-goal', status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  state.batch.goalId = goal.goal_id;
  state.batch = reactive({ ...state.batch, events: [], syncState: 'live' });
  vi.mocked(apiBatchEvents).mockImplementation(async (_cfg, goal_id, opts) => {
    const page = (events: unknown[], has_earlier: boolean, next_before: number | null) => ({
      goal_id, events, last_seq: 10, next_after: null, has_more: false, next_before, has_earlier,
    } as never);
    if (opts?.after !== undefined) return page([], false, null);
    if (opts?.before === Number.MAX_SAFE_INTEGER) return page([
      { goal_id, seq: 10, event_type: 'agent_action_selected', payload: { item_id: 'b', action: 'build_repair_mask' } },
    ], true, 10);
    return page([
      { goal_id, seq: 1, event_type: 'agent_action_selected', payload: { item_id: 'a', action: 'detect_repair_item' } },
    ], false, null);
  });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: plan({ status: 'STARTED', goal_id: goal.goal_id }), goal, counts: counts() }) as never);
  await mount(plan({ status: 'STARTED', goal_id: goal.goal_id }));
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  expect(trace.textContent).toContain('检测差异');
  expect(trace.textContent).toContain('生成掩码');
  expect(trace.querySelectorAll('[data-state=running]')).toHaveLength(2);
});

it('exposes the blocked reason when hovering the blocked step summary', async () => {
  const goal = { goal_id: 'trace-goal', status: 'RUNNING', phase: 'dispatching', execution_owner: 'local_agent' };
  state.batch.goalId = goal.goal_id;
  state.batch = reactive({ ...state.batch, events: [], syncState: 'live' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: plan({ status: 'STARTED', goal_id: goal.goal_id }), goal, counts: counts() }) as never);
  await mount(plan({ status: 'STARTED', goal_id: goal.goal_id }));
  const trace = root.querySelector('[data-e2e=repair-tool-record]')!;
  state.batch.events = [
    { goal_id: goal.goal_id, seq: 1, event_type: 'agent_action_selected', step_ordinal: 4,
      payload: { item_id: 'a', action: 'detect_repair_item' } },
    { goal_id: goal.goal_id, seq: 2, event_type: 'item_state_changed',
      payload: { item_id: 'a', to: 'BLOCKED', todo: { error: '差异候选未全部处理，禁止部分掩码自动提交' } } },
  ];
  await nextTick();
  const summary = trace.querySelector('[data-state=failed] .step-summary');
  expect(summary?.textContent).toContain('执行受阻');
  expect(summary?.getAttribute('title')).toBe('差异候选未全部处理，禁止部分掩码自动提交');
});

it('shows progress and pause icons during execution and clears the status from result headers', async () => {
  // Snapshot swaps must reach the card's computed goal, so this test's store
  // needs the same reactive wrapper Pinia provides in the app.
  state.batch = reactive({ ...state.batch });
  const snapshot = {
    goal: { goal_id: 'g1', status: 'RUNNING', phase: 'monitoring', monitoring_done: false },
    counts: counts({ verified: 1, submitted: 2, detected: 2 }),
    progress: progress(1), quality: null,
    active_jobs: [], recent_jobs: [], producer: { current: null },
  };
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({ status: 'STARTED' }),
    goal: { goal_id: 'g1', status: 'RUNNING', phase: 'monitoring', monitoring_done: false },
    counts: snapshot.counts, progress: snapshot.progress,
  }) as never);
  await mount(plan({ status: 'STARTED' }));
  state.batch.snapshot = snapshot as never;
  await flush();
  const ring = () => root.querySelector('[data-e2e=repair-state-ring]')!;
  expect(ring().getAttribute('data-state-icon')).toBe('running');
  expect(ring().classList.contains('running')).toBe(true);
  expect(ring().querySelector('.loading-arc')?.getAttribute('stroke-dasharray')).toBe('75 25');
  expect(ring().querySelector('.ring')).toBeNull();
  expect(root.querySelector('section.execution-details')).not.toBeNull();

  for (const [status, phase] of [['WAITING_USER', 'waiting_review'], ['WAITING_EXTERNAL', 'monitoring'], ['VERIFYING', 'verifying']]) {
    state.batch.snapshot = { ...snapshot, goal: { ...snapshot.goal, status, phase } } as never;
    await flush();
    expect(ring().getAttribute('data-state-icon')).toBe('running');
  }
  for (const [itemStatus, jobId, label] of [
    ['DETECTING', null, '检测中'], ['WAITING_SR', 123, '等待外部超分'],
  ]) {
    state.batch.snapshot = {
      ...snapshot, goal: { ...snapshot.goal, status: 'WAITING_EXTERNAL', phase: 'draining' },
      todos: [{ item_id: 'a', ordinal: 1, name: '场景一', status: itemStatus, job_id: jobId }],
    } as never;
    await flush();
    expect(root.querySelector('.task-state')?.textContent).toContain(label);
  }
  state.batch.snapshot = { ...snapshot, goal: { ...snapshot.goal, status: 'RUNNING', phase: 'waiting_quality_review' } } as never;
  await flush();
  expect(root.querySelector('[data-stage=done] .task-head')).not.toBeNull();
  expect(root.querySelector('.task-state')).toBeNull();
  state.batch.snapshot = { ...snapshot, goal: { ...snapshot.goal, status: 'PAUSED', phase: 'waiting_review' } } as never;
  await flush();
  expect(ring().getAttribute('data-state-icon')).toBe('paused');

  // Paused: rotation is gone, the ring keeps a static pause glyph.
  state.batch.snapshot = { ...snapshot, goal: { ...snapshot.goal, status: 'PAUSED' } } as never;
  await flush();
  expect(ring().getAttribute('data-state-icon')).toBe('paused');
  expect(ring().classList.contains('running')).toBe(false);
  expect(ring().querySelector('.loading-arc')).toBeNull();
  expect(ring().querySelector('.ring')).not.toBeNull();

  state.batch.snapshot = {
    ...snapshot,
    goal: { ...snapshot.goal, status: 'COMPLETED', phase: 'done', monitoring_done: true },
  } as never;
  await flush();
  expect(root.querySelector('.task-state')).toBeNull();
  expect(root.querySelector('.execution-details')).toBeNull();

  state.batch.snapshot = {
    ...snapshot,
    goal: { ...snapshot.goal, status: 'FAILED', phase: 'done', monitoring_done: true },
  } as never;
  await flush();
  expect(root.querySelector('.task-state')).toBeNull();
});

it('shows the plan stage and confirms/starts on the same card', async () => {
  await mount(plan({ mask_policy: 'auto_diff' }));
  expect(root.textContent).toContain('修复计划 · 2 景');
  expect(root.textContent).not.toContain('MSS 校验关闭');
  expect(root.querySelector('[data-e2e=repair-plan-confirm]')).toBeNull();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).not.toBeNull();
});

it('requires a full hold and cancels the bound task through the existing control chain', async () => {
  state.batch.goalId = 'cancel-goal';
  state.batch.control = vi.fn().mockResolvedValue('已请求取消');
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({status:'STARTED'}),
    goal: {goal_id:'cancel-goal',status:'WAITING_USER',phase:'waiting_review',monitoring_done:false},
  }) as never);
  await mount(plan({status:'STARTED'}));
  expect(root.textContent).not.toContain('在后台执行，可随时查看进度');
  const button = root.querySelector<HTMLButtonElement>('[data-e2e=repair-stop-task]')!;
  const key = (type: string) => button.dispatchEvent(new KeyboardEvent(type, { key: ' ' }));
  vi.useFakeTimers();
  try {
    button.click();
    key('keydown');
    await vi.advanceTimersByTimeAsync(999);
    key('keyup');
    await vi.advanceTimersByTimeAsync(1);
    expect(state.batch.control).not.toHaveBeenCalled();
    key('keydown');
    await vi.advanceTimersByTimeAsync(1000);
    key('keyup');
  } finally {
    vi.useRealTimers();
  }
  expect(state.batch.control).toHaveBeenCalledTimes(1);
  expect(state.batch.control).toHaveBeenCalledWith('cancel');
  expect(apiStartRepair).not.toHaveBeenCalled();
});

it('opens the matching mask review from the waiting card without approving or starting SR', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({status:'STARTED'}),
    goal: {goal_id:'mask-goal',status:'WAITING_USER',phase:'waiting_review',monitoring_done:false},
  }) as never);
  await mount(plan({status:'STARTED'}));
  const button = root.querySelector<HTMLButtonElement>('[data-e2e=repair-mask-review]')!;
  expect(button.textContent).toBe('前往复核');
  button.click(); button.click(); await flush();
  expect(state.batch.selectGoal).toHaveBeenCalledTimes(1);
  expect(state.batch.selectGoal).toHaveBeenCalledWith('mask-goal');
  expect(router.push).toHaveBeenCalledWith('/viewer');
  expect(requestMaskReview).toHaveBeenCalledWith('mask-goal');
  expect(apiStartRepair).not.toHaveBeenCalled();
});

it('keeps unstarted historical Demo plans truthful and refuses to run them', async () => {
  const old = plan({mode:'demo',execution:{allowed:true,mode:'demo',reason:null}});
  vi.mocked(apiRepairStatus).mockResolvedValue(status({plan:old}) as never);
  await mount(old);
  expect(root.textContent).toContain('历史演示计划');
  expect(root.textContent).toContain('重新准备自动修复');
  expect(root.querySelector('.plan-body details, .plan-body [aria-expanded]')).toBeNull();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
  expect(apiStartRepair).not.toHaveBeenCalled();
});

it('labels a prepared plan with unavailable execution clearly', async () => {
  const unavailable = plan({ execution: { allowed: false, mode: 'demo', reason: '演示工作目录不可写' } });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: unavailable }) as never);
  await mount(unavailable);
  expect(root.textContent).toContain('暂不可执行');
  expect(root.textContent).toContain('演示工作目录不可写');
  expect(root.textContent).not.toContain('待确认');
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
});

it('transitions the same card into the running stage after start', async () => {
  vi.mocked(apiStartRepair).mockResolvedValueOnce({
    plan: plan({ status: 'STARTED' }),
    goal: { goal_id: 'g1' }, reused: false,
  } as never);
  vi.mocked(apiRepairStatus)
    .mockResolvedValueOnce(status() as never)
    .mockResolvedValue(status({
      plan: plan({ status: 'STARTED' }),
      goal: { goal_id: 'g1', status: 'RUNNING', phase: 'dispatching', monitoring_done: false },
      counts: counts({ verified: 1, submitted: 2, detected: 2 }),
      progress: progress(1),
      items: [{ item_id: 'i1', ordinal: 1, name: 'SCENE_A', status: 'WAITING_SR',
                attempt: 1, job_id: 7, image_path: '/a/PAN.tif', overlay_ready: true }],
    }) as never);
  await mount(plan());
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-start]')!.click();
  await flush();
  expect(apiStartRepair).toHaveBeenCalledTimes(1);
  expect(root.textContent).toContain('自动修复');
  expect(root.textContent).toContain('SCENE_A');
  expect(root.querySelector('[data-stage=verification]')?.textContent).toContain('1 / 2');
  expect(root.querySelector('[data-e2e=repair-task-actions]')).not.toBeNull();
});

it('switches to a deterministic demo summary and does not fake a result artifact', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({ status: 'STARTED', mode: 'demo',
                 targets: { total: 12, excluded: 0, applicable: 12, items: [] } }),
    goal: { goal_id: 'g1', status: 'COMPLETED', phase: 'done',
            monitoring_done: true, monitor_done: true },
    counts: counts({ total: 12, eligible: 12, needs_repair: 10, detected: 12,
                     submitted: 10, verified: 10, failed: 2 }),
    progress: progress(10),
    items: [
      { item_id: 'i1', ordinal: 1, name: 'A', status: 'SUCCEEDED', attempt: 1,
        verification_ok: true, job_id: 1, image_path: '/a/PAN.tif', overlay_ready: true },
    ],
  }) as never);
  await mount(plan({ status: 'STARTED', mode: 'demo' }));
  const text = root.textContent ?? '';
  expect(text).toContain('修复结果');
  expect(text).not.toContain('本批次 12 景影像的演示 / Fake SR 计算已结束');
  expect(text).not.toContain('通过演示契约验证');
  expect(root.querySelector('.result-counts')?.textContent).toContain('演示验证10');
  expect(root.querySelector('.result-counts')?.textContent).toContain('失败 / 受阻2');
  expect(text).toContain('不产生真实修复成果');
  // Demo has no passed artifacts layer, so the original PAN must not be
  // offered as a repair result, and there is nothing to quality-review.
  expect(root.querySelector('[data-e2e=repair-view-result]')).toBeNull();
  expect(root.querySelector('[data-e2e=repair-start-review]')).toBeNull();
});

it('does not treat a missing monitoring_done marker as convergence', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({ status: 'STARTED' }),
    goal: { goal_id: 'g1', status: 'COMPLETED', phase: 'done' },
    counts: counts(),
    progress: progress(2),
    items: [],
  }) as never);
  await mount(plan({ status: 'STARTED' }));
  expect(root.querySelector('[data-e2e=repair-result-summary]')).toBeNull();
  expect(root.querySelector('[data-e2e=repair-closing-message]')).toBeNull();
  expect(root.querySelector('[data-e2e=agent-repair-task]')!.getAttribute('data-stage'))
    .toBe('running');
});

it('shows the verified SR output and opens the existing review block directly', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({ status: 'STARTED', mode: 'production' }),
    goal: { goal_id: 'g1', status: 'WAITING_EXTERNAL',
            phase: 'waiting_quality_review', monitoring_done: false },
    counts: counts({ verified: 0, verified_demo: 0, verified_production: 0,
                     in_flight_sr: 0 }),
    progress: progress(1),
    items: [
      { item_id: 'i1', ordinal: 1, name: 'A', status: 'AWAITING_REVIEW', attempt: 1,
        quality_review_id: 'rev-1', job_id: 9,
        image_path: '/a/PAN_input.tif', output_path: '/a/PAN_job9.tif',
        overlay_ready: true },
    ],
    quality: { waiting_scenes: 1, rejected_scenes: 0, items: [] },
    quality_reviews: { approved: 0, rejected: 0, pending: 1 },
    quality_products: { approved: 0, rejected: 0, pending: 1 },
    quality_regions: { approved: 1, rejected: 0, pending: 2, total: 3 },
  }) as never);
  await mount(plan({ status: 'STARTED', mode: 'production' }));
  const text = root.textContent ?? '';
  expect(text).not.toContain('等待人工质量复核');
  expect(text).toContain('待审区域 2');
  expect(text).toContain('区域通过 1');
  expect(root.querySelector('[data-e2e=repair-start-review]')).not.toBeNull();

  root.querySelector<HTMLButtonElement>('[data-e2e=repair-view-result]')!.click();
  await flush();
  // The artifacts layer path, not the frozen target/backup, is opened.
  expect(state.batch.openItem).toHaveBeenCalledWith({
    item_id: 'i1', image_path: '/a/PAN_job9.tif', overlay_ready: false,
  });

  root.querySelector<HTMLButtonElement>('[data-e2e=repair-start-review]')!.click();
  await flush();
  expect(router.push).toHaveBeenCalledWith('/viewer');
  expect(requestQualityReview).toHaveBeenCalledWith('i1', undefined, 'g1');
});

it('marks a fully approved production result as quality accepted', async () => {
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: plan({ status: 'STARTED', mode: 'production' }),
    goal: { goal_id: 'g1', status: 'COMPLETED', phase: 'done',
            monitoring_done: true, monitor_done: true },
    counts: counts({ verified: 2, verified_demo: 0, verified_production: 2 }),
    progress: progress(2),
    items: [
      { item_id: 'i1', ordinal: 1, name: 'A', status: 'SUCCEEDED', attempt: 1,
        quality_review_id: 'rev-1', output_path: '/a/PAN.tif' },
      { item_id: 'i2', ordinal: 2, name: 'B', status: 'SUCCEEDED', attempt: 1,
        quality_review_id: 'rev-2', output_path: '/b/PAN.tif' },
    ],
    quality_reviews: { approved: 2, rejected: 0, pending: 0 },
    quality_products: { approved: 2, rejected: 0, pending: 0 },
    quality_regions: { approved: 4, rejected: 0, pending: 0, total: 4 },
    acceptance: { mode: 'production', computed: true, quality_required: 2,
                  quality_approved: 2, quality_rejected: 0, quality_pending: 0,
                  quality_passed: true },
  }) as never);
  await mount(plan({ status: 'STARTED', mode: 'production' }));
  const text = root.textContent ?? '';
  expect(text).not.toContain('全部必要区域已通过人工质量审核');
  expect(text).toContain('已通过景2');
  expect(root.querySelector('[data-e2e=repair-closing-message]')?.textContent)
    .toBe('本轮修复处理已结束，逐景结果和质检记录请查看上方修复结果卡片。');
  expect(text).not.toContain('请以逐区域人工验收为准');
  const stateEl = root.querySelector('[data-e2e=agent-repair-task] .state');
  expect(stateEl).toBeNull();
});

it('embeds single-scene evidence in the completed card and retains the separate tool timeline', async () => {
  const current = plan({ status: 'STARTED', goal_id: 'g1', targets: { total: 1, applicable: 1, excluded: 0, items: [] } });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: current, goal: { goal_id: 'g1', status: 'COMPLETED', phase: 'done', monitoring_done: true },
    counts: counts({ total: 1, verified: 0, no_issue: 1 }),
    report: { available: true, repair_quality: true },
  }) as never);
  vi.mocked(apiRepairQualityReport).mockResolvedValue({
    kind: 'repair_quality', totals: { total: 1, qualified: 0, no_repair: 1, manual: 0, processing: 0 },
    items: [{ item_id: 'i1', name: 'PAN.tif', status: '无需修复', no_repair: true, scene_thumbnail: '/overview.jpg' }],
  } as never);
  await mount(current);
  const resultCard = root.querySelector('[data-e2e=agent-repair-task]')!;
  const report = resultCard.querySelector('[data-e2e=batch-result]')!;
  expect(report.querySelector('.inspection-card > header')).toBeNull();
  expect(report.querySelector('.inspection-card')?.classList.contains('inline-repair')).toBe(true);
  expect([...report.querySelectorAll('th')].map(cell => cell.textContent)).toEqual(['修复前', '修复后', '修复状态']);
  expect([...report.querySelectorAll('img')].map(img => img.getAttribute('src'))).toEqual(['/overview.jpg', '/overview.jpg']);
  expect(report.querySelector('.repair-state')?.textContent).toBe('无需修复');
  const table = report.querySelector('table')!;
  const summary = resultCard.querySelector('.inline-repair-summary')!;
  expect(summary.textContent).toContain('通过 1 景');
  const button = summary.querySelector<HTMLButtonElement>('.result-table-button')!;
  expect(summary.lastElementChild).toBe(button);
  expect(resultCard.querySelector('.task-head .result-table-button')).toBeNull();
  expect(button.textContent).toBe('查看整表');
  expect(resultCard.querySelector('.task-state')).toBeNull();
  expect(report.querySelector('.expand-table')).toBeNull();
  const dialog = report.querySelector('dialog')!;
  dialog.showModal = vi.fn();
  button.click();
  await nextTick();
  expect(dialog.showModal).toHaveBeenCalledOnce();
  expect(dialog.querySelector('table')).toBe(table);
  expect(report.closest('details')).toBeNull();
  expect(resultCard.querySelector('.result-counts')).toBeNull();
  expect(resultCard.querySelector('details, summary')).toBeNull();
  expect(resultCard.textContent).not.toContain('处理记录');
  expect(root.querySelector('[data-e2e=repair-tool-record]')?.previousElementSibling).toBe(resultCard);
  expect(resultCard.querySelector('[data-e2e=repair-result-summary]')).toBeNull();
});


it('updates local Todos in place and links the reported region to a before-after comparison', async () => {
  const current = plan({ status: 'STARTED', goal_id: 'g' });
  const goal = { goal_id: 'g', status: 'RUNNING', phase: 'dispatching', last_seq: 1 };
  state.batch.goalId = 'g';
  state.batch.snapshot = reactive({
    goal, counts: counts({ waiting_sr: 1, detecting: 1 }), progress: progress(2),
    producer: { current: null }, active_jobs: [],
    todos: [
      { todo_id: 'a', item_id: 'a', ordinal: 1, name: 'A', status: 'WAITING_SR', job_id: 42 },
      { todo_id: 'b', item_id: 'b', ordinal: 2, name: 'B', status: 'DETECTING' },
    ] as Record<string, unknown>[],
  });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: current, goal, items: [{ item_id: 'a', status: 'AWAITING_REVIEW', quality_review_id: 'q' }],
  }) as never);
  await mount(current);
  const section = root.querySelector('[aria-label=执行待办]')!;
  expect(section.querySelector('[data-todo-id="a"] .todo-status')?.textContent).toBe('修复中');
  expect(section.querySelector('[data-todo-id="b"] .todo-status')?.textContent).toBe('正在检查');
  const original = section.querySelector('[data-todo-id="a"]');
  state.batch.snapshot.todos[0] = {
    ...state.batch.snapshot.todos[0], status: 'AWAITING_REVIEW',
    effect_review: { status: 'measured', regions: [{ region_id: 'r1', bbox: [0, 0, 20, 20] }] },
  };
  await flush();
  expect(section.querySelector('[data-todo-id="a"]')).toBe(original);
  expect(original?.querySelector('.todo-fill')).toBeNull();
  const second = section.querySelector('[data-todo-id="b"]')!;
  state.batch.snapshot.todos[1] = { ...state.batch.snapshot.todos[1], status: 'FAILED' };
  await flush();
  expect(second.querySelector('.todo-fill')).toBeNull();
  state.batch.snapshot.todos[1] = { ...state.batch.snapshot.todos[1], status: 'SUCCEEDED' };
  await flush();
  expect(section.querySelector('[data-todo-id="b"]')).toBe(second);
  expect(second.matches('.is-complete')).toBe(true);
  expect(second.querySelector('.todo-fill path')).not.toBeNull();
  expect(original?.querySelector('.todo-status')?.textContent).toBe('待人工验收');
  expect(original?.querySelector('.todo-name')?.getAttribute('title')).toBe('A');
  expect(section.querySelector('details, select')).toBeNull();
  const region = [...section.querySelectorAll('button')].find(button => button.textContent === '查看区域')!;
  region.click();
  await flush();
  expect(requestQualityReview).toHaveBeenCalledWith('a', 'r1', 'g', undefined, true);
  state.batch.snapshot.goal = { ...goal, status: 'COMPLETED', phase: 'done', monitoring_done: true };
  await flush();
  const results = root.querySelector('[data-stage=done]')!;
  expect(results.querySelector('[aria-label=执行待办]')).toBeNull();
  expect(results.querySelector('[data-e2e=repair-start-review]')).not.toBeNull();
});

it('shows the inline sequence and focuses each completed Todo before advancing', async () => {
  const current = plan({ status: 'STARTED', goal_id: 'g', targets: { total: 3, excluded: 0, applicable: 3, items: [] } });
  const goal = { goal_id: 'g', status: 'RUNNING', phase: 'dispatching' };
  state.batch.goalId = 'g';
  state.batch.snapshot = reactive({
    goal, counts: counts(), progress: progress(3), producer: { current: null }, active_jobs: [],
    todos: ['DETECTING', 'PENDING', 'PENDING'].map((status, index) => ({
      todo_id: String(index), item_id: String(index), ordinal: index + 1, name: String(index), status,
      effect_review: index === 0 ? { status: 'pending' } : null,
    })),
  });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current, goal }) as never);
  await mount(current);
  expect(root.querySelector('[data-e2e=repair-task-actions]')?.textContent).toContain('中止任务');
  const focused = () => root.querySelector('.todo-viewport > .is-focused')?.getAttribute('data-todo-id');
  expect(focused()).toBe('0');
  state.batch.snapshot.todos[0].status = 'NO_ISSUE';
  state.batch.snapshot.todos[1].status = 'NO_ISSUE';
  await nextTick();
  expect(focused()).toBe('0');
  expect(root.querySelector('[data-todo-id="1"] .todo-fill')).toBeNull();
  await vi.waitFor(() => expect(focused()).toBe('1'));
  expect(root.querySelector('[data-todo-id="1"] .todo-fill')).not.toBeNull();
  await vi.waitFor(() => expect(focused()).toBe('2'));
});

it('pauses and resumes the inline task without controlling a different selected goal', async () => {
  const goalId = 'card-goal';
  let phase = 'RUNNING';
  const control = vi.fn(async (action: string) => {
    expect(state.batch.goalId).toBe(goalId);
    phase = action === 'pause' ? 'PAUSED' : 'RUNNING';
    return 'updated';
  });
  const selectGoal = vi.fn(async (id: string) => { state.batch.goalId = id; return true; });
  state.batch.goalId = 'other-goal';
  state.batch.control = control;
  state.batch.selectGoal = selectGoal;
  vi.mocked(apiRepairStatus).mockImplementation(async () => status({
    plan: plan({ status: 'STARTED' }),
    goal: { goal_id: goalId, status: phase, phase: phase.toLowerCase(), monitoring_done: false },
  }) as never);
  await mount(plan({ status: 'STARTED' }));
  expect(card.taskControl?.icon).toBe('pause');
  state.batch.goalId = 'other-goal';
  const pending = card.togglePause();
  expect(card.taskControl).toMatchObject({ icon: 'square', busy: true });
  await card.togglePause();
  await pending;
  expect(selectGoal).toHaveBeenLastCalledWith(goalId);
  expect(control.mock.calls).toEqual([['pause']]);
  expect(card.taskControl?.icon).toBe('play');
  await card.togglePause();
  expect(control.mock.calls).toEqual([['pause'], ['resume']]);
  expect(root.querySelector('[data-e2e=repair-stop-task]')).toBeTruthy();
});

it('explains the land constraint block and keeps the production start unavailable', async () => {
  const blocked = plan({
    status: 'BLOCKED',
    execution: { allowed: false, mode: 'production', reason: '可信陆地约束不可用' },
    blocking: [{ code: 'land_constraint_unavailable', reason: 'registration_required',
      message: 'MSS 与 PAN 缺少可信执行级配准' }],
  });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: blocked }) as never);
  await mount(blocked);
  expect(root.querySelector('[data-e2e=repair-land-block]')?.textContent).toContain('缺少可信执行级配准');
  expect(root.textContent).toContain('差异定位 → 自动绘制');
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
});

const planWith = (over: Record<string, unknown>) => plan(over);
it.each<[string, Record<string, unknown>, string]>([
  ['READY', {}, '[data-e2e=repair-plan-start]'],
  ['CONFIRMED', { status: 'CONFIRMED' }, '[data-e2e=repair-plan-start]'],
  ['BLOCKED execution_profile', {
    status: 'BLOCKED',
    execution: { allowed: false, mode: 'production', reason: '可信陆地约束不可用' },
    blocking: [{ code: 'land_constraint_unavailable', reason: 'execution_profile',
      message: '缺少适用且经验证的 MSS 执行 Profile' }],
  }, '[data-e2e=repair-plan-reprepare]'],
  ['BLOCKED registration_required', {
    status: 'BLOCKED',
    execution: { allowed: false, mode: 'production', reason: '可信陆地约束不可用' },
    blocking: [{ code: 'land_constraint_unavailable', reason: 'registration_required',
      message: 'MSS 与 PAN 缺少可信执行级配准' }],
  }, '[data-e2e=repair-plan-auto-draw]'],
  ['BLOCKED no_items', {
    status: 'BLOCKED',
    blocking: [{ code: 'no_items', message: '清单没有可执行的目标项' }],
  }, '[data-e2e=repair-plan-return-workspace]'],
  ['BLOCKED mask_unavailable', {
    status: 'BLOCKED',
    blocking: [{ code: 'mask_unavailable', message: '人工掩码不存在' }],
  }, '[data-e2e=repair-plan-reprepare]'],
  ['SKIPPED', { status: 'SKIPPED' }, '[data-e2e=repair-plan-skipped]'],
  ['EXPIRED', { status: 'EXPIRED' }, '[data-e2e=repair-plan-reprepare]'],
  ['SUPERSEDED', { status: 'SUPERSEDED' }, '[data-e2e=repair-plan-reprepare]'],
  ['READY execution blocked', {
    execution: { allowed: false, mode: 'production', reason: '工作目录不可写' },
  }, '[data-e2e=repair-plan-reprepare]'],
])('keeps an executable exit for %s plans', async (_label, over, selector) => {
  const current = planWith(over);
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current }) as never);
  await mount(current);
  expect(root.querySelector(selector)).not.toBeNull();
  expect(root.querySelector('.plan-body')?.textContent?.trim()).toBeTruthy();
  if (_label.startsWith('BLOCKED') || ['SKIPPED', 'EXPIRED', 'SUPERSEDED'].includes(_label)
      || _label === 'READY execution blocked') {
    expect(root.textContent).not.toContain('确认并启动');
  }
});

it('keeps an owner action on a started plan with a linked Goal', async () => {
  const current = plan({ status: 'STARTED', goal_id: 'g1' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({
    plan: current,
    goal: { goal_id: 'g1', status: 'RUNNING', phase: 'dispatching', monitoring_done: false },
    counts: counts(),
  }) as never);
  await mount(current);
  expect(root.querySelector('[data-e2e=repair-stop-task]')).not.toBeNull();
  expect(root.querySelector('[data-e2e=repair-plan-start]')).toBeNull();
});

it('labels the historical demo exit as a production re-prepare', async () => {
  const demo = plan({ mode: 'demo', execution: { allowed: true, mode: 'demo', reason: null } });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: demo }) as never);
  await mount(demo);
  const button = root.querySelector('[data-e2e=repair-plan-reprepare]');
  expect(button?.textContent).toContain('重新准备 production');
});

it('re-prepares a blocked plan without excluding unrelated conflicts and replaces the card', async () => {
  const blocked = plan({ status: 'BLOCKED', blocking: [{ code: 'mask_unavailable', message: '人工掩码不存在' }] });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: blocked }) as never);
  const next = plan({ status: 'READY', version: 2, plan_id: 'plan_' + 'b'.repeat(24) });
  await mount(blocked);
  vi.mocked(apiPrepareRepair).mockResolvedValue(next as never);
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: next }) as never);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-reprepare]')!.click();
  await flush();
  expect(apiPrepareRepair).toHaveBeenCalledWith(expect.objectContaining({
    manifest_ref: blocked.manifest_ref, exclusions: [], mode: 'production',
  }));
  expect(apiStartRepair).not.toHaveBeenCalled();
  expect(root.textContent).toContain('待确认');
});

it('opens the Viewer diff panel from a registration block without changing the mask scope', async () => {
  const blocked = plan({
    status: 'BLOCKED',
    execution: { allowed: false, mode: 'production', reason: '可信陆地约束不可用' },
    blocking: [{ code: 'land_constraint_unavailable', reason: 'registration_required',
      message: 'MSS 与 PAN 缺少可信执行级配准' }],
  });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: blocked }) as never);
  await mount(blocked);
  root.querySelector<HTMLButtonElement>('[data-e2e=repair-plan-auto-draw]')!.click();
  await flush();
  expect(router.push).toHaveBeenCalledWith('/viewer');
  expect(state.diff.openPanel).toHaveBeenCalledTimes(1);
});

it('shows task-link-missing for a started plan with no recoverable Goal', async () => {
  const current = plan({ status: 'STARTED' });
  vi.mocked(apiRepairStatus).mockResolvedValue(status({ plan: current, goal: null }) as never);
  await mount(current);
  const missing = root.querySelector('[data-e2e=repair-task-link-missing]');
  expect(missing?.textContent).toContain('任务关联缺失');
  expect(missing?.querySelector('[data-e2e=repair-task-reload]')).not.toBeNull();
  expect(missing?.querySelector('[data-e2e=repair-plan-reprepare]')).not.toBeNull();
});

it.each(['RUNNING', 'WAITING_EXTERNAL', 'VERIFYING', 'RETRY_WAIT', 'PAUSED', 'WAITING_USER'])(
  'keeps an owner action for %s goals', async goalStatus => {
    vi.mocked(apiRepairStatus).mockResolvedValue(status({
      plan: plan({ status: 'STARTED' }),
      goal: { goal_id: 'g1', status: goalStatus, phase: 'dispatching', monitoring_done: false },
      counts: counts(),
    }) as never);
    await mount(plan({ status: 'STARTED' }));
    expect(root.querySelector('[data-e2e=repair-stop-task]')).not.toBeNull();
    expect(root.querySelector('[data-e2e=repair-task-actions]')).not.toBeNull();
  });

it('falls back to a truthful close-out when a terminal goal never reports monitoring_done', async () => {
  vi.useFakeTimers();
  try {
    state.batch = reactive({ ...state.batch });
    vi.mocked(apiRepairStatus).mockResolvedValue(status({
      plan: plan({ status: 'STARTED' }),
      goal: { goal_id: 'g1', status: 'FAILED', phase: 'done' },
      counts: counts({ failed: 2 }), progress: progress(0),
    }) as never);
    const mounted = mount(plan({ status: 'STARTED' }));
    await vi.advanceTimersByTimeAsync(120);
    await mounted;
    expect(root.querySelector('[data-e2e=agent-repair-task]')?.getAttribute('data-stage')).toBe('running');
    expect(root.textContent).toContain('收尾中');
    await vi.advanceTimersByTimeAsync(5000);
    await nextTick();
    expect(root.querySelector('[data-e2e=agent-repair-task]')?.getAttribute('data-stage')).toBe('done');
    expect(root.querySelector('[data-e2e=repair-closing-message]')?.textContent).toContain('收尾未完成');
    expect(root.querySelector('[data-e2e=repair-plan-reprepare]')).not.toBeNull();
    expect(root.textContent).not.toContain('收尾中');
  } finally {
    vi.useRealTimers();
  }
});
