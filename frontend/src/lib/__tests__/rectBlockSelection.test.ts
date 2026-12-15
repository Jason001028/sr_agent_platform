import { expect, it } from 'vitest';
import { rasterMask, type Pt } from '../maskgen';
import { selectRectBlock } from '../rectBlockSelection';

const width = 401, height = 321;
const inside = (x: number, y: number) => x >= 40 && x <= 360 && y >= 40 && y <= 280;
function image(fn: (x: number, y: number) => number) {
  return Uint16Array.from({ length: width * height }, (_, i) => fn(i % width, Math.floor(i / width)));
}
function select(dn: Uint16Array, seed: Pt = [200, 160], noData?: number) {
  return selectRectBlock({ dn, width, height, seed, noData });
}

const textured = image((x, y) => {
  const noise = ((x * 73856093 ^ y * 19349663) >>> 0) % 161;
  if (!inside(x, y)) return x === 361 && y === 111 ? 42000 : 1200 + noise;
  if (Math.abs(x - 200) < 3 && Math.abs(y - 160) < 3) return 800;
  if (x === 110 && y === 120) return 65535;
  return 41500 + x + noise - (x === 360 || y === 280 ? 3000 : 0);
});

it('covers every native pixel including the last row, last column, dark hole and highlights', () => {
  const expected = Uint8Array.from(image((x, y) => +inside(x, y)));
  const seeds: Pt[] = [[110, 120]];
  for (const x of [42, 200, 358]) for (const y of [42, 160, 278]) seeds.push([x, y]);
  for (const seed of seeds) {
    const result = select(textured, seed);
    if (result.strategy !== 'rect-block') throw Error(JSON.stringify(result));
    expect(result.polygons).toEqual([[[40, 40], [360, 40], [360, 280], [40, 280]]]);
    expect(rasterMask(result.polygons, width, height).every((v, i) => v === expected[i])).toBe(true);
  }
});

const negatives: [string, (x: number, y: number) => number][] = [
  ['31 by 61 background notch', (x, y) => inside(x, y) && !(y <= 100 && x >= 90 && x <= 120) ? 2000 : 500],
  ['uniform', () => 90],
  ['pond with curved shore', (x, y) => (x - 200) ** 2 + (y - 160) ** 2 < 10000 ? 40 : 900],
  ['field with a missing long edge', (x, y) => inside(x, y) || (x > 360 && y < 220 && y > 100) ? 900 : 40],
  ['building shadows forming a cross', (x, y) => inside(x, y) && (Math.abs(x - 200) < 50 || Math.abs(y - 160) < 50) ? 900 : 40],
  ['tilted roof', (x, y) => inside(x - y / 5, y) ? 900 : 40],
  ['trapezoid', (x, y) => inside(x, y) && x < 360 - y / 4 ? 900 : 40],
  ['road crossing', (x, y) => Math.abs(x - 200) < 20 || Math.abs(y - 160) < 20 ? 900 : 40],
  ['rectangular pond with a narrow bank', (x, y) =>
    !inside(x, y) && x >= 37 && x <= 363 && y >= 37 && y <= 283 ? 1000 : 400],
  ['building shadows without corners', (x, y) =>
    inside(x, y) && !(x < 59 && y < 58) ? 800 : 300],
  ['adjacent fields divided by a thin path', (x, y) =>
    inside(x, y) && Math.abs(x - 240) > 1 ? 850 : 200],
  ['adjacent fields divided by a single pixel', (x, y) =>
    inside(x, y) && x !== 240 ? 850 : 200],
];
it.each(negatives)('rejects %s', (_, fn) => {
  expect(select(image(fn)).strategy).toBe('rect-rejected');
});

it('tolerates one noisy corner sample and a gradual right and bottom transition', () => {
  const dn = image((x, y) => {
    if (x === 40 && y === 40) return 20;
    if (x < 40 || y < 40) return 100;
    const d = Math.min(360 - x, 280 - y);
    return d >= 2 ? 1100 : d < -1 ? 100 : 600 + 250 * d;
  });
  const result = select(dn);
  if (result.strategy !== 'rect-block') throw Error(JSON.stringify(result));
  expect(rasterMask(result.polygons, width, height).every((v, i) =>
    v === Number(inside(i % width, Math.floor(i / width))))).toBe(true);
});

function fadingRight(x: number, y: number) {
  const noise = ((x * 73856093 ^ y * 19349663) >>> 0) % 61;
  const center = 360.5 + 2 * Math.sin(y / 8) - (y > 110 && y < 145 ? 8 : 0);
  const level = x < 40 || y < 40 || y > 280 ? 0 : Math.max(0, Math.min(1, .5 + (center - x) / 24));
  return 500 + noise + 1600 * level;
}

it('estimates a noisy fading right edge across rows despite a local indentation', () => {
  const result = select(image(fadingRight));
  if (result.strategy !== 'rect-block') throw Error(result.reason);
  expect(result.polygons[0][0]).toEqual([40, 40]);
  expect(result.polygons[0][2][1]).toBe(280);
  expect(Math.abs(result.polygons[0][2][0] - 360)).toBeLessThanOrEqual(1);
  expect(result.diagnostics).toMatchObject({ estimatedRight: true });
});

it('rejects a fade that recovers to a bright plateau or lacks exterior samples', () => {
  const recovered = image((x,y) => x >= 380 && y >= 40 && y <= 280 ? 2100 : fadingRight(x,y));
  expect(select(recovered).strategy).toBe('rect-rejected');
  const clipped = image((x,y) => fadingRight(x - 33, y));
  expect(selectRectBlock({ dn: clipped, width, height, seed: [200,160],
    openEdges: { left: false, right: true, top: false, bottom: false } }).strategy).toBe('rect-rejected');
});

it('evaluates all 81 legal boxes in a three-ring scene', () => {
  const dn = image((x, y) => !inside(x, y) ? 0 : x < 70 || x > 330 || y < 70 || y > 250 ? 500
    : x < 100 || x > 300 || y < 100 || y > 220 ? 1000 : 1500);
  expect(select(dn)).toMatchObject({ reason: 'ambiguous', diagnostics: { evaluated: 81 } });
});

it('preserves a thin dark block and checks the surrounding pixels', () => {
  const dn = image((x, y) => x >= 40 && x <= 360 && y >= 155 && y <= 165 ? 5 : 800);
  const result = select(dn);
  if (result.strategy !== 'rect-block') throw Error(JSON.stringify(result));
  expect(rasterMask(result.polygons, width, height).every((v, i) => v === Number(dn[i] === 5))).toBe(true);
});

it('rejects comparable nested rectangles after scoring combinations', () => {
  const dn = image((x, y) => !inside(x, y) ? 500 : x >= 80 && x <= 320 && y >= 70 && y <= 250 ? 2500 : 1500);
  expect(select(dn)).toMatchObject({ strategy: 'rect-rejected', reason: 'ambiguous' });
});

it('never fills NoData or treats missing data as a boundary', () => {
  const dn = textured.slice();
  dn[150 * width + 132] = 0;
  expect(select(dn, [150, 120], 0)).toMatchObject({ reason: 'nodata' });
  expect(select(dn, [132, 150], 0)).toMatchObject({ reason: 'nodata' });
  expect(select(image((x, y) => inside(x, y) ? 800 : 0), [100, 90], 0).strategy).toBe('rect-rejected');
});

it('does not submit a clipped window', () => {
  const dn = image((x, y) => x >= 40 && y >= 40 && y <= 280 ? 900 : 100);
  expect(selectRectBlock({
    dn, width, height, seed: [200, 160],
    openEdges: { left: false, right: true, top: false, bottom: false }
  })).toMatchObject({ reason: 'window-edge' });
});

it('does not bridge 39600 missing pixels between the 65 coarse transects', () => {
  const w = 2130;
  const dn = Uint16Array.from({ length: w * height }, (_, i) => {
    const x = i % w, y = Math.floor(i / w);
    return x >= 40 && x <= 2088 && y >= 40 && y <= 280 &&
      (y > 59 || x % 32 === 8 || x <= 42 || x >= 2086) ? 2000 : 500;
  });
  expect(selectRectBlock({ dn, width: w, height, seed: [1064, 160] }).strategy).toBe('rect-rejected');
});

it.each([0, 1, 2, 3])('checks the exterior beyond internal stripes on side %i', side => {
  const openEdges = { left: side === 0, top: side === 1, right: side === 2, bottom: side === 3 };
  const seeds: Pt[] = [[200, 160], [43, 43], [125, 278], [115, 212], [158, 43]];
  for (const stripe of [5, 16, 32, 64]) {
    const dn = image((x, y) => {
      const distances = [x, y, width - 1 - x, height - 1 - y];
      if (distances.some((d, i) => i !== side && d < 40)) return 1100;
      return distances[side] >= 7 && distances[side] < 7 + stripe ? 1200 : 42000;
    });
    for (const seed of seeds)
      expect(selectRectBlock({ dn, width, height, seed, openEdges }).strategy).toBe('rect-rejected');
  }
});

it('requires sufficient exterior evidence at an open edge but accepts a complete noisy block', () => {
  const openEdges = { left: false, top: false, right: true, bottom: false };
  const input = { width, height, seed: [200, 160] as Pt, openEdges };
  const near = image((x, y) => x >= 40 && x <= width - 6 && y >= 40 && y <= 280 ? 2000 : 500);
  expect(selectRectBlock({ ...input, dn: near })).toMatchObject({ reason: 'window-edge' });
  const result = selectRectBlock({ ...input, dn: textured });
  if (result.strategy !== 'rect-block') throw Error(result.reason);
  expect(rasterMask(result.polygons, width, height).every((v, i) =>
    v === Number(inside(i % width, Math.floor(i / width))))).toBe(true);
});

it.each([0, 1, 2, 3])('rejects an unresolved one-pixel transition on side %i', side => {
  for (const outer of [false, true]) {
    const dn = image((x, y) => {
      const d = [x - 40, y - 40, 360 - x, 280 - y];
      if (d.some((v, i) => i !== side && v < 0)) return 1000;
      if (d[side] === (outer ? -1 : 0)) return outer ? 1700 : 1300;
      return inside(x, y) ? 2000 : 1000;
    });
    expect(select(dn).strategy).toBe('rect-rejected');
  }
});

it.each([0, 1, 2, 3])('snaps side %i to the full-span consensus in both directions', side => {
  for (const delta of [-3, -2, -1, 1, 2, 3]) {
    const dn = image((x, y) => {
      const box = [40, 40, 360, 280];
      // Shift the seed transects, leaving the rest of the span intact.
      if ([0, 2, 8, 16, 32].includes(Math.abs(side % 2 ? x - 200 : y - 160))) box[side] += delta;
      return x >= box[0] && x <= box[2] && y >= box[1] && y <= box[3] ? 1800 : 500;
    });
    const result = select(dn);
    expect(result.diagnostics.proposals[side][0]).toBe([40, 40, 360, 280][side] + delta);
    if (result.strategy !== 'rect-block') throw Error('no rectangle for offset ' + delta);
    expect(rasterMask(result.polygons, width, height).every((v, i) =>
      v === Number(inside(i % width, Math.floor(i / width))))).toBe(true);
  }
});

it.each([0, 1, 2, 3])('refuses a sustained three-pixel ledge on side %i', side => {
  for (const delta of [-3, 3]) {
    const dn = image((x, y) => {
      const box = [40, 40, 360, 280];
      if (Math.abs(side % 2 ? x - 200 : y - 160) <= 32) box[side] += delta;
      return x >= box[0] && x <= box[2] && y >= box[1] && y <= box[3] ? 1800 : 500;
    });
    expect(select(dn).strategy).toBe('rect-rejected');
  }
});
