// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { computed, createApp, h, nextTick, reactive, renderSlot } from 'vue';
import type { App, Slots } from 'vue';

/* 侧舱 Agent tab 的输入区解锁。这里的重点是「没有已加载影像」的场景：点击
 * 质检清单的 Agent协助 后，输入区不该继续被 .at-input-lock 磨砂遮罩盖住。 */
const state = vi.hoisted(() => ({ chat: {} as any, viewer: {} as any, annotations: {} as any, togglePause: vi.fn(), control: {} as any }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../stores/chat.js', () => ({ useChatStore: () => state.chat }));
vi.mock('../../stores/chat', () => ({ useChatStore: () => state.chat }));
vi.mock('../../stores/scenes', () => ({ useScenesStore: () => ({ openByName: vi.fn() }) }));
vi.mock('../../stores/annotations', () => ({ useAnnotationsStore: () => state.annotations }));
state.annotations = reactive({ all: [], demo: [], hidden: false, status: '', selected: null, hovered: null });
// 会话一挂上就会去拉澄清项；本用例不测那条网络链路。
vi.mock('../GoalClarifications.vue', () => ({ default: { setup: () => () => null } }));
vi.mock('../AgentRepairPlanCard.vue', () => ({
  default: {
    props: { data: Object },
    setup(props: { data: { plan_id: string } }, { expose, slots }: {
      expose: (exposed: object) => void;
      slots: Slots;
    }) {
      expose({ taskControl: computed(() => state.control[props.data.plan_id]), togglePause: state.togglePause });
      return () => [
        h('div', { 'data-plan-id': props.data.plan_id }, '修复计划'),
        state.control[props.data.plan_id]?.closing
          ? renderSlot(slots, 'closing', { text: '本轮修复已停止' }, () => [
            h('div', { 'data-e2e': 'repair-closing-message' }, '本轮修复已停止'),
          ])
          : null,
      ];
    },
  },
}));

import Tab from '../AgentChatTab.vue';

let app: App;
let root: HTMLDivElement;

beforeEach(() => {
  state.control = reactive({});
  state.togglePause.mockClear();
  // AgentBotIcon 用 matchMedia 判断减少动态；jsdom 没有，给个静态替身。
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn() })),
  });
  state.viewer = reactive({
    activeRec: null, activeStretch: 'linear', settingsOpen: false, panes: [], recs: [], recsOrdered: [],
    questionRegion: null, roiStats: null, roiSelIndex: () => -1,
  });
  state.chat = reactive({
    messages: [], sending: false, sessionId: 's1', sessions: [], error: '',
    agentStatus: 'idle', pendingImages: [], thinkingProfile: 'standard', thinkingStatus: '',
    activity: { label: '' }, streamTick: 0,
    restoreSession: vi.fn(), refreshSessions: vi.fn(), newSession: vi.fn(), selectSession: vi.fn(),
    deleteSession: vi.fn(), send: vi.fn(), loadHistory: vi.fn(),
    addPendingImage: vi.fn(), removePendingImage: vi.fn(),
  });
  root = document.createElement('div');
  document.body.append(root);
  app = createApp(Tab);
  app.mount(root);
});

afterEach(() => { app.unmount(); root.remove(); localStorage.removeItem('sr.agent.task-view.v1'); });

it('keeps the same collapsed trace row from thinking phase through preparation', async () => {
  state.chat.sending = true;
  state.chat.messages = [
    { seq: 1, role: 'user', content: '准备修复', repairTrace: true },
    { seq: null, role: 'assistant', phase: 'thinking', progress: ['thinking'], streaming: true, reasoning: '', content: '' },
  ];
  await nextTick();
  const row = root.querySelector('.reason-toggle');
  expect(row?.textContent).toContain('深度思考中');
  expect(row?.getAttribute('aria-expanded')).toBe('false');
  state.chat.messages[1].phase = 'tool_call';
  await nextTick();
  expect(root.querySelector('.reason-toggle')).toBe(row);
  state.chat.messages[1].reasoning = '准备计划的过程';
  await nextTick();
  expect(root.querySelector('.reason-toggle')).toBe(row);
  state.chat.messages[1].streaming = false;
  state.chat.messages[1].toolCalls = [{ id: 'p', name: 'prepare_repair', args: {} }];
  state.chat.activity.pending = [{ id: 'p' }];
  await nextTick();
  expect(root.querySelector('.reason-toggle')).toBe(row);
  expect(root.querySelector('.reason-body')).toBeNull();
  expect(root.querySelector('.thinking')).toBeNull();
  expect(root.querySelector('.activity-step')).not.toBeNull();
});

it('shows the stop notice after repair preparation prose and before the next turn', async () => {
  state.chat.sending = true;
  state.control.p = { closing: true };
  state.chat.messages = [
    { seq: 1, role: 'user', content: '准备修复' },
    { seq: 2, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] },
    { seq: 3, role: 'tool', content: '', toolName: 'prepare_repair', toolCallId: 'p', ok: true,
      data: { kind: 'repair_plan.v1', plan_id: 'p' } },
  ];
  await nextTick();
  const card = root.querySelector('[data-plan-id=p]')!;
  expect(card).not.toBeNull();
  expect(root.querySelector('[data-e2e=repair-closing-message]')).toBeNull();
  state.chat.messages.push({ seq: 4, role: 'assistant', content: '已经核对修复前的影像。' });
  await nextTick();
  expect(root.querySelector('[data-e2e=repair-closing-message]')).toBeNull();
  state.chat.sending = false;
  await nextTick();
  await nextTick();
  const closing = root.querySelector('[data-e2e=repair-closing-message]')!;
  const prose = [...root.querySelectorAll('.bubble.assistant')].find(node => node.textContent?.includes('已经核对修复前的影像。'))!;
  expect(prose.compareDocumentPosition(closing) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(root.querySelector('[data-plan-id=p]')).toBe(card);
  state.chat.messages.push({ seq: 5, role: 'user', content: '继续追问' });
  state.chat.sending = true;
  await nextTick();
  const next = [...root.querySelectorAll('.bubble.user')].at(-1)!;
  expect(closing.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

function handoff(autoSend: boolean): void {
  window.dispatchEvent(new CustomEvent('batch-agent-handoff', { detail: {
    text: '请准备修复计划',
    autoSend,
    repairSettings: autoSend ? { inspection_only: true, detection_method: 'smart' } : undefined,
  } }));
}

it('locks the composer while no image is loaded', () => {
  expect(root.querySelector('.at-input-lock')).not.toBeNull();
  expect(root.querySelector('.at-foot')!.classList.contains('locked')).toBe(true);
  expect(root.querySelector('.at-prompts')).toBeNull();
});

it.each([['JXGF07D03', 'GF07'], ['JL1KF02B04', 'KF02']])(
  'inserts the short %s repair draft and keeps user additions before sending', async (satellite, series) => {
  const image = { id: 1, name: 'PAN.tif', stageKind: 'input', W: 40, H: 40,
    sceneId: 'pan', sceneDir: `/scenes/${satellite}_scene_PAN`, thumb: { width: 40, height: 40 } };
  state.viewer.activeRec = image;
  state.viewer.recs = [image];
  state.viewer.recsOrdered = [image];
  await nextTick();

  const prompt = root.querySelector<HTMLButtonElement>('.at-prompt')!;
  const input = root.querySelector<HTMLTextAreaElement>('.at-input')!;
  expect(root.querySelectorAll('.at-prompt')).toHaveLength(2);
  expect(prompt.textContent).toBe('修复并质检');
  prompt.click();
  await nextTick();
  expect(input.value).toBe(`请你开始修复这张${series}图像，最后质检一下修复效果。`);
  expect(document.activeElement).toBe(input);
  expect(input.selectionStart).toBe(input.value.length);
  expect(state.chat.send).not.toHaveBeenCalled();

  const editedDraft = input.value + ' 重点关注左上角的条带。';
  input.value = editedDraft;
  input.dispatchEvent(new Event('input'));
  await nextTick();
  root.querySelector<HTMLButtonElement>('.at-inputbar .cbtn')!.click();
  expect(state.chat.send).toHaveBeenCalledWith(expect.stringContaining(editedDraft));
});

it('offers repair all for the full list even before opening an image', async () => {
  state.viewer.recsOrdered = [{ id: 1, name: '景一' }, { id: 2, name: '景二' }];
  state.viewer.recs = state.viewer.recsOrdered;
  await nextTick();
  const button = [...root.querySelectorAll<HTMLButtonElement>('.at-prompt')]
    .find(prompt => prompt.textContent === '修复全部')!;
  expect(button).toBeDefined();
  button.click();
  await nextTick();
  expect(state.chat.send).toHaveBeenCalledExactlyOnceWith(
    expect.stringContaining('scope=workspace'),
    expect.objectContaining({ repairSettings: expect.objectContaining({ inspection_only: false }) }),
  );
  expect(state.chat.send.mock.calls[0][0]).toContain('未选中或未上屏');
});

it('uses the visible first group and appends a recommendation without sending or losing the draft', async () => {
  const nosr = { id: 1, name: 'PAN_ori.tif', stageKind: 'nosr', W: 40, H: 40,
    sceneId: 'nosr', sceneDir: '/scenes/one', thumb: { width: 40, height: 40 } };
  const sr = { ...nosr, id: 2, name: 'PAN_SR.tif', stageKind: 'product', sceneId: 'sr' };
  const unrelated = { ...sr, id: 3, sceneId: 'other', sceneDir: '/scenes/two' };
  state.viewer.activeRec = nosr;
  state.viewer.recs = [unrelated, nosr, sr];
  state.viewer.recsOrdered = [nosr, unrelated];
  await nextTick();
  const input = root.querySelector<HTMLTextAreaElement>('.at-input')!;
  expect(root.querySelector('.at-prompt')?.textContent).toBe('检查局部模糊');
  input.value = '优先检查影像左上角。';
  input.dispatchEvent(new Event('input'));
  state.viewer.recsOrdered = [nosr, unrelated, sr];
  await nextTick();
  const prompt = root.querySelector<HTMLButtonElement>('.at-prompt')!;
  expect(prompt.textContent).toBe('对比 NOSR 与 SR');
  prompt.click();
  await nextTick();
  expect(input.value).toBe('优先检查影像左上角。 ' + prompt.title);
  expect(document.activeElement).toBe(input);
  expect(state.chat.send).not.toHaveBeenCalled();
  prompt.click();
  expect(input.value).toBe('优先检查影像左上角。 ' + prompt.title);

  state.viewer.recsOrdered = [unrelated, nosr, sr];
  await nextTick();
  expect(root.querySelector('.at-prompt')?.textContent).toBe('检查局部模糊');
  expect(input.value).toContain('对比当前 NOSR 与同组 SR');
  input.value += ' 先给出检查计划。';
  input.dispatchEvent(new Event('input'));
  await nextTick();
  root.querySelector<HTMLButtonElement>('.at-inputbar .cbtn')!.click();
  expect(state.chat.send).toHaveBeenCalledWith(expect.stringContaining('先给出检查计划。'));
});

it('keeps the full multiline draft while reserving Enter for sending', async () => {
  handoff(true);
  await nextTick();
  state.chat.send.mockClear();
  const input = root.querySelector<HTMLTextAreaElement>('.at-input')!;
  const text = '第一行\n第二行\n第三行\n第四行';
  input.value = text;
  input.dispatchEvent(new Event('input'));
  await nextTick();
  expect(root.querySelector('.at-draft-preview')?.getAttribute('aria-hidden')).toBe('true');
  expect(input.value).toBe(text);
  const key = (init: KeyboardEventInit = {}) =>
    new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...init });
  expect(input.dispatchEvent(key({ shiftKey: true }))).toBe(true);
  expect(input.dispatchEvent(key({ isComposing: true }))).toBe(true);
  expect(state.chat.send).not.toHaveBeenCalled();
  expect(input.dispatchEvent(key())).toBe(false);
  expect(state.chat.send).toHaveBeenCalledWith(text);
});

it('unlocks the composer on the auto-sent Agent协助 handoff', async () => {
  handoff(true);
  await nextTick();
  expect(root.querySelector('.at-input-lock')).toBeNull();
  expect(root.querySelector('.at-foot')!.classList.contains('locked')).toBe(false);
  expect(state.chat.send).toHaveBeenCalledTimes(1);
});

it('keeps the composer unlocked after sending the handed-off context', async () => {
  handoff(true);
  await nextTick();
  state.chat.send.mockClear();
  const input = root.querySelector<HTMLTextAreaElement>('.at-input')!;
  expect(input.disabled).toBe(false);
  input.value = '继续追问';
  input.dispatchEvent(new Event('input'));
  await nextTick();   // 等发送键从 disabled 刷新出来
  root.querySelector<HTMLButtonElement>('.cbtn')!.click();
  await nextTick();
  expect(state.chat.send).toHaveBeenCalledTimes(1);
  expect(root.querySelector('.at-input-lock')).toBeNull();
});

it('keeps the Agent assist plan and follow-up in the conversation even with a legacy standalone preference', async () => {
  localStorage.setItem('sr.agent.task-view.v1', 'standalone');
  handoff(true);
  state.chat.sending = true;
  state.chat.messages = [
    { seq: 1, role: 'user', content: '准备修复计划' },
    { seq: 2, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] },
    { seq: 3, role: 'tool', content: '', toolCallId: 'p', toolName: 'prepare_repair', ok: true,
      data: { kind: 'repair_plan.v1', plan_id: 'p' } },
  ];
  await nextTick();
  expect(root.querySelector('.agent-task-pane')).toBeNull();
  expect(root.querySelector('.at-scroll [data-plan-id="p"]')?.textContent).toBe('修复计划');
  expect(root.textContent).not.toMatch(/返回聊天|去 Chat 页继续/);
  state.chat.sending = false;
  await nextTick();
  expect(root.querySelector<HTMLTextAreaElement>('.at-input')?.disabled).toBe(false);
  state.chat.sessionId = 's2';
  state.chat.messages = [];
  await nextTick();
  expect(root.querySelector('.agent-task-pane')).toBeNull();
});

it('shows a blocked plan explanation as a native assistant bubble', async () => {
  state.chat.messages = [
    { seq: 1, role: 'user', content: '准备修复计划' },
    { seq: 2, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] },
    { seq: 3, role: 'tool', content: '', toolCallId: 'p', toolName: 'prepare_repair', ok: true,
      data: { kind: 'repair_plan.v1', plan_id: 'p', status: 'BLOCKED' } },
    { seq: 4, role: 'assistant', content: '**修复计划已生成**，但缺少可信陆地约束，需要处理后再确认。' },
  ];
  await nextTick();
  const bubble = [...root.querySelectorAll('.bubble.assistant')]
    .find(node => node.textContent?.includes('缺少可信陆地约束'));
  expect(bubble).toBeTruthy();
});

it('still folds ready plan commentary instead of duplicating it beside the card', async () => {
  state.chat.messages = [
    { seq: 1, role: 'user', content: '准备修复计划' },
    { seq: 2, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] },
    { seq: 3, role: 'tool', content: '', toolCallId: 'p', toolName: 'prepare_repair', ok: true,
      data: { kind: 'repair_plan.v1', plan_id: 'p', status: 'READY' } },
    { seq: 4, role: 'assistant', content: '**修复计划已就绪**，请确认后启动。' },
  ];
  await nextTick();
  expect([...root.querySelectorAll('.bubble.assistant')]
    .some(node => node.textContent?.includes('修复计划已就绪'))).toBe(false);
});

it('uses the composer button to pause and resume the default Agent assist card', async () => {
  handoff(true);
  state.chat.messages = [
    { seq: 1, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] },
    { seq: 2, role: 'tool', content: '', toolCallId: 'p', toolName: 'prepare_repair', ok: true,
      data: { kind: 'repair_plan.v1', plan_id: 'p' } },
  ];
  const button = () => root.querySelector<HTMLButtonElement>('.at-inputbar .cbtn')!;
  await nextTick();
  expect(button().getAttribute('aria-label')).toBe('发送');
  state.control.p = { icon: 'pause', label: '暂停执行', busy: false };
  await nextTick();
  expect(root.querySelector('.agent-task-pane')).toBeNull();
  expect(button().getAttribute('aria-label')).toBe('暂停执行');
  button().click();
  expect(state.togglePause).toHaveBeenCalledTimes(1);
  state.control.p = { icon: 'square', label: '正在暂停…', busy: true };
  await nextTick();
  expect(button().disabled).toBe(true);
  state.control.p = { icon: 'play', label: '继续执行', busy: false };
  await nextTick();
  expect(button().getAttribute('aria-label')).toBe('继续执行');
  button().click();
  expect(state.togglePause).toHaveBeenCalledTimes(2);
  state.chat.messages = [];
  await nextTick();
  expect(button().getAttribute('aria-label')).toBe('发送');
});
