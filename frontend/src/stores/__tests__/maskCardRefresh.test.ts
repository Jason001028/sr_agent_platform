// @vitest-environment jsdom
import { beforeEach, afterEach, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
vi.mock('../../router/index.js', () => ({ default: {} }));
vi.mock('../../lib/api.js', async original => ({
  ...await original<typeof import('../../lib/api.js')>(),
  apiBakeMask: vi.fn(),
  apiSceneSiblings: vi.fn(),
  fetchDropSceneJpg: vi.fn(),
  fetchSceneJpg: vi.fn(),
}));
import { apiBakeMask, apiSceneSiblings } from '../../lib/api';
import type { SceneRow } from '../../lib/scene';
import { useViewerStore } from '../viewer';

const dir = '/DiskArray/mask-card-scene';
const row = (): SceneRow => ({
  id: 'input', name: 'PAN.tif', satellite: null, sensor: null, date: null,
  size_bytes: 64, fake: false, W: 64, H: 64, rel: null, jpgUrl: null,
  hasPreview: false, lq_path: dir,
});

beforeEach(() => {
  setActivePinia(createPinia()); vi.clearAllMocks(); localStorage.clear();
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 404 })));
});
afterEach(() => { useViewerStore().stopImageLoad(); vi.unstubAllGlobals(); });

it('adds the written mask.tif as a card and refreshes its source identity', async () => {
  const store = useViewerStore();
  const id = store.insertSceneCard({
    name: 'PAN.tif', W: 64, H: 64, sceneId: 'input',
    lqPath: dir, sceneDir: dir, stageKind: 'input', srcRev: 'source-rev',
  }, row());
  const rec = store.recs.find(r => r.id === id)!;
  rec.thumb = {} as never;                 // 写盘前置条件：这张图已经打开过
  rec.maskRois = [[[2, 2], [8, 2], [8, 8]]] as never;
  rec.serverSourceVerified = true;

  vi.mocked(apiBakeMask).mockResolvedValue({
    mask_path: `${dir}/PAN_mask.tif`, mask_txt: `${dir}/PAN_mask.txt`, lq_path: dir,
    task_draft: { lq_path: dir, mask_path: `${dir}/PAN_mask.tif` } as never,
  });
  vi.mocked(apiSceneSiblings).mockResolvedValue({
    sceneId: 'input', lqPath: dir, suffix: '', suffixFrom: 'query', div: 4,
    productCandidates: [], nosrCandidates: [], items: [],
    mask: { kind: 'product', id: 'mask-file', name: 'PAN_mask.tif', exists: true,
      W: 64, H: 64, sizeBytes: 10, mtime: 1, srcRev: 'mask-rev', jpgUrl: null, rel: 'PAN_mask.tif' },
  } as never);

  expect(await store.bakeMaskToServer(rec)).toBe(true);
  await vi.waitFor(() => expect(store.recs.some(r => r.stageKind === 'mask')).toBe(true));

  const card = store.recs.find(r => r.stageKind === 'mask')!;
  expect(card.name).toBe('PAN_mask.tif');
  expect(card.sceneId).toBe('mask-file');
  expect(card.srcRev).toBe('mask-rev');
  expect(card.previewOnly).toBe(true);
  expect(card.tileDisplay).toBe('binary');
  expect(apiSceneSiblings).toHaveBeenLastCalledWith(expect.anything(), 'input',
    undefined, false, [], undefined, true);
});
