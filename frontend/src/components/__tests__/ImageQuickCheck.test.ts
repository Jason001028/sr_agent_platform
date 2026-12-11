// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { createApp, nextTick, type App } from 'vue';
import ImageQuickCheck from '../ImageQuickCheck.vue';

const rec = { thumb: { width: 300, height: 176 }, stretchPreview: null, paintedMode: null, displayStretch: null };
const state = vi.hoisted(() => ({
  check: null as null | { total: number; points: [number, number, number][] },
  rec: null as null | typeof rec,
  cloud: null as null | { n: number; hiPct: number },
}));

vi.mock('../../stores/diff', () => ({
  useDiffStore: () => ({ get activeQuickCheck() { return state.check; } }),
}));
vi.mock('../../stores/viewer', () => ({
  useViewerStore: () => ({
    get activeRec() { return state.rec; },
    get cloudScene() { return state.cloud; },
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
  state.check = null;
  state.rec = rec;
  state.cloud = null;
  root = document.createElement('div');
  document.body.append(root);
});

afterEach(() => {
  app?.unmount();
  root.remove();
  app = undefined;
  vi.unstubAllGlobals();
});

function mount(
  check: { total: number; points: [number, number, number][] },
  opts: { rec?: typeof rec | null; cloud?: { n: number; hiPct: number } | null } = {},
) {
  app?.unmount();
  state.check = check;
  if ('rec' in opts) state.rec = opts.rec ?? null;
  if ('cloud' in opts) state.cloud = opts.cloud ?? null;
  app = createApp(ImageQuickCheck);
  app.mount(root);
  return nextTick();
}

const readout = (index: number) => root.querySelectorAll('.metric-value')[index]?.textContent?.replace(/\s+/g, '');

it('keeps every point when the global candidate count is at most 30', async () => {
  await mount({ total: 30, points: [[0.1, 0.1, 3], [0.5, 0.5, 5], [0.9, 0.9, 10]] });
  expect(root.querySelectorAll('.quick-check-bubble')).toHaveLength(3);
});

it('drops points representing four or fewer candidates once the global count exceeds 30', async () => {
  await mount({ total: 31, points: [[0.1, 0.1, 3], [0.5, 0.5, 5], [0.9, 0.9, 10]] });
  expect(root.querySelectorAll('.quick-check-bubble')).toHaveLength(2);
});

it('shows a real zero candidate count instead of a status, with no dots', async () => {
  await mount({ total: 0, points: [] });
  expect(readout(0)).toBe('0处');
  expect(root.querySelectorAll('.quick-check-bubble')).toHaveLength(0);
});

it('separates unmeasured, unavailable and real zero cloud values', async () => {
  await mount({ total: 1, points: [] });
  expect(readout(1)).toBe('未估算');
  await mount({ total: 1, points: [] }, { cloud: { n: 0, hiPct: 0 } });
  expect(readout(1)).toBe('不可用');
  await mount({ total: 1, points: [] }, { cloud: { n: 10, hiPct: 0 } });
  expect(readout(1)).toBe('0%');
  await mount({ total: 1, points: [] }, { cloud: { n: 10, hiPct: 22.2 } });
  expect(readout(1)).toBe('22.2%');
});

it('shows unavailable readings and an empty tile when there is no active image', async () => {
  await mount({ total: 1, points: [] }, { rec: null });
  expect(readout(0)).toBe('不可用');
  expect(readout(1)).toBe('不可用');
  expect(root.querySelector('.quick-check-thumb')?.classList.contains('empty')).toBe(true);
});
