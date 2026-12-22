import { expect, it } from 'vitest';
import { prepareFineTune, previewFade, roundDn } from '../fineTuneDn';
import type { FineTuneMeta } from '../fineTune';

it('matches backend DN vectors across scale switches and excludes a bright mask hole', () => {
  const meta = { box: [0,0,33,17], region: [0,0,33,17], black: 0, white: 4095,
    pivot: 2000, upper: 65535, nodata: null } as FineTuneMeta;
  const pixels = Uint16Array.from({ length: 33*17 }, (_, i) => 2000 + Math.round(200*Math.cos((i%33)*Math.PI/8)));
  const flags = new Uint8Array(pixels.length).fill(7);
  flags[278] = 1;
  pixels[278] = 65535;
  const sample = prepareFineTune(pixels, flags, meta);
  for (const [sharpScale, sharpness, expected] of [
    [7, 100, [2004,2092,65535,2204,2221,2205,2156]],
    [15, 100, [2003,2106,65535,2248,2267,2248,2188]],
    [15, -100, [1997,2048,65535,2122,2133,2122,2094]],
    [7, -100, [1996,2062,65535,2166,2179,2165,2126]],
    [3, 100, [2000,2103,65535,2180,2208,2192,2146]],
  ] as const) {
    const dn = pixels.slice();
    sample.render({ brightness: 0, contrast: 0, sharpScale, sharpness }, undefined, false, dn);
    expect([...dn.slice(276,283)]).toEqual(expected);
  }
});

it('paints only the exterior from frozen UInt16 samples without accumulating across toggles', () => {
  const meta = { rectangle: true, box: [100, 200, 16, 12], region: [102, 208, 12, 4],
    black: 60000, white: 60255, upper: 65535, nodata: 0 } as FineTuneMeta;
  const pixels = new Uint16Array(192).fill(60100);
  const flags = new Uint8Array(192).fill(1);
  for (let y = 8; y < 12; y++) flags.fill(7, y * 16 + 2, y * 16 + 14);
  for (const [d, shift] of [45, 30, 15].entries()) {
    const start = (7 - d) * 16 + 2;
    pixels.fill(60100 + shift, start, start + 12);
    pixels[start] += 3;
  }
  const frozen = pixels.slice();
  const patch = new Uint16Array(48).fill(60088);
  const sample = prepareFineTune(pixels, flags, meta);
  const params = { brightness: -50, contrast: 0, sharpness: 0 };
  const baseline = sample.render(params, patch);
  for (let k = 0; k < 3; k++) {
    const result = sample.render(params, patch, true);
    expect(result.exterior).toBe(36);
    for (let i = 0; i < pixels.length; i++) {
      const x = i % 16, y = Math.floor(i / 16);
      const corrected = y >= 5 && y < 8 && x >= 2 && x < 14;
      expect(result.after[4 * i]).toBe(corrected ? (x === 2 ? 103 : 100) : baseline.after[4 * i]);
    }
    expect(sample.render(params, patch, false)).toEqual(baseline);
  }
  expect(pixels).toEqual(frozen);
  expect(patch.every(dn => dn === 60088)).toBe(true);
  for (const blocked of [0, 3, 7]) {
    flags[2] = blocked;
    expect(previewFade(pixels, flags, meta, -50, () => expect.fail())).toBe(0);
  }
});

it('skips single rows, flat stripes and clipped profiles and rounds half DN to even', () => {
  const meta = { rectangle: true, box: [0, 0, 12, 10], region: [0, 8, 12, 2],
    upper: 65535, nodata: 0 } as FineTuneMeta;
  const pixels = new Uint16Array(120).fill(65490);
  const flags = new Uint8Array(120).fill(1);
  pixels.fill(65470, 84, 96);
  for (const level of [65490, 65470]) {
    pixels.fill(level, 72, 84);
    expect(previewFade(pixels, flags, meta, 40, () => expect.fail())).toBe(0);
  }
  pixels.fill(65480, 72, 84);
  pixels.fill(65469, 84, 90);
  pixels[90] = 65534;
  const out = pixels.slice();
  expect(previewFade(pixels, flags, meta, 40, (i, dn) => { out[i] = dn; })).toBe(24);
  expect(out[84]).toBe(65489);
  expect(out[90]).toBe(65535);
  meta.region[1] = 7;
  expect(previewFade(pixels, flags, meta, 40, () => expect.fail())).toBe(0);
});

it('matches native compensation with a fixed pivot and a masked halo', () => {
  const pixels = new Uint16Array([10, 20, 30, 40, 50, 30, 65, 80, 90, 100, 110, 120]);
  const flags = new Uint8Array([1, 3, 1, 1, 3, 7, 7, 3, 1, 1, 1, 1]);
  const meta = { box: [0, 0, 4, 3], black: 0, white: 255, pivot: 47.5, nodata: 0, upper: 255 } as FineTuneMeta;
  const sample = prepareFineTune(pixels, flags, meta);
  const zero = sample.render({ brightness: 0, sharpness: 0, contrast: 0 });
  expect(zero.after).toEqual(sample.before);
  expect(zero.changed).toBe(0);
  const edited = sample.render({ brightness: 7, sharpness: 50, contrast: 10 });
  expect(Array.from(edited.after.filter((_, i) => i % 4 === 0))).toEqual(
    [10, 20, 30, 40, 50, 27, 79, 80, 90, 100, 110, 120],
  );
  expect(edited.changed).toBe(2);
  expect(sample.boundaryBefore).toBeCloseTo(-80 / 3);
  expect(edited.boundaryAfter).toBeCloseTo(-55 / 3);
  expect(sample.contour).toContain('M1 1h2');

  const softened = sample.render({ brightness: 0, sharpness: -50, contrast: 0 });
  expect(Array.from(softened.after.filter((_, i) => i % 4 === 0))).toEqual(
    [10, 20, 30, 40, 50, 38, 60, 80, 90, 100, 110, 120],
  );
});

it('uses ties-to-even rounding and flags NoData produced by clipping', () => {
  expect([-1.5, -.5, .5, 1.5, 2.5].map(roundDn)).toEqual([-2, 0, 0, 2, 2]);
  const meta = { box: [0, 0, 1, 1], black: 0, white: 255, pivot: 2, nodata: 0, upper: 255 } as FineTuneMeta;
  const result = prepareFineTune(new Uint16Array([2]), new Uint8Array([7]), meta)
    .render({ brightness: -8, sharpness: 100, contrast: 0 });
  expect(result.invalid).toBe(true);
  expect(result.boundaryAfter).toBeNull();
});

it('renders the exact backend crop at its native offset including restored DN', () => {
  const meta = { box: [11, 12, 4, 2], region: [12, 13, 2, 1], black: 0, white: 255,
    pivot: 50, upper: 65535, nodata: 0 } as FineTuneMeta;
  const sample = prepareFineTune(new Uint16Array(8).fill(40), new Uint8Array([1,1,1,1,1,7,7,1]), meta);
  const result = sample.render({ brightness: -60, contrast: 0, sharpness: 0 }, new Uint16Array([40, 20]));
  expect(result.changed).toBe(1);
  expect(result.invalid).toBe(false);
  expect(result.after[20]).toBe(40);
  expect(result.after[24]).toBe(20);
});
