import { expect, it } from 'vitest';
import { cardFileName } from '../importTypes';

it('本地与 F5 恢复的 GF 卡片共用短名，产物需匹配场景目录', () => {
  const serial = 'JXGF07D03_PMS_20260622052600_200516571_101_0006_001_L1';
  const name = serial + '_PAN.tif';
  expect(cardFileName(name)).toBe('PAN.tif');
  expect(cardFileName(name, null)).toBe('PAN.tif');
  expect(cardFileName(name, 'product', '/data/' + serial + '_PAN/')).toBe('PAN.tif');
  expect(cardFileName(name, 'product', '/data/' + serial)).toBe('PAN.tif');
  expect(cardFileName(name, 'product', '/data/GF07_other')).toBe(name);
  expect(cardFileName(name, 'nosr', '/data/' + serial)).toBe(name);
  expect(cardFileName('JL1KF02_L1_PAN.tif')).toBe('JL1KF02_L1_PAN.tif');
});

it('只简写 GF 系列 PAN 输入卡，不混淆同名 SC 产物', () => {
  const name = 'JXGF07D03_PMS_20260622052600_200516571_101_0006_001_L1_PAN.tif';
  expect(cardFileName(name, 'input')).toBe('PAN.tif');
  expect(cardFileName(name.slice(2), 'input')).toBe('PAN.tif');
  expect(cardFileName(name, 'product')).toBe(name);
  for (const file of ['PAN.tif', 'PAN_ori.tif', 'GF07_L1_MSS.tif', 'JL1KF02_L1_PAN.tif']) {
    expect(cardFileName(file, 'input')).toBe(file);
  }
});
