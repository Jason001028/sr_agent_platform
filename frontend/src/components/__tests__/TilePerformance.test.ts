// @vitest-environment jsdom
import { createApp, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import TilePerformance from '../TilePerformance.vue';
import { tileDecodeLimit, setTileDecodeLimit } from '../../lib/tileSource';
import { tileSettings } from '../../lib/imageOpen';

vi.mock('../../lib/imageOpen', async importOriginal => ({
  ...await importOriginal<typeof import('../../lib/imageOpen')>(),
  tileSettings: vi.fn(),
}));

it('loads on expand and applies or resets all five tile limits', async () => {
  const defaults = { workers: 3, defaultWorkers: 3, pending: 32, cache: 32, gdal: 0 };
  vi.mocked(tileSettings).mockImplementation(async options => ({ ...(options ?? defaults) }));
  const root = document.createElement('div');
  const app = createApp(TilePerformance);
  app.mount(root);
  try {
    expect(tileSettings).not.toHaveBeenCalled();
    const panel = root.querySelector('details')!;
    panel.open = true;
    panel.dispatchEvent(new Event('toggle'));
    await vi.waitFor(() => expect(root.querySelectorAll('select')).toHaveLength(5));
    root.querySelectorAll('select').forEach(select => {
      select.selectedIndex = select.options.length - 1;
      select.dispatchEvent(new Event('change'));
    });
    await nextTick();
    const buttons = root.querySelectorAll('button');
    buttons[1].click();
    await vi.waitFor(() => expect(tileDecodeLimit()).toBe(8));
    expect(tileSettings).toHaveBeenLastCalledWith({ ...defaults, workers: 8, pending: 48, cache: 512, gdal: 2048 });
    buttons[0].click();
    await nextTick();
    buttons[1].click();
    await vi.waitFor(() => expect(tileDecodeLimit()).toBe(4));
    expect(tileSettings).toHaveBeenLastCalledWith(defaults);
  } finally {
    app.unmount();
    setTileDecodeLimit(4);
  }
});
