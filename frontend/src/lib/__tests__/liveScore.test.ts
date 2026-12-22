import { describe, expect, it, vi } from 'vitest';
import { evaluator } from '../blockQuality';
import { compactScore } from '../liveScore';
import { eligibleScore, shortlist } from '../tuneRanking';
import type { FineTuneMeta } from '../fineTune';

const p = { brightness: 0, sharpness: 0, contrast: 0 };
const W = 640, H = 160;
function sample(mode = '', shift = 0) {
  const raw = new Uint16Array(W * H);
  const clean = raw.slice();
  const flags = new Uint8Array(raw.length).fill(1);
  const meta: FineTuneMeta = {
    box: [100, 200, W, H], region: [132, 232, 576, 96], upper: 4095, black: 900, white: 1200,
    revision: 'r1', scene_id: 'test', version: null, token: 'test', brightness_step: 1, nodata: 0, pivot: 1095, count: 576 * 96, undo_available: false
  };
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const i = y * W + x;
    const z = 9 * Math.sin(.49 * x + .2 * y) + 7 * Math.cos(.85 * x - .37 * y) + 4 * Math.sin(i * i % 733);
    clean[i] = 1000 + shift + (mode === 'flat' ? 0 : Math.round(z)) + (mode === 'shore' && x >= 320 ? 180 : 0);
    raw[i] = clean[i];
    if (x >= 32 && x < 608 && y >= 32 && y < 128) {
      flags[i] = 7;
      if (mode === 'partial' && x >= 464 || mode === 'line' && y >= 126 && x >= 96 && x < 176) continue;
      raw[i] += 95;
    } else if (mode === 'nodata' || mode === 'edge' && y < 32) flags[i] = 0;
  }
  const evaluate = evaluator(raw, flags, meta, mode === 'neighbor' ? [{ center: [200, 215], polygon: [[100, 200], [739, 200], [739, 231], [100, 231]] }] : []);
  const corrected = raw.map((v, i) => v - (flags[i] === 7 ? 95 : 0));
  return { evaluate, corrected, raw, flags, clean, meta };
}
describe('LC-1.2', () => {
  it('scores native worker candidates without replacing the active compensated preview', async () => {
    const { raw, flags, corrected, meta } = sample();
    const port = { postMessage: vi.fn(), onmessage: undefined as unknown as (event: { data: object }) => void };
    vi.stubGlobal('self', port);
    try {
      await import('../fineTune.worker');
      const send = (data: object) => {
        port.onmessage({ data });
        return port.postMessage.mock.calls.at(-1)![0];
      };
      send({ type: 'open', pixels: raw, flags, meta, neighbors: [] });
      const patch = corrected.filter((_, i) => flags[i] === 7);
      const original = send({ type: 'render', sequence: 1, params: p, patch });
      const trial = send({ type: 'rank', sequence: 2, params: { ...p, brightness: -95 } });
      expect(trial.rating.after).toBeGreaterThan(trial.rating.before);
      expect(trial.rating.after).toBe(original.quality.rating.after);
      expect(send({ type: 'rank', sequence: 3, params: { ...p, brightness: 4095 } }).rating).toBeUndefined();
      expect(send({ type: 'render', sequence: 4, params: p, reuse: true }).quality.rating.after).toBe(trial.rating.after);
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it('ranks only full, safe improvements with preserved detail', () => {
    const { evaluate, raw, corrected } = sample();
    const base = evaluate(raw, p).rating;
    const good = evaluate(corrected, { ...p, brightness: -95 }).rating;
    expect(eligibleScore(base, good)).toBe(true);
    expect(eligibleScore(good, good)).toBe(false);
    expect(eligibleScore(base, { ...good, partial: true })).toBe(false);
    expect(eligibleScore(base, evaluate(corrected, p, 1).rating)).toBe(false);
    good.items[4].after!.score = 0;
    expect(eligibleScore(base, good)).toBe(false);
  });
  it('never silently clips validated choices or repeats a candidate', () => {
    const alt = { ...p, brightness: -16 };
    expect(shortlist(p, [alt, alt, { ...p, brightness: 61 }, { ...p, contrast: 101 }], 60)).toEqual([p, alt]);
  });
  it.each([[1, 95], [2, 95], [2, -95], [3, 95]])('checks a %i px missed band with %i DN offset', (width, delta) => {
    const { raw, flags, meta, corrected } = sample();
    for (let y = 32 - width; y < 128 + width; y++) for (let x = 32 - width; x < 608 + width; x++) {
      const i = y * W + x;
      if (flags[i] === 1) corrected[i] = raw[i] += delta;
      else raw[i] = corrected[i] + delta;
    }
    const s = evaluator(raw, flags, meta, [])(corrected, p).rating;
    if (width > 2) {
      expect(s.after).toBeNull();
      return;
    }
    expect(s.after).toBeGreaterThan(s.before!);
    expect(s.warnings.join()).toContain('外侧窄带');
    expect(s.risk?.text).toContain(width + ' px');
  });
  it('freezes reference, independent of candidate order, display and uniform shifts', () => {
    const { evaluate, raw, corrected, meta } = sample();
    const a = evaluate(corrected, p);
    expect(a.rating.after).toBeGreaterThan(80);
    expect(a.rating.after!).toBeGreaterThan(a.rating.before!);
    expect(a.rating.items.reduce((n, r) => n + r.weight, 0)).toBe(100);
    const reset = evaluate(raw, p);
    expect(reset.rating.after).toBe(a.rating.before);
    expect(compactScore(reset.rating)).toContain('· 0 分');
    meta.black = 0;
    meta.white = 4095;
    expect(evaluate(corrected, { ...p, brightness: 120 }).rating.items).toEqual(a.rating.items);
    for (const shift of [-300, 300]) {
      const s = sample('', shift);
      expect(s.evaluate(s.corrected, p).rating.items).toEqual(a.rating.items);
    }
  });
  it('retains an independent risk at high scores and locates the actual line', () => {
    const { evaluate, corrected } = sample('line');
    const s = evaluate(corrected, p).rating;
    expect(s.after).toBeGreaterThan(85);
    expect(s.risk?.text).toMatch(/下边缘 2 px.*暗/);
    expect(s.risk?.box[1]).toBe(126);
    expect(s.risk?.section[0]).toBeGreaterThanOrEqual(96);
    expect(s.risk?.section[0]).toBeLessThan(176);
  });
  it('catches overcorrection of initially normal segments', () => {
    const { evaluate, corrected } = sample('partial');
    expect(evaluate(corrected, p).rating.risk?.text).toContain('恶化');
  });
  it.each(['edge', 'neighbor'])('marks three well-supported sides as partial for %s', mode => {
    const { evaluate, corrected } = sample(mode);
    const s = evaluate(corrected, p).rating;
    expect(s.after).toBeGreaterThan(s.before!);
    expect(compactScore(s)).toContain('部分评分');
  });
  it('uses the same available weights before and after when noise is unmeasurable', () => {
    const { raw, flags, meta } = sample();
    const clean = raw.map((_, i) => 1000 + Math.round(12*Math.sin(.6*(i%W))) + Math.round(10*Math.cos(.5*Math.floor(i/W))));
    const dn = clean.map((v,i) => v + (flags[i] === 7 ? 95 : 0));
    const s = evaluator(dn,flags,meta,[])(clean,p).rating;
    expect(s.items[5].before).toBeNull();
    expect(s.after).toBeGreaterThan(s.before!);
    expect(compactScore(s)).toContain('部分评分');
    expect(s.items.reduce((n,i)=>n+i.weight,0)).toBeCloseTo(100);
  });
  it.each(['flat', 'shore', 'nodata'])('withholds unsupported totals for %s', mode => {
    const { evaluate, corrected } = sample(mode);
    const s = evaluate(corrected, p).rating;
    expect(s.before).toBeNull();
    expect(s.after).toBeNull();
    expect(s.reason).toBeTruthy();
    expect(compactScore(s)).toBe('参考不足');
    expect(s.items.every(i => !i.after || Number.isFinite(i.after.score))).toBe(true);
  });
  it('separates a change of spatial frequency from a pure gain', () => {
    const { evaluate, corrected, flags } = sample();
    const gain = corrected.map((v, i) => flags[i] === 7 ? 1000 + 2 * (v - 1000) : v);
    const long = corrected.map((v, i) => flags[i] === 7 ? 1000 + Math.round(11 * Math.sin(i % W * .17 + Math.floor(i / W) * .07)) : v);
    const a = evaluate(gain, p).rating, b = evaluate(long, p).rating;
    expect(a.items[2].after!.score).toBeLessThan(30);
    expect(a.items[3].after!.score).toBeGreaterThan(85);
    expect(b.items[3].after!.score).toBeLessThan(a.items[3].after!.score - 30);
    expect(b.items[5].after!.score).toBeLessThan(50);
  });
  it('keeps interior anomalies separate from the weighted score', () => {
    const { evaluate, corrected } = sample();
    const before = evaluate(corrected, p);
    for (let y = 46; y < 114; y++) for (let x = 46; x < 594; x++) corrected[y * W + x] += 40;
    const after = evaluate(corrected, p);
    expect(after.rating.after).toBe(before.rating.after);
    expect(after.rating.risk?.text).toContain('块内中位数');
    expect(after.fingerprint).not.toBe(before.fingerprint);
  });
  it('reports clipping and changed invalid samples without dropping them', () => {
    const { evaluate, corrected } = sample();
    corrected[0]++;
    const q = evaluate(corrected, p, 3);
    expect(q.rating.warnings.join()).toMatch(/截断 3 px.*选区外改动 1 px/);
  });
});

