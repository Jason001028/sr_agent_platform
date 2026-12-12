import { floodSelect, rowIntervals, simplifyPoly, traceContour, type Poly, type Pt } from './maskgen';

export interface NativeWandRequest {
  dn: ArrayLike<number>;
  width: number;
  height: number;
  seed: Pt;
  tolerance: number;
  edge: number;
  noData?: number | string | null;
  openEdges?: { left: boolean; top: boolean; right: boolean; bottom: boolean };
}

export function selectNativeWand({ dn, width, height, seed: [x,y], tolerance, edge, noData, openEdges }: NativeWandRequest) {
  if (dn.length !== width * height) throw new Error('源像素窗尺寸不一致');
  const index = y * width + x;
  const level = wandDnLevels(dn, index, noData);
  let limited = false;
  const seed = floodSelect(width, height, level, x, y, tolerance, edge, () => { limited = true; });
  if (limited) return { strategy: 'incomplete' as const, reason: 'pixel-limit' as const };
  if (openEdges) {
    const lastRow = (height - 1) * width;
    if ((openEdges.top && seed.subarray(0, width).includes(1))
      || (openEdges.bottom && seed.subarray(lastRow).includes(1))) {
      return { strategy: 'incomplete' as const, reason: 'window-edge' as const };
    }
    for (let row = 0; row < height; row++) {
      if ((openEdges.left && seed[row * width]) || (openEdges.right && seed[(row + 1) * width - 1])) {
        return { strategy: 'incomplete' as const, reason: 'window-edge' as const };
      }
    }
  }
  return refineWandGeometry(seed, width, height, level, index);
}

/** Map the existing tolerance scale to a deterministic native DN window.
 * Use floating values, so two distinct native DNs never become one byte. */
export function wandDnLevels(dn: ArrayLike<number>, seed: number, noData?: number | string | null) {
  const invalid = noData == null ? NaN : Number(noData);
  const origin = dn[seed];
  // Bounded, deterministic stratified samples avoid using a distant hot
  // pixel as the scale and avoid locking onto a periodic scan-line pattern.
  const count = Math.min(4096, dn.length);
  const sample: number[] = [];
  let random = 0x98d8;
  for (let i = 0; i < count; i++) {
    random = (Math.imul(random, 1664525) + 1013904223) >>> 0;
    const start = Math.floor(i * dn.length / count);
    const end = Math.floor((i + 1) * dn.length / count);
    const v = dn[start + Math.floor(random / 2 ** 32 * (end - start))];
    if (Number.isFinite(v) && v !== invalid) sample.push(v);
  }
  sample.sort((a, b) => a - b);
  const lo = sample[Math.floor((sample.length - 1) * .02)];
  const hi = sample[Math.ceil((sample.length - 1) * .98)];
  const range = hi > lo ? hi - lo : Math.abs(origin - lo);
  // One integer DN must not consume most of the tolerance scale when a
  // nearly flat window has a percentile span of only a few quantization steps.
  const scaleRange = sample.every(Number.isInteger) ? Math.max(64, range || 0) : range;
  const unit = scaleRange > 0 ? scaleRange / 255 : 1;
  return (i: number) => Number.isFinite(dn[i]) && dn[i] !== invalid ? (dn[i] - origin) / unit : NaN;
}

type Box = [left: number, top: number, right: number, bottom: number];
const rectangle = ([l, t, r, b]: Box): Poly => [[l,t], [r,t], [r,b], [l,b]];
const MAX_FALLBACK_REGIONS = 2048;

function measure(mask: Uint8Array, w: number, h: number) {
  let area = 0, perimeter = 0;
  const box: Box = [w, h, -1, -1];
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const i = y * w + x;
    if (!mask[i]) continue;
    area++;
    perimeter += Number(!x || !mask[i - 1]) + Number(x + 1 === w || !mask[i + 1])
      + Number(!y || !mask[i - w]) + Number(y + 1 === h || !mask[i + w]);
    box[0] = Math.min(box[0], x); box[1] = Math.min(box[1], y);
    box[2] = Math.max(box[2], x); box[3] = Math.max(box[3], y);
  }
  return { area, perimeter, box };
}

/** Exact four-connected count, used only when a failure needs diagnostics. */
function componentCount(mask: Uint8Array, w: number, area: number) {
  const remaining = mask.slice();
  const stack = new Int32Array(area);
  let size = 0, count = 0;
  function visit(i: number) {
    if (remaining[i]) {
      remaining[i] = 0;
      stack[size++] = i;
    }
  }
  for (let i = 0; i < remaining.length; i++) {
    if (!remaining[i]) continue;
    count++;
    visit(i);
    while (size) {
      const j = stack[--size], x = j % w;
      if (x > 0) visit(j - 1);
      if (x + 1 < w) visit(j + 1);
      visit(j - w);
      visit(j + w);
    }
  }
  return count;
}

/** Exact polygon union for holes, multiple components or an unverified contour.
 * Consecutive equal runs become one rectangle, including one-pixel runs. */
function runRectangles(mask: Uint8Array, w: number, [l, t, r, b]: Box): Poly[] | { row: number; column: number } {
  const boxes: Box[] = [];
  let active = new Map<number, Box>();
  for (let y = t; y <= b; y++) {
    const next = new Map<number, Box>();
    for (let x = l; x <= r;) {
      if (!mask[y * w + x]) { x++; continue; }
      const start = x++;
      while (x <= r && mask[y * w + x]) x++;
      const key = start * w + (x - 1);
      const box = active.get(key);
      if (box) { box[3] = y; next.set(key, box); }
      else {
        // Bound undo snapshots and each saved geometry sidecar for fragmented windows.
        if (boxes.length >= MAX_FALLBACK_REGIONS) return { row: y, column: start };
        const span: Box = [start, y, x - 1, y];
        boxes.push(span);
        next.set(key, span);
      }
    }
    active = next;
  }
  return boxes.map(rectangle);
}

function cross(a: Pt, b: Pt, c: Pt) {
  return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]);
}

function polygonRejection(poly: Poly) {
  if (poly.length < 3) return 'too-few-vertices';
  if (poly.length > 256) return 'vertex-limit';
  let area = 0;
  for (let i = 0; i < poly.length; i++) {
    const a = poly[i], b = poly[(i + 1) % poly.length];
    const dx = b[0] - a[0], dy = b[1] - a[1];
    area += a[0] * b[1] - a[1] * b[0];
    // Horizontal, vertical and 45-degree edges intersect integer scanlines at integer columns.
    // Keep Pillow and the browser scan converter on the same pixel convention.
    if (!dx && !dy) return 'duplicate-vertex';
    if (dx && dy && Math.abs(dx) !== Math.abs(dy)) return 'edge-direction';
    for (let j = i + 2; j < poly.length; j++) {
      if (!i && j === poly.length - 1) continue;
      const c = poly[j], d = poly[(j + 1) % poly.length];
      if (Math.max(a[0], b[0]) < Math.min(c[0], d[0]) || Math.max(c[0], d[0]) < Math.min(a[0], b[0])
        || Math.max(a[1], b[1]) < Math.min(c[1], d[1]) || Math.max(c[1], d[1]) < Math.min(a[1], b[1])) continue;
      if (Math.sign(cross(a,b,c)) * Math.sign(cross(a,b,d)) <= 0
        && Math.sign(cross(c,d,a)) * Math.sign(cross(c,d,b)) <= 0) return 'self-intersection';
    }
  }
  return area === 0 ? 'zero-area' : null;
}

export function refineWandGeometry(seed: Uint8Array, w: number, h: number,
  level: (index: number) => number, seedIndex: number) {
  const initial = measure(seed, w, h);
  if (!initial.area) return null;
  let refined = seed;
  function edit(i: number, selected: number) {
    if (refined === seed) refined = seed.slice();
    refined[i] = selected;
  }
  const [l, t, r, b] = initial.box;
  const width = 4 * initial.area / initial.perimeter;
  // Initial engineering budgets in source pixels. Narrow targets keep all
  // foreground. Larger regions can spend a little more on local corrections.
  const budget = width >= 3 ? Math.min(128, Math.floor(initial.area * .01)) : 0;
  const neighbours = [-w, 1, w, -1];
  const corners = [1 - w, w + 1, w - 1, -1 - w];
  function supportedGap(mask: Uint8Array, i: number, value: number) {
    const n = neighbours.filter(offset => mask[i + offset]);
    const joins = corners.filter((offset, j) => mask[i + offset]
      && mask[i + neighbours[j]] && mask[i + neighbours[(j + 1) % 4]]).length;
    return n.length >= 3 && joins >= n.length - 1
      && n.every(offset => Math.abs(value - level(i + offset)) <= 12);
  }
  let removed = 0, added = 0;
  for (let y = Math.max(1, t); budget && y <= Math.min(h - 2, b); y++) {
    for (let x = Math.max(1, l); x <= Math.min(w - 2, r); x++) {
      const i = y * w + x;
      const n = seed[i - w] + seed[i + 1] + seed[i + w] + seed[i - 1];
      if (seed[i] && i !== seedIndex && removed < budget && n <= 1) {
        const root = i + (neighbours.find(offset => seed[i + offset]) ?? 0);
        const rx = root % w, ry = Math.floor(root / w);
        const grounded = rx > 0 && rx + 1 < w && ry > 0 && ry + 1 < h
          && neighbours.filter(offset => seed[root + offset]).length >= 3;
        const supported = neighbours.some(offset => !seed[i + offset]
          && !(Math.abs(level(i) - level(i + offset)) <= 18));
        if ((n === 0 || grounded) && !supported) { edit(i, 0); removed++; }
      } else if (!seed[i] && added < budget && n >= 3 && supportedGap(seed, i, level(i))) {
        // The selected neighbours are already joined around the gap.
        edit(i, 1); added++;
      }
    }
  }
  const target = refined === seed ? initial : measure(refined, w, h);
  const core = initial.area - removed;
  const [left, top, right, bottom] = target.box;
  function edgeEvidence(i: number, inward: number) {
    return refined[i + inward] && Math.abs(level(i) - level(i + inward)) <= 12
      && Math.abs(level(i) - level(i - inward)) >= 24;
  }
  const fits = (poly: Poly, box: Box = target.box, snapping = false) => {
    let intersection = 0, extra = 0, coreHit = 0;
    const extraBudget = Math.min(Math.floor(target.area * .005), 64);
    for (let y = box[1]; y <= box[3]; y++) {
      for (const [a,b] of rowIntervals([poly], y)) for (let x = Math.ceil(a); x <= Math.floor(b); x++) {
        const i = y * w + x;
        if (refined[i]) { intersection++; coreHit += seed[i]; continue; }
        if (++extra > extraBudget || seed[i]) return null;
        const inward = x < left ? 1 : x > right ? -1 : y < top ? w : y > bottom ? -w : 0;
        if (snapping && inward && edgeEvidence(i, inward)) continue;
        if (x < 1 || x + 1 >= w || y < 1 || y + 1 >= h || !supportedGap(refined, i, level(i))) return null;
      }
    }
    if (coreHit !== core || intersection !== target.area) return null;
    return { coverage: intersection / target.area, extraRatio: extra / target.area,
      iou: intersection / (target.area + extra), coreCoverage: coreHit / core, boundaryOffset: extra ? 1 : 0 };
  };

  const boxArea = (right - left + 1) * (bottom - top + 1);
  const rect = target.area / boxArea >= .98 ? rectangle(target.box) : null;
  const exact = { coverage: 1, extraRatio: 0, iou: 1, coreCoverage: 1, boundaryOffset: 0 };
  const rectMetrics = rect && (target.area === boxArea ? exact : fits(rect));
  if (rect && rectMetrics) {
    let polygon = rect, metrics = rectMetrics;
    let snappedBox = target.box;
    // Search one native pixel outward on each side. A proposed side needs
    // continuous target-like DN followed by a contrast edge on its exterior.
    for (const [side, slack, start, step, length, inward] of [
      [0, left, top * w + left - 1, w, bottom - top + 1, 1],
      [1, top, (top - 1) * w + left, 1, right - left + 1, w],
      [2, w - 1 - right, top * w + right + 1, w, bottom - top + 1, -1],
      [3, h - 1 - bottom, (bottom + 1) * w + left, 1, right - left + 1, -w],
    ]) {
      if (slack < 2 || length > Math.min(Math.floor(target.area * .005), 64)) continue;
      let support = 0;
      for (let j = 0; j < length; j++) support += Number(Boolean(edgeEvidence(start + j * step, inward)));
      if (support !== length) continue;
      const box: Box = [...snappedBox];
      box[side] += side < 2 ? -1 : 1;
      const candidate = rectangle(box);
      const checked = fits(candidate, box, true);
      if (checked) { polygon = candidate; metrics = checked; snappedBox = box; }
    }
    return { strategy: 'rectangle' as const, polygons: [polygon], metrics, removed, added, originalVertices: null };
  }

  const pw = right - left + 3, ph = bottom - top + 3;
  const padded = new Uint8Array(pw * ph);
  for (let y = top; y <= bottom; y++) {
    padded.set(refined.subarray(y * w + left, y * w + right + 1), (y - top + 1) * pw + 1);
  }
  const contour = traceContour(padded, pw, ph, 32768).map(([x, y]): Pt => [x + left - 1, y + top - 1]);
  const originalVertices = contour.length;
  const maxEpsilon = Math.min(1.25, Math.max(.5, width / 16));
  // The trace may revisit pixels at a narrow neck. Verification falls back
  // to a union of runs if a single simple ring cannot represent the selection.
  let best: { poly: Poly; metrics: NonNullable<ReturnType<typeof fits>> } | undefined;
  const candidates: { epsilon: number; vertices: number; rejection: string }[] = [];
  for (const epsilon of new Set([0, .5, maxEpsilon])) {
    const poly = simplifyPoly(contour, epsilon);
    const rejection = polygonRejection(poly);
    if (rejection) { candidates.push({ epsilon, vertices: poly.length, rejection }); continue; }
    if (best && best.poly.length <= poly.length) continue;
    const metrics = fits(poly);
    if (metrics) best = { poly, metrics };
    else candidates.push({ epsilon, vertices: poly.length, rejection: 'coverage' });
  }
  if (best) return { strategy: 'contour' as const, polygons: [best.poly], metrics: best.metrics,
    removed, added, originalVertices };
  const polygons = runRectangles(refined, w, target.box);
  if (!Array.isArray(polygons)) {
    const initialComponents = componentCount(seed, w, initial.area);
    const refinedComponents = refined === seed ? initialComponents : componentCount(refined, w, target.area);
    const contacts = ([l, t, r, b]: Box) => ({
      left: l === 0, top: t === 0, right: r === w - 1, bottom: b === h - 1,
    });
    return { strategy: 'too-complex' as const, diagnostics: {
      initial: { ...initial, components: initialComponents, edgeContacts: contacts(initial.box) },
      refined: { ...target, components: refinedComponents, edgeContacts: contacts(target.box), removed, added },
      rectangleRejection: rect ? 'coverage' : 'fill-ratio',
      contour: { vertices: originalVertices, traceLimitReached: originalVertices === 0, candidates },
      fallback: { limit: MAX_FALLBACK_REGIONS, ...polygons },
    } };
  }
  return { strategy: 'runs' as const, polygons,
    metrics: exact,
    removed, added, originalVertices };
}
