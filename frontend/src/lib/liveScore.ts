import type { FineTuneMeta } from './fineTune';
import type { Line } from './blockQuality';

export const scoreVersion = 'LC-1.4';
const names = ['亮度', '边界', '对比度', '中频纹理', '高频细节', '噪声'];
const weights = [25, 25, 15, 15, 10, 10];
const floors = [1, 1.5, 5, 6, 8, 7];
const halves = [5, 6, 18, 20, 24, 20];
const reasons = ['缺少可比内外带', '缺少稳定边段', '反差过低', '中频能量不足', '结构样本不足', '平坦样本不足'];
type Rows = number[][];
export type Risk = { text: string; box: Line; section: Line; location: string };
type Reading = { width: number; bias: number; jump: number; values: number[] };
type Detail = { before: Reading; after: Reading };
export function percentile(a: number[], q = .5) {
  if (!a.length) return NaN;
  a.sort((x, y) => x - y);
  const t = (a.length - 1) * q, i = Math.floor(t);
  return a[i] + (a[Math.ceil(t)] - a[i]) * (t - i);
}
const relative = (v: number, ref: number, floor: number) => ref >= floor ? 100 * Math.abs(v / ref - 1) : NaN;
const kernel = [1, 2, 3, 4, 3, 2, 1];

// Freeze the two spatial supports before seeing any candidate. A quantile split alone
// cannot establish structure on a constant surface, so also require measurable energy.
export function stripCenters(rows: Rows, step: number, radius: number) {
  const result: number[] = [];
  if (rows.length < 2*radius+1 || !rows[0].length) return result;
  const stride = rows[1][0]-rows[0][0];
  const width = Math.max(step, Math.abs(stride));
  // Each scanline starts at a different boundary pixel. Intersect its
  // validated depth interval with all neighbouring intervals in native XY.
  for (let c = radius; c < rows[0].length-radius; c++) {
    const origin = rows[0][c];
    let lo = radius, hi = rows.length-radius;
    for (let k = -radius; k <= radius; k++) {
      const adjacent = rows[0][c+k];
      const expected = origin+k*step;
      if (step === 1 ? adjacent%width !== expected%width :
          Math.floor(adjacent/width) !== Math.floor(expected/width)) { hi=0; break; }
      const offset = (adjacent-expected)/stride;
      lo = Math.max(lo, radius+offset);
      hi = Math.min(hi, rows.length-radius+offset);
    }
    for (let y=lo; y<hi; y++) result.push(rows[y][c]);
  }
  return result;
}

function bands(raw: Uint16Array, rows: Rows, step: number, stride: number) {
  const points: { i: number; gradient: number }[] = [];
  for (const i of stripCenters(rows,step,3)) {
      function slope(a: number, b: number) {
        let sum = 0;
        for (let k = -1; k <= 1; k++) sum += raw[i + 2 * a + k * b] - raw[i - 2 * a + k * b];
        return Math.abs(sum) / 3;
      }
      points.push({ i, gradient: Math.max(slope(step, stride), slope(stride, step)) });
  }
  const gradients = points.map(p => p.gradient);
  const residual = points.map(({ i }) => (raw[i] - raw[i + step] - raw[i + stride] + raw[i + step + stride]) / 2);
  const center = percentile(residual);
  const sigma = 1.4826 * percentile(residual.map(v => Math.abs(v - center)));
  const lo = percentile(gradients, .4), hi = Math.max(2, 1.5 * sigma, percentile(gradients, .6));
  return (d: Uint16Array) => {
    let mid = 0, high = 0, structure = 0, n = 0;
    const noise: number[] = [];
    for (const { i, gradient } of points) {
      let a = 0, b = 0;
      for (let y = -3; y <= 3; y++) for (let x = -3; x <= 3; x++) {
        const v = d[i + y * stride + x * step];
        b += kernel[y + 3] * kernel[x + 3] * v;
        if (Math.abs(x) <= 1 && Math.abs(y) <= 1) a += (x ? 1 : 2) * (y ? 1 : 2) * v;
      }
      const band = (a / 16 - b / 256) ** 2;
      mid += band;
      if (gradient >= hi) {
        high += (d[i] - a / 16) ** 2;
        structure += band;
        n++;
      } else if (gradient <= lo) {
        noise.push((d[i] - d[i + step] - d[i + stride] + d[i + step + stride]) / 2);
      }
    }
    const center = percentile(noise);
    return [
      points.length >= 24 ? Math.sqrt(mid / points.length) : NaN,
      n >= 12 ? Math.sqrt(high / n) / Math.max(.5, Math.sqrt(structure / n)) : NaN,
      noise.length >= 12 ? 1.4826 * percentile(noise.map(v => Math.abs(v - center))) : NaN
    ];
  };
}

export function scoreStrip(raw: Uint16Array, inside: Rows, outside: Rows, calibration: {near:Rows;far:Rows;spread:number} | undefined,
  step: number, inward: number, name: string, spread: number, center: number, meta: FineTuneMeta, rawWidth: number, skip = 0) {
  const [ox, oy, W, H] = meta.box;
  const bg = bands(raw, outside, step, inward)(raw);
  const sample = bands(raw, inside, step, inward);
  function errors(f: number[], width: number, reference = bg, span = spread) {
    return [
      span >= 2 && reference[0] >= .5 ? relative(f[0] / Math.max(1, width), reference[0] / span, .001) : NaN,
      reference[0] >= .5 ? relative(f[1], reference[1], .1) : NaN,
      relative(f[2], reference[2], .5)
    ];
  }
  let natural: number[] = [];
  if (calibration) {
    const { near, far:virtual, spread:span } = calibration;
    const reference = near === outside ? bg : bands(raw,near,step,inward)(raw);
    const centers = virtual.map(r => percentile(r.map(i => raw[i])));
    const diff = centers.map((v, y) => v - percentile(near[y].map(i => raw[i])));
    const residual = virtual.flatMap((r, y) => r.map(i => raw[i] - centers[y]));
    const width = percentile(residual, .9) - percentile(residual, .1);
    natural = [Math.abs(percentile(diff.slice())), Math.max(...diff.slice(0, 3).map(Math.abs)),
    relative(width, span, 2), ...errors(bands(raw, virtual, step, inward)(raw), width, reference, span)];
  }
  const before = errors(sample(raw), rawWidth);
  function locate(first: number, last: number, text: string): Risk {
    const x = first % W, y = Math.floor(first / W), u = last % W, v = Math.floor(last / W);
    const cx = (x + u) >> 1, cy = (y + v) >> 1;
    return {
      text, location: name + ' (' + (ox + x) + ',' + (oy + y) + ')', box: [Math.min(x, u), Math.min(y, v), Math.abs(u - x) + 1, Math.abs(v - y) + 1],
      section: step === 1 ? [cx, 0, cx, H - 1] : [0, cy, W - 1, cy]
    };
  }
  const row = inside[0];
  const margin = skip ? locate(row[0] - inward, row[row.length - 1] - skip * inward,
    name + '边外侧窄带 ' + skip + ' px 未计入参考，请核对选区') : undefined;
  function inspect(d: Uint16Array, threshold: number) {
    let risk: Risk | undefined, severity = 0;
    // Compare contiguous short runs with both exterior and deeper interior.
    for (let c = 0; c + 8 <= inside[0].length; c += 4) {
      const run = row.slice(c,c+8);
      const along = (i:number) => step === 1 ? i%W : Math.floor(i/W);
      if (along(run[7])-along(run[0]) !== 7 ||
          run.some((i,k) => k && Math.abs(i-run[k-1]-step)>2*Math.abs(inward))) continue;
      function mean(data: Uint16Array, from: number, to: number) {
        let sum = 0;
        for (let j = from; j < to; j++) for (const i of run) sum += data[i + j * inward];
        return sum / (8 * (to - from));
      }
      const ref = mean(raw, -4 - skip, -skip), deep = mean(d, 3, Math.min(inside.length, 8));
      const delta = mean(d, 0, 1) - ref;
      const limit = Math.max(threshold, spread * 1.25);
      if (Math.abs(delta) <= limit) continue;
      let width = 1;
      while (width < 3 && (mean(d, width, width + 1) - ref) * Math.sign(delta) > limit) width++;
      const e = mean(d, 0, width) - ref;
      const line = Math.abs(deep - ref) < Math.abs(e) * .5;
      const prior = mean(raw, 0, width) - ref;
      const worse = Math.abs(prior) + limit < Math.abs(e) || prior * e < 0;
      const rank = Math.abs(e) * (line ? 2 : 1);
      const coherent = run.filter(i => (d[i] - ref) * Math.sign(e) > limit * .5).length >= 6;
      if (coherent && (line || worse) && rank > severity) {
        severity = rank;
        const footprint = run.concat(run.map(i => i+(width-1)*inward));
        const xs = footprint.map(i=>i%W), ys = footprint.map(i=>Math.floor(i/W));
        risk = locate(Math.min(...ys)*W+Math.min(...xs), Math.max(...ys)*W+Math.max(...xs),
          name + '边缘' + (line ? ' ' + width + ' px' : '原有段恶化') + ' · 比外侧平均' + (e < 0 ? '暗' : '亮') + ' ' + Math.round(Math.abs(e)) + ' DN');
      }
    }
    return { risk, severity };
  }
  return { name, length: inside[0].length, center, spread, natural, before, margin, inspect, measure: (d: Uint16Array, width: number) => errors(sample(d), width) };
}
type Strip = ReturnType<typeof scoreStrip>;
export function makeScore(strips: Strip[], coverage: number, raw: Uint16Array, flags: Uint8Array, meta: FineTuneMeta) {
  const [ox, oy, W, H] = meta.box;
  const valid = strips.filter(s => s.natural.length);
  const margin = strips.find(s => s.margin)?.margin;
  const centers = strips.map(s => s.center);
  const mismatch = percentile(centers, .9) - percentile(centers, .1) > Math.max(32, 3 * percentile(strips.map(s => s.spread)));
  const sides = ['上','下','左','右'].filter((name,i) =>
    strips.filter(s => s.name === name).reduce((n,s) => n+s.length,0) >= .65*meta.region[i<2 ? 2 : 3]);
  const reason = coverage < 65 && sides.length < 3 ? '有效边界覆盖不足 65%' : new Set(strips.map(s => s.name)).size < 3 ? '可比边不足三侧' :
    mismatch ? '外带亮度分层，地物可能不匹配' : valid.length < 2 ? '虚拟参考带不足' : '';
  const calibration = names.map((name, k) => {
    const natural = valid.map(s => s.natural[k]).filter(Number.isFinite);
    const tau = Math.max(floors[k], percentile(natural, .65) || 0);
    return { name, weight: weights[k], unit: k < 2 ? 'DN' : '%', tau, k: Math.max(halves[k], tau * 1.5), samples: natural.length };
  });
  // Sparse interior probes are warnings only. Never reward agreement with the damaged block.
  const [gx, gy, w, h] = meta.region;
  const probes: number[] = [];
  for (let y = 16; y < h - 16; y += Math.max(1, Math.ceil(h / 24)))
    for (let x = 16; x < w - 16; x += Math.max(1, Math.ceil(w / 48))) {
      const i = (gy - oy + y) * W + gx - ox + x;
      if (flags[i] & 4) probes.push(i);
    }
  const peaks: number[] = [];
  const peakFloor = Math.max(20, 3 * percentile(strips.map(s => s.spread)));
  for (let i = W; i < raw.length - W; i++) {
    if (!(flags[i] & 4) || i % W === 0 || i % W === W - 1) continue;
    if (raw[i] - Math.max(raw[i - 1], raw[i + 1], raw[i - W], raw[i + W]) > peakFloor &&
      [i - 1, i + 1, i - W, i + W].every(j => flags[j] & 4)) peaks.push(i);
  }
  return (dn: Uint16Array, details: Detail[], clipped: number, invalid: number, outside: number) => {
    const start = performance.now();
    let risk: Risk | undefined, severity = 0;
    const responses = strips.map((s, i) => {
      const { before, after } = details[i];
      const found = s.inspect(dn, Math.max(6, calibration[1].tau * 2));
      if (found.severity > severity) { severity = found.severity; risk = found.risk; }
      return [before.values.slice(0, 3).concat(s.before), after.values.slice(0, 3).concat(s.measure(dn, after.width))];
    });
    for (const i of peaks) {
      const peak = (d: Uint16Array) => d[i] - Math.max(d[i - 1], d[i + 1], d[i - W], d[i + W]);
      if (risk) break;
      if (peak(dn) >= .6 * peak(raw) && peak(dn) <= 1.4 * peak(raw)) continue;
      const x = i % W, y = Math.floor(i / W);
      risk = {
        text: '孤立亮点局部反差' + (peak(dn) > peak(raw) ? '过冲 ' : '下降 ') + Math.round(Math.abs(peak(raw) - peak(dn))) + ' DN',
        location: '(' + (x + ox) + ',' + (y + oy) + ')', box: [x, y, 1, 1], section: [x, 0, x, H - 1]
      };
    }
    if (!risk && !reason && probes.length >= 64) {
      const edge = percentile(details.map((d, i) => d.after.bias + strips[i].center));
      const offset = percentile(probes.map(i => dn[i])) - edge;
      if (Math.abs(offset) > Math.max(8, 4 * calibration[0].tau, percentile(strips.map(s => s.spread)))) {
        const i = probes.reduce((best, j) => Math.abs(dn[j] - edge - offset) < Math.abs(dn[best] - edge - offset) ? j : best);
        const x = i % W, y = Math.floor(i / W);
        risk = {
          text: '块内中位数比内边带估计值' + (offset > 0 ? '亮' : '暗') + ' ' + Math.round(Math.abs(offset)) + ' DN',
          location: '代表点 (' + (x + ox) + ',' + (y + oy) + ')', box: [x, y, 1, 1], section: [x, 0, x, H - 1]
        };
      }
    }
    const items = calibration.map((cal, i) => {
      const pairs = responses.filter(pair => Number.isFinite(pair[0][i]));
      const n = pairs.length;
      const why = mismatch ? '地物不匹配' : n < 2 || cal.samples < 2 ? reasons[i] : '';
      function read(t: number) {
        const a = pairs.map(p => p[t][i]);
        const median = percentile(a);
        const error = i === 1 ? .7 * median + .3 * percentile(a, .85) : median;
        if (why || !Number.isFinite(error)) return null;
        const z = Math.max(0, error - cal.tau) / cal.k;
        return { error, score: 100 / (1 + z * z) };
      }
      const before = read(0), after = read(1);
      return { ...cal, n, before, after, reason: why || (!after ? '候选支持不足' : '') };
    });
    // Freeze eligibility on the original pixels. A candidate cannot improve
    // its score by destroying a previously measurable feature.
    const support = items.reduce((n,i) => n + (i.before ? i.weight : 0), 0);
    const missing = reason || items[0].reason || items[1].reason ||
      (support < 75 ? `有效指标权重 ${support}%（至少 75%），缺少${items.filter(i=>!i.before).map(i=>i.name).join('、')}` : items.find(i => i.before && !i.after)?.reason || '');
    const partial = !missing && (support < 100 || sides.length < 4);
    if (!missing && support < 100) for (const item of items)
      item.weight = item.before ? 100 * item.weight / support : 0;
    const total = (key: 'before' | 'after') => missing ? null : Math.round(items.reduce((v, r) => v + (r[key]?.score ?? 0) * r.weight, 0) / 100);
    const bias = (key: 'before' | 'after') => details.length ? percentile(details.map(d => d[key].bias)) : null;
    risk ??= margin;
    const warnings = [risk ? risk.text + ' ' + risk.location : '', margin && risk !== margin ? margin.text : '',
    clipped ? '新增截断 ' + clipped + ' px' : '',
    invalid ? '无效变化 ' + invalid + ' px' : '', outside ? '选区外改动 ' + outside + ' px' : ''].filter(Boolean);
    return {
      version: scoreVersion, coverage, partial, sides, support, signedBefore: bias('before'), signedAfter: bias('after'), items, before: total('before'), after: total('after'), reason: missing, risk, warnings,
      ms: performance.now() - start
    };
  };
}
export type LiveScore = ReturnType<ReturnType<typeof makeScore>>;
export function points(a: number, b: number) {
  const d = Math.round(b) - Math.round(a);
  return (d > 0 ? '+' : '') + d + ' 分';
}
export function compactScore(s?: LiveScore) {
  return !s ? '未计算' : s.after === null ? '参考不足' : (s.partial ? '部分评分 ' : '') + s.after + ' 分 · ' + points(s.before!, s.after);
}

export function scoreSummary(scores: LiveScore[]) {
  const full = scores.filter(s => s.after !== null && !s.partial);
  const partial = scores.filter(s => s.partial);
  const mean = (list: LiveScore[]) => list.length ? (list.reduce((n,s) => n+s.after!,0)/list.length).toFixed(1) : '—';
  return '完整评分 ' + full.length + ' 块 · 均分 ' + mean(full) + ' · 部分评分 ' + partial.length +
    ' 块 · 均分 ' + mean(partial) + ' · 参考不足 ' + (scores.length-full.length-partial.length) + ' 块';
}

