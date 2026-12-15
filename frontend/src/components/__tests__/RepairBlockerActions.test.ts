// @vitest-environment jsdom
import { createApp, h, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import RepairBlockerActions from '../RepairBlockerActions.vue';

const mocks = vi.hoisted(() => ({
  lookup: vi.fn(), cancel: vi.fn(), snapshot: vi.fn(), select: vi.fn(),
}));
vi.mock('../../lib/api', () => ({
  apiRepairBlockers: mocks.lookup, apiBatchControl: mocks.cancel,
  apiBatchSnapshot: mocks.snapshot, loadSrConfig: () => ({}),
}));
vi.mock('../../stores/chat', () => ({ useChatStore: () => ({
  selectSession: mocks.select, sending: false, sessionId: 'other',
}) }));

it('jumps to the owner and rechecks it before cancelling only the confirmed batch', async () => {
  const owner = { session_id: 'other', title: '占用计划', goal_id: 'batch-a', status: 'RUNNING' };
  mocks.lookup.mockResolvedValue([owner]);
  mocks.snapshot.mockResolvedValue({ goal: { session_id: 'other', control_revision: 7 } });
  mocks.cancel.mockResolvedValue({ goal: { status: 'CANCELLED' } });
  const root = document.createElement('div');
  const app = createApp(() => h(RepairBlockerActions, { sceneId: 'pan' }));
  app.mount(root);
  const button = (text: string) => [...root.querySelectorAll('button')].find(el => el.textContent === text);
  await vi.waitFor(() => expect(button('打开所属对话')).toBeDefined());
  button('打开所属对话')!.click();
  expect(mocks.select).toHaveBeenCalledWith('other');
  button('取消占用计划')!.click();
  await nextTick();
  expect(mocks.cancel).not.toHaveBeenCalled();
  button('确认取消整批')!.click();
  await vi.waitFor(() => expect(mocks.cancel).toHaveBeenCalledWith({}, 'batch-a', 'cancel', 7));
  expect(mocks.lookup).toHaveBeenCalledTimes(2);
  expect(button('取消占用计划')).toBeUndefined();
  app.unmount();
});
