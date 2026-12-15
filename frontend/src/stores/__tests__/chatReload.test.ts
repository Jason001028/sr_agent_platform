// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { createPinia, disposePinia, setActivePinia } from 'pinia';
import { useChatStore } from '../chat';

afterEach(() => {
  sessionStorage.clear();
  vi.unstubAllGlobals();
});

it('restores the selected session and waits for Continue before reconciling its original turn', async () => {
  const sid = 'scene-review';
  let requestId = '';
  let requestStarted!: () => void;
  let stopStream!: () => void;
  const started = new Promise<void>(resolve => { requestStarted = resolve; });
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      requestId = JSON.parse(init.body as string).request_id;
      requestStarted();
      return new Promise<Response>(resolve => {
        stopStream = () => resolve(new Response('{}', { status: 400 }));
      });
    }
    if (url.endsWith('/usage')) return Response.json({ usage: null });
    if (url.includes('?request_id=')) return Response.json({
      run: { run_id: 'original-run', status: 'succeeded' },
      messages: [{ seq: 2, role: 'assistant', content: '已恢复结果' }],
    });
    return Response.json({ messages: [{ seq: 1, role: 'user', content: '检查当前景' }] });
  });
  vi.stubGlobal('fetch', fetch);

  const first = createPinia();
  setActivePinia(first);
  const beforeReload = useChatStore();
  beforeReload.sessionId = sid;
  const live = beforeReload.send('检查当前景');
  await started;

  const second = createPinia();
  setActivePinia(second);
  const afterReload = useChatStore();
  try {
    await afterReload.restoreSession();
    expect(afterReload.sessionId).toBe(sid);
    expect(afterReload.messages[0].content).toBe('检查当前景');
    expect(afterReload.recovery).toMatchObject({ waiting: true, requestId });
    expect(fetch.mock.calls.some(([url]) => url.includes('?request_id='))).toBe(false);

    await afterReload.reconcileTurn();
    expect(afterReload.recovery?.resolved).toBe(true);
    expect(afterReload.messages[0].content).toBe('已恢复结果');
    expect(fetch.mock.calls.some(([url]) => url.endsWith(`?request_id=${requestId}`))).toBe(true);
    expect(fetch.mock.calls.filter(([, options]) => options?.method === 'POST')).toHaveLength(1);
  } finally {
    stopStream();
    await live;
    disposePinia(first);
    disposePinia(second);
  }
});

it('keeps polling an interrupted stream until the original turn completes', async () => {
  vi.useFakeTimers();
  const pinia = createPinia();
  setActivePinia(pinia);
  let checks = 0;
  vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
    if (options?.method === 'POST') throw new TypeError('disconnected');
    if (url.includes('?request_id=')) {
      checks++;
      return Response.json({ run: { run_id: 'r', status: checks <= 3 ? 'running' : 'succeeded' },
        messages: [{ seq: 1, role: 'assistant', content: '已同步' }] });
    }
    return Response.json({ messages: [] });
  }));
  try {
    const chat = useChatStore();
    chat.sessionId = 'stream';
    const sent = chat.send('检查');
    await vi.advanceTimersByTimeAsync(3000);
    await sent;
    expect(chat.recovery?.running).toBe(true);
    await vi.advanceTimersByTimeAsync(3000);
    expect(checks).toBe(4);
    expect(chat.recovery?.resolved).toBe(true);
    expect(chat.messages[0].content).toBe('已同步');
  } finally {
    disposePinia(pinia);
    vi.useRealTimers();
  }
});
