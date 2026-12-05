// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';

const state = vi.hoisted(() => ({ viewer: {} as any, eligible: vi.fn(), region: vi.fn(), open: vi.fn(), suggest: vi.fn(), reference: vi.fn() }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../lib/fineTune', () => ({ fineTuneEligible: state.eligible, openFineTune: state.open,
  fineTuneRegionEligible: state.region, suggestFineTune: state.suggest, checkFineTuneReference: state.reference }));
vi.mock('../FineTuneComparison.vue', () => ({ default: { render: () => null } }));
import FineTuneTool from '../FineTuneTool.vue';

it('opens the original mask by default and verifies the viewport when a ROI is selected', async () => {
  state.viewer = reactive({ activeRec: null, drawMode: false, center: [8, 8], polygon: undefined,
    fineTunePublication: { busy: false, refreshing: false, error: '' },
    fineTuneTarget: () => ({ id: state.viewer.activeRec.id, scene_id: state.viewer.activeRec.sceneId,
      revision: state.viewer.activeRec.srcRev, center: state.viewer.center, viewport: [0, 0, 32, 32],
      polygon: state.viewer.polygon }) } as any);
  const regions = new Map<number, { resolve: (result: boolean) => void; signal: AbortSignal }>();
  state.region.mockImplementation((target, signal) => new Promise<boolean>(resolve => regions.set(target.center[0], { resolve, signal })));
  const pending = new Map<string, { resolve: (result: boolean) => void; signal: AbortSignal }>();
  state.eligible.mockImplementation((id: string, _revision: string, signal: AbortSignal) =>
    new Promise<boolean>(resolve => pending.set(id, { resolve, signal })));
  const app = createApp({ render: () => h(FineTuneTool) });
  const host = document.createElement('div');
  app.mount(host);
  try {
    const button = host.querySelector<HTMLButtonElement>('[data-e2e="fine-tune"]')!;
    expect(button.textContent).toBe('超分结果微调');
    expect(button.classList.contains('outbtn')).toBe(true);
    expect(button.disabled).toBe(true);

    const image = { id: 1, sceneId: 'old', lqPath: null, thumb: {}, srcRev: 'v1', stageKind: 'input' };
    state.viewer.activeRec = image;
    await nextTick();
    state.viewer.activeRec = { ...image, id: 2, sceneId: 'current', stageKind: 'product' };
    await nextTick();
    expect(pending.get('old')?.signal.aborted).toBe(true);
    pending.get('old')!.resolve(true);
    await Promise.resolve();
    await nextTick();
    expect(button.disabled).toBe(true);

    pending.get('current')!.resolve(true);
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    expect(regions.size).toBe(0);
    state.viewer.polygon = [[1, 1], [15, 1], [1, 15]];
    await vi.waitFor(() => expect(regions.has(8)).toBe(true));
    expect(button.disabled).toBe(true);
    state.viewer.center = [12, 8];
    await vi.waitFor(() => expect(regions.has(12)).toBe(true));
    expect(regions.get(8)?.signal.aborted).toBe(true);
    regions.get(8)!.resolve(true);
    regions.get(12)!.resolve(false);
    await nextTick();
    expect(button.disabled).toBe(true);
    state.viewer.center = [16, 8];
    await vi.waitFor(() => expect(regions.has(16)).toBe(true));
    regions.get(16)!.resolve(true);
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    state.viewer.polygon = undefined;
    await nextTick();
    expect(button.disabled).toBe(false);
    state.viewer.drawMode = true;
    await nextTick();
    expect(button.disabled).toBe(true);
    state.viewer.activeRec = { ...image, sceneId: 'nosr', stageKind: 'nosr' };
    state.viewer.drawMode = false;
    await nextTick();
    expect(button.disabled).toBe(true);
    expect(pending.has('nosr')).toBe(false);
  } finally {
    app.unmount();
  }
});

it('fills only the open draft, rejects duplicate clicks, and clears the draft on reopen', async () => {
  const target = { id: 1, scene_id: 'pan', revision: 'v1', center: [8, 8], viewport: [0, 0, 16, 16] };
  const publishFineTune = vi.fn().mockResolvedValue(true);
  state.viewer = reactive({ activeRec: { id: 1, sceneId: 'pan', lqPath: '/scene', thumb: {}, srcRev: 'v1' },
    fineTunePublication: { busy: false, refreshing: false, error: '' }, fineTuneTarget: () => target,
    roiSelIndex: () => -1, publishFineTune, requestedFineTuneDraft: undefined,
    canPreviewFineTuneDraft: (draft: { revision: string }) => draft.revision === state.viewer.activeRec.srcRev });
  state.eligible.mockResolvedValue(true);
  state.region.mockResolvedValue(true);
  state.reference.mockResolvedValue(undefined);
  state.open.mockImplementation(async () => ({
    meta: { token: 'session', revision: state.viewer.activeRec.srcRev, box: [0, 0, 2, 2], upper: 4095, brightness_step: 16 },
    pixels: new Uint16Array(4),
  }));
  let resolve!: (value: object) => void;
  state.suggest.mockImplementation(() => new Promise(value => { resolve = value; }));
  class PreviewWorker {
    onmessage?: (message: object) => void;
    postMessage(data: { type: string; sequence?: number }) {
      queueMicrotask(() => this.onmessage?.({ data: { ...data, before: new Uint8ClampedArray(4), changed: 1 } }));
    }
    terminate() { this.onmessage = undefined; }
  }
  vi.stubGlobal('Worker', PreviewWorker);
  vi.stubGlobal('matchMedia', () => ({ matches: true }));
  const dialogPrototype = HTMLDialogElement.prototype;
  const methods = { showModal: dialogPrototype.showModal, close: dialogPrototype.close };
  Object.assign(dialogPrototype, { showModal: vi.fn(), close: vi.fn() });
  const app = createApp({ render: () => h(FineTuneTool) });
  const host = document.createElement('div');
  app.mount(host);
  const waitFrame = async () => { for (let i = 0; i < 5; i++) await nextTick(); };
  const open = async () => {
    const entry = host.querySelector<HTMLButtonElement>('[data-e2e="fine-tune"]')!;
    await vi.waitFor(() => expect(entry.disabled).toBe(false));
    entry.click();
    await waitFrame();
  };
  const field = (key: string) => document.querySelector<HTMLInputElement>(`#fine-${key}`)!;
  try {
    await waitFrame();
    await open();
    const button = document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!;
    expect(button.nextElementSibling?.textContent?.trim()).toBe('取消');
    button.click();
    button.click();
    await waitFrame();
    expect(button.disabled).toBe(true);
    expect(state.suggest).toHaveBeenCalledTimes(1);
    expect(state.suggest.mock.calls[0].slice(0, 2)).toEqual(['session', { brightness: 0, sharpness: 0, contrast: 0 }]);
    resolve({ recommended: { brightness: 41, sharpness: 7, contrast: -4 }, windows: 8, improved: true });
    await waitFrame();
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([41, 7, -4]);
    expect(publishFineTune).not.toHaveBeenCalled();
    document.querySelector<HTMLButtonElement>('[aria-label="关闭"]')!.click();
    await waitFrame();
    state.reference.mockRejectedValueOnce(new Error('NOSR 未配准'));
    await open();
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([0, 0, 0]);
    expect(document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!.disabled).toBe(true);
    expect(document.querySelector('.fine-auto-status')?.textContent).toBe('NOSR 未配准');
    expect(field('brightness').matches(':disabled')).toBe(false);
    document.querySelector<HTMLButtonElement>('[aria-label="关闭"]')!.click();
    await waitFrame();
    await open();
    document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!.click();
    const signal = state.suggest.mock.calls[1][2] as AbortSignal;
    state.viewer.activeRec = { ...state.viewer.activeRec, id: 2, srcRev: 'next' };
    await waitFrame();
    expect(signal.aborted).toBe(true);
    resolve({ recommended: { brightness: 99, sharpness: 0, contrast: 0 }, windows: 4, improved: true });
    await waitFrame();
    expect(document.querySelector('#fine-brightness')).toBeNull();
    const draft = { kind: 'sr_fine_tune_draft.v1', scene_id: 'pan', revision: 'v1', mode: 'auto',
      region: { center: [8, 8], viewport: [0, 0, 16, 16] }, params: { brightness: 20, sharpness: 2, contrast: -3 } };
    state.viewer.requestedFineTuneDraft = draft;
    await waitFrame();
    expect(document.querySelector('#fine-brightness')).toBeNull();
    state.viewer.requestedFineTuneDraft = { ...draft, revision: 'next' };
    await waitFrame();
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([20, 2, -3]);
    expect(publishFineTune).not.toHaveBeenCalled();
    document.querySelector<HTMLButtonElement>('.fine-apply')!.click();
    expect(publishFineTune).toHaveBeenCalledWith(2, 'session', draft.params);
  } finally {
    app.unmount();
    Object.assign(dialogPrototype, methods);
    vi.unstubAllGlobals();
  }
});
