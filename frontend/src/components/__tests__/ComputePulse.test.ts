// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';

const stores = vi.hoisted(() => ({
  batch: { snapshot: null as { goal: { status: string; phase: string; finished_at?: number | null; updated_at?: number };
    counts?: { eligible: number; detected: number; submitted: number; verified: number } } | null, isDone: false },
  queue: { tasks: [] as { state: string; job_id: number; updated_at?: number; finished_at?: number | null }[],
    error: null, serverNowSeconds: () => Date.now() / 1000 },
  fetchGpu: vi.fn(),
}));
vi.mock('../../stores/batchGoal', () => ({ useBatchGoalStore: () => stores.batch }));
vi.mock('../../stores/queue', async importOriginal => ({
  ...await importOriginal<typeof import('../../stores/queue')>(),
  useQueueStore: () => stores.queue,
}));
vi.mock('../../lib/gpuTelemetry', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/gpuTelemetry')>(),
  fetchGpuTelemetry: stores.fetchGpu,
}));
import ComputePulse from '../ComputePulse.vue';

it('clears a settled batch after 30 seconds even when the snapshot stays attached', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  stores.batch = reactive({ snapshot: { goal: { status: 'RUNNING', phase: 'monitoring' },
    counts: { eligible: 1, detected: 1, submitted: 1, verified: 0 } }, isDone: false });
  stores.queue = reactive({ ...stores.queue, tasks: [], error: null });
  const host = document.createElement('div');
  const app = createApp({ render: () => h(ComputePulse, { visible: true }) });
  app.mount(host);
  const status = () => host.querySelector('.pulse-toggle-status')?.textContent?.trim();
  try {
    expect(status()).toBe('运行中');
    const finished = {
      goal: { status: 'COMPLETED', phase: 'done', finished_at: Date.now() / 1000 },
      counts: { eligible: 1, detected: 1, submitted: 1, verified: 1 },
    };
    stores.batch.snapshot = finished;
    stores.batch.isDone = true;
    await nextTick();
    expect(status()).toBe('已完成');
    expect(host.querySelector('.pulse-tracks')).not.toBeNull();
    await vi.advanceTimersByTimeAsync(29_999);
    expect(status()).toBe('已完成');
    await vi.advanceTimersByTimeAsync(1);
    expect(status()).toBe('空闲');
    expect(host.querySelector('.pulse-tracks')).toBeNull();
    stores.batch.snapshot = { ...finished, goal: { ...finished.goal, updated_at: Date.now() / 1000 } };
    await nextTick();
    expect(status()).toBe('空闲');
    expect(stores.batch.snapshot.goal.status).toBe('COMPLETED');
  } finally {
    app.unmount();
    hidden.mockRestore();
    vi.useRealTimers();
  }
});

it('shows a recently completed single SR job until the next job takes priority', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  stores.batch = reactive({ snapshot: null, isDone: false });
  const first = { state: 'COMPLETED', job_id: 42, finished_at: Date.now() / 1000 };
  stores.queue = reactive({ ...stores.queue, tasks: [first], error: null });
  const host = document.createElement('div');
  const app = createApp({ render: () => h(ComputePulse, { visible: true }) });
  app.mount(host);
  const status = () => host.querySelector('.pulse-toggle-status')?.textContent?.trim();
  try {
    expect(status()).toBe('已完成');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('Job #42');
    await vi.advanceTimersByTimeAsync(5000);
    stores.queue.tasks = [first, { state: 'PENDING', job_id: 43 }];
    await nextTick();
    expect(status()).toBe('排队中');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('Job #43');
    await vi.advanceTimersByTimeAsync(1000);
    stores.queue.tasks[1] = { state: 'COMPLETED', job_id: 43, finished_at: Date.now() / 1000 };
    await nextTick();
    expect(status()).toBe('已完成');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('Job #43');
    await vi.advanceTimersByTimeAsync(30_000);
    expect(status()).toBe('空闲');
  } finally {
    app.unmount();
    hidden.mockRestore();
    vi.useRealTimers();
  }
});

it('filters blocked history while following active SR jobs and batches', async () => {
  const historical = { goal: { status: 'BLOCKED', phase: 'blocked' } };
  stores.batch = reactive({ snapshot: historical, isDone: true });
  stores.queue = reactive({ ...stores.queue, tasks: [], error: null });
  const host = document.createElement('div');
  const app = createApp({ render: () => h(ComputePulse, { visible: true }) });
  app.mount(host);
  try {
    host.querySelector<HTMLButtonElement>('.pulse-toggle')!.click();
    await nextTick();
    const status = () => host.querySelector('.pulse-toggle-status')?.textContent?.trim();
    expect(status()).toBe('空闲');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('暂无活动作业');
    expect(host.querySelector('.pulse-tracks')).toBeNull();

    stores.queue.tasks = [{ state: 'PENDING', job_id: 42 }];
    await nextTick();
    expect(status()).toBe('排队中');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('Job #42');
    expect(stores.batch.snapshot).toEqual(historical);

    stores.batch.snapshot = { goal: { status: 'PAUSED', phase: 'paused' } };
    stores.batch.isDone = false;
    stores.queue.tasks = [{ state: 'RUNNING', job_id: 43 }];
    await nextTick();
    expect(status()).toBe('运行中');
    expect(host.querySelector('.pulse-job')?.textContent).toContain('Job #43');

    stores.batch.snapshot = historical;
    stores.queue.tasks = [{ state: 'UNKNOWN', job_id: 44, updated_at: Date.now() / 1000 }];
    await nextTick();
    expect(status()).toBe('状态待确认');
    expect(host.querySelector('.pulse-dot.attention')).not.toBeNull();
    expect(host.querySelector('.pulse-dot.live')).toBeNull();
    stores.queue.tasks[0].updated_at! -= 16 * 60;
    await nextTick();
    expect(status()).toBe('空闲');

    stores.queue.tasks = [];
    stores.batch.snapshot = { goal: { status: 'WAITING_EXTERNAL', phase: 'waiting_review' },
      counts: { eligible: 1, detected: 1, submitted: 1, verified: 0 } };
    stores.batch.isDone = false;
    await nextTick();
    expect(status()).toBe('等待掩码复核');
    expect(host.querySelector('.pulse-tracks')).not.toBeNull();
    const progress = [...host.querySelectorAll('[role="progressbar"]')];
    expect(progress.map(row => row.getAttribute('aria-valuenow'))).toEqual(['1', '1', '0']);
  } finally {
    app.unmount();
  }
});

it('keeps running SR separate from an unavailable sample and restores exact GPU totals', async () => {
  vi.useFakeTimers();
  const visible = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const gib = 1024 ** 3;
  const device = (index: number, total: number, used: number) => ({
    uuid: `gpu-${index}`, name: 'GPU', index, total_bytes: total * gib, used_bytes: used * gib,
    sr_bytes: 0, agent_bytes: 0, other_bytes: used * gib, free_bytes: (total - used) * gib,
    process_complete: false,
  });
  stores.fetchGpu.mockResolvedValueOnce({
    nodes: [{ node: 'node81-135', state: 'unavailable', gpus: [] }],
  }).mockResolvedValue({
    agent_node: 'node81-135', sr_attribution_known: true,
    nodes: [{ node: 'node81-135', state: 'ok', source: 'nvidia-smi', gpus: [device(0, 24, 11), device(1, 40, 9)] }],
  });
  stores.batch = reactive({ snapshot: { goal: { status: 'RUNNING', phase: 'dispatching' },
    counts: { eligible: 1, detected: 1, submitted: 1, verified: 0 } }, isDone: false });
  stores.queue = reactive({ ...stores.queue, tasks: [], error: null });
  const host = document.createElement('div');
  const app = createApp({ render: () => h(ComputePulse, { visible: true }) });
  app.mount(host);
  try {
    host.querySelector<HTMLButtonElement>('.pulse-toggle')!.click();
    await nextTick();
    await vi.advanceTimersByTimeAsync(600);
    expect(host.querySelector('.pulse-dot.live')).not.toBeNull();
    expect(host.querySelector('.pulse-empty')?.textContent?.trim()).toBe('数据不可用');
    expect(host.querySelector('.pulse-headline')).toBeNull();
    expect(host.querySelector('.pulse-metric-value')).toBeNull();

    await vi.advanceTimersByTimeAsync(2100);
    expect(host.querySelector('.pulse-headline strong')?.textContent).toBe('20.0');
    expect(host.querySelector('.pulse-total')?.textContent).toContain('64.0');
    expect(host.querySelectorAll('.pulse-gpu')).toHaveLength(2);
    expect(host.querySelector('.pulse-legend')?.textContent).toContain('待归属');
    expect(host.querySelector('.pulse-metric-value')).toBeNull();
  } finally {
    app.unmount();
    stores.fetchGpu.mockReset();
    visible.mockRestore();
    vi.useRealTimers();
  }
});

it('switches capacity atomically and qualifies incomplete attribution; expires stale samples', async () => {
  vi.useFakeTimers();
  const visible = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const gib = 1024 ** 3;
  const gpu = (uuid: string, used: number, sr: number) => ({
    uuid, name: 'GPU', index: 0, total_bytes: 32 * gib, used_bytes: used * gib, sr_bytes: sr * gib,
    agent_bytes: 0, other_bytes: (used - sr) * gib, free_bytes: (32 - used) * gib, process_complete: true,
  });
  const sample = (used: number, sr: number, remote: boolean) => ({
    sampled_at: Date.now() / 1000, agent_node: 'local', sr_attribution_known: remote,
    nodes: [
      { node: 'local', state: 'ok', sampled_at: Date.now() / 1000, agent_configured: false, gpus: [gpu('a', used, sr)] },
      { node: 'remote', state: remote ? 'ok' : 'unavailable', agent_configured: false,
        gpus: remote ? [gpu('b', 25, 0)] : [] },
    ],
  });
  stores.fetchGpu.mockResolvedValueOnce(sample(30, 11, true))
    .mockResolvedValueOnce(sample(20, 8, false))
    .mockRejectedValue(new Error('offline'));
  stores.batch = reactive({ snapshot: null, isDone: false });
  stores.queue = reactive({ ...stores.queue, tasks: [], error: null });
  const visibility = reactive({ shown: true });
  const host = document.createElement('div');
  const app = createApp({ render: () => h(ComputePulse, { visible: visibility.shown }) });
  app.mount(host);
  try {
    host.querySelector<HTMLButtonElement>('.pulse-toggle')!.click();
    await vi.advanceTimersByTimeAsync(600);
    expect(host.querySelector('.pulse-headline strong')?.textContent).toBe('55.0');
    await vi.advanceTimersByTimeAsync(1900);
    expect(host.querySelector('.pulse-headline strong')?.textContent).toBe('20.0');
    expect(host.querySelector('.pulse-total')?.textContent).toContain('32.0');
    expect(host.querySelector('.pulse-legend')?.textContent).toContain('≥ 8.0 GB');
    const details = host.querySelector('.pulse-gpu')?.getAttribute('aria-label');
    expect(details).toContain('SR：≥ 8.0 GB');
    expect(details).toContain('Agent：待归属');
    expect(details).toContain('采样时间');

    await vi.advanceTimersByTimeAsync(2000);
    expect(host.querySelector('.pulse-memory-note')?.textContent).toContain('上次采样');
    expect(host.querySelector('.pulse-headline strong')?.textContent).toBe('20.0');
    await vi.advanceTimersByTimeAsync(18000);
    expect(host.querySelector('.pulse-headline')).toBeNull();
    expect(host.querySelector('.pulse-empty')?.textContent).toContain('数据不可用');

    visibility.shown = false;
    await nextTick();
    expect(host.querySelector<HTMLButtonElement>('.pulse-toggle')?.disabled).toBe(true);
    expect(host.querySelector('.pulse-toggle')?.getAttribute('aria-expanded')).toBe('false');
    const polls = stores.fetchGpu.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30000);
    expect(stores.fetchGpu).toHaveBeenCalledTimes(polls);
  } finally {
    app.unmount();
    stores.fetchGpu.mockReset();
    visible.mockRestore();
    vi.useRealTimers();
  }
});
