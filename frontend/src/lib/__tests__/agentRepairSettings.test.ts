import { expect, it } from 'vitest';
import { agentRepairSettingsForAgent, DEFAULT_AGENT_REPAIR_SETTINGS } from '../agentRepairSettings';

it('forces both surfaces and SSIM for the agent when the auto-mask control selects water', () => {
  const out = agentRepairSettingsForAgent({
    ...DEFAULT_AGENT_REPAIR_SETTINGS, water_only: true, mask_draw_strategy: 'fine',
    detection_method: 'smart',
  });
  expect(out).toMatchObject({
    water_only: false, require_mss_land: false, detection_method: 'ssim', mask_draw_strategy: 'fine',
  });
});

it('forces both surfaces and SSIM for the agent when the auto-mask control selects land', () => {
  const out = agentRepairSettingsForAgent({
    ...DEFAULT_AGENT_REPAIR_SETTINGS, require_mss_land: true, detection_method: 'absdiff',
  });
  expect(out).toMatchObject({ water_only: false, require_mss_land: false, detection_method: 'ssim' });
});
