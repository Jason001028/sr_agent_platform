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

it('replots completed iterative rounds even if the recursive arm failed', async () => {
  viewer.autoSubmission = true;
  state.queue = reactive({ tasks: [], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn() });
  const pinia = createPinia();
  const root = document.createElement('div');
  const app = createApp(QueuePage).use(pinia);
  const experiments = useExperiments(pinia);
  experiments.jobs.push({ job: '104', source: '/GF/PAN.tif', directory: '/results', finished: true,
    counts: { iterative: 1, recursive: 1 }, rows: [
      { mode: 'recursive', index: 1, state: 'FAILED', output: '', error: 'OOM' },
      { mode: 'iterative', index: 1, state: 'COMPLETED', output: 'round1.tif' },
    ] });
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({
    job: '105', report_for: '104', rounds: [1], rows: [], finished: true,
  }))));
  try {
    app.mount(root);
    await nextTick();
    root.querySelector<HTMLButtonElement>('.experiment-head button')!.click();
    await vi.waitFor(() => expect(root.textContent).toContain('迭代补图 · 来源 #104'));
    expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body)).report_for).toBe('104');
  } finally {
    app.unmount();
    vi.unstubAllGlobals();
    localStorage.clear();
  }
});

it('offers paired tests only in manual mode and keeps a failed round in the message center', async () => {
  state.queue = reactive({ tasks: [], list: vi.fn(), connect: vi.fn(), disconnect: vi.fn(),
    draft: { from: 'viewer', lq_path: '/DiskArray/GF' } });
  const root = document.createElement('div');
  const pinia = createPinia();
  const app = createApp(QueuePage).use(pinia);
  viewer.autoSubmission = false;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({
    job: '31', model: 'Espan2-50-newSRv3.pth', rows: [{ mode: 'recursive', index: 2, state: 'FAILED', error: '空间不足' }],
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
    const model = root.querySelector<HTMLSelectElement>('[data-e2e="experiment-model"]')!;
    expect(model.value).toBe('Espan3.pth');
    expect(Array.from(model.options, option => option.value)).toContain('Espan2-40w-newSRv4-261221.pth');
    model.value = 'Espan2-50-newSRv3.pth';
    model.dispatchEvent(new Event('change'));
    const normalize = root.querySelector<HTMLInputElement>('[data-e2e="experiment-uint16"]')!;
    normalize.checked = true;
    normalize.dispatchEvent(new Event('change', { bubbles: true }));
    const rounds = root.querySelector<HTMLInputElement>('.qp-form input[max="3"]')!;
    rounds.value = '0';
    rounds.dispatchEvent(new Event('input'));
    await nextTick();
    expect(root.textContent).toContain('提交迭代测试');
    root.querySelector<HTMLButtonElement>('.qp-submit-row button')!.click();
    await vi.waitFor(() => expect(useExperiments(pinia).jobs.length).toBe(1));
    expect(JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body))).toMatchObject({ model: model.value, recursive: 0, normalize_uint16: true });
    expect(root.querySelector('.experiment')!.textContent).toContain(model.value);
    expect(root.textContent).toContain('递归超分 2/2');
    root.querySelector<HTMLButtonElement>('.experiment-head button')!.click();
    await nextTick();
    expect(root.querySelector('.experiment')).toBeNull();
    expect(Object.keys(localStorage).filter(k => k.startsWith('sr-experiments:'))
      .some(k => JSON.parse(localStorage.getItem(k)!).includes('31'))).toBe(false);
    expect(useMessageCenterStore(pinia).messages[0].reason).toBe('空间不足');
    const sweep = root.querySelectorAll<HTMLInputElement>('.qp-form input[type=checkbox]')[1];
    sweep.checked = true;
    sweep.dispatchEvent(new Event('change'));
    await nextTick();
    const path = root.querySelector<HTMLInputElement>('.qp-form input[placeholder="/DiskArray/…"]')!;
    path.value = '/DiskArray/results';
    path.dispatchEvent(new Event('input'));
    await nextTick();
    vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify({ job: '32', rows: [], finished: true })));
    root.querySelector<HTMLButtonElement>('.qp-submit-row button')!.click();
    await vi.waitFor(() => expect(useExperiments(pinia).jobs[0]?.job).toBe('32'));
    expect(JSON.parse(String(vi.mocked(fetch).mock.calls[1][1]?.body))).toEqual({
      lq_path: '/DiskArray/GF', dn_sweep: true, output_dir: path.value, model: model.value,
    });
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

it('polls independently and keeps a stopped experiment dismissed after a late response', async () => {
  const experiments = useExperiments(createPinia());
  const job = (job: string, finished = false) => ({ job, finished, rows: [] });
  const reply = (data: object) => new Response(JSON.stringify(data));
  let release!: (response: Response) => void;
  const slow = new Promise<Response>(resolve => { release = resolve; });
  const fetcher = vi.fn().mockResolvedValueOnce(reply(job('11'))).mockResolvedValueOnce(reply(job('12')))
    .mockReturnValueOnce(slow).mockResolvedValueOnce(reply(job('12', true)))
    .mockResolvedValueOnce(reply({ ...job('11', true), cancelled: true }));
  vi.stubGlobal('fetch', fetcher);
  vi.stubGlobal('confirm', () => true);
  try {
    await experiments.submit('/one', 1, 1);
    await experiments.submit('/two', 1, 1);
    const polling = experiments.poll();
    await vi.waitFor(() => expect(experiments.jobs.find(j => j.job === '12')?.finished).toBe(true));
    await experiments.cancel('11');
    expect(fetcher.mock.calls[4][0]).toContain('/11/cancel');
    experiments.dismiss();
    release(reply(job('11')));
    await polling;
    expect(experiments.jobs).toHaveLength(0);
  } finally { vi.unstubAllGlobals(); }
});
