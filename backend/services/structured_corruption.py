"""Native PAN geometry and DN checks. Coordinates are half-open source pixels."""
from collections import defaultdict, deque
from bisect import bisect_left
from dataclasses import dataclass
from time import perf_counter
import math

import numpy as np


VERSION = 'structured-corruption-v2'
TILE = 512
MAX_RETAINED_SPANS = 1_000_000
MAX_REGIONS = 4_000
CORNER_TOLERANCE = 3
LINE_WIDTH = 8
LINE_END_TOLERANCE = 8
MAX_STRIP_BAND_BYTES = 64*1024*1024


class NativeStripWindows:
    """Reuse native strip data across adjacent scan windows."""

    def __init__(self, path, info, strips, checkpoint, *, full_scene=False):
        self.path = path
        self.info = info
        self.strips = strips
        self.checkpoint = checkpoint
        self.span = None
        self.data = None
        self.stream = None
        self.full_scene = (full_scene and info.width > 4096
                           and info.width*TILE*strips.dtype.itemsize <= MAX_STRIP_BAND_BYTES)
        self.row_band = None
        self.band_y = None

    def __enter__(self):
        if self.full_scene:
            self.stream = open(self.path, "rb")
        return self

    def __exit__(self, *_):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.row_band = self.data = None
        self.span = self.band_y = None

    def __call__(self, x, y, w, h):
        x, y, w, h = map(int, (x, y, w, h))
        if self.row_band is not None and self.band_y == (y, h):
            return self.row_band[:, x:x+w].astype(self.info.dtype, copy=False)
        if w < 464 or h < 464:
            return self.strips.read(self.path, self.info, x, y, w, h, w, h, checkpoint=self.checkpoint)
        if self.stream is not None and h <= TILE:
            if self.band_y != (y, h):
                self.row_band = None
                self.row_band = self.strips.read_contiguous_rows(self.stream, self.info.width, y, h,
                                                                checkpoint=self.checkpoint)
                self.band_y = (y, h)
            if self.row_band is not None:
                return self.row_band[:, x:x+w].astype(self.info.dtype, copy=False)
        if (self.span is None or y != self.span[1] or h != self.span[3]
                or x < self.span[0] or x+w > self.span[0]+self.span[2]):
            # Keep the final halo for the last window within this span. The
            # temporary buffer holds at most 4096 by 512 native pixels.
            width = min(4096, self.info.width-x)
            self.data = self.strips.read(self.path, self.info, x, y, width, h, width, h,
                                         checkpoint=self.checkpoint)
            self.span = (x, y, width, h)
        left = x-self.span[0]
        return self.data[:, left:left+w]


@dataclass(frozen=True)
class Options:
    sensitivity: str = 'standard'
    minLineLength: int = 12
    minRectangleArea: int = 96
    statisticsThreshold: float = 3.0

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict) or set(raw) - set(cls.__dataclass_fields__):
            raise ValueError('无效的压缩块检测参数')
        result = cls(**raw)
        if (result.sensitivity not in ('low', 'standard', 'high')
                or type(result.minLineLength) is not int or not 4 <= result.minLineLength <= 8192
                or type(result.minRectangleArea) is not int or not 16 <= result.minRectangleArea <= 10**9
                or type(result.statisticsThreshold) not in (int, float)
                or not 0.5 <= result.statisticsThreshold <= 20):
            raise ValueError('压缩块检测参数超出范围')
        return result


def _valid(dn, nodata):
    result = np.isfinite(dn)
    if nodata is not None:
        result &= dn != nodata
    return result


def _edge_runs(mask):
    if not mask.any():
        empty = np.empty(0, dtype=np.intp)
        return empty, empty, empty
    changes = np.diff(mask.astype(np.int8), axis=1, prepend=np.int8(0), append=np.int8(0))
    rows, starts = np.nonzero(changes == 1)
    _, ends = np.nonzero(changes == -1)
    cuts = np.flatnonzero((rows[1:] != rows[:-1]) | (starts[1:] > ends[:-1]+2)) + 1
    return rows[np.r_[0, cuts]], starts[np.r_[0, cuts]], ends[np.r_[cuts-1, len(ends)-1]]


def _gap_limits(mask):
    # Widen support across the same tolerance used to match perpendicular corners.
    padded = np.pad(mask, ((CORNER_TOLERANCE+1, CORNER_TOLERANCE+1), (0, 0)))
    near = np.zeros((mask.shape[0]+2, mask.shape[1]), dtype=bool)
    for shift in range(2*CORNER_TOLERANCE+1):
        near |= padded[shift:shift+len(near)]

    def forward_gap(data):
        width = data.shape[1]
        gap = ~data[:, :-2] & ~data[:, 1:-1] & ~data[:, 2:]
        starts = np.full(data.shape, width, dtype=np.int32)
        starts[:, :-2] = np.where(gap, np.arange(width-2, dtype=np.int32), width)
        return np.minimum.accumulate(starts[:, ::-1], axis=1)[:, ::-1]

    return forward_gap(near), forward_gap(near[:, ::-1])


def _could_close(rows, starts, ends, domain, masks, axis, sign, options, gaps):
    """Prune short, fully observed sides only when both inward directions dead-end."""
    along_origin, along_size, along_min, along_max, fixed_size = domain
    length = ends-starts
    needed = np.maximum(4, (options.minRectangleArea+length-1)//length)
    # Runs close to a read edge can continue into another core or bridge a small gap.
    short = ((length < options.minLineLength) & (needed > 4) & (starts > 2) & (ends < along_size-2))
    if not np.any(short):
        return ~short
    starts, ends, rows, needed = starts[short], ends[short], rows[short], needed[short]
    possible = np.zeros(len(rows), dtype=bool)
    for direction, index in ((1, 0), (-1, 1)):
        origin = rows if direction == 1 else fixed_size-rows
        # Allow a small discontinuity at the corner and use all observed support.
        sample = np.minimum(fixed_size-1, origin+2)
        need = origin + needed - CORNER_TOLERANCE
        strong = []
        for along, side, image_edge in ((starts, 1, along_min), (ends, -1, along_max)):
            other = 1-axis, sign*side*direction
            if other not in gaps:
                gaps[other] = _gap_limits(masks[other])
            reach = gaps[other][index][along, sample]
            strong.append((reach >= need) | (reach == fixed_size) | (along+along_origin == image_edge))
        possible |= strong[0] & strong[1]
    keep = ~short
    keep[short] = possible
    return keep


def _collect_edges(dn, nodata, options, origin, core, bounds):
    if dn.dtype.kind == 'u' and dn.dtype.itemsize == 2 and dn.min() == dn[0, 0] == dn.max():
        return [], 0
    values = dn.astype(np.float32 if dn.dtype.itemsize <= 2 else np.float64)
    valid = None if nodata is None and dn.dtype.kind in 'iu' else _valid(dn, nodata)
    masks = {}
    factor = {'low': 8, 'standard': 6, 'high': 4}[options.sensitivity]
    for axis in (0, 1):
        image = values if axis == 0 else values.T
        delta = np.diff(image, axis=0)
        sample = delta[::4, ::4]
        if valid is not None:
            good = valid if axis == 0 else valid.T
            valid_edges = good[1:] & good[:-1]
            sample = sample[valid_edges[::4, ::4]]
        sample = np.abs(sample).ravel()
        nonzero = sample[sample > 0]
        # A constant window can still contain a genuine strong boundary.
        if nonzero.size >= .08*sample.size:
            sample = nonzero
        limit = max(1.0, factor * float(np.median(sample))) if sample.size else 1.0
        masks[axis, -1] = delta <= -limit
        masks[axis, 1] = delta >= limit
        if valid is not None:
            masks[axis, -1] &= valid_edges
            masks[axis, 1] &= valid_edges

    groups, raw = [], 0
    gaps = {}
    for (axis, sign), mask in masks.items():
        fixed_origin, along_origin = origin[1-axis], origin[axis]
        fixed_min, fixed_max = core[1-axis], core[3-axis]
        along_min, along_max = core[axis], core[axis+2]
        rows, starts, ends = _edge_runs(mask)
        raw += len(rows)
        rows += 1
        keep = ((rows+fixed_origin >= fixed_min) & (rows+fixed_origin < fixed_max)
                & (ends+along_origin > along_min) & (starts+along_origin < along_max)
                & ((ends-starts >= 4) | (starts <= 2) | (ends >= mask.shape[1]-2)))
        rows, starts, ends = rows[keep], starts[keep], ends[keep]
        domain = (along_origin, mask.shape[1], bounds[axis], bounds[axis+2], mask.shape[0]+1)
        keep = _could_close(rows, starts, ends, domain, masks, axis, sign, options, gaps)
        groups.append((axis, sign, rows[keep]+fixed_origin, np.maximum(starts[keep]+along_origin, along_min),
                       np.minimum(ends[keep]+along_origin, along_max)))
    return groups, raw


def _near_start(spans, position, tolerance=CORNER_TOLERANCE):
    index = bisect_left(spans, (position-tolerance,))
    while index < len(spans) and spans[index][0] <= position+tolerance:
        yield spans[index]
        index += 1


def _propose_edge(edges, options, bounds, axis, fixed, sign, start, end):
    """Opposite lines are bounded in width. Rectangles are seeded by a corner."""
    length = end-start
    opposite = 1-axis
    if sign > 0 and length >= options.minLineLength:
        kind = 'horizontal_line' if axis == 0 else 'vertical_line'
        for far in range(fixed+1, fixed+1+min(LINE_WIDTH, length//3)):
            for left, right in _near_start(edges.get((axis, far, -sign), ()), start, LINE_END_TOLERANCE):
                a, b = max(start, left), min(end, right)
                if abs(right-end) <= LINE_END_TOLERANCE and b-a >= max(options.minLineLength, 3*(far-fixed)):
                    box = (a, fixed, b, far) if axis == 0 else (fixed, a, far, b)
                    yield box, kind

    first_edge, last_edge = bounds[axis], bounds[axis+2]
    if length < 4 or (axis == 1 and start != first_edge and end != last_edge):
        return
    minimum = max(4, (options.minRectangleArea+length-1)//length)
    sides = [(coordinate, polarity) for coordinate, polarity in ((start, sign), (end, -sign))
             if coordinate not in (first_edge, last_edge)]
    if not sides:
        return
    coordinate, polarity = sides[0]
    for _, corner in _near_start(edges.get((opposite, coordinate, polarity), ()), fixed):
        for far in range(max(fixed+minimum, corner-CORNER_TOLERANCE), corner+CORNER_TOLERANCE+1):
            if len(sides) == 2:
                coordinate2, polarity2 = sides[1]
                if not any(abs(stop-far) <= CORNER_TOLERANCE for _, stop in
                           _near_start(edges.get((opposite, coordinate2, polarity2), ()), fixed)):
                    continue
            for left, right in _near_start(edges.get((axis, far, -sign), ()), start):
                a, b = max(start, left), min(end, right)
                thickness = far-fixed
                if (abs(right-end) > CORNER_TOLERANCE or b-a < 4 or (b-a)*thickness < options.minRectangleArea
                        or (sign > 0 and thickness <= LINE_WIDTH and b-a >= max(options.minLineLength, 3*thickness))):
                    continue
                box = (a, fixed, b, far) if axis == 0 else (fixed, a, far, b)
                yield box, 'rectangle'


def _stat_samples(read, box, kind, bounds, nodata, sign):
    x, y, r, b = box
    x0, y0, x1, y1 = bounds
    inside, outside, support, inward, outward = [], [], [], [], []
    for axis, fixed, start, end, direction, thickness in (
            (0, y, x, r, 1, b-y), (0, b, x, r, -1, b-y),
            (1, x, y, b, 1, r-x), (1, r, y, b, -1, r-x)):
        if (kind == 'horizontal_line' and axis != 0) or (kind == 'vertical_line' and axis != 1):
            continue
        low, high = (y0, y1) if axis == 0 else (x0, x1)
        if fixed <= low or fixed >= high:
            continue
        depth = min(6, thickness, fixed-low, high-fixed)
        # Distributed native strips bound work even for scene-wide defects.
        length = min(64, end-start)
        starts = sorted(set(np.linspace(start, end-length, min(3, math.ceil((end-start)/length)), dtype=int)))
        steps, baselines = [], []
        for along in starts:
            dn = (read(along, fixed-depth, length, 2*depth) if axis == 0
                  else read(fixed-depth, along, 2*depth, length).T)
            ok = _valid(dn, nodata)
            values = np.where(ok, dn, np.nan).astype(np.float64)
            if direction < 0:
                values = values[::-1]
            a, c = values[depth:], values[:depth]
            inside.extend(a[np.isfinite(a)])
            outside.extend(c[np.isfinite(c)])
            edge = sign * (a[0] - c[-1])
            steps.extend(edge[np.isfinite(edge)])
            for data, target in ((a, inward), (c, outward)):
                diffs = np.abs(np.diff(data, axis=1))
                target.extend(diffs[np.isfinite(diffs)])
            diffs = np.abs(np.diff(c, axis=1))
            baselines.extend(diffs[np.isfinite(diffs)])
        if not steps or not baselines:
            support.append(0.0)
        else:
            local_scale = max(1., float(np.median(baselines)))
            support.append(float(np.mean(np.asarray(steps) >= 3 * local_scale)))
    # Include interior windows so residual texture and fill are represented away from edges.
    for fy, fx in ((.25, .25), (.5, .5), (.75, .75)):
        w, h = min(32, r-x), min(32, b-y)
        dn = read(x+int((r-x-w)*fx), y+int((b-y-h)*fy), w, h)
        inside.extend(dn[_valid(dn, nodata)])
    return inside, outside, support, inward, outward


def _evaluate(read, box, kind, bounds, nodata, sign, options, dn_max):
    inside, outside, support, inward, outward = _stat_samples(read, box, kind, bounds, nodata, sign)
    limit = {'low': .8, 'standard': .65, 'high': .55}[options.sensitivity]
    if len(support) < (3 if kind == 'rectangle' else 2) or min(support) < limit or not inside or not outside:
        return None
    a, b = np.percentile(inside, (10, 50, 90)), np.percentile(outside, (10, 50, 90))
    gradient = float(np.median(outward)) if outward else 0.
    # Side neighborhoods can be internally smooth yet span a broad range of
    # DN, for example a roof in a sloping field or illuminated cloud edges.
    baseline = max(1., gradient, float((b[2]-b[0])/2))
    contrast = float(sign * (a[1]-b[1]) / baseline)
    energy_in = float(np.mean(np.square(inward))) if inward else 0.
    energy_out = float(np.mean(np.square(outward))) if outward else 0.
    var_in, var_out = float(np.var(inside)), float(np.var(outside))
    flattening = energy_in <= .2 * energy_out and var_in <= .25 * max(1., var_out)
    if contrast < options.statisticsThreshold and not (kind == 'rectangle' and flattening and contrast >= 1):
        return None
    return dict(edgeSupport=support, quantilesIn=a.tolist(), quantilesOut=b.tolist(),
                varianceIn=var_in, varianceOut=var_out, gradientEnergyIn=energy_in,
                gradientEnergyOut=energy_out, relativeContrast=contrast,
                fillFractionIn=float(np.mean((np.asarray(inside) == 0) | (np.asarray(inside) == dn_max))),
                fillFractionOut=float(np.mean((np.asarray(outside) == 0) | (np.asarray(outside) == dn_max))),
                score=round(.7*np.mean(support) + .3*min(1., contrast/(2*options.statisticsThreshold)), 4))


def presence_result(coverage, candidate=None, reason=None):
    status = 'FOUND' if candidate else 'INCONCLUSIVE' if reason or coverage < 1 else 'NOT_FOUND'
    return dict(status=status, has_suspected_blocks=None if status == 'INCONCLUSIVE' else bool(candidate),
                first_candidate=candidate, scan_coverage=coverage, early_stopped=bool(candidate and coverage < 1),
                reason=reason)


def _seeds(edges, changed):
    """Revisit the leading edge when a later tile supplies a missing side or opposite edge."""
    for axis, fixed, sign, start, end in changed:
        yield axis, fixed, sign, start, end
        if sign < 0:
            for near in range(fixed-LINE_WIDTH, fixed):
                for a, b in _near_start(edges.get((axis, near, 1), ()), start, LINE_END_TOLERANCE):
                    yield axis, near, 1, a, b
        if axis == 1:
            # Left or right side now complete. Find the top via the left corner.
            tops = range(start-CORNER_TOLERANCE, start+CORNER_TOLERANCE+1)
            for row in tops:
                # A right side exactly on a core seam belongs to the next tile.
                spans = edges.get((0, row, -sign), ())
                idx = bisect_left(spans, (fixed+1,))
                if idx and abs(spans[idx-1][1]-fixed) <= CORNER_TOLERANCE:
                    yield 0, row, -sign, *spans[idx-1]
            left, polarity = fixed, sign
        else:
            # Bottom now complete. The vertical edge at its left gives the top row.
            sides = edges.get((1, start, -sign), ())
            idx = bisect_left(sides, (fixed+CORNER_TOLERANCE+1,))
            if not idx:
                continue
            top, stop = sides[idx-1]
            if abs(stop-fixed) > CORNER_TOLERANCE:
                continue
            tops = range(top-CORNER_TOLERANCE, top+CORNER_TOLERANCE+1)
            left, polarity = start, -sign
        for row in tops:
            for a, b in _near_start(edges.get((0, row, polarity), ()), left):
                yield 0, row, polarity, a, b


def _first_candidate(edges, changed, options, bounds, read, dn, window, nodata, dn_max, checkpoint):
    left, top, right, bottom = window
    x0, y0, x1, y1 = bounds
    weak = invalid = False

    def local_read(u, v, w, h):
        nonlocal invalid
        checkpoint()
        if left <= u and top <= v and u+w <= right and v+h <= bottom:
            patch = dn[v-top:v-top+h, u-left:u-left+w]
        else:
            patch = read(u, v, w, h)
        if not _valid(patch, nodata).all():
            invalid = True
        return patch

    seen = set()
    for seed in _seeds(edges, changed):
        checkpoint()
        if seed in seen:
            continue
        seen.add(seed)
        for box, kind in _propose_edge(edges, options, bounds, *seed):
            x, y, r, b = box
            if x <= x0 or y <= y0 or r >= x1 or b >= y1:
                weak = True
                continue
            invalid = False
            evidence = _evaluate(local_read, box, kind, bounds, nodata, seed[2], options, dn_max)
            if evidence is None:
                continue
            # Opposite edges alone can describe a truncated line. Check both tips in native DN.
            if kind != 'rectangle':
                if kind == 'horizontal_line':
                    tips = [local_read(i, y, 1, b-y) for i in (x-1, r)]
                else:
                    tips = [local_read(x, j, r-x, 1) for j in (y-1, b)]
                midpoint = (evidence['quantilesIn'][1] + evidence['quantilesOut'][1]) / 2
                if any(np.median(tip) >= midpoint for tip in tips):
                    invalid = True
            if invalid or min(evidence['edgeSupport']) < .8 or evidence['score'] < .85:
                weak = True
                continue
            return dict(bbox=list(box), confidence='high', type=kind), weak
    return None, weak


def detect_steps(read, bounds, options, *, nodata=None, dtype='uint16', checkpoint=lambda: None, core=480,
                 executor=None, in_flight=4, diagnostics=None, presence=False):
    """Merge native spans incrementally. Presence scans verify changed geometry immediately."""
    x0, y0, x1, y1 = bounds
    edges = defaultdict(list)
    retained = fragments = windows = pairs = 0
    read_time = edge_time = merge_time = propose_time = verify_time = 0.
    pending = deque()

    changed = []
    uncertain = False
    any_valid = False
    covered = 0
    area = (x1-x0)*(y1-y0)
    dn_max = np.iinfo(dtype).max if np.issubdtype(np.dtype(dtype), np.integer) else np.inf
    if presence and executor is not None:
        raise ValueError('Presence scans require sequential windows')

    def merge(output):
        nonlocal retained, fragments, merge_time
        groups, raw = output
        started = perf_counter()
        fragments += raw
        for axis, sign, coords, starts, ends in groups:
            for coord, left, right in zip(coords.tolist(), starts.tolist(), ends.tolist()):
                spans = edges[axis, coord, sign]
                if spans and left <= spans[-1][1]+2:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], right))
                else:
                    spans.append((left, right))
                    retained += 1
                if presence:
                    changed.append((axis, coord, sign, *spans[-1]))
        if retained > MAX_RETAINED_SPANS:
            raise ValueError('已合并边缘索引超出内存预算，请缩小检测范围')
        merge_time += perf_counter()-started

    def drain():
        nonlocal edge_time
        checkpoint()
        started = perf_counter()
        output = pending.popleft().result()
        edge_time += perf_counter()-started
        merge(output)

    try:
        for y in range(y0, y1, core):
            for x in range(x0, x1, core):
                checkpoint()
                ownership = x, y, min(x1, x+core), min(y1, y+core)
                left, top = max(x0, x-8), max(y0, y-8)
                right, bottom = min(x1, x+core+8), min(y1, y+core+8)
                started = perf_counter()
                dn = read(left, top, right-left, bottom-top)
                read_time += perf_counter()-started
                args = dn, nodata, options, (left, top), ownership, bounds
                if executor is None:
                    started = perf_counter()
                    output = _collect_edges(*args)
                    edge_time += perf_counter()-started
                    merge(output)
                else:
                    # Caller reads remain sequential. Strip-cache views own their
                    # old backing array until the worker returns.
                    pending.append(executor.submit(_collect_edges, *args))
                    if len(pending) >= in_flight:
                        drain()
                windows += 1
                if presence:
                    checkpoint()
                    if not any_valid:
                        any_valid = bool(_valid(dn, nodata).any())
                    candidate, weak = _first_candidate(
                        edges, changed, options, bounds, read, dn, (left, top, right, bottom),
                        nodata, dn_max, checkpoint)
                    uncertain |= weak
                    changed.clear()
                    covered += (ownership[2]-x)*(ownership[3]-y)
                    if diagnostics is not None:
                        diagnostics.update(windows=windows, coverage=covered/area, readMs=round(read_time*1000),
                                           edgeMs=round(edge_time*1000), mergeMs=round(merge_time*1000))
                    if candidate:
                        return presence_result(covered/area, candidate)
                if windows % (4 if presence else 16) == 0:
                    while pending:
                        drain()
                    yield
        while pending:
            drain()
    finally:
        for future in pending:
            future.cancel()

    if presence:
        return presence_result(covered/area, reason='insufficient_evidence' if uncertain or not any_valid else None)

    regions = []
    accepted = set()
    segment_count = 0
    for (axis, fixed, sign), spans in sorted(edges.items()):
        for start, end in spans:
            segment_count += 1
            if segment_count % 1024 == 0:
                checkpoint()
                yield
            started = perf_counter()
            proposals = sorted(set(_propose_edge(edges, options, bounds, axis, fixed, sign, start, end)))
            propose_time += perf_counter()-started
            for box, kind in proposals:
                if (box, kind) in accepted:
                    continue
                checkpoint()
                pairs += 1
                started = perf_counter()
                evidence = _evaluate(read, box, kind, bounds, nodata, sign, options, dn_max)
                verify_time += perf_counter()-started
                if evidence is not None:
                    accepted.add((box, kind))
                    x, y, r, b = box
                    w, h = r-x, b-y
                    regions.append(dict(type=kind, bbox=[x, y, w, h], areaPx=w*h, centroid=[(x+r)/2, (y+b)/2],
                                        contour=[[x, y], [r, y], [r, b], [x, b]], maskEligible=False,
                                        diagnostics={**evidence, 'aspectRatio': max(w, h)/min(w, h)}))
                    if len(regions) > MAX_REGIONS:
                        raise ValueError('检测结果超出候选上限，请缩小检测范围或降低敏感度')
                if pairs % 16 == 0:
                    yield
    regions.sort(key=lambda r: (-r['diagnostics']['score'], r['bbox'], r['type']))
    if diagnostics is not None:
        diagnostics.update(windows=windows, fragments=fragments, retainedSpans=retained, verifiedPairs=pairs,
                           readMs=round(read_time*1000), edgeWaitMs=round(edge_time*1000),
                           mergeMs=round(merge_time*1000), proposalMs=round(propose_time*1000),
                           verificationMs=round(verify_time*1000))
    return [dict(region, id=f'c{index}') for index, region in enumerate(regions, 1)]


def advance(steps):
    try:
        next(steps)
    except StopIteration as end:
        return end.value
    return None


def detect(read, bounds, options, **kwargs):
    steps = detect_steps(read, bounds, options, **kwargs)
    result = advance(steps)
    while result is None:
        result = advance(steps)
    return result


def mask_window(regions, x, y, w, h):
    mask = np.zeros((h, w), dtype=np.uint8)
    for region in regions:
        rx, ry, rw, rh = region['bbox']
        left, top, right, bottom = max(x, rx), max(y, ry), min(x+w, rx+rw), min(y+h, ry+rh)
        if left < right and top < bottom:
            mask[top-y:bottom-y, left-x:right-x] = 1
    return mask
