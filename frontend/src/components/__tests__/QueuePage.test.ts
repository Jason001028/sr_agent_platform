// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, nextTick, reactive } from 'vue';
import type { QueueTask } from '../../lib/api';

const state = vi.hoisted(() => ({ queue: undefined as unknown, timing: vi.fn(), download: vi.fn() }));
vi.mock('vue-router', () => ({ useRoute: () => ({ hash: '' }) }));
vi.mock('../../lib/api.js', async (original) => ({
  ...await original<typeof import('../../lib/api')>(),
  apiQueueTimingReport: state.timing,
}));
vi.mock('../../lib/saver.js', () => ({ downloadBlob: state.download }));
vi.mock('../../stores/queue.js', async (original) => ({
  ...await original<typeof import('../../stores/queue')>(),
  useQueueStore: () => state.queue,
}));
import QueuePage from '../../pages/QueuePage.vue';

it('toggles the failure details below the status without showing details from a prior attempt', async () => {
  const reason = 'Mask dimensions match neither body nor NOSR';
  const task = { task_id: 1, job_id: 42, state: 'FAILED', fingerprint: 'fp', failure_reason: reason,
    params: { lq_path: '/DiskArray/scene', sr_scale: 2 }, created_at: 0 } as QueueTask;
  const queue = reactive({ tasks: [task], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), serverNowSeconds: () => 0 });
  state.queue = queue;
  const root = document.createElement('div');
  const app = createApp(QueuePage);
  app.mount(root);
  try {
    const label = root.querySelector<HTMLButtonElement>('.failure-tag')!;
    expect(label.getAttribute('aria-expanded')).toBe('false');
    label.click(); await nextTick();
    expect(root.querySelector('.failure-panel')?.textContent).toContain(reason);
    label.click(); await nextTick();
    expect(root.querySelector('.failure-panel')).toBeNull();
    label.click(); await nextTick();
    queue.tasks = [{ ...task, job_id: 43, failure_reason: 'another attempt' }];
    await nextTick();
    expect(root.querySelector('.failure-panel')).toBeNull();
  } finally {
    app.unmount();
  }
});

it('downloads this job attempt from the actions cell and exposes the full parameters on hover', async () => {
  const lqPath = '/DiskArray/long/scene/path';
  const maskPath = `${lqPath}/publication_mask.tif`;
  const task = { task_id: 5, job_id: 42, state: 'COMPLETED', fingerprint: 'fp',
    params: { lq_path: lqPath, mask_path: maskPath, sr_scale: 2, suffix: 'test' }, created_at: 0 } as QueueTask;
  state.queue = reactive({ tasks: [task], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), serverNowSeconds: () => 0 });
  const report = new Blob(['timing report'], { type: 'text/plain' });
  state.timing.mockResolvedValueOnce(report);
  const root = document.createElement('div');
  const app = createApp(QueuePage);
  app.mount(root);
  try {
    const button = root.querySelector<HTMLButtonElement>('.qp-ops button[title="下载 SR 耗时报告（TXT）"]')!;
    expect(button.textContent).toBe('下载');
    expect(root.querySelector('td.params')?.getAttribute('title')).toContain(maskPath);
    button.click();
    await nextTick();
    expect(state.timing).toHaveBeenCalledWith(expect.anything(), 5, 42);
    expect(state.download).toHaveBeenCalledWith(report, 'sr-timing-5-42.txt');
  } finally {
    app.unmount();
  }
});
