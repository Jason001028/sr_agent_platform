import type { Poly } from './maskgen';
import type { NativeWandRequest } from './wandGeometry';

export type RectInput = Omit<NativeWandRequest, 'edge' | 'tolerance'>;
type Box = [number, number, number, number]; // inclusive, window-local L,T,R,B
type Reason = 'nodata' | 'weak' | 'window-edge' | 'ambiguous';
const median = (v: number[]) => v.sort((a, b) => a - b)[v.length >> 1];
function stats(v: number[]) {
  const center = median(v);
  return { center, mad: median(v.map(x => Math.abs(x - center))) };
}

// A seed proposes positions only. Every proposed span must then stand on its own.
export function selectRectBlock({ dn, width: w, height: h, seed: [sx, sy], noData, openEdges }: RectInput) {
  const invalid = noData == null ? NaN : Number(noData);
  const valid = (v: number) => Number.isFinite(v) && v !== invalid;
  const at = (x: number, y: number) => dn[y * w + x];
  const sides = ['left', 'top', 'right', 'bottom'] as const;
  const proposals: number[][] = [];
  const diagnostics = {
    proposals, evaluated: 0, estimatedRight: false, ranked: [] as ReturnType<typeof evaluate>[], localMad: [] as number[],
    rejectedEdges: [] as { box: Box; side: string; reason: Reason }[],
  };
  const reject = (reason: Reason) => ({ strategy: 'rect-rejected' as const, reason, diagnostics });
  if (dn.length !== w * h || sx < 0 || sy < 0 || sx >= w || sy >= h || !valid(at(sx, sy))) return reject('nodata');

  // A robust noise floor suppresses isolated texture without depending on display stretch.
  for (const radius of [3, 7, 15]) {
    const samples = [];
    for (let y = Math.max(0, sy - radius); y <= Math.min(h - 1, sy + radius); y++)
      for (let x = Math.max(0, sx - radius); x <= Math.min(w - 1, sx + radius); x++)
        if (valid(at(x, y))) samples.push(at(x, y));
    diagnostics.localMad.push(stats(samples).mad);
  }
  const noise = Math.max(Number.EPSILON, Math.min(...diagnostics.localMad));
  function axis(side: number) {
    const vertical = side % 2 === 0;
    const dir = side < 2 ? -1 : 1;
    const size = vertical ? w : h;
    const start = vertical ? sx : sy;
    const cross = vertical ? sy : sx;
    const crossSize = vertical ? h : w;
    const read = (p: number, q: number) => vertical ? at(p, q) : at(q, p);

    // p is the last inside pixel. Compare the step and the two three-pixel
    // flanks. For a transition band, look farther out for stable plateaus.
    function edge(p: number, q: number) {
      if (p < 3 || p >= size - 3) return 0;
      const a = read(p, q), b = read(p + dir, q);
      if (!valid(a) || !valid(b) || Math.abs(a - b) < noise) return 0;
      const inner = [a, read(p - dir, q), read(p - 2 * dir, q)];
      const outer = [b, read(p + 2 * dir, q), read(p + 3 * dir, q)];
      if (!inner.every(valid) || !outer.every(valid)) return 0;
      const i = stats(inner), o = stats(outer);
      const diff = i.center - o.center;
      if ((a - b) * diff <= 0) return 0;
      if (Math.abs(diff) >= 4 * (noise + i.mad + o.mad))
        return Math.sign(diff) * Math.min(Math.abs(diff), Math.abs(a - b));
      if (p < 6 || p >= size - 6 || Math.abs(diff) < 4 * noise) return 0;
      const farIn = [3, 4, 5].map(j => read(p - dir * j, q));
      const farOut = [4, 5, 6].map(j => read(p + dir * j, q));
      if (!farIn.every(valid) || !farOut.every(valid)) return 0;
      const fi = stats(farIn), fo = stats(farOut);
      const step = fi.center - fo.center;
      if (step * diff <= 0 || Math.abs(step) < 4 * (noise + fi.mad + fo.mad)) return 0;
      // Require the two adjacent pixels to straddle the half-contrast level.
      const middle = (fi.center + fo.center) / 2;
      return (a - middle) * step >= 0 && (b - middle) * step < 0 ? a - b : 0;
    }

    function propose() {
      const hits = new Map<number, number[]>();
      for (const offset of [-32, -16, -8, -2, 0, 2, 8, 16, 32]) {
        const q = cross + offset;
        if (q < 0 || q >= crossSize) continue;
        for (let p = start; p >= 0 && p < size; p += dir) {
          const strength = Math.abs(edge(p, q));
          if (!strength) continue;
          const votes = hits.get(p) ?? [];
          votes.push(strength);
          hits.set(p, votes);
        }
      }
      return [...hits].filter(([, v]) => v.length >= 3)
        .map(([p, v]) => ({ p, score: median(v) * v.length }))
        .sort((a, b) => b.score - a.score).slice(0, 3).map(c => c.p);
    }

    // Uniform endpoint-inclusive transects. Never extrapolate a local edge across a gap.
    function verify(p: number, lo: number, hi: number) {
      const count = Math.min(65, hi - lo + 1);
      const peaks = [];
      let validLines = 0;
      for (let j = 0; j < count; j++) {
        const q = lo + Math.round(j * (hi - lo) / (count - 1));
        if ([-2, -1, 0, 1, 2, 3].every(d => valid(read(p + dir * d, q)))) validLines++;
        let pos = p, value = edge(p, q);
        for (let d = -3; d <= 3; d++) {
          const next = edge(p + d, q);
          if (Math.abs(next) > Math.abs(value)) { value = next; pos = p + d; }
        }
        peaks.push({ pos, value });
      }
      const contrast = median(peaks.map(v => v.value));
      const positions = peaks.filter(v => v.value * contrast > 0).map(v => v.pos);
      const { center, mad } = positions.length ? stats(positions) : { center: p, mad: 0 };
      let gap = 0, longest = 0, hits = 0;
      const segments = [0, 0, 0, 0];
      for (const [j, v] of peaks.entries()) {
        if (v.value * contrast > 0 && Math.abs(v.pos - center) <= 1) {
          hits++;
          segments[Math.floor(4 * j / count)]++;
          gap = 0;
        } else longest = Math.max(longest, ++gap);
      }
      // Corners need local support too: a long edge can pass the global
      // fraction even when its intersection with the next edge is absent.
      const corner = (end: number, step: number) => [0, 1, 2].filter(j =>
        edge(center, end + j * step) * contrast > 0).length >= 2;
      const corners = corner(lo, 1) && corner(hi, -1);
      const support = hits / count;
      const validRatio = validLines / count;
      const ok = corners && validRatio >= .85 && support >= .8 && longest <= Math.ceil(count * .12) && mad === 0
        && segments.every(n => n >= Math.floor(count / 8));
      return { center, mad, support, validRatio, longest, contrast, corners, ok };
    }
    // Distances are relative to the last included pixel, positive outwards.
    // Use a cross-section median so isolated speckle cannot define a plateau.
    function review(p: number, lo: number, hi: number, contrast: number): Reason | undefined {
      const room = dir < 0 ? p : size - 1 - p;
      const open = openEdges?.[sides[side]];
      if (open && room < 8) return 'window-edge';
      const count = Math.min(65, hi - lo + 1);
      function profile(d: number) {
        const values = [];
        for (let i = 0; i < count; i++) {
          const v = read(p + dir * d, lo + Math.round(i * (hi - lo) / (count - 1)));
          if (valid(v)) values.push(v);
        }
        return values.length >= .8 * count ? median(values) : NaN;
      }
      const inner = profile(-3), outer = profile(3);
      const step = inner - outer;
      if (!Number.isFinite(step) || step * contrast <= 0) return 'weak';

      // A single intermediate row/column between flat flanks has two
      // plausible assignments. A resolved ramp has several intermediate levels.
      const levels = [-2, -1, 0, 1, 2].map(d => (profile(d) - outer) / step);
      if (!levels.every(Number.isFinite)) return 'weak';
      const intermediate = (v: number) => v > .15 && v < .85;
      if ((intermediate(levels[2]) || intermediate(levels[3])) && levels.filter(intermediate).length === 1)
        return 'ambiguous';

      // Allow three confirmation samples beyond a stripe up to 64 pixels wide.
      let recovered = 0;
      for (let d = 4; d <= Math.min(64 + 3, room); d++) {
        const v = profile(d);
        if (!Number.isFinite(v)) return open ? 'window-edge' : 'weak';
        recovered = Math.abs(v - inner) < .25 * Math.abs(step) ? recovered + 1 : 0;
        if (recovered >= 3) return open ? 'window-edge' : 'ambiguous';
      }
      if (open && room < 67 && recovered) return 'window-edge';

      // Check every native position. Keep the +/-1 support tolerance of
      // verify(), but measure continuous gaps in pixels, not transect counts.
      let hits = 0, gap = 0;
      for (let q = lo; q <= hi; q++) {
        let supported = false;
        for (const d of [0, -1, 1]) {
          const v = edge(p + d, q);
          if (v * contrast > 0 && Math.abs(v) >= .2 * Math.abs(contrast)) {
            supported = true;
            break;
          }
        }
        if (supported) { hits++; gap = 0; }
        else if (++gap > 8) return 'weak';
      }
      if (hits < .75 * (hi - lo + 1)) return 'weak';
    }
    return { propose, verify, review };
  }
  const axes = sides.map((_, i) => axis(i));
  for (const a of axes) proposals.push(a.propose());
  if (proposals.some((v, i) => i !== 2 && !v.length)) {
    const clipped = sides.some((s, i) => !proposals[i].length && openEdges?.[s]);
    return reject(clipped ? 'window-edge' : 'weak');
  }

  function evaluate(box: Box) {
    const [l, t, r, b] = box;
    const edges = axes.map((a, i) => i % 2 ? a.verify(box[i], l, r) : a.verify(box[i], t, b));
    const snapped = edges.map(e => e.center) as Box;
    const samples = [];
    for (let j = 0; j < 9; j++) for (let i = 0; i < 9; i++) {
      const v = at(l + Math.round((r - l) * (i + .5) / 9), t + Math.round((b - t) * (j + .5) / 9));
      if (valid(v)) samples.push(v);
    }
    const spread = samples.length ? stats(samples).mad : Infinity;
    const weakest = Math.min(...edges.map(e => e.support));
    const mean = edges.reduce((s, e) => s + e.support, 0) / 4;
    const contrast = Math.min(...edges.map(e => Math.abs(e.contrast)));
    const separation = contrast / (contrast + spread + noise);
    const ok = samples.length >= 75 && edges.every(e => e.ok && e.contrast * edges[0].contrast > 0)
      && separation >= .7;
    return { box, snapped, edges, ok, spread, contrast, separation, score: .4 * weakest + .3 * mean + .3 * separation };
  }
  const legal = ([l, t, r, b]: Box) => l <= sx && sx <= r && t <= sy && sy <= b && r - l >= 5 && b - t >= 5;
  const [left, top, right, bottom] = proposals;
  for (const l of left) for (const t of top) for (const r of right) for (const b of bottom) {
    const box: Box = [l, t, r, b];
    if (!legal(box)) continue;
    diagnostics.evaluated++;
    const coarse = evaluate(box);
    if (!legal(coarse.snapped)) {
      diagnostics.ranked.push({ ...coarse, ok: false });
      continue;
    }
    const final = coarse.snapped.every((v, i) => v === box[i]) ? coarse : evaluate(coarse.snapped);
    final.ok &&= final.snapped.every((v, i) => v === final.box[i]);
    diagnostics.ranked.push(final);
  }
  diagnostics.ranked.sort((a, b) => Number(b.ok) - Number(a.ok) || b.score - a.score);
  // Different coarse boxes may snap to the same four coordinates. Review
  // each distinct finalist once, then compare only surviving alternatives.
  const seen = new Set<string>();
  const finalists = [];
  let failure: Reason | undefined;
  for (const candidate of diagnostics.ranked) {
    if (!candidate.ok || (finalists.length && finalists[0].score - candidate.score > .06)) break;
    const key = candidate.box.join(',');
    if (seen.has(key)) continue;
    seen.add(key);
    const [l, t, r, b] = candidate.box;
    const typical = median(candidate.edges.map(e => Math.abs(e.contrast)));
    let reason: Reason | undefined;
    for (const [i, edge] of candidate.edges.entries()) {
      // A tiny internal step is insufficient evidence of closure facing an open window.
      if (openEdges?.[sides[i]] && Math.abs(edge.contrast) < .1 * typical) reason = 'window-edge';
      else reason = axes[i].review(edge.center, i % 2 ? l : t, i % 2 ? r : b, edge.contrast);
      if (reason) {
        diagnostics.rejectedEdges.push({ box: candidate.box, side: sides[i], reason });
        break;
      }
    }
    if (reason) failure ??= reason;
    else finalists.push(candidate);
  }
  // A broad fade need not produce a single strong derivative. Require a
  // resolved ramp on individual rows, not just a blurred average of a slope.
  function fadingRight() {
    if ([left, top, bottom].some(p => p.some(x => Math.abs(x - p[0]) > 3))) return;
    const l = left[0], t = top[0], b = bottom[0];
    if (b - t < 24 || sx - l < 8 || l < 4) return;
    function straight(side: number, p: number, lo: number, hi: number) {
      const edge = axes[side].verify(p, lo, hi);
      return edge.ok && edge.center === p && edge.contrast > 0 &&
        !axes[side].review(p, lo, hi, edge.contrast) ? edge.contrast : 0;
    }
    const contrast = straight(0, l, t, b);
    if (!contrast) return;
    const count = Math.min(65, b - t + 1);
    const positions: number[] = [];
    for (let j = 0; j < count; j++) {
      const y = t + Math.round(j * (b - t) / (count - 1));
      const outer = [1, 2, 3, 4].map(d => at(l - d, y));
      const inner = [2, 3, 4, 5, 6].map(d => at(l + d, y));
      if (!outer.every(valid) || !inner.every(valid)) continue;
      const bg = median(outer), contrast = median(inner) - bg;
      if (contrast < 8 * noise) continue;
      let start = -1, half = -1, end = -1, previous = 1, levels = 0;
      for (let x = sx; x < w; x++) {
        const v = at(x, y);
        if (!valid(v)) break;
        const level = (v - bg) / contrast;
        if (start < 0 && level >= .85) continue;
        if (start < 0) start = x;
        if (end < 0) {
          if (x - start > 64 || level > previous + .15 || previous - level > .4) break;
          if (level > .15 && level < .85) levels++;
          if (half < 0 && level < .5) half = x - 1;
          if (level <= .15) end = x;
          previous = level;
        } else if (Math.abs(level) > .25) break;
        if (end >= 0 && x === Math.min(w - 1, end + 67)) {
          if (levels >= 4 && x - end >= 8 && half >= sx) positions.push(half);
          break;
        }
      }
    }
    if (positions.length < .75 * count) return;
    const { center: r, mad } = stats(positions);
    if (mad > 3 || positions.filter(x => Math.abs(x - r) <= 6).length < .7 * count) return;
    if (!straight(1, t, l, r) || !straight(3, b, l, r)) return;
    const box: Box = [l, t, r, b];
    diagnostics.estimatedRight = true;
    return { box, contrast };
  }
  const best = finalists[0] ?? (failure ? undefined : fadingRight());
  if (!best && !right.length && openEdges?.right) return reject('window-edge');
  if (!best) return reject(failure ?? 'weak');
  const [l, t, r, b] = best.box;
  const area = (r - l + 1) * (b - t + 1);
  for (const other of finalists.slice(1)) {
    const [x, y, u, v] = other.box;
    const intersection = (Math.min(r, u) - Math.max(l, x) + 1) * (Math.min(b, v) - Math.max(t, y) + 1);
    const iou = intersection / (area + (u - x + 1) * (v - y + 1) - intersection);
    if (iou < .97 || other.box.some((p, i) => Math.abs(p - best.box[i]) > 1)) return reject('ambiguous');
  }
  for (let y = t; y <= b; y++) for (let x = l; x <= r; x++) if (!valid(at(x, y))) return reject('nodata');
  // A one-pixel field divider disappears in a median filter. A coherent
  // step spanning the interior makes the joint outer box ambiguous.
  function divided(start: number, end: number, lo: number, hi: number, read: typeof at) {
    const threshold = Math.max(6 * noise, best.contrast * .6);
    for (let p = start + 3; p <= end - 2; p++) {
      let rising = 0, falling = 0;
      for (let j = 0; j < 17; j++) {
        const q = lo + Math.round((hi - lo) * j / 16);
        const diff = read(p, q) - read(p - 1, q);
        if (diff >= threshold) rising++;
        if (diff <= -threshold) falling++;
      }
      if (Math.max(rising, falling) >= 16) return true;
    }
    return false;
  }
  if (divided(l, r, t, b, at) || divided(t, b, l, r, (y, x) => at(x, y))) return reject('ambiguous');
  const polygon: Poly = [[l, t], [r, t], [r, b], [l, b]];
  return { strategy: 'rect-block' as const, polygons: [polygon], width: r - l + 1, height: b - t + 1, diagnostics };
}
