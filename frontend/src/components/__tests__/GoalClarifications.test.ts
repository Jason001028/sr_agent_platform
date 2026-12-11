// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, h, nextTick } from 'vue';
import type { App } from 'vue';

vi.mock('../../lib/api.js', () => ({
  loadSrConfig: vi.fn(() => ({})),
  apiSessionGoals: vi.fn(),
  apiRespondClarification: vi.fn(),
}));

import GoalClarifications from '../GoalClarifications.vue';
import { apiSessionGoals } from '../../lib/api.js';

let app: App | undefined;
let root: HTMLDivElement;

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(apiSessionGoals).mockResolvedValue([] as never);
  root = document.createElement('div');
  document.body.append(root);
});

afterEach(() => {
  app?.unmount();
  app = undefined;
  root.remove();
});

async function mount(sessionId = 's') {
  app = createApp({ render: () => h(GoalClarifications, { sessionId }) });
  app.mount(root);
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    await nextTick();
  }
}

const goal = (status: string, clarifications: unknown[] = []) => ({
  goal_id: 'g', status, version: 1, clarifications,
});

it('shows an error and retry entry when a waiting goal has no actionable clarification', async () => {
  vi.mocked(apiSessionGoals).mockResolvedValue([goal('WAITING_USER')] as never);
  await mount();
  const notice = root.querySelector('[data-e2e=clarification-missing]');
  expect(notice?.textContent).toContain('没有读到可回答的问题');
  const calls = vi.mocked(apiSessionGoals).mock.calls.length;
  notice!.querySelector<HTMLButtonElement>('button')!.click();
  for (let i = 0; i < 4; i++) { await Promise.resolve(); await nextTick(); }
  expect(apiSessionGoals).toHaveBeenCalledTimes(calls + 1);
});

it('does not show the error while an answerable clarification exists', async () => {
  vi.mocked(apiSessionGoals).mockResolvedValue([goal('WAITING_USER', [{
    clarification_id: 'c1', status: 'PENDING', question: '选择范围？',
    options: [{ id: 'a', label: '当前影像' }], allow_free_text: false,
  }])] as never);
  await mount();
  expect(root.querySelector('[data-e2e=clarification-missing]')).toBeNull();
  expect(root.textContent).toContain('选择范围？');
});

it('treats an answered-but-still-waiting goal as missing an actionable row', async () => {
  vi.mocked(apiSessionGoals).mockResolvedValue([goal('WAITING_USER', [{
    clarification_id: 'c1', status: 'ANSWERED', question: '选择范围？',
    answer: { selected_option_id: 'a', answer_text: '' },
    options: [{ id: 'a', label: '当前影像' }], allow_free_text: false,
  }])] as never);
  await mount();
  expect(root.querySelector('[data-e2e=clarification-missing]')).not.toBeNull();
});
