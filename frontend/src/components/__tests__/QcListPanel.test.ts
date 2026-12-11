// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, nextTick, reactive } from 'vue';
import type { App } from 'vue';
const state = vi.hoisted(() => ({ qc: {} as any, viewer: {} as any, send: vi.fn() }));
vi.mock('../../stores/qclist', () => ({ useQcListStore: () => state.qc }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../stores/scenes', () => ({ useScenesStore: () => ({}) }));
vi.mock('../../stores/queue', () => ({ useQueueStore: () => ({ tasks: [] }) }));
vi.mock('../../lib/batchHandoff', () => ({ requestAgentRepair: state.send }));
import Panel from '../QcListPanel.vue';
let app: App, root: HTMLDivElement, finish: () => void;
const flush = async () => { await Promise.resolve(); await nextTick(); await Promise.resolve(); };
beforeEach(() => {
  state.send.mockClear();
  state.viewer = { recs: [], showErr: vi.fn(), clearSpotlight: vi.fn(), clearLights: vi.fn() };
  state.qc = reactive({ list: {}, coordinateImportRevision: 1, loaded: true,
    issues: [{ name: 'scene', row: null, col: null }], counts: { done: 0, total: 1 },
    bakeState: 'idle', bakeFails: {}, bakeNotes: {}, bakeParsed: new Set(), targetPath: '',
    rowForScene: () => null, selectForScene: vi.fn(), select: vi.fn(), statusOf: () => undefined,
    bakeAll: vi.fn(() => new Promise<void>(resolve => { finish = resolve; })),
  });
  root = document.createElement('div'); document.body.append(root);
  app = createApp(Panel); app.mount(root);
});
afterEach(() => { app.unmount(); root.remove(); });
function click() { root.querySelector<HTMLButtonElement>('[data-e2e="qc-agent-repair"]')!.click(); }
it.each(['idle', 'running'])('waits for the entire %s batch and sends only once', async status => {
  state.qc.bakeState = status;
  click(); click(); await flush();
  expect(state.qc.bakeAll).toHaveBeenCalledTimes(1);
  expect(state.send).not.toHaveBeenCalled();
  expect(root.querySelector<HTMLButtonElement>('.qc-agent')!.disabled).toBe(true);
  state.qc.bakeState = 'done'; finish(); await flush();
  expect(state.send).toHaveBeenCalledTimes(1);
});
it('sends immediately when already parsed successfully', () => {
  state.qc.bakeState = 'done'; click();
  expect(state.qc.bakeAll).not.toHaveBeenCalled();
  expect(state.send).toHaveBeenCalledTimes(1);
});
it('retires the focused row, its lights and spotlight on handoff', () => {
  state.qc.bakeState = 'done'; click();
  expect(state.qc.select).toHaveBeenCalledWith(null);
  expect(state.viewer.clearLights).toHaveBeenCalled();
  expect(state.viewer.clearSpotlight).toHaveBeenCalled();
});
it.each(['failure', 'stopped', 'changed', 'closed'])('does not send after %s', async outcome => {
  click();
  state.qc.bakeState = outcome === 'stopped' ? 'stopped' : 'done';
  if (outcome === 'failure') state.qc.bakeFails = { scene: { reason: 'missing' } };
  if (outcome === 'changed') state.qc.coordinateImportRevision++;
  if (outcome === 'closed') state.qc.list = null;
  finish(); await flush();
  expect(state.send).not.toHaveBeenCalled();
  expect(state.viewer.showErr).toHaveBeenCalled();
});
it('reports unexpected errors and allows retry', async () => {
  state.qc.bakeAll.mockRejectedValueOnce(new Error('offline'));
  click(); await flush();
  expect(state.send).not.toHaveBeenCalled();
  expect(state.viewer.showErr).toHaveBeenCalledWith(expect.stringContaining('offline'));
  expect(root.querySelector<HTMLButtonElement>('.qc-agent')!.disabled).toBe(false);
});

it('keeps the empty state to one row and reveals the batch on import', async () => {
  state.qc.loaded = false;
  await flush();
  expect(root.querySelector('.qc-content')).toBeNull();
  expect(root.querySelector('button')?.textContent?.trim()).toBe('导入 TXT');
  expect(root.querySelector('.qc-title-text')?.textContent?.trim()).toBe('质检 TXT 清单');
  expect(root.querySelector('.qc-title-mark svg')).not.toBeNull();
  expect(root.querySelector('.qc-ob-icon svg')).not.toBeNull();
  state.qc.loaded = true;
  await flush();
  expect(root.querySelector('.qc-title-text')?.textContent?.trim()).toBe('质检 TXT 清单');
  expect(root.querySelector('.qc-ob')?.textContent?.trim()).toBe('换清单');
  expect(root.querySelector('.qc-progress-head')?.textContent).toContain('0 / 1 景');
  expect(root.querySelector('.qc-primary')?.textContent?.trim()).toBe('一键解析');
});

it('shows independent parsing and disposition states without expanding or replacing rows', async () => {
  const row = root.querySelector('.qc-row')!;
  expect(row.textContent).toContain('待复核');
  expect(row.textContent).not.toContain('scene');
  state.qc.bakeState = 'running';
  state.qc.bakeNotes = { scene: 'missing' };
  await flush();
  expect(root.querySelector('.qc-row')).toBe(row);
  expect(row.textContent).toContain('缺 NOSR');
  expect(root.querySelector('.qc-segments')?.textContent).toContain('缺 NOSR 1');
  expect(root.querySelector('.qc-primary')?.textContent?.trim()).toBe('停止解析');
  state.qc.bakeState = 'done';
  await flush();
  expect(root.querySelector('.qc-primary')).toBeNull();
  expect(root.querySelector('.qc-agent')?.textContent?.trim()).toBe('Agent 协助');
});

it('puts only Agent, close, and sync in the light action row', async () => {
  const buttons = [...root.querySelectorAll<HTMLButtonElement>('.qc-actions > button')];
  expect(buttons.map(button => button.textContent?.trim())).toEqual(['Agent 协助', '关闭清单', '同步到 TXT']);
  expect(buttons[2].disabled).toBe(true);
  state.qc.targetPath = '/fixture/list.txt';
  state.qc.syncToTarget = vi.fn(async () => true);
  state.qc.close = vi.fn(() => { state.qc.loaded = false; });
  await flush();
  buttons[2].click();
  expect(state.qc.syncToTarget).toHaveBeenCalledOnce();
  buttons[1].click();
  await flush();
  expect(root.querySelector('.qc-actions')).toBeNull();
});
