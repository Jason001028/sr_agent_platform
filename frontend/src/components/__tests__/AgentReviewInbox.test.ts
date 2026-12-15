// @vitest-environment jsdom
import { createApp, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import AgentReviewInbox from '../AgentReviewInbox.vue';

const actions = vi.hoisted(() => ({
  list: vi.fn(), mask: vi.fn(), quality: vi.fn(), push: vi.fn(),
}));
vi.mock('../../lib/batchQuality', () => ({ pendingReviews: actions.list }));
vi.mock('../../lib/batchDock', () => ({ requestMaskReview: actions.mask, requestQualityReview: actions.quality }));
vi.mock('../../router', () => ({ default: { push: actions.push } }));
vi.mock('../../stores/batchGoal', () => ({
  useBatchGoalStore: () => ({ goalId: 'earlier', selectGoal: async (id: string) => id === 'earlier' }),
}));

it.each(['quality', 'mask'])('opens the original %s task from an earlier plan', async kind => {
  actions.list.mockResolvedValue([{ kind, goal_id: 'earlier', item_id: 'scene', name: 'PAN', review_id: 'r1' }]);
  const root = document.createElement('div');
  const app = createApp(AgentReviewInbox, { session: 's1' });
  app.mount(root);
  try {
    root.querySelector('button')!.click();
    await nextTick();
    await nextTick();
    expect(actions.list).toHaveBeenCalledWith('s1', 0);
    root.querySelector<HTMLButtonElement>('.entry')!.click();
    await vi.waitFor(() => {
      expect(actions.push).toHaveBeenCalledWith('/viewer');
      if (kind === 'mask') expect(actions.mask).toHaveBeenCalledWith('earlier', 'scene');
      else expect(actions.quality).toHaveBeenCalledWith('scene', undefined, 'earlier', 'r1');
    });
  } finally { app.unmount(); }
});
