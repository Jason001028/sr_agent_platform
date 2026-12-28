import { makeScore, scoreStrip, stripCenters } from './liveScore';
import type { FineTuneMeta, FineTuneParams, FineTuneBlock } from './fineTune';

export const labels = ['亮度偏差', '边界跳变', '对比度偏差', '纹理偏差'];
export const unit = (k: number) => (k < 2 ? 'DN' : '%');
export const fmt = (v: number) => (Number.isFinite(v) ? v.toFixed(1) : '—');
export const signed = (v: number) => (v > 0 ? '+' : '') + v;
export function median(a: number[]) {
  a.sort((x, y) => x - y);
  return (a[a.length >> 1] + a[(a.length - 1) >> 1]) / 2;
}
export type Line = [number, number, number, number];
export function defaultLine({ box: [x, y, w, h], region: [a, b, c, d] }: FineTuneMeta): Line {
  const i = a - x + (c >> 1),
    j = b - y + (d >> 1);
  return c >= d ? [i, 0, i, h - 1] : [0, j, w - 1, j];
}

function stats(d: Uint16Array, rows: number[][], step: number, stride: number) {
  const centers = rows.map((row) => median(row.map((i) => d[i])));
  const residual: number[] = [];
  for (let r = 0; r < rows.length; r++) for (const i of rows[r]) residual.push(d[i] - centers[r]);
  residual.sort((a, b) => a - b);
  const spread = residual[Math.floor(residual.length * 0.9)] - residual[Math.floor(residual.length * 0.1)];
  // Nested binomial filters. Only complete 5x5 supports within this strip contribute.
  const energy = [0, 0];
  let n = 0;
  const kernel = [1, 4, 6, 4, 1];
    for (const i of stripCenters(rows, step, 2)) {
      let small = 0,
        large = 0;
      for (let a = -2; a <= 2; a++)
        for (let b = -2; b <= 2; b++) {
          const v = d[i + a * step + b * stride];
          large += v * kernel[a + 2] * kernel[b + 2];
          if (Math.abs(a) < 2 && Math.abs(b) < 2) small += v * (a ? 1 : 2) * (b ? 1 : 2);
        }
      energy[0] += (d[i] - small / 16) ** 2;
      energy[1] += (small / 16 - large / 256) ** 2;
      n++;
    }
  const total = energy[0] + energy[1];
  return { centers, spread, texture: n >= 8 && total / n > 0.25 ? energy[0] / total : NaN };
}

export function evaluator(raw: Uint16Array, flags: Uint8Array, meta: FineTuneMeta, neighbors: FineTuneBlock[]) {
  const [ox, oy, W, H] = meta.box,
    [x, y, w, h] = meta.region;
  const excluded = new Uint8Array(raw.length);
  for (const { polygon } of neighbors) {
    const xs = polygon.map((p) => p[0]),
      ys = polygon.map((p) => p[1]);
    const left = Math.max(0, Math.min(...xs) - ox),
      right = Math.min(W, Math.max(...xs) - ox + 1);
    if (left >= right) continue;
    for (let j = Math.max(0, Math.min(...ys) - oy); j < Math.min(H, Math.max(...ys) - oy + 1); j++)
      excluded.fill(1, j * W + left, j * W + right);
  }
  const ref = new Set<number>();
  const strips:ReturnType<typeof scoreStrip>[]=[];
  let setupMs=0;
  type Reading = { width:number; bias: number; jump: number; values: number[] };
  const segments: { location: string; section: Line; measure: (d: Uint16Array) => Reading; noise: number; before: Reading }[] =
    [];
  let total = 0,
    possible = 0,
    used = 0;
  const first = (y - oy) * W + x - ox;
  for (const [name, start, step, inward, length, depth, room] of [
    ['上', first, 1, W, w, h, y - oy],
    ['下', first + (h - 1) * W, 1, -W, w, h, H - y + oy - h],
    ['左', first, W, 1, h, w, x - ox],
    ['右', first + w - 1, W, -1, h, w, W - x + ox - w],
  ] as const) {
    for (let s = 0; s < length; s += 48) {
      let size = Math.min(12, depth);
      total++;
      const end = Math.min(length, s + 48);
      possible += end - s;
      if (size < 4) continue;
      const clearance: number[] = [];
      const inside = Array.from({ length: size }, () => [] as number[]),
        outside = inside.map(() => [] as number[]);
      columns: for (let k = s; k < end; k++) {
        // An SR selection can be inset from the ROI. Follow each scanline
        // to its first editable pixel, keeping both strips inside the crop.
        let i = start + k * step;
        let offset = 0;
        if (!meta.rectangle) {
          while (offset < depth && !(flags[i] & 4)) {
            offset++;
            i += inward;
          }
          if (depth - offset < size) continue;
        }
        if (room + offset < size) continue;
        for (let r = 0; r < size; r++) {
          const j = i - (r + 1) * inward;
          if (!(flags[i + r * inward] & 4) || flags[j] !== 1 || excluded[j] || raw[j] >= meta.upper || !raw[j])
            continue columns;
        }
        clearance.push(room + offset);
        for (let r = 0; r < size; r++) {
          inside[r].push(i + r * inward);
          outside[r].push(i - (r + 1) * inward);
        }
      }
      if (inside[0].length < Math.max(4, (end - s) * 0.65)) continue;
      // At 45° a 7x7 footprint needs 13 depths. Keep the original 12
      // for narrow regions and when a wider reference would hit a hole.
      const edge = inside[0];
      if (!meta.rectangle && size === 12 && depth >= 16 &&
          edge.some((i,c) => c && i-edge[c-1] !== step)) {
        const extra = [12,13,14,15].map(r => edge.map(i => i+r*inward));
        const outer = [13,14,15,16].map(r => edge.map(i => i-r*inward));
        const keep = clearance.map((n,c) => n>=32 && depth-(n-room)>=16 &&
          extra.every(row => flags[row[c]] & 4) && outer.every(row => {
            const i=row[c];
            return flags[i]===1 && !excluded[i] && raw[i]>0 && raw[i]<meta.upper;
          }));
        if (keep.filter(Boolean).length >= Math.max(4, .65*(end-s))) {
          inside.push(...extra);
          outside.push(...outer);
          for (let c=keep.length-1;c>=0;c--) if (!keep[c]) {
            clearance.splice(c,1);
            for (const row of inside) row.splice(c,1);
            for (const row of outside) row.splice(c,1);
          }
          size = 16;
        }
      }
      // A slightly undersized rectangle can leave a coherent line in the
      // exterior. Keep the intercept anchored at the actual mask boundary.
      function fit(skip: number) {
        const rows = outside.slice(skip);
        const bg = stats(raw, rows, step, inward);
        const c = bg.centers;
        const slope = median(c.slice(1).map((v, i) => v - c[i]));
        const intercept = median(c.map((v, i) => v - slope * (skip + i + 0.5)));
        const residual = c.map((v, i) => Math.abs(v - intercept - slope * (skip + i + 0.5)));
        const noise = median(residual);
        const limit = Math.max(12, bg.spread);
        if (noise > Math.max(6, bg.spread * 0.5) || Math.abs(slope) > 8 || residual.some(v => v > limit)) return;
        if (skip) {
          const direction = Math.sign(median(inside[0].map(i => raw[i])) - intercept);
          for (let r = 0; r < skip; r++) {
            const delta = median(outside[r].map(i => raw[i])) - intercept - slope * (r + 0.5);
            if (delta * direction <= limit) return;
          }
        }
        return { rows, bg, slope, intercept, noise, skip };
      }
      const reference = fit(0) ?? (size >= 12 ? fit(1) ?? fit(2) : undefined);
      if (!reference) continue;
      const { rows, bg, slope, intercept, noise, skip } = reference;
      used += inside[0].length;
      for (const row of rows) for (const i of row) ref.add(i);
      function measure(d: Uint16Array) {
        const t = stats(d, inside, step, inward);
        const diff = t.centers.map((v, i) => v - intercept + slope * (i + 0.5));
        const bias = median(diff.slice());
        const jump = diff.slice(0, 3).reduce((a, b) => (Math.abs(a) > Math.abs(b) ? a : b));
        return {
          width:t.spread, bias,
          jump,
          values: [
            Math.abs(bias),
            Math.abs(jump),
            bg.spread >= 2 ? 100 * Math.abs(t.spread / bg.spread - 1) : NaN,
            100 * Math.abs(t.texture - bg.texture),
          ],
        };
      }
      const before=measure(raw);
      const started=performance.now();
      // Calibrate on matched columns. A missing far reference must not
      // discard a whole segment or hide a risk on the near boundary.
      const paired = clearance.map((room, c) => room >= 2*size && rows.every(row => {
        const i = row[c] - size*inward;
        return flags[i] === 1 && !excluded[i] && raw[i] > 0 && raw[i] < meta.upper;
      }));
      const count = paired.filter(Boolean).length;
      let calibration;
      if (count >= Math.max(4, .65*(end-s))) {
        const near = count === paired.length ? rows : rows.map(row => row.filter((_,c) => paired[c]));
        const far = near.map(row => row.map(i => i-size*inward));
        calibration = { near, far, spread: near === rows ? bg.spread : stats(raw,near,step,inward).spread };
      }
      strips.push(scoreStrip(raw,inside,rows,calibration,step,inward,name,bg.spread,intercept,meta,before.width,skip));
      setupMs+=performance.now()-started;
      const at = inside[0][inside[0].length >> 1];
      const col = at % W, row = Math.floor(at / W);
      segments.push({
        section: step === 1 ? [col,0,col,H-1] : [0,row,W-1,row],
        location: name + ' (' + (ox + col) + ',' + (oy + row) + ')',
        measure,
        noise: Math.max(1, noise * 2),
        before,
      });
    }
  }
  const refs = Uint32Array.from(ref);
  const started=performance.now();
  const score=makeScore(strips,100*used/possible,raw,flags,meta);
  setupMs+=performance.now()-started;
  let scale = 1;
  return (dn: Uint16Array, params: FineTuneParams, clipped = 0) => {
    let fingerprint = 2166136261;
    let changed = 0,
      outside = 0,
      invalid = 0,
      min = Infinity,
      max = -Infinity;
    for (let i = 0; i < dn.length; i++) {
      if (raw[i] !== dn[i]) {
        changed++;
        if (!(flags[i] & 4)) outside++;
        if (!(flags[i] & 1) || dn[i] === meta.nodata) invalid++;
        scale = Math.max(scale, Math.abs(dn[i] - raw[i]));
      }
      if (flags[i] & 4) {
        fingerprint = Math.imul(fingerprint ^ i,16777619);
        fingerprint = Math.imul(fingerprint ^ dn[i],16777619);
        min = Math.min(min, raw[i], dn[i]);
        max = Math.max(max, raw[i], dn[i]);
      }
    }
    for (const i of refs) {
      min = Math.min(min, raw[i]);
      max = Math.max(max, raw[i]);
    }
    const bin = Math.max(1, Math.ceil((max - min + 1) / 128));
    const hist = [raw, dn, raw].map((d, k) => {
      const bins = new Float64Array(Math.floor((max - min) / bin) + 1);
      if (k === 2) {
        for (const i of refs) bins[Math.floor((d[i] - min) / bin)]++;
      } else for (let i = 0; i < d.length; i++) if (flags[i] & 4) bins[Math.floor((d[i] - min) / bin)]++;
      return bins.map((n) => (100 * n) / (k === 2 ? refs.length : meta.count));
    });
    const details = segments.map(({ location, section, measure, noise, before }) => {
      const after = measure(dn);
      const overshoot =
        (before.bias * after.bias < 0 && Math.abs(after.bias) > noise) ||
        (before.jump * after.jump < 0 && Math.abs(after.jump) > noise);
      return { location, section, before, after, overshoot, noise };
    });
    const metrics = labels.map((label, k) => {
      const pairs = details.filter((r) => Number.isFinite(r.before.values[k] + r.after.values[k]));
      const before = median(pairs.map((r) => r.before.values[k])),
        after = median(pairs.map((r) => r.after.values[k]));
      const floor = k < 2 ? median(pairs.map((r) => r.noise)) : 1;
      const delta = (r: (typeof pairs)[number]) => r.after.values[k] - r.before.values[k];
      const worst = pairs.sort((a, b) => delta(b) - delta(a))[0];
      const loss = worst ? delta(worst) : NaN;
      return {
        label,
        before,
        after,
        n: pairs.length,
        rate: before > floor ? (100 * (before - after)) / before : NaN,
        loss,
        location: worst?.location,
        warn: !!worst && loss > (k < 2 ? Math.max(5, worst.noise) : 10),
      };
    });
    const peak = details.slice().sort((a, b) => b.after.values[1] - a.after.values[1])[0];
    const warnings = metrics.filter((m) => m.warn).map((m) => m.label + '恶化 ' + m.location);
    if (!details.length) warnings.push('参考不足或边界不稳定');
    else if (metrics.some((m) => !m.n)) warnings.push('幅度、能量或有效支持不足');
    if (details.some((d) => d.overshoot)) warnings.push('反向过冲 ' + details.find((d) => d.overshoot)!.location);
    if (clipped || outside || invalid) warnings.push('检查截断、无效值或选区外改动');
    const rating=score(dn,details,clipped,invalid,outside);
    warnings.push(...rating.warnings);
    return {
      rating, setupMs, fingerprint:(fingerprint>>>0).toString(16).padStart(8,'0'),
      raw,
      dn,
      flags,
      meta,
      params,
      changed,
      outside,
      invalid,
      clipped,
      scale,
      min,
      bin,
      hist,
      metrics,
      details,
      coverage: (100 * used) / possible,
      total,
      reference: refs.length,
      peak,
      warnings,
      line: defaultLine(meta),
      edge: '关闭',
      protected: 0,
      ms: 0,
    };
  };
}
export type Quality = ReturnType<ReturnType<typeof evaluator>>;
export function profile(q: Quality) {
  const [x, y, u, v] = q.line,
    n = Math.max(Math.abs(u - x), Math.abs(v - y)),
    [ox, oy, w] = q.meta.box;
  let distance = 0,
    last = x + y * w;
  return Array.from({ length: n + 1 }, (_, k) => {
    const a = Math.round(x + ((u - x) * k) / (n || 1)),
      b = Math.round(y + ((v - y) * k) / (n || 1)),
      i = a + b * w;
    distance += Math.hypot(a - (last % w), b - Math.floor(last / w));
    last = i;
    return {
      x: a,
      y: b,
      gx: a + ox,
      gy: b + oy,
      distance,
      inside: !!(q.flags[i] & 2),
      before: q.flags[i] & 1 ? q.raw[i] : NaN,
      after: q.flags[i] & 1 ? q.dn[i] : NaN,
    };
  });
}
// Disjoint windows use their existing counts. For overlap, earlier changed pixels win.
export function unionChanged(list: Quality[]) {
  let count = 0;
  list.forEach((q, k) => {
    const [x, y, w, h] = q.meta.region;
    const overlaps = list.slice(0, k).filter(
      ({
        meta: {
          region: [a, b, c, d],
        },
      }) => a < x + w && x < a + c && b < y + h && y < b + d,
    );
    if (!overlaps.length) {
      count += q.changed;
      return;
    }
    function changedAt(candidate: Quality, u: number, v: number) {
      const [a, b, c, d] = candidate.meta.box;
      const j = (v - b) * c + u - a;
      return u >= a && v >= b && u < a + c && v < b + d && candidate.raw[j] !== candidate.dn[j];
    }
    for (let v = y; v < y + h; v++)
      for (let u = x; u < x + w; u++) if (changedAt(q, u, v) && !overlaps.some((p) => changedAt(p, u, v))) count++;
  });
  return count;
}
export function summary(list: Quality[], k: number) {
  const rates = list.map((q) => q.metrics[k].rate).filter(Number.isFinite);
  return labels[k] + '降幅中位数 ' + fmt(median(rates)) + '% · 有效 ' + rates.length + ' 块';
}
