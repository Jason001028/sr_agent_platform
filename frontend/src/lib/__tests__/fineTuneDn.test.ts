import { expect, it } from 'vitest';
import { prepareFineTune, roundDn } from '../fineTuneDn';
import type { FineTuneMeta } from '../fineTune';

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
