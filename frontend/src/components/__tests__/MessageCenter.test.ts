// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, h, nextTick, type App } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import MessageCenter from '../MessageCenter.vue';
import { useMessageCenterStore } from '../../stores/messageCenter';
import {
  autoDrawBlockedMessage, missingMaskMessage, missingSceneMessage, missingWaterProfileMessage,
  unlinkedImageMessage, wandTooComplexMessage,
} from '../../lib/messageCenter';

const mocks = vi.hoisted(() => ({
  viewer: {} as any, openPanel: vi.fn(), enterDraw: vi.fn(), showModal: vi.fn(),
}));
vi.mock('../../stores/diff', () => ({ useDiffStore: () => ({ openPanel: mocks.openPanel }) }));
vi.mock('../../stores/viewer', () => ({
  useViewerStore: () => mocks.viewer,
}));

let app: App | undefined;
let root: HTMLDivElement;
let store: ReturnType<typeof useMessageCenterStore>;

function mount() {
  root = document.createElement('div');
  document.body.append(root);
  const pinia = createPinia();
  setActivePinia(pinia);
  app = createApp({ render: () => h(MessageCenter) });
  app.use(pinia);
  store = useMessageCenterStore();
  app.mount(root);
}

function seed() {
  store.report(missingWaterProfileMessage({
    groupKey: 'scene-02', groupLabel: '影像组 02', detail: '缺少适用且经验证的 MSS 执行 Profile',
  }), 100);
  store.report(missingWaterProfileMessage({
    groupKey: 'scene-03', groupLabel: '影像组 03', detail: '服务端未配置水面修复 Profile',
  }), 200);
  store.dismissPrompt();
}

async function openStack() {
  root.querySelector<HTMLButtonElement>('[data-message-row]')!.click();
  await nextTick();
}

async function openFirstDetail() {
  await openStack();
  root.querySelectorAll<HTMLButtonElement>('[data-message-row]')[0].click();
  await nextTick();
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.viewer = { enterDraw: mocks.enterDraw, showModal: mocks.showModal };
  mount();
});
afterEach(() => {
  app?.unmount();
  root.remove();
  app = undefined;
});

it('opens a staged block in one click and removes it independently of alerts', async () => {
  const entry = { region: [10,20,5,5], params: { brightness: 3, sharpness: 4, contrast: 5 } };
  Object.assign(mocks.viewer, { activeBlocks: [entry], stagedBlocks: [entry], fineTunePublication: { busy: false } });
  seed();
  await nextTick();
  const buttons = root.querySelectorAll<HTMLButtonElement>('.stage-card button');
  expect(buttons[0].textContent).toContain('亮度 3');
  buttons[0].click();
  expect(mocks.viewer.requestedBlock).toBe(entry);
  buttons[1].click();
  expect(mocks.viewer.stagedBlocks).toEqual([]);
  expect(store.messages).toHaveLength(2);
});

it('collapses to the priority card with paper edges for the rest', async () => {
  seed();
  await nextTick();
  expect(root.querySelector('#message-center-title')?.textContent).toBe('消息中心');
  expect(root.querySelector('.mc-count')?.textContent).toBe('2 条待处理');
  const cards = [...root.querySelectorAll('.mc-item')];
  expect(cards).toHaveLength(1);
  expect(cards[0].querySelector('.mc-title')?.textContent).toBe('缺少水面修复 Profile');
  expect(cards[0].querySelector('.mc-group')?.textContent).toBe('影像组 03');
  expect(root.querySelectorAll('.mc-paper')).toHaveLength(1);
  expect(root.querySelector('[data-message-stack]')).not.toBeNull();
});

it('clicking the priority card pins the stack open; 收起 closes it again', async () => {
  seed();
  await nextTick();
  expect(root.querySelector('.mc-collapse')).toBeNull();
  await openStack();
  expect(root.querySelectorAll('.mc-item')).toHaveLength(2);
  expect(root.querySelectorAll('.mc-paper')).toHaveLength(0);
  expect(root.querySelector('.mc-collapse')).not.toBeNull();
  root.querySelector<HTMLButtonElement>('.mc-collapse')!.click();
  await nextTick();
  expect(root.querySelectorAll('.mc-item')).toHaveLength(1);
  expect(root.querySelectorAll('.mc-paper')).toHaveLength(1);
});

it('expands one card in the open stack to reveal reason and next step', async () => {
  seed();
  await nextTick();
  const row = root.querySelector<HTMLButtonElement>('[data-message-row]')!;
  expect(row.getAttribute('aria-expanded')).toBe('false');
  expect(root.querySelector('.mc-detail')).toBeNull();
  await openFirstDetail();
  expect(row.getAttribute('aria-expanded')).toBe('true');
  const detail = root.querySelector('.mc-detail')?.textContent ?? '';
  expect(detail).toContain('原因');
  expect(detail).toContain('服务端未配置水面修复 Profile');
  expect(detail).toContain('下一步');
});

it('copies the wand diagnostic and keeps its card in the stack', async () => {
  const raw = JSON.stringify({ reason: 'too-complex', source: { seed: [12, 34] } });
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  try {
    store.report(wandTooComplexMessage({ groupKey: 'scene-01', groupLabel: '影像组 01', limit: 2048,
      detail: { body: '初始选区 3500 px', hint: '', raw } }));
    store.dismissPrompt();
    await nextTick();
    await openFirstDetail();
    const button = [...root.querySelectorAll<HTMLButtonElement>('.mc-action')].find(el => el.textContent === '复制诊断');
    expect(button).toBeDefined();
    button!.click();
    await vi.waitFor(() => expect(store.receipt?.text).toBe('诊断已复制'));
    expect(writeText).toHaveBeenCalledExactlyOnceWith(raw);
    expect(store.pendingCount).toBe(1);
  } finally { vi.unstubAllGlobals(); }
});

it('clears only the chosen row and promotes the next priority card', async () => {
  seed();
  await nextTick();
  const clear = root.querySelector<HTMLButtonElement>('.mc-clear')!;
  expect(clear.getAttribute('aria-label')).toBe('清除消息：缺少水面修复 Profile，影像组 03');
  clear.click();
  await nextTick();
  expect(store.messages).toHaveLength(1);
  expect(root.querySelectorAll('.mc-item')).toHaveLength(1);
  expect(root.querySelector('.mc-group')?.textContent).toBe('影像组 02');
  expect(root.querySelector('.mc-count')?.textContent).toBe('1 条待处理');
  expect(root.querySelectorAll('.mc-paper')).toHaveLength(0);
});

it('shows the empty state after the last message is cleared', async () => {
  store.report(missingWaterProfileMessage({ groupKey: 'scene-02', groupLabel: '影像组 02' }));
  await nextTick();
  root.querySelector<HTMLButtonElement>('.mc-clear')!.click();
  await nextTick();
  expect(root.querySelectorAll('.mc-item')).toHaveLength(0);
  expect(root.querySelector('.mc-count')).toBeNull();
  expect(root.querySelector('.mc-empty')?.textContent).toBe('暂无消息');
});

it('renders the collapsed card and clear control as keyboard-focusable buttons', async () => {
  seed();
  await nextTick();
  const row = root.querySelector('[data-message-row]')!;
  expect(row.tagName).toBe('BUTTON');
  expect(row.getAttribute('aria-expanded')).toBe('false');
  expect(row.getAttribute('aria-controls')).toBe('message-stack-list');
  expect(root.querySelector('.mc-clear')!.tagName).toBe('BUTTON');
});

it('opens the diff panel from an automatic-draw card and uses its own status icon', async () => {
  store.report(autoDrawBlockedMessage({
    groupKey: 'scene-02', groupLabel: '影像组 02', title: '请先完成差异定位',
    reason: '自动绘制需要先完成差异定位。', nextStep: '打开差异定位并完成分析后，再点自动绘制。',
    action: { kind: 'diff-panel', label: '打开差异定位' },
  }));
  await nextTick();
  const icon = root.querySelector<HTMLElement>('[data-message-icon] .app-icon-tint');
  expect(icon?.getAttribute('style')).toContain('scan-search.svg');
  await openFirstDetail();
  [...root.querySelectorAll<HTMLButtonElement>('.mc-action')]
    .find(button => button.textContent === '打开差异定位')!.click();
  expect(mocks.openPanel).toHaveBeenCalledOnce();
});

it('dispatches the candidate-selection entry for a smart-compare block', async () => {
  const listener = vi.fn();
  window.addEventListener('show-diff-candidates', listener);
  store.report(autoDrawBlockedMessage({
    groupKey: 'scene-02', groupLabel: '影像组 02', title: '请先勾选修复区域',
    reason: '智能比较结果需要先勾选修复区域。', nextStep: '在候选清单里勾选要绘制的区域后重试。',
    action: { kind: 'diff-candidates', label: '勾选修复区域', value: 'select' },
  }));
  await nextTick();
  await openFirstDetail();
  [...root.querySelectorAll<HTMLButtonElement>('.mc-action')]
    .find(button => button.textContent === '勾选修复区域')!.click();
  expect(listener).toHaveBeenCalledOnce();
  expect((listener.mock.calls[0][0] as CustomEvent).detail).toBe('select');
  window.removeEventListener('show-diff-candidates', listener);
});

it('shows both scene-library and link-source entries for a readable local TIFF', async () => {
  store.report(missingSceneMessage({
    groupKey: 'local:a.tif', groupLabel: 'a.tif', trigger: 'mask', recId: 7, canLink: true,
  }));
  await nextTick();
  await openFirstDetail();
  expect([...root.querySelectorAll('.mc-action')].map(button => button.textContent))
    .toEqual(['去场景库', '关联盘阵目录']);
});

it('enters draw mode from a missing-mask record', async () => {
  store.report(missingMaskMessage({ groupKey: 'scene-04', groupLabel: '影像组 04', trigger: 'write' }));
  await nextTick();
  await openFirstDetail();
  [...root.querySelectorAll<HTMLButtonElement>('.mc-action')]
    .find(button => button.textContent === '开始绘制')!.click();
  expect(mocks.enterDraw).toHaveBeenCalledOnce();
});

it('shows the unlinked-image hint in the expanded row and opens the detail modal on demand', async () => {
  store.report(unlinkedImageMessage({
    groupKey: 'PAN_001.jpg', name: 'PAN_001.jpg', reason: '后端原话', hint: '长说明文字',
  }));
  await nextTick();
  await openFirstDetail();
  expect(root.querySelector('.mc-detail')?.textContent).toContain('长说明文字');
  [...root.querySelectorAll<HTMLButtonElement>('.mc-action')]
    .find(button => button.textContent === '查看详情')!.click();
  expect(mocks.showModal).toHaveBeenCalledWith('未关联盘阵目录', '后端原话', '长说明文字', '');
});

it('shows a temporary receipt below the stack without changing the stack state', async () => {
  seed();
  await nextTick();
  await openStack();
  const before = root.querySelectorAll('.mc-item').length;
  store.showReceipt('坐标已复制 1,2', 'copy-coordinate');
  await nextTick();
  expect(root.querySelector('.mc-receipt-text')?.textContent).toBe('坐标已复制 1,2');
  expect(root.querySelectorAll('.mc-item')).toHaveLength(before);
  expect(root.querySelector('.mc-collapse')).not.toBeNull();
  root.querySelector<HTMLButtonElement>('.mc-receipt-close')!.click();
  await nextTick();
  expect(store.receipt).toBeNull();
  expect(root.querySelectorAll('.mc-item')).toHaveLength(before);
});

it('pauses the receipt timer while the pointer stays inside', async () => {
  vi.useFakeTimers();
  try {
    store.showReceipt('已导入 TXT', 'import-txt');
    await nextTick();
    const row = root.querySelector<HTMLElement>('.mc-receipt-row')!;
    row.dispatchEvent(new MouseEvent('mouseenter'));
    vi.advanceTimersByTime(10000);
    expect(store.receipt).not.toBeNull();
    row.dispatchEvent(new MouseEvent('mouseleave'));
    vi.advanceTimersByTime(4000);
    expect(store.receipt).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});
