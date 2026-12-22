// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';

const state = vi.hoisted(() => ({ viewer: {} as any, edge: vi.fn(), eligible: vi.fn(), open: vi.fn(), suggest: vi.fn(), reference: vi.fn() }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../lib/fineTune', async importOriginal => ({ ...await importOriginal<typeof import('../../lib/fineTune')>(), fineTuneEligible: state.eligible, openFineTune: state.open,
  previewEdges: state.edge, suggestFineTune: state.suggest, checkFineTuneReference: state.reference }));
vi.mock('../FineTuneComparison.vue', () => ({ default: { render: () => null } }));
vi.mock('../RestoreRepairButton.vue', () => ({ default: { render: () => null } }));
import FineTuneTool from '../FineTuneTool.vue';

it.each(['polygon', 'enabled', 'disabled', 'aligned', 'stage'])('batches explicitly checked blocks with %s preview', async mode => {
  const target = { id: 1, scene_id: 'pan', revision: 'v1', center: [5, 5], polygon: [[2, 2], [8, 2], [8, 8]], compression_block: true };
  if (mode !== 'polygon') target.polygon.push([2, 8]);
  state.edge.mockReset().mockImplementation(async (_token, _params, _blocks, confirm) => ({
    result: { candidate: confirm ? 'confirmed' : 'auto', changed: 10,
      reports: [{ high: [34], medium: [35], bands: [{}], references: { top: 1 } }] },
    patch: new Uint16Array(49),
  }));
  const first = { center: target.center, polygon: target.polygon };
  const second = { center: [12, 12], polygon: [[10, 10], [14, 10], [14, 14]] };
  const third = { center: [30, 30], polygon: [[28, 28], [32, 28], [32, 32]] };
  const publishFineTune = vi.fn().mockResolvedValue(true);
  state.viewer = reactive({ activeRec: { id: 1, sceneId: 'pan', srcRev: 'v1' }, localMask: null,
    fineTunePublication: { busy: false, refreshing: false, error: '' },
    publishFineTune,
    compressionBlockSelection: () => state.viewer.localMask
      ? { target: state.viewer.localMask, blocks: [first, second, third] } : { reason: '当前视野没有掩码' } });
  const app = createApp({ render: () => h(FineTuneTool, { compressionBlock: true }) });
  const host = document.createElement('div');
  app.mount(host);
  const button = host.querySelector<HTMLButtonElement>('[data-e2e="compression-block-repair"]')!;
  const dialogPrototype = HTMLDialogElement.prototype;
  const methods = { showModal: dialogPrototype.showModal, close: dialogPrototype.close };
  Object.assign(dialogPrototype, { showModal: vi.fn(), close: vi.fn() });
  state.reference.mockResolvedValue(undefined);
  state.open.mockResolvedValueOnce({ meta: { scene_id: mode === 'stage' ? '~absolute' : 'pan', token: 'batch', rectangle: mode !== 'polygon', revision: 'v1', box: [0, 0, 16, 16], region: [2, 2, 7, 7], upper: 4095 },
    pixels: new Uint16Array(256) });
  const messages = vi.fn();
  class PreviewWorker {
    onmessage?: (message: object) => void;
    postMessage(data: { params?: { brightness: number } }) {
      messages(data);
      queueMicrotask(() => this.onmessage?.({ data: { ...data, changed: Number(!!data.params?.brightness) } }));
    }
    terminate() { this.onmessage = undefined; }
  }
  vi.stubGlobal('Worker', PreviewWorker);
  try {
    expect(button.disabled).toBe(true);
    expect(button.title).toBe('当前视野没有掩码');
    const previousChecks = state.eligible.mock.calls.length;
    state.viewer.localMask = target;
    await nextTick();
    expect(button.disabled).toBe(false);
    expect(button.classList.contains('compression-ready')).toBe(true);
    expect(state.eligible.mock.calls).toHaveLength(previousChecks);
    button.click();
    await vi.waitFor(() => expect(state.open).toHaveBeenLastCalledWith(target));
    const batch = () => Array.from(document.querySelectorAll<HTMLButtonElement>('.fine-footer button'))
      .find(item => item.textContent === '应用到所有选中块')!;
    await vi.waitFor(() => expect(batch()?.disabled).toBe(true));
    expect(document.querySelector('.fine-scope')?.textContent).toContain('7 × 7 原图像素');
    if (mode === 'aligned') {
      vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
      const aligned = { center: [5,5], polygon: [[1,1],[9,1],[9,9],[1,9]] };
      state.suggest.mockResolvedValueOnce({ improved: true, aligned, message: '范围已校准',
        recommended: { brightness: -120, sharpness: 0, contrast: 0 } });
      state.open.mockResolvedValueOnce({ meta: { scene_id: 'pan', token: 'aligned', rectangle: true,
        revision: 'v1', box: [0,0,16,16], region: [1,1,9,9], upper: 4095 }, pixels: new Uint16Array(256) });
      document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!.click();
      await vi.waitFor(() => expect(state.edge.mock.calls.at(-1)?.[2]).toEqual([aligned]));
      expect(document.querySelector('.fine-scope')?.textContent).toContain('9 × 9 原图像素');
      expect(document.querySelector('.fine-auto-status')?.textContent).toContain('范围已校准');
      const apply = document.querySelector<HTMLButtonElement>('.fine-apply')!;
      await vi.waitFor(() => expect(apply.disabled).toBe(false));
      apply.click();
      await vi.waitFor(() => expect(publishFineTune).toHaveBeenCalledWith(1,'aligned',
        expect.objectContaining({ brightness: -120, candidate: 'auto' })));
      return;
    }
    const input = document.querySelector<HTMLInputElement>('input[aria-label="亮度精确 DN"]')!;
    if (mode === 'disabled') {
      document.querySelector<HTMLInputElement>('.fine-edge input')!.click();
      await nextTick();
    }
    if (mode === 'disabled') {
      vi.stubGlobal('matchMedia', () => ({ matches: true }));
      state.suggest.mockResolvedValueOnce({ improved: true, message: '周边影像',
        recommended: { brightness: -237, sharpness: 0, contrast: 12 } });
      document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!.click();
      await vi.waitFor(() => expect(input.value).toBe('-237'));
      expect([input.min, input.max, input.step]).toEqual(['-300', '300', '1']);
      expect(document.querySelector<HTMLInputElement>('#fine-brightness')!.value).toBe('-237');
      expect(messages).toHaveBeenCalledWith(expect.objectContaining({
        params: { gamma: 1, midTexture: 0, denoise: 0, brightness: -237, sharpness: 0, contrast: 12 },
      }));
      const contrast = document.querySelector<HTMLInputElement>('#fine-contrast')!;
      contrast.value = '0';
      contrast.dispatchEvent(new Event('input'));
    }
    input.value = '42';
    input.dispatchEvent(new Event('change'));
    if (mode === 'stage') {
      const stage = document.querySelector<HTMLButtonElement>('[data-e2e="stage-block"]')!;
      expect(stage.textContent).toBe('暂存本次修改');
      state.viewer.stageBlock = vi.fn();
      state.viewer.locatePixel = vi.fn();
      await vi.waitFor(() => expect(stage.disabled).toBe(false));
      stage.click();
      expect(publishFineTune).not.toHaveBeenCalled();
      const entry = state.viewer.stageBlock.mock.calls[0][0];
      expect(entry.params.brightness).toBe(42);
      state.viewer.activeBlocks = [entry];
      state.open.mockResolvedValueOnce({ meta: { scene_id: 'pan', token: 'new', rectangle: true,
        revision: 'v1', box: [0,0,16,16], region: [2,2,7,7], upper: 4095 }, pixels: new Uint16Array(256) });
      state.viewer.requestedBlock = entry;
      await vi.waitFor(() => expect(state.viewer.locatePixel).toHaveBeenCalledWith(5.5,5.5));
      await vi.waitFor(() => expect(document.querySelector<HTMLInputElement>('input[aria-label="亮度精确 DN"]')?.value).toBe('42'));
      expect(state.open).toHaveBeenLastCalledWith(target);
      return;
    }
    const fade = document.querySelector<HTMLButtonElement>('.fine-fade');
    if (mode === 'enabled') {
      const apply = document.querySelector<HTMLButtonElement>('.fine-apply')!;
      await vi.waitFor(() => expect(apply.disabled).toBe(false));
      expect(fade!.getAttribute('aria-checked')).toBe('false');
      for (const on of [true, false, true, false]) {
        fade!.click();
        await nextTick();
        await nextTick();
        expect(messages).toHaveBeenLastCalledWith(expect.objectContaining({ reuse: true, fade: on }));
        expect(fade!.getAttribute('aria-checked')).toBe(String(on));
        expect(apply.disabled).toBe(on);
        expect(input.value).toBe('42');
        expect(state.edge).toHaveBeenCalledTimes(1);
        expect(publishFineTune).not.toHaveBeenCalled();
      }
    } else if (mode === 'polygon') expect(fade).toBeNull();
    else expect(fade!.disabled).toBe(true);
    document.querySelectorAll<HTMLInputElement>('.fine-blocks input')[1].click();
    await vi.waitFor(() => expect(batch().disabled).toBe(false));
    if (mode === 'enabled') {
      expect(document.querySelector('.fine-edge')?.textContent).toContain('待确认 1');
      expect(fade!.disabled).toBe(true);
      document.querySelectorAll<HTMLInputElement>('.fine-edge input')[1].click();
      await vi.waitFor(() => expect(document.querySelector('.fine-edge')?.textContent).toContain('已确认 1'));
      expect(state.edge.mock.calls.at(-1)?.[3]).toBe(true);
    } else expect(state.edge).not.toHaveBeenCalled();
    batch().click();
    await vi.waitFor(() => expect(publishFineTune).toHaveBeenCalledExactlyOnceWith(
      1, 'batch', { gamma: 1, midTexture: 0, denoise: 0, brightness: 42, sharpness: 0, contrast: 0, ...(mode === 'enabled' ? { candidate: 'confirmed', edge_compensation: true } : {}) }, [first, second],
    ));
  } finally {
    state.suggest.mockClear();
    app.unmount();
    Object.assign(dialogPrototype, methods);
    vi.unstubAllGlobals();
  }
});

it('enables original-mask tuning after verifying the current PAN revision', async () => {
  state.viewer = reactive({ activeRec: null, drawMode: false,
    fineTunePublication: { busy: false, refreshing: false, error: '' },
    fineTuneMaskTarget: () => state.viewer.drawMode ? null : ({
      id: state.viewer.activeRec.id, scene_id: state.viewer.activeRec.sceneId,
      revision: state.viewer.activeRec.srcRev, center: [8, 8],
    }) });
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
    expect(button.title).toBe('打开原超分掩码范围进行微调');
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
  const target = { id: 1, scene_id: 'pan', revision: 'v1', center: [8, 8] };
  const publishFineTune = vi.fn().mockResolvedValue(true);
  state.viewer = reactive({ activeRec: { id: 1, sceneId: 'pan', lqPath: '/scene', thumb: {}, srcRev: 'v1' },
    fineTunePublication: { busy: false, refreshing: false, error: '' }, fineTuneMaskTarget: () => target,
    publishFineTune, requestedFineTuneDraft: undefined,
    canPreviewFineTuneDraft: (draft: { revision: string }) => draft.revision === state.viewer.activeRec.srcRev });
  state.eligible.mockResolvedValue(true);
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
    expect(state.open).toHaveBeenLastCalledWith(target);
    const exact = document.querySelector<HTMLInputElement>('input[aria-label="亮度精确 DN"]')!;
    expect([field('brightness').min, field('brightness').max, exact.min, exact.max]).toEqual(['-60', '60', '-60', '60']);
    for (const [entered, expected] of [[90, 60], [-90, -60], [0, 0]]) {
      exact.value = String(entered);
      exact.dispatchEvent(new Event('change'));
      await waitFrame();
      expect(field('brightness').valueAsNumber).toBe(expected);
      expect(exact.valueAsNumber).toBe(expected);
    }
    const button = document.querySelector<HTMLButtonElement>('[data-e2e="fine-auto-tune"]')!;
    expect(button.nextElementSibling?.textContent?.trim()).toBe('取消');
    button.click();
    button.click();
    await waitFrame();
    expect(button.disabled).toBe(true);
    expect(state.suggest).toHaveBeenCalledTimes(1);
    expect(state.suggest.mock.calls[0].slice(0, 2)).toEqual(['session', { brightness: 0, sharpness: 0, contrast: 0 }]);
    expect([field('sharpness').min, field('sharpness').max]).toEqual(['-100', '100']);
    resolve({ recommended: { brightness: 78, sharpness: -16, contrast: -4 }, windows: 8, improved: true });
    await waitFrame();
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([60, -16, -4]);
    expect(document.querySelector('[aria-label="局部一致性评分"]')).toBeTruthy();
    const restore = Array.from(document.querySelectorAll('button')).find(b => b.textContent === '恢复推荐')!;
    field('brightness').value = '0';
    field('brightness').dispatchEvent(new Event('input'));
    await waitFrame();
    restore.click();
    await waitFrame();
    expect(field('brightness').valueAsNumber).toBe(60);
    expect(document.querySelector('.fine-auto-status')?.textContent).toContain('已按边界填入');
    Array.from(document.querySelectorAll('button')).find(b => b.textContent === '恢复调参前')!.click();
    await waitFrame();
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([0, 0, 0]);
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
      region: { center: [8, 8], viewport: [0, 0, 16, 16], polygon: [[2, 2], [8, 2], [2, 8]] },
      params: { brightness: 20, sharpness: -12, contrast: -3 } };
    state.viewer.requestedFineTuneDraft = draft;
    await waitFrame();
    expect(document.querySelector('#fine-brightness')).toBeNull();
    state.viewer.requestedFineTuneDraft = { ...draft, revision: 'next' };
    await waitFrame();
    expect(state.open).toHaveBeenLastCalledWith(expect.objectContaining({ polygon: draft.region.polygon }));
    expect(['brightness', 'sharpness', 'contrast'].map(key => field(key).valueAsNumber)).toEqual([20, -12, -3]);
    expect(publishFineTune).not.toHaveBeenCalled();
    document.querySelector<HTMLButtonElement>('.fine-apply')!.click();
    expect(publishFineTune).toHaveBeenCalledWith(2, 'session', draft.params);
  } finally {
    app.unmount();
    Object.assign(dialogPrototype, methods);
    vi.unstubAllGlobals();
  }
});
