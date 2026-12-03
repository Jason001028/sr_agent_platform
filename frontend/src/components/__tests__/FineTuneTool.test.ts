// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';

const state = vi.hoisted(() => ({ viewer: {} as any, eligible: vi.fn() }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../lib/fineTune', () => ({ fineTuneEligible: state.eligible }));
import FineTuneTool from '../FineTuneTool.vue';

it('keeps the toolbar button disabled until the current image revision is verified', async () => {
  state.viewer = reactive({ activeRec: null, drawMode: false } as any);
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

    const image = { id: 1, sceneId: 'old', lqPath: '/scene', thumb: {}, srcRev: 'v1', stageKind: 'input' };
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
    await Promise.resolve();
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
