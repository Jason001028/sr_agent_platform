// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { expect, it, vi } from 'vitest';
import { useStructuredCorruption } from '../structuredCorruption';

const api = vi.hoisted(() => ({
  apiStructuredCorruption: vi.fn(), apiStructuredResult: vi.fn(),
  cancelStructuredCorruption: vi.fn().mockResolvedValue(undefined),
}));
vi.mock('../../lib/api', () => api);
vi.mock('../../lib/scene', () => ({ loadSrConfig: () => ({}) }));
vi.mock('../viewer', () => ({ useViewerStore: () => ({
  activeRec: { id: 1, sceneId: 'pan', name: 'PAN.tif', srcRev: 'v', W: 900, H: 900 },
  overlayMasterVisible: true,
}) }));

it('cancels even a late acknowledgement and keeps the new native location', async () => {
  setActivePinia(createPinia());
  const store = useStructuredCorruption();
  let acknowledge!: (value: unknown) => void;
  api.apiStructuredCorruption.mockReturnValueOnce(new Promise(resolve => { acknowledge = resolve; }))
    .mockResolvedValueOnce({ status: 'running', id: 'new' });
  api.apiStructuredResult.mockResolvedValueOnce({
    status: 'FOUND', id: 'new', first_candidate: { bbox: [10, 20, 50, 80] },
    source: { sceneId: 'pan', sourceRevision: 'v', width: 900, height: 900 },
  });
  const old = store.start();
  const current = store.start();
  acknowledge({ status: 'running', id: 'old' });
  await old;
  expect(api.cancelStructuredCorruption).toHaveBeenCalledWith({}, 'old');
  expect(store.busy).toBe(true);
  await current;
  expect(api.apiStructuredCorruption.mock.calls[0][1].presenceOnly).toBe(true);
  expect(store.result?.id).toBe('new');
  const rec = { id: 1, sceneId: 'pan', srcRev: 'v', W: 900, H: 900 };
  expect(store.regionsFor(rec)).toEqual([]);
  store.visible = true;
  expect(store.regionsFor(rec)[0].bbox).toEqual([10, 20, 40, 60]);
});
