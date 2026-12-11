// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { useMessageCenterStore } from '../messageCenter';
import {
  missingMaskMessage, missingSceneMessage, missingWaterProfileMessage, unlinkedImageMessage,
} from '../../lib/messageCenter';

const draft = (group: string, label: string, detail = '缺少适用且经验证的 MSS 执行 Profile') =>
  missingWaterProfileMessage({ groupKey: group, groupLabel: label, detail });

beforeEach(() => setActivePinia(createPinia()));

it('registers one record per image group and updates repeats in place', () => {
  const store = useMessageCenterStore();
  store.report(draft('scene-02', '影像组 02'), 100);
  store.report(draft('scene-02', '影像组 02', '服务端仍缺少 Profile'), 200);
  expect(store.messages).toHaveLength(1);
  expect(store.messages[0].occurrences).toBe(2);
  expect(store.messages[0].reason).toBe('服务端仍缺少 Profile');
  expect(store.messages[0].updatedAt).toBe(200);
  expect(store.promptId).toBe(store.messages[0].id);
  expect(store.pendingCount).toBe(1);
});

it('keeps different image groups as separate records', () => {
  const store = useMessageCenterStore();
  store.report(draft('scene-02', '影像组 02'));
  store.report(draft('scene-03', '影像组 03'));
  expect(store.messages.map(item => item.groupLabel)).toEqual(['影像组 02', '影像组 03']);
  expect(store.pendingCount).toBe(2);
});

it('dismissing the prompt keeps the pending record', () => {
  const store = useMessageCenterStore();
  store.report(draft('scene-02', '影像组 02'));
  store.dismissPrompt();
  expect(store.promptId).toBeNull();
  expect(store.prompt).toBeNull();
  expect(store.messages).toHaveLength(1);
  expect(store.pendingCount).toBe(1);
});

it('clears one record at a time and closes its prompt', () => {
  const store = useMessageCenterStore();
  const first = store.report(draft('scene-02', '影像组 02'));
  const second = store.report(draft('scene-03', '影像组 03'));
  store.dismiss(first.id);
  expect(store.messages.map(item => item.groupLabel)).toEqual(['影像组 03']);
  expect(store.promptId).toBe(second.id);
  expect(store.pendingCount).toBe(1);
  store.dismiss('unknown');
  expect(store.messages).toHaveLength(1);
  store.dismiss(second.id);
  expect(store.messages).toHaveLength(0);
  expect(store.promptId).toBeNull();
});

it('reopens the prompt when the same group fails again', () => {
  const store = useMessageCenterStore();
  store.report(draft('scene-02', '影像组 02'));
  store.dismissPrompt();
  store.report(draft('scene-02', '影像组 02'));
  expect(store.promptId).toBe(store.messages[0].id);
  expect(store.messages).toHaveLength(1);
});

it('records silent messages without opening the prompt', () => {
  const store = useMessageCenterStore();
  store.report(missingMaskMessage({ groupKey: 'a', groupLabel: '影像组 02', trigger: 'write' }));
  expect(store.messages).toHaveLength(1);
  expect(store.pendingCount).toBe(1);
  expect(store.promptId).toBeNull();
  expect(store.messages[0].prompt).toBe(false);
});

it('orders the card stack by kind priority, then by most recent update', () => {
  const store = useMessageCenterStore();
  store.report(missingMaskMessage({ groupKey: 'm', groupLabel: '影像组 04', trigger: 'write' }), 100);
  store.report(missingSceneMessage({ groupKey: 's1', groupLabel: '影像组 03', trigger: 'submit' }), 200);
  store.report(unlinkedImageMessage({ groupKey: 'u', name: 'u.jpg', reason: 'r', hint: 'h' }), 300);
  store.report(missingSceneMessage({ groupKey: 's2', groupLabel: '影像组 05', trigger: 'mask' }), 400);
  store.report(missingWaterProfileMessage({ groupKey: 'w', groupLabel: '影像组 01' }), 500);
  expect(store.topMessage?.kind).toBe('water-profile');
  expect(store.orderedMessages.map(item => item.groupLabel))
    .toEqual(['影像组 01', 'u.jpg', '影像组 05', '影像组 03', '影像组 04']);
});

describe('temporary receipts', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('keeps one receipt, refreshes the same key, and does not touch the stack', () => {
    const store = useMessageCenterStore();
    store.showReceipt('坐标已复制 1,2', 'copy-coordinate');
    expect(store.receipt?.text).toBe('坐标已复制 1,2');
    const firstId = store.receipt!.id;
    store.showReceipt('坐标已复制 3,4', 'copy-coordinate');
    expect(store.receipt?.id).toBe(firstId);
    expect(store.receipt?.text).toBe('坐标已复制 3,4');
    expect(store.messages).toHaveLength(0);
    expect(store.pendingCount).toBe(0);
  });

  it('replaces a different receipt and auto-dismisses after the linger time', () => {
    const store = useMessageCenterStore();
    store.showReceipt('已导入 TXT', 'import-txt');
    store.showReceipt('已导入 2 张', 'import-images');
    expect(store.receipt?.key).toBe('import-images');
    vi.advanceTimersByTime(3999);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
    expect(store.messages).toHaveLength(0);
  });

  it('restarts the linger when the same key is refreshed', () => {
    const store = useMessageCenterStore();
    store.showReceipt('坐标已复制 1,2', 'copy-coordinate');
    vi.advanceTimersByTime(3000);
    store.showReceipt('坐标已复制 3,4', 'copy-coordinate');
    vi.advanceTimersByTime(3000);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1000);
    expect(store.receipt).toBeNull();
  });

  it('pauses while hovered or focused and resumes with the remaining time', () => {
    const store = useMessageCenterStore();
    store.showReceipt('坐标已复制 1,2', 'copy-coordinate');
    vi.advanceTimersByTime(2000);
    store.pauseReceipt();
    vi.advanceTimersByTime(10000);
    expect(store.receipt).not.toBeNull();
    store.resumeReceipt();
    vi.advanceTimersByTime(1999);
    expect(store.receipt).not.toBeNull();
    vi.advanceTimersByTime(1);
    expect(store.receipt).toBeNull();
  });
});
