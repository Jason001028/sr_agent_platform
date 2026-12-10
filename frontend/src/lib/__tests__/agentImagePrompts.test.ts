import { expect, it } from 'vitest';
import { agentImagePrompts } from '../agentImagePrompts';

type Image = Parameters<typeof agentImagePrompts>[0];
const dir = '/scenes/JXGF07D03_PMS_20260101010101_200516571_101_0001_001_L1_PAN';
const pan: Image = { id: 1, name: 'PAN.tif', W: 120, H: 90, sceneDir: dir, lqPath: dir, sceneId: 'pan', stageKind: 'input' };
const nosr: Image = { ...pan, id: 2, name: 'PAN_ori.tif', sceneId: 'nosr', stageKind: 'nosr' };
const sr: Image = { ...pan, id: 3, name: 'PAN_sr.tif', sceneId: 'sr', stageKind: 'product', resolvedSuffix: 'SR' };

it('offers one short repair and quality-check draft for a bound GF07 PAN', () => {
  const prompt = { label: '修复并质检', text: '请你开始修复这张GF07图像，最后质检一下修复效果。' };
  expect(agentImagePrompts(pan, [pan, nosr, sr])).toEqual([prompt]);
  expect(agentImagePrompts(pan, [pan])).toEqual([prompt]);
  const unbound = { ...pan, sceneId: null };
  expect(agentImagePrompts(unbound, [unbound])[0].label).toBe('检查局部模糊');
});

it.each([
  ['JL1KF01A', 'KF01'],
  ['JL1KF02B04', 'KF02'],
  ['KF02B04', 'KF02'],
])('offers a repair and quality-check draft for a bound %s PAN', (satellite, series) => {
  const sceneDir = `/scenes/${satellite}_PMS03_20260917120612_200538728_102_0020_001_L1_PAN`;
  const kfPan = { ...pan, sceneDir, lqPath: sceneDir };
  expect(agentImagePrompts(kfPan, [kfPan])).toEqual([
    { label: '修复并质检', text: `请你开始修复这张${series}图像，最后质检一下修复效果。` },
  ]);
  for (const other of [{ ...kfPan, sceneId: null }, { ...kfPan, stageKind: 'nosr' as const }]) {
    expect(agentImagePrompts(other, [other])[0].label).toBe('检查局部模糊');
  }
});

it('counts an identified unopened SR card but ignores pending, unverified, and incompatible peers', () => {
  expect(agentImagePrompts(nosr, [nosr, { ...sr, W: 0, H: 0 }])[0].label).toBe('对比 NOSR 与 SR');
  for (const excluded of [
    { ...sr, sceneId: null }, { ...sr, pending: true }, { ...sr, pendingError: '读取失败' },
    { ...sr, name: 'MSS_sr.tif' }, { ...sr, stageKind: undefined }, { ...sr, sceneDir: '/other' },
  ]) {
    expect(agentImagePrompts(nosr, [nosr, excluded])[0].label).toBe('检查局部模糊');
  }
});

it('keeps standalone SR and MSS tasks grounded in their own data', () => {
  expect(agentImagePrompts(sr, [sr])[0].label).toBe('修复质量验收');
  expect(agentImagePrompts(sr, [sr])).toHaveLength(1);
  const old = { ...sr, resolvedSuffix: 'old_latest' };
  expect(agentImagePrompts(old, [old])[0].text).toContain('历史 SR 结果');
  const mss = { ...pan, name: 'MSS.tif' };
  expect(agentImagePrompts(mss, [mss])[0].text).toContain('当前 MSS 影像');
  expect(agentImagePrompts({ ...pan, stageKind: 'mask' }, [pan])).toEqual([]);
});
