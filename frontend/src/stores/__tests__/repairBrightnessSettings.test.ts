// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { expect, it, vi } from 'vitest';
import { apiGetSettings, apiSaveSettings } from '../../lib/api.js';
import { useViewerStore } from '../viewer.js';

vi.mock('../../lib/api.js', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/api.js')>(),
  apiGetSettings: vi.fn(),
  apiSaveSettings: vi.fn(),
}));

it('uses server bounds and reloads the saved local SR compensation settings', async () => {
  const platformSettings = (brightness: number, sharpness = 0, contrast = 0) => ({
    settings: { preview_max_edge: 32768, repair_brightness_dn: brightness,
      repair_sharpness_pct: sharpness, repair_contrast_pct: contrast },
    options: { preview_max_edge: [32768], repair_brightness_dn: { min: -65535, max: 65535 },
      repair_sharpness_pct: { min: 0, max: 100 }, repair_contrast_pct: { min: -100, max: 100 } },
  });
  vi.mocked(apiGetSettings).mockResolvedValueOnce(platformSettings(25))
    .mockResolvedValueOnce(platformSettings(-29, 40, -35));
  vi.mocked(apiSaveSettings).mockResolvedValueOnce(platformSettings(-29))
    .mockResolvedValueOnce(platformSettings(-29, 40)).mockResolvedValueOnce(platformSettings(-29, 40, -35));

  setActivePinia(createPinia());
  const viewer = useViewerStore();
  await viewer.loadPlatformSettings();
  expect(viewer.repairCompensation).toEqual({ repair_brightness_dn: 25, repair_sharpness_pct: 0, repair_contrast_pct: 0 });
  await viewer.setRepairCompensation('repair_brightness_dn', 1.5);
  await viewer.setRepairCompensation('repair_sharpness_pct', -1);
  await viewer.setRepairCompensation('repair_contrast_pct', 101);
  expect(apiSaveSettings).not.toHaveBeenCalled();
  await viewer.setRepairCompensation('repair_brightness_dn', -29);
  expect(apiSaveSettings).toHaveBeenCalledWith(expect.anything(), { repair_brightness_dn: -29 });
  await viewer.setRepairCompensation('repair_sharpness_pct', 40);
  expect(apiSaveSettings).toHaveBeenLastCalledWith(expect.anything(), { repair_sharpness_pct: 40 });
  await viewer.setRepairCompensation('repair_contrast_pct', -35);
  expect(apiSaveSettings).toHaveBeenLastCalledWith(expect.anything(), { repair_contrast_pct: -35 });

  setActivePinia(createPinia());
  const refreshed = useViewerStore();
  await refreshed.loadPlatformSettings();
  expect(refreshed.repairCompensation).toEqual({ repair_brightness_dn: -29, repair_sharpness_pct: 40, repair_contrast_pct: -35 });
});
