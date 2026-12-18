/**
 * chatImages.test.ts — 聊天截图的待发托盘与发送路径（chat store 实例）
 * ------------------------------------------------------------------
 * 断言四件事：
 *  1. 托盘上限 2、可增删；
 *  2. `init` / `loadHistory` **不**清托盘（否则「查看器加好图 → 去 /chat」会被抹掉），
 *     只有切到别的会话 / 当前会话被删才清；
 *  3. 纯图（空话术）允许发送，请求体带 `images`，发送即清托盘；
 *  4. 历史投影把 `images` 映射进展示消息，`loadHistory` 一次换算 URL。
 */
import { beforeEach, describe, expect, it, vi, afterEach } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { useChatStore } from '../chat.js';
import { msgFromHistory } from '../chat.js';
import { DEFAULT_AGENT_REPAIR_SETTINGS } from '../../lib/agentRepairSettings';

const shot = (name: string) => ({ dataUrl: `data:image/jpeg;base64,${name}`, name });

function sseResponse(frames: string[]): Response {
  return new Response(frames.map((f) => `data: ${f}\n\n`).join(''), { status: 200 });
}

/** /messages 与 /usage 的 GET 打桩（loadHistory 会依次调这两个）。 */
function stubHistory(messages: unknown[] = []): void {
  vi.stubGlobal('fetch', (u: string) => {
    if (u.endsWith('/usage')) {
      return Promise.resolve(new Response(JSON.stringify({ usage: null }), { status: 200 }));
    }
    return Promise.resolve(new Response(JSON.stringify({ messages }), { status: 200 }));
  });
}

beforeEach(() => {
  setActivePinia(createPinia());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('待发截图托盘', () => {
  it('最多 2 张，第 3 张返回 false 且不入列', () => {
    const chat = useChatStore();
    expect(chat.addPendingImage(shot('a'))).toBe(true);
    expect(chat.addPendingImage(shot('b'))).toBe(true);
    expect(chat.addPendingImage(shot('c'))).toBe(false);
    expect(chat.pendingImages.map((p) => p.name)).toEqual(['a', 'b']);
  });

  it('按 id 删除；清空', () => {
    const chat = useChatStore();
    chat.addPendingImage(shot('a'));
    chat.addPendingImage(shot('b'));
    const first = chat.pendingImages[0].id;
    chat.removePendingImage(first);
    expect(chat.pendingImages.map((p) => p.name)).toEqual(['b']);
    chat.clearPendingImages();
    expect(chat.pendingImages).toEqual([]);
  });

  it('loadHistory 不清托盘（查看器加图 → 去 /chat 的路径）', async () => {
    const chat = useChatStore();
    chat.addPendingImage(shot('a'));
    stubHistory();
    await chat.loadHistory('s1');
    expect(chat.pendingImages).toHaveLength(1);
  });

  it('切到别的会话才清；切回同一会话不清', async () => {
    const chat = useChatStore();
    chat.addPendingImage(shot('a'));
    stubHistory();
    chat.sessionId = 's1';
    await chat.selectSession('s1');            // 同一会话：保留
    expect(chat.pendingImages).toHaveLength(1);
    await chat.selectSession('s2');            // 换会话：清空
    expect(chat.pendingImages).toEqual([]);
  });
});

describe('发送', () => {
  it.each([true, false])('offers only unique confirmed hits after collection, interrupted=%s', async interrupted => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    const row = { scene_id: 'a', name: 'A', state: 'matched' };
    const frames = [
      { type: 'tool_call', id: 'c', name: 'search_scenes', args: {} },
      { type: 'tool_progress', id: 'c', phase: 'collection', state: 'matched', row },
      { type: 'tool_progress', id: 'c', phase: 'collection', state: 'analyzing',
        row: { ...row, scene_id: 'b', state: 'analyzing' } },
      ...interrupted ? [] : [{ type: 'tool_result', id: 'c', name: 'search_scenes', ok: true,
        data: { source: 'production', import_cards: false, results: [row, { ...row, scene_id: 'c' }] } }],
      { type: 'turn_done', content: interrupted ? '已停止' : '完成' },
    ];
    vi.stubGlobal('fetch', async () => sseResponse(frames.map(f => JSON.stringify(f))));
    await chat.send('查找影像');
    expect(chat.associationHits.map(r => r.scene_id)).toEqual(interrupted ? ['a'] : ['a', 'c']);
    chat.sessionId = 's2';
    expect(chat.associationHits).toEqual([]);
  });
  it('reconciles a lost stream using server history without sending the prompt again', async () => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      if (init?.method === 'POST') {
        return sseResponse([JSON.stringify({ type: 'tool_call', id: 'p', name: 'prepare_repair', args: {} })]);
      }
      return new Response(JSON.stringify({
        run: { run_id: 'completed-run', status: 'succeeded', error: null },
        messages: [
          { role: 'user', seq: 1, content: '修复' },
          { role: 'assistant', seq: 2, tool_calls: [{ id: 'p', name: 'prepare_repair' }] },
          { role: 'tool', seq: 3, tool_call_id: 'p', tool_name: 'prepare_repair', ok: true,
            data: { kind: 'repair_plan.v1', plan_id: 'prepared-plan', status: 'READY' } },
        ],
      }));
    });
    vi.stubGlobal('fetch', fetch);
    await chat.send('修复');
    const posted = JSON.parse(fetch.mock.calls[0][1]?.body as string);
    expect(fetch.mock.calls.map(([url]) => url.split('?')[1])).toEqual([undefined, `request_id=${posted.request_id}`]);
    expect(chat.recovery).toMatchObject({ resolved: true, message: '已恢复本轮结果，请查看下方回执' });
    expect(chat.messages.at(-1)?.data).toMatchObject({ plan_id: 'prepared-plan' });
    expect(chat.messages.at(-1)?.autoStartRepair).toBeUndefined();
    expect(chat.sending).toBe(false);
  });

  it.each([false, true])('keeps the launch choice after a fast prepare response (%s)', async confirmBeforeStart => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    const result = { type: 'tool_result', id: 'p', name: 'prepare_repair', ok: true, data: { plan_id: 'p' } };
    vi.stubGlobal('fetch', () => Promise.resolve(sseResponse([
      JSON.stringify(result),
      JSON.stringify({ type: 'turn_done', content: '后续状态见执行轨迹' }),
    ])));
    await chat.send('开始修复', { repairSettings: { ...DEFAULT_AGENT_REPAIR_SETTINGS, confirm_before_start: confirmBeforeStart } });
    expect(chat.sending).toBe(false);
    expect(chat.messages.at(-1)?.role).toBe('assistant');
    expect(chat.messages.find(message => message.toolName === 'prepare_repair')?.autoStartRepair)
      .toBe(confirmBeforeStart ? undefined : true);
  });
  it('纯图消息：请求体带 images、乐观气泡带 images、托盘清空', async () => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    chat.addPendingImage(shot('a'));
    chat.addPendingImage(shot('b'));
    let body: { content: string; images?: { data: string; name: string }[] } | null = null;
    vi.stubGlobal('fetch', (_u: string, init: RequestInit) => {
      body = JSON.parse(String(init.body));
      return Promise.resolve(sseResponse(['{"type":"turn_done","content":"收到"}']));
    });

    await chat.send('');

    expect(body!.content).toBe('');
    expect(body!.images).toEqual([
      { data: 'data:image/jpeg;base64,a', name: 'a' },
      { data: 'data:image/jpeg;base64,b', name: 'b' },
    ]);
    const user = chat.messages.find((m) => m.role === 'user');
    expect(user?.content).toBe('');
    expect(user?.images?.map((i) => i.name)).toEqual(['a', 'b']);
    expect(chat.pendingImages).toEqual([]);
  });

  it('无文字又无图 → 不发请求', async () => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    const fetchStub = vi.fn();
    vi.stubGlobal('fetch', fetchStub);
    await chat.send('   ');
    expect(fetchStub).not.toHaveBeenCalled();
  });

  it('无图时不带 images，viewer_context 是空观察（没有当前影像/工作区条目）', async () => {
    const chat = useChatStore();
    chat.sessionId = 's1';
    let body: Record<string, unknown> | null = null;
    vi.stubGlobal('fetch', (_u: string, init: RequestInit) => {
      body = JSON.parse(String(init.body));
      return Promise.resolve(sseResponse(['{"type":"turn_done","content":"ok"}']));
    });
    await chat.send('你好');
    expect(body!.content).toBe('你好');
    expect(body!.images).toBeUndefined();
    expect(body!.stream).toBeUndefined();
    const ctx = body!.viewer_context as Record<string, unknown>;
    expect(ctx.current).toBeNull();
    expect(ctx.displayed).toEqual([]);
    expect(ctx.selected_ids).toEqual([]);
    expect((ctx.workspace as Record<string, unknown>).items).toEqual([]);
    expect(ctx.attachment_count).toBe(0);
  });
});

describe('历史投影', () => {
  it('msgFromHistory 把 images 映射进展示消息；老行没有 images → null', () => {
    const withImg = msgFromHistory({
      seq: 1, role: 'user', content: '',
      images: [{ url: '/api/chat/sessions/s1/images/0123456789abcdef0123456789abcdef.jpg', name: 'GF07' }],
    });
    expect(withImg.images).toEqual([{
      url: '/api/chat/sessions/s1/images/0123456789abcdef0123456789abcdef.jpg',
      name: 'GF07',
    }]);
    expect(msgFromHistory({ seq: 2, role: 'user', content: 'hi' }).images).toBeNull();
  });

  it('loadHistory 后 user 消息带着可用的图片 src', async () => {
    const chat = useChatStore();
    const url = '/api/chat/sessions/s1/images/0123456789abcdef0123456789abcdef.jpg';
    stubHistory([{ seq: 1, role: 'user', content: '', images: [{ url, name: 'GF07' }] }]);
    await chat.loadHistory('s1');
    expect(chat.messages[0].images?.[0]).toEqual({ url, name: 'GF07' });
  });
});


it.each(['fast', 'low', 'balanced', 'deep'] as const)('sends thinking profile %s', async (profile) => {
  const chat = useChatStore();
  expect(chat.thinkingProfile).toBe('fast');
  chat.sessionId = 's1';
  chat.thinkingProfile = profile;
  let body: Record<string, unknown> = {};
  vi.stubGlobal('fetch', (_url: string, init?: RequestInit) => {
    body = JSON.parse(String(init?.body));
    return Promise.resolve(sseResponse(['{"type":"turn_done","ok":true}']));
  });
  await chat.send('hello');
  expect(body.thinking_profile).toBe(profile);
  expect(chat.thinkingProfile).toBe(profile);
});

it('allows changing the next profile while preserving an in-flight request', async () => {
  const chat = useChatStore();
  chat.sessionId = 's1';
  let finish!: (response: Response) => void;
  let body: Record<string, unknown> = {};
  vi.stubGlobal('fetch', (_url: string, init?: RequestInit) => {
    body = JSON.parse(String(init?.body));
    return new Promise<Response>(resolve => { finish = resolve; });
  });
  const request = chat.send('hello');
  expect(chat.sending).toBe(true);
  chat.thinkingProfile = 'deep';
  expect(body.thinking_profile).toBe('fast');
  finish(sseResponse(['{"type":"turn_done","ok":true}']));
  await request;
  expect(chat.thinkingProfile).toBe('deep');
});
