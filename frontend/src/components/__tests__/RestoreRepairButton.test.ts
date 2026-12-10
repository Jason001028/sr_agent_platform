// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createApp, h, nextTick, reactive } from 'vue';

const state = vi.hoisted(() => ({ viewer: {} as any, eligible: vi.fn(), apply: vi.fn(), discardMtfc: vi.fn(),
  refreshCards: vi.fn().mockResolvedValue(undefined) }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => state.viewer }));
vi.mock('../../stores/imageRefresh', () => ({ useImageRefreshStore: () => ({
  discardRestoredMtfc: state.discardMtfc, refreshCards: state.refreshCards,
}) }));
vi.mock('../../lib/repairRestore', () => ({
  repairRestoreEligible: state.eligible, applyRepairRestore: state.apply,
}));
import RestoreRepairButton from '../RestoreRepairButton.vue';

function mount() {
  const app = createApp({ render: () => h(RestoreRepairButton) });
  const host = document.createElement('div');
  app.mount(host);
  return { app, host };
}

it('stays light until the scene has a verified repair record', async () => {
  state.viewer = reactive({ activeRec: { id: 1, sceneId: 'scene', srcRev: 'rev', previewOnly: false, stageKind: 'input' } });
  state.eligible.mockResolvedValue({ available: false, reason: '没有修复前备份，无需恢复' });
  const { app, host } = mount();
  try {
    const button = host.querySelector<HTMLButtonElement>('[data-e2e="restore-repair"]')!;
    expect(button.textContent?.trim()).toBe('恢复现场');
    await vi.waitFor(() => expect(button.title).toBe('没有修复前备份，无需恢复'));
    expect(button.disabled).toBe(true);
    expect(button.classList.contains('restore-ready')).toBe(false);
    expect(button.querySelector('svg')).toBeNull();
  } finally {
    app.unmount();
  }
});

it('turns light green with a same-colour icon and restores after confirmation', async () => {
  const refreshFineTunedPan = vi.fn().mockResolvedValue(true);
  const showToast = vi.fn();
  const rec = { id: 7, sceneId: 'scene', srcRev: 'rev', sceneDir: '/scene', previewOnly: false,
    stageKind: 'input', mtfcAdded: false };
  state.viewer = reactive({ activeRec: rec, recs: [rec], refreshFineTunedPan, showToast });
  state.eligible.mockResolvedValue({ available: true, body: 'PAN.tif', backup: 'PAN_old_latest.tif',
    receipt: '_SRREPAIR_x.json', archive: 'PAN_rejected_20260101000000.tif', revision: 'rev', mtfc_added: true });
  state.apply.mockResolvedValue({ body: 'PAN.tif', backup: 'PAN_old_latest.tif',
    archive: 'PAN_rejected_20260101000000.tif', receipt: '_SRRESTORE_x.json',
    revision: 'rev-old', scene_id: 'scene', mtfc_reverted: true });
  const methods = { showModal: HTMLDialogElement.prototype.showModal, close: HTMLDialogElement.prototype.close };
  Object.assign(HTMLDialogElement.prototype, { showModal: vi.fn(), close: vi.fn() });
  const { app, host } = mount();
  try {
    const button = host.querySelector<HTMLButtonElement>('[data-e2e="restore-repair"]')!;
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    expect(state.viewer.activeRec.mtfcAdded).toBe(true);
    expect(button.classList.contains('restore-ready')).toBe(true);
    expect(button.querySelector('svg')).not.toBeNull();
    expect(button.textContent?.trim()).toBe('恢复现场');

    button.click();
    await nextTick();
    expect(state.refreshCards).not.toHaveBeenCalled();
    const confirm = document.querySelector<HTMLButtonElement>('[data-e2e="restore-confirm"]')!;
    expect(confirm.textContent?.trim()).toBe('确认恢复');
    confirm.click();
    await vi.waitFor(() => expect(state.apply).toHaveBeenCalledWith('scene', 'rev'));
    await vi.waitFor(() => expect(showToast).toHaveBeenCalled());
    expect(state.viewer.activeRec.mtfcAdded).toBe(false);
    expect(state.discardMtfc).toHaveBeenCalledWith('/scene');
    expect(refreshFineTunedPan).toHaveBeenCalledWith(7, {
      token: '', scene_id: 'scene', revision: 'rev-old', undo_available: false, version: null,
    });
    expect(showToast).toHaveBeenCalledWith('已恢复现场，超分产物已归档为 PAN_rejected_20260101000000.tif');
    expect(state.refreshCards).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(button.disabled).toBe(true));
  } finally {
    Object.assign(HTMLDialogElement.prototype, methods);
    app.unmount();
  }
});
