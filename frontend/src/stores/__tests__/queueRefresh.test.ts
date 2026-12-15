// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { expect, it, vi } from 'vitest';
vi.mock('../../lib/api.js', () => ({ apiListQueue: vi.fn(), apiSubmitQueue: vi.fn(), apiCancelQueue: vi.fn(), subscribeQueueEvents: vi.fn() }));
import { apiListQueue, subscribeQueueEvents } from '../../lib/api';
import type { QueueTask } from '../../lib/api';
import { mergeJobUpdate, taskElapsed, useQueueStore } from '../queue';
it('stops timing at composition while the same job continues QC', () => {
  setActivePinia(createPinia());
  vi.mocked(subscribeQueueEvents).mockReturnValueOnce(() => {});
  const queue = useQueueStore();
  queue.tasks = [{ task_id: 1, job_id: 42, state: 'RUNNING', started_at: 1000, sr_elapsed_seconds: null } as QueueTask];
  queue.connect();
  const receive = vi.mocked(subscribeQueueEvents).mock.calls[0][1];
  receive({ type: 'sr_elapsed', task_id: 1, job_id: 41, seconds: 99 });
  expect(taskElapsed(queue.tasks[0], 1012)).toEqual({ seconds: 12, running: true });
  receive({ type: 'sr_elapsed', task_id: 1, job_id: 42, seconds: 12.5 });
  expect(queue.tasks[0].state).toBe('RUNNING');
  expect(taskElapsed(queue.tasks[0], 1100)).toEqual({ seconds: 13, running: false });
  queue.disconnect();
});
it('serializes concurrent list requests and publishes only the trailing refresh', async () => {
  setActivePinia(createPinia());
  type Snapshot = Awaited<ReturnType<typeof apiListQueue>>;
  let resolveOld!: (snapshot: Snapshot) => void;
  let resolveNew!: (snapshot: Snapshot) => void;
  vi.mocked(apiListQueue).mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }))
    .mockImplementationOnce(() => new Promise(resolve => { resolveNew = resolve; }));
  const queue = useQueueStore(); const first = queue.list();
  const others = Array.from({ length: 50 }, () => queue.list());
  expect(apiListQueue).toHaveBeenCalledTimes(1);
  resolveOld({ tasks: [{ task_id: 1 } as QueueTask] }); await Promise.resolve(); await Promise.resolve();
  expect(queue.tasks).toEqual([]); expect(apiListQueue).toHaveBeenCalledTimes(2);
  resolveNew({ tasks: [{ task_id: 2 } as QueueTask] }); await Promise.all([first, ...others]);
  expect(queue.tasks.map(t => t.task_id)).toEqual([2]); expect(queue.loading).toBe(false);
});

it('keeps the running and finished durations on the server clock with a skewed browser', async () => {
  setActivePinia(createPinia());
  const browserClock = vi.spyOn(Date, 'now').mockReturnValue(1_080_000);
  const monotonic = vi.spyOn(performance, 'now').mockReturnValue(5_000);
  try {
    const running = { task_id: 1, job_id: 42, state: 'RUNNING', started_at: 1000 } as QueueTask;
    vi.mocked(apiListQueue).mockResolvedValueOnce({ tasks: [running], server_now: 1128 });
    const queue = useQueueStore();
    await queue.list();
    expect(taskElapsed(queue.tasks[0], Date.now() / 1000)?.seconds).toBe(80);
    expect(taskElapsed(queue.tasks[0], queue.serverNowSeconds(5000))?.seconds).toBe(128);
    browserClock.mockReturnValue(950_000);
    expect(taskElapsed(queue.tasks[0], queue.serverNowSeconds(6000))?.seconds).toBe(129);
    const [finished] = mergeJobUpdate(queue.tasks, {
      type: 'job_update', task_id: 1, job_id: 42, state: 'COMPLETED', prev_state: 'RUNNING',
      ok: true, error: null, started_at: 1000, finished_at: 1129,
    });
    expect(taskElapsed(finished, queue.serverNowSeconds(6000))).toEqual({ seconds: 129, running: false });
  } finally {
    browserClock.mockRestore();
    monotonic.mockRestore();
  }
});
