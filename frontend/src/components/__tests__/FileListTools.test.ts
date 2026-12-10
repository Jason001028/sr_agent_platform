// @vitest-environment jsdom
import { createPinia } from 'pinia';
import { createApp, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import FileListTools from '../FileListTools.vue';
import { useViewerStore } from '../../stores/viewer';
import type { SceneRow } from '../../lib/scene';

vi.mock('../../router/index.js', () => ({ default: {} }));

it('refreshes the body and removes a vanished backup while retaining an unverified card', async () => {
  const pinia = createPinia();
  const store = useViewerStore(pinia);
  const add = (id: string, name: string, stageKind: 'input' | 'product') => {
    return store.insertSceneCard({ sceneId: id, name, W: 32, H: 32, lqPath: null,
      sceneDir: '/scenes/GF07A_TEST', stageKind, stageSuffix: stageKind === 'product' ? 'old' : undefined },
    { id, name, size_bytes: 100 } as SceneRow, undefined, true);
  };
  const body = add('body', 'PAN.tif', 'input');
  const backup = add('backup', 'PAN_old_latest.tif', 'product');
  const unavailable = add('unavailable', 'other.tif', 'product');
  store.recs[0].stageLabel = '待核对';
  store.recs[0].mtfcAdded = true;
  store.recs[1].fav = true;
  store.activeId = backup;
  const fetchMock = vi.fn(async (url: string) => {
    if (url.endsWith('/body/card-status')) return Response.json({ exists: true, name: 'PAN.tif', mtfcAdded: false });
    if (url.endsWith('/backup/card-status')) return Response.json({ exists: false });
    return Response.json({ detail: '场景目录暂不可访问' }, { status: 503 });
  });
  vi.stubGlobal('fetch', fetchMock);
  const host = document.createElement('div');
  const app = createApp(FileListTools).use(pinia);
  app.mount(host);
  try {
    const button = host.querySelector<HTMLButtonElement>('[data-e2e="ft-refresh"]')!;
    expect(button.querySelector('img')?.src).toContain('/icon/refresh-cw.svg');
    button.click();
    await nextTick();
    expect(button.disabled).toBe(true);
    await vi.waitFor(() => expect(button.disabled).toBe(false));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(store.recs.map(rec => rec.id)).toEqual([body, unavailable]);
    expect(store.activeId).toBeNull();
    expect(store.recs[0]).toMatchObject({ stageLabel: 'PAN', mtfcAdded: false });
  } finally {
    app.unmount();
    vi.unstubAllGlobals();
  }
});
