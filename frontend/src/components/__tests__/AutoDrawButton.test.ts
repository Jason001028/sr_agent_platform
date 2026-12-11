// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, h, type App } from 'vue';
import { createPinia, setActivePinia } from 'pinia';
import AutoDrawButton from '../AutoDrawButton.vue';
import { useMessageCenterStore } from '../../stores/messageCenter';

const mocks = vi.hoisted(() => ({
  diff: {
    autoDrawReason: '',
    autoPreparing: false,
    autoDrawing: null as null | { reviewing: boolean },
    autoDrawPhase: '',
    openPanel: vi.fn(),
    autoDraw: vi.fn(async () => true),
    cancelAutoDraw: vi.fn(),
  },
  viewer: {
    toast: '',
    activeRec: {
      id: 1, name: 'PAN.tif', sceneDir: '/prod/SCENE_A', lqPath: '/prod/SCENE_A',
      file: { name: 'PAN.tif' },
    },
    imageGroupKey: (dir?: string | null) => dir ? 'production:' + dir.split('/').pop() : '',
    sceneOrdinalOf: () => 2,
    showToast: vi.fn(),
  },
}));

vi.mock('../../stores/diff', () => ({
  AUTO_DRAW_GUIDANCE: {
    analyze: '请先完成差异定位',
    refine: '请先完成原图精检',
    select: '请先勾选修复区域',
    stale: '请重新执行差异分析',
    mismatch: '当前影像与分析结果不匹配',
  },
  useDiffStore: () => mocks.diff,
}));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => mocks.viewer }));
vi.mock('../../lib/agentRepairSettings', () => ({ agentRepairSettings: { value: { water_only: false } } }));

let app: App | undefined;
let root: HTMLDivElement;
let emitted: string[];

function mount() {
  root = document.createElement('div');
  document.body.append(root);
  emitted = [];
  const pinia = createPinia();
  setActivePinia(pinia);
  app = createApp({
    render: () => h(AutoDrawButton, { onShowCandidates: (action: string) => emitted.push(action) }),
  });
  app.use(pinia);
  app.mount(root);
}

function clickDraw() {
  root.querySelector<HTMLButtonElement>('[data-e2e="auto-mask-draw"]')!.click();
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.diff.autoDrawReason = '';
  mocks.diff.autoPreparing = false;
  mocks.diff.autoDrawing = null;
});

afterEach(() => {
  app?.unmount();
  root.remove();
  app = undefined;
});

it('records a blocked automatic draw, keeps the candidate side effect, and skips the toast', () => {
  mocks.diff.autoDrawReason = '请先完成原图精检';
  mount();
  clickDraw();

  const messages = useMessageCenterStore();
  expect(messages.messages).toHaveLength(1);
  expect(messages.messages[0].title).toBe('请先完成原图精检');
  expect(messages.messages[0].groupLabel).toBe('影像组 02');
  expect(messages.promptId).toBe(messages.messages[0].id);
  expect(emitted).toEqual(['refine']);
  expect(mocks.viewer.showToast).not.toHaveBeenCalled();
});

it('opens the diff panel for a missing analysis and still records the message', () => {
  mocks.diff.autoDrawReason = '请先完成差异定位';
  mount();
  clickDraw();

  const messages = useMessageCenterStore();
  expect(messages.messages).toHaveLength(1);
  expect(messages.messages[0].actions).toEqual([{ kind: 'diff-panel', label: '打开差异定位' }]);
  expect(mocks.diff.openPanel).toHaveBeenCalledOnce();
  expect(mocks.viewer.showToast).not.toHaveBeenCalled();
});

it('keeps the original toast for refusals outside the five guidance reasons', () => {
  mocks.diff.autoDrawReason = '正在处理，请稍候';
  mount();
  clickDraw();

  const messages = useMessageCenterStore();
  expect(messages.messages).toHaveLength(0);
  expect(mocks.viewer.showToast).toHaveBeenCalledWith('正在处理，请稍候');
});
