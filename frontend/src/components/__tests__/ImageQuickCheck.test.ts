// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, nextTick, type App } from 'vue';
import ImageQuickCheck from '../ImageQuickCheck.vue';

const state = vi.hoisted(() => ({
  check: null as null | { total: number; points: [number, number, number][] },
}));

vi.mock('../../stores/diff', () => ({
  useDiffStore: () => ({ get activeQuickCheck() { return state.check; } }),
}));
vi.mock('../../stores/viewer', () => ({
  useViewerStore: () => ({
    activeRec: { thumb: { width: 300, height: 176 }, stretchPreview: null, paintedMode: null, displayStretch: null },
    cloudScene: null,
    cloudShow: false,
    setCloudShow: () => {},
  }),
}));

class ResizeObserverStub {
  constructor(private callback: (entries: { contentRect: { width: number } }[]) => void) {}
  observe() { this.callback([{ contentRect: { width: 300 } }]); }
  disconnect() {}
}

let app: App | undefined;
let root: HTMLDivElement;

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', ResizeObserverStub);
  root = document.createElement('div');
  document.body.append(root);
});

afterEach(() => {
  app?.unmount();
  root.remove();
  app = undefined;
  vi.unstubAllGlobals();
});

function mount(check: { total: number; points: [number, number, number][] }) {
  state.check = check;
  app = createApp(ImageQuickCheck);
  app.mount(root);
  return nextTick();
}

it('keeps every point when the global candidate count is at most 30', async () => {
  await mount({ total: 30, points: [[0.1, 0.1, 3], [0.5, 0.5, 5], [0.9, 0.9, 10]] });
  expect(root.querySelectorAll('.quick-check-bubble')).toHaveLength(3);
});

it('drops points representing four or fewer candidates once the global count exceeds 30', async () => {
  await mount({ total: 31, points: [[0.1, 0.1, 3], [0.5, 0.5, 5], [0.9, 0.9, 10]] });
  expect(root.querySelectorAll('.quick-check-bubble')).toHaveLength(2);
});
