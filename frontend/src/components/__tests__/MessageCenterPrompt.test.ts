// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it } from 'vitest';
import { createApp, defineComponent, h, nextTick, type App } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import MessageCenter from '../MessageCenter.vue';
import MessageCenterPrompt from '../MessageCenterPrompt.vue';
import { useMessageCenterStore } from '../../stores/messageCenter';
import { missingWaterProfileMessage, unlinkedImageMessage } from '../../lib/messageCenter';

let app: App | undefined;
let root: HTMLDivElement;
let store: ReturnType<typeof useMessageCenterStore>;

const Wrapper = defineComponent({
  render: () => h('div', [h(MessageCenter), h(MessageCenterPrompt)]),
});

function mount() {
  root = document.createElement('div');
  document.body.append(root);
  const pinia = createPinia();
  setActivePinia(pinia);
  app = createApp(Wrapper);
  app.use(pinia);
  store = useMessageCenterStore();
  app.mount(root);
}

function report() {
  store.report(missingWaterProfileMessage({
    groupKey: 'scene-02', groupLabel: '影像组 02', detail: '缺少适用且经验证的 MSS 执行 Profile',
  }));
}

beforeEach(mount);
afterEach(() => {
  app?.unmount();
  root.remove();
  document.querySelectorAll('.mcp-layer, .mcp-flight').forEach(node => node.remove());
  app = undefined;
});

it('shares the record between the central prompt and the message row', async () => {
  report();
  await nextTick();
  const dialog = document.querySelector('[role="dialog"]');
  expect(dialog?.textContent).toContain('缺少水面修复 Profile');
  expect(dialog?.textContent).toContain('影像组 02 · 本次绘制未开始');
  expect(root.querySelector('.mc-group')?.textContent).toBe('影像组 02');
});

it('shows only the image name when the message has no outcome line', async () => {
  store.report(unlinkedImageMessage({
    groupKey: 'PAN_001.jpg', name: 'PAN_001.jpg', reason: '后端原话', hint: '长说明',
  }));
  await nextTick();
  expect(document.querySelector('.mcp-body')?.textContent?.trim()).toBe('PAN_001.jpg');
});

it('acknowledging closes the prompt but keeps the record; flight is skipped when the target is hidden in jsdom', async () => {
  report();
  await nextTick();
  document.querySelector<HTMLButtonElement>('.mcp-ok')!.click();
  await nextTick();
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(store.messages).toHaveLength(1);
  expect(store.promptId).toBeNull();
  expect(document.querySelector('.mcp-flight')).toBeNull();
  expect(root.querySelector('.mc-item')).not.toBeNull();
});

it('clearing the record also closes its prompt', async () => {
  report();
  await nextTick();
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();
  store.dismiss(store.messages[0].id);
  await nextTick();
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(root.querySelector('.mc-empty')?.textContent).toBe('暂无消息');
});
