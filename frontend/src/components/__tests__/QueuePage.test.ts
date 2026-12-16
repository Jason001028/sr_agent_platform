// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, nextTick, reactive } from 'vue';
import { createPinia } from 'pinia';
import { useExperiments } from '../../stores/srExperiments';
import { useMessageCenterStore } from '../../stores/messageCenter';
import type { QueueTask } from '../../lib/api';

const state = vi.hoisted(() => ({ queue: undefined as unknown, timing: vi.fn(), download: vi.fn() }));
vi.mock('vue-router', () => ({ useRoute: () => ({ hash: '' }) }));
const viewer = vi.hoisted(() => ({ autoSubmission: true }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => viewer }));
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

it('offers paired tests only in manual mode and keeps a failed round in the message center', async () => {
  state.queue = reactive({ tasks: [], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn(),
    draft: { from: 'viewer', lq_path: '/DiskArray/GF' } });
  const root = document.createElement('div');
  const pinia = createPinia();
  const app = createApp(QueuePage).use(pinia);
  viewer.autoSubmission = false;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({
    job: '31', rows: [{ mode: 'recursive', index: 2, state: 'FAILED', error: '空间不足' }],
    counts: { recursive: 2, iterative: 5 }, finished: true,
  }))));
  try {
    app.mount(root);
    await nextTick();
    const toggle = root.querySelector<HTMLInputElement>('.qp-form input[type=checkbox]')!;
    toggle.checked = true;
    toggle.dispatchEvent(new Event('change', { bubbles: true }));
    await nextTick();
    expect(root.textContent).toContain('迭代超分轮数');
    expect(root.textContent).not.toContain('mask_path');
    root.querySelector<HTMLButtonElement>('.qp-submit-row button')!.click();
    await vi.waitFor(() => expect(useExperiments(pinia).jobs.length).toBe(1));
    expect(root.textContent).toContain('递归超分 2/2');
    expect(useMessageCenterStore(pinia).messages[0].reason).toBe('空间不足');
  } finally {
    vi.unstubAllGlobals();
    viewer.autoSubmission = true;
    app.unmount();
  }
});

it('toggles the failure details below the status without showing details from a prior attempt', async () => {
  const reason = 'Mask dimensions match neither body nor NOSR';
  const task = { task_id: 1, job_id: 42, state: 'FAILED', fingerprint: 'fp', failure_reason: reason,
    params: { lq_path: '/DiskArray/scene', sr_scale: 2 }, created_at: 0 } as QueueTask;
  const queue = reactive({ tasks: [task], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn(), serverNowSeconds: () => 0 });
  state.queue = queue;
  const root = document.createElement('div');
  const app = createApp(QueuePage).use(createPinia());
  app.mount(root);
  try {
    const label = root.querySelector<HTMLButtonElement>('.failure-tag')!;
    expect(root.textContent).not.toContain('GF 全局超分对照实验');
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
  const app = createApp(QueuePage).use(createPinia());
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
