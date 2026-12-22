import { describe, expect, it } from 'vitest';
import { evaluator, profile, defaultLine, unionChanged } from '../blockQuality';
import { prepareFineTune } from '../fineTuneDn';
import { record } from '../qualityReport';
import type { FineTuneMeta } from '../fineTune';

function sample(w = 48, h = 24, offset = 120, padding = 12) {
  const W = w + padding * 2,
    H = h + padding * 2;
  const raw = new Uint16Array(W * H).fill(1000),
    flags = new Uint8Array(W * H).fill(1);
  const meta: FineTuneMeta = {
    region: [padding + 100, padding + 200, w, h],
    box: [100, 200, W, H],
    count: w * h,
    pivot: 1000 + offset,
    revision: 'rev',
    version: null,
    scene_id: 'pan',
    token: 'private-session',
    undo_available: false,
    black: 900,
    white: 1300,
    upper: 4095,
    nodata: 0,
    brightness_step: 16,
  };
  for (let j = padding; j < h + padding; j++)
    for (let i = padding; i < w + padding; i++) {
      const k = j * W + i;
      raw[k] += offset;
      flags[k] = 7;
    }
  const params = { brightness: -offset, sharpness: 0, contrast: 0 };
  function run() {
    const dn = raw.slice();
    const { clipped } = prepareFineTune(raw, flags, meta).render(params, undefined, false, dn);
    return evaluator(raw, flags, meta, [])(dn, params, clipped);
  }
  return { W, raw, flags, meta, params, run };
}
describe('PAN consistency v1', () => {
  it('samples the selected SR boundary inside a larger ROI and ignores empty scanlines', () => {
    const { meta, run } = sample(48, 48, 120, 32);
    meta.region = [128, 228, 56, 56];
    const q = run();
    // The last 8-column segment has only 4 valid columns, below the 65% threshold.
    expect(q.coverage).toBeCloseTo(100 * 44 / 56);
    expect(q.metrics[0].before).toBe(120);
    expect(q.metrics[0].after).toBe(0);
    expect(profile(q).some(p => p.before === 1120 && p.after === 1000)).toBe(true);
  });
  it.each([120, -120, 240])('measures signed steps and exact correction %i', (d) => {
    const { run, meta } = sample(8, 8, d);
    const q = run();
    expect(q.metrics.map((m) => m.before)).toEqual([Math.abs(d), Math.abs(d), NaN, NaN]);
    expect(q.metrics[1].after).toBe(0);
    expect(q.metrics[0].rate).toBe(100);
    expect(q.changed).toBe(64);
    expect(unionChanged([q, q])).toBe(64);
    expect(q.outside).toBe(0);
    const p = profile(q)[12];
    expect([p.gx, p.gy, p.after - p.before]).toEqual([116, 212, -d]);
    meta.black = 10;
    meta.white = 3000;
    expect(run().metrics).toEqual(q.metrics);
    expect(
      record({
        entries: [{ id: '01', q, note: '' }],
        image: 'PAN',
        revision: 'rev',
        scene: 's',
        scope: '单块',
        time: 'now',
        status: '预评估',
      }),
    ).not.toContain(meta.token);
  });
  it('counts only new clipped pixels after compensation', () => {
    const { run, params, meta, raw, flags } = sample(8, 8);
    params.brightness = meta.upper - 1120;
    expect(run().clipped).toBe(0);
    params.brightness++;
    expect(run().clipped).toBe(64);
    const patch = new Uint16Array(64).fill(meta.upper);
    patch[0] = 1120;
    expect(prepareFineTune(raw, flags, meta).render(params, patch, false, raw.slice()).clipped).toBe(63);
  });
  it('retains normal segments even when aggregate improves', () => {
    const { W, raw, run } = sample(384);
    for (let j = 12; j < 36; j++) raw.fill(1000, j * W + 300, j * W + 396);
    const q = run();
    expect(q.metrics[0].rate).toBe(100);
    expect(q.metrics[0].loss).toBe(120);
    expect(q.warnings.join()).toContain('恶化');
    expect(q.details.some((d) => d.after.jump === -120)).toBe(true);
  });
  it.each([1, 2, 3])('exposes narrow residual at row %i', (r) => {
    const { W, raw, run } = sample();
    raw.fill(1000, (11 + r) * W + 12, (11 + r) * W + 60);
    expect(run().peak?.after.jump).toBe(-120);
  });
  it('respects mask holes, NoData, neighbors and clipped borders', () => {
    const { W, raw, flags, meta, params, run } = sample();
    flags[16 * W + 36] = 0;
    const q = run();
    expect(profile(q)[16].before).toBeNaN();
    q.line = [0, 0, 3, 3];
    expect(profile(q)[3].distance).toBeCloseTo(3 * Math.SQRT2);
    expect(
      evaluator(raw, flags, meta, [
        {
          center: [120, 205],
          polygon: [
            [100, 200],
            [171, 200],
            [171, 211],
            [100, 211],
          ],
        },
      ])(q.dn, params).coverage,
    ).toBeLessThan(100);
    expect(sample(24, 48, 120, 0).run().metrics[0].n).toBe(0);
    expect(defaultLine(sample(24, 48).meta)).toEqual([0, 36, 47, 36]);
  });
  it('rejects a shoreline crossing the outside strip and gaps in an interpolated mask', () => {
    const { run, raw, W, flags } = sample();
    for (let y = 0; y < 6; y++) raw.fill(1450, y*W, (y+1)*W);
    expect(run().details.some(d => d.location.startsWith('上'))).toBe(false);
    for (let y = 17; y <= 20; y++) flags[y*W+36] = 1;
    const p = profile(run());
    expect([p[16].inside,p[17].inside,p[20].inside,p[21].inside]).toEqual([true,false,false,true]);
  });
  it('detects reversed bias and suppresses a percentage on a zero baseline', () => {
    const { run, params } = sample();
    params.brightness = -130;
    expect(run().details.every(d => d.overshoot)).toBe(true);
    const clean = sample(48, 24, 0);
    clean.params.brightness = 10;
    const q = clean.run();
    expect(q.metrics[0].rate).toBeNaN();
    expect(q.metrics[0].warn).toBe(true);
  });
  it('measures mixed blur and contrast against fixed textured support', () => {
    const { run, raw, flags, W, params } = sample(96, 48);
    const scene = raw.map((_,i)=>Math.round(1000+20*Math.sin(i%W*.32+Math.floor(i/W)*.24)+8*(i%2)));
    raw.set(scene);
    for (let i=0; i<raw.length; i++) if(flags[i]&4)
      raw[i]=1120+Math.round(.65*((scene[i-1]+scene[i]+scene[i+1])/3-1000));
    params.contrast=50;
    params.sharpness=75;
    const q=run();
    expect(q.metrics[2].after).toBeLessThan(q.metrics[2].before);
    expect(q.metrics[3].before).toBeGreaterThan(0);
  });
  it('normalizes independently under diagonal texture, highlights and mixed distortion', () => {
    const { W, raw, flags, params, run } = sample(96, 48);
    for (let i = 0; i < raw.length; i++)
      raw[i] += Math.round((flags[i] === 7 ? 12 : 20) * Math.sin(((i % W) + Math.floor(i / W)) * 0.7));
    raw[20 * W + 29] = 4095;
    params.contrast = 30;
    params.sharpness = 35;
    const q = run();
    expect(q.metrics[2].after).toBeLessThan(q.metrics[2].before);
    expect(q.metrics[3].n).toBeGreaterThan(0);
    for (const bins of q.hist) expect(bins.reduce((a, b) => a + b)).toBeCloseTo(100);
  });
});
