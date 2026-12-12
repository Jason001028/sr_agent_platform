import { expect, it } from 'vitest';
import { floodSelect, rowIntervals } from '../maskgen';
import { refineWandGeometry, selectNativeWand, wandDnLevels } from '../wandGeometry';

function fixture(w: number, h: number, target: (x: number, y: number) => boolean) {
  const seed = Uint8Array.from({ length: w * h }, (_, i) => Number(target(i % w, Math.floor(i / w))));
  const dn = Uint16Array.from(seed, on => on ? 49000 : 1100);
  return { seed, dn, w, h };
}

function run({ seed, dn, w, h }: ReturnType<typeof fixture>, pixel = seed.indexOf(1)) {
  const result = refineWandGeometry(seed, w, h, wandDnLevels(dn, pixel), pixel);
  if (!result || result.strategy === 'too-complex') throw new Error('Fixture was not representable');
  const actual = new Uint8Array(w * h);
  for (let y = 0; y < h; y++) for (const [a,b] of rowIntervals(result.polygons, y)) {
    actual.fill(1, y * w + Math.ceil(a), y * w + Math.floor(b) + 1);
  }
  return { ...result, actual, vertices: result.polygons.reduce((n, p) => n + p.length, 0) };
}

it('fits native rectangles at the image frame, including a one-pixel scan line', () => {
  for (const shape of [fixture(1031, 519, (x, y) => x >= 505 && x < 530 && y >= 498),
    fixture(301, 21, (x, y) => y === 10 && x < 300)]) {
    const result = run(shape);
    expect(result.strategy).toBe('rectangle');
    expect(result.vertices).toBe(4);
    expect(result.actual.findIndex((value, i) => value !== shape.seed[i])).toBe(-1);
    expect(result.metrics).toEqual({ coverage: 1, extraRatio: 0, iou: 1, coreCoverage: 1, boundaryOffset: 0 });
  }
});

it('snaps only to a supported native edge within the additional-pixel budget', () => {
  const shape = fixture(281, 40, (x, y) => x >= 9 && x <= 268 && y >= 6 && y <= 30);
  for (let y = 6; y <= 30; y++) shape.dn[y * shape.w + 8] = 49000;
  const result = run(shape);
  expect(result.strategy).toBe('rectangle');
  expect(result.polygons[0][0]).toEqual([8, 6]);
  expect(result.metrics).toEqual({ coverage: 1, coreCoverage: 1,
    extraRatio: 1 / 260, iou: 260 / 261, boundaryOffset: 1 });
});

it.each([
  ['L', (x: number, y: number) => x < 28 || y >= 69],
  ['U', (x: number, y: number) => x < 28 || x >= 68 || y >= 69],
  ['staircase', (x: number, y: number) => y >= 56 - x || x >= 60],
])('simplifies a concave %s with exact coverage', (_, body) => {
  const shape = fixture(96, 94, (x, y) => x >= 10 && x < 86 && y >= 10 && y < 84 && body(x,y));
  const result = run(shape);
  expect(result.strategy).toBe('contour');
  expect(result.vertices).toBeLessThan(result.originalVertices! / 4);
  expect(result.actual).toEqual(shape.seed);
});

it('removes deterministic weak spurs while preserving a narrow DN-supported branch', () => {
  const shape = fixture(256, 180, (x, y) =>
    (x >= 20 && x < 170 && y >= 30 && y < 145 && (x < 100 || y > 76))
    || (y === 104 && x >= 170 && x < 242));
  const expected = shape.seed.slice();
  let prng = 4312, spurs = 0;
  for (let x = 22; x < 98; x += 2) {
    prng = (Math.imul(prng, 1664525) + 1013904223) >>> 0;
    if (prng % 7 > 3) { shape.seed[29 * shape.w + x] = 1; spurs++; }
  }
  expect(spurs).toBeGreaterThan(10);
  const result = run(shape, 31 * shape.w + 30);
  expect(result.removed).toBe(spurs);
  expect(result.actual).toEqual(expected);
  expect(result.actual[104 * shape.w + 241]).toBe(1);
  expect(result.metrics.coreCoverage).toBe(1);
});

it('fills a weak pinhole while preserving a real hole and a nearby disconnected target', () => {
  const shape = fixture(100, 72, (x, y) =>
    (x >= 7 && x <= 81 && y >= 7 && y <= 64 && !(x >= 30 && x <= 58 && y >= 21 && y <= 46))
    || (x === 83 && y >= 27 && y <= 44));
  const expected = shape.seed.slice();
  shape.seed[13 * shape.w + 13] = 0;
  const result = run(shape);
  expect(result.strategy).toBe('runs');
  expect(result.added).toBe(1);
  expect(result.actual).toEqual(expected);
  expect(result.actual[34 * shape.w + 82]).toBe(0);
});

it('rejects a near rectangle with a real notch and preserves native DN distinctions and NoData', () => {
  const shape = fixture(181, 116, (x,y) => x >= 8 && x <= 171 && y >= 8 && y <= 106 && !(x === 171 && y > 45 && y < 61));
  const result = run(shape);
  expect(result.strategy).not.toBe('rectangle');
  expect(result.actual).toEqual(shape.seed);
  const dns = Uint16Array.from([40271, 40272, 40273, 65535]);
  const level = wandDnLevels(dns, 1, 65535);
  expect(level(0)).not.toEqual(level(1));
  expect(level(2)).not.toEqual(level(1));
  expect(Array.from(floodSelect(4, 1, level, 1, 0, 5, 64))).toEqual([0, 1, 0, 0]);
  expect(Array.from(floodSelect(4, 1, level, 3, 0, 20, 64))).toEqual([0, 0, 0, 0]);
});

it('returns an explicit result instead of truncating a heavily fragmented union', () => {
  const shape = fixture(73, 73, (x, y) => (x + y) % 2 === 0);
  expect(refineWandGeometry(shape.seed, shape.w, shape.h, wandDnLevels(shape.dn, 0), 0))
    .toMatchObject({
      strategy: 'too-complex',
      diagnostics: {
        initial: { area: 2665, components: 2665, box: [0, 0, 72, 72] },
        refined: { area: 2665, components: 2665, added: 0, removed: 0 },
        rectangleRejection: 'fill-ratio',
      contour: { candidates: expect.arrayContaining([expect.objectContaining({ vertices: 284, rejection: 'vertex-limit' })]) },
        fallback: { limit: 2048, row: expect.any(Number), column: expect.any(Number) },
      },
    });
});

it('anchors growth to the clicked DN in a ramp with a distant hot pixel', () => {
  const w = 320, h = 80, x = 20, y = 40;
  const dn = Uint16Array.from({ length: w * h }, (_, i) => i % w === 319 ? 65000 : 1000 + i % w * 190);
  const level = wandDnLevels(dn, y * w + x);
  const mask = floodSelect(w, h, level, x, y, 20, 64);
  expect(mask[y * w + x]).toBe(1);
  expect(mask[y * w + 33]).toBe(1);
  expect(mask.reduce((n, pixel, i) => n + (i % w >= 35 ? pixel : 0), 0)).toBe(0);
});

it('keeps a low-contrast UInt16 rectangle separate from nearby background despite one hot pixel', () => {
  const { seed, w, h } = fixture(167, 117, (x, y) => x >= 40 && x < 95 && y >= 34 && y < 82);
  const dn = Uint16Array.from(seed, on => on ? 15000 : 14000);
  dn[110 * w + 160] = 65535;
  const pixel = 60 * w + 70;
  const mask = floodSelect(w, h, wandDnLevels(dn, pixel), 70, 60, 20, 64);
  expect(mask).toEqual(seed);
});

it('joins a nearly saturated UInt16 plate through one- and two-DN steps without crossing its dark edge', () => {
  const w = 131, h = 129, bottom = 127;
  const dn = Uint16Array.from({ length: w * h }, (_, i) => {
    const x = i % w, y = Math.floor(i / w);
    return y < bottom ? 42000 + ((x + y) % 3) - 1 : 1250;
  });
  // Pick the lowest DN within the plate, rather than its middle value.
  for (const tolerance of [20, 255]) {
    expect(selectNativeWand({ dn, width: w, height: h, seed: [30, 30], tolerance, edge: 64 }))
      .toMatchObject({
        strategy: 'rectangle', polygons: [[[0, 0], [130, 0], [130, 126], [0, 126]]],
        metrics: { coverage: 1, extraRatio: 0 },
      });
  }
});

it('rejects an internal window edge but accepts the same run at the scene boundary', () => {
  const { dn, w, h } = fixture(4096, 17, (_, y) => y >= 5 && y < 11);
  const request = { dn, width: w, height: h, seed: [2048, 7] as [number, number], tolerance: 20, edge: 64 };
  expect(selectNativeWand({ ...request, openEdges: { left: true, right: true, top: false, bottom: false } }))
    .toEqual({ strategy: 'incomplete', reason: 'window-edge' });
  expect(selectNativeWand(request)).toMatchObject({
    strategy: 'rectangle', polygons: [[[0, 5], [4095, 5], [4095, 10], [0, 10]]],
  });
});

it('never converts a selection stopped by the growth pixel budget to geometry', () => {
  const width = 3001, height = 2700;
  const dn = new Uint16Array(width * height).fill(1000);
  expect(selectNativeWand({ dn, width, height, seed: [1400, 1300], tolerance: 0, edge: 64 }))
    .toEqual({ strategy: 'incomplete', reason: 'pixel-limit' });
});
