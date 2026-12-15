"""Native paired DN and spatial measures shared by the SR adapter and API."""
from time import perf_counter

import numpy as np

from SR_code.variants import repair_tuning, repair_samples

PROFILE_RADIUS = 6
WINDOW_EDGE = 512
MAX_WINDOWS = 48


def read_gdal_window(ds, box, gdal):
    if ds.RasterCount != 1:
        raise ValueError('requires_single_band')
    x, y, right, bottom = box
    size = ds.RasterXSize, ds.RasterYSize
    x, y, right, bottom = max(0, x), max(0, y), min(size[0], right), min(size[1], bottom)
    band = ds.GetRasterBand(1)
    window = x, y, right - x, bottom - y
    if min(window[2:]) <= 0 or max(window[2:]) > WINDOW_EDGE:
        raise ValueError('window_budget')
    native = repair_samples.array(band, window)
    dn = native.astype(np.float32)
    valid = np.isfinite(dn)
    nodata = band.GetNoDataValue()
    if nodata is not None:
        valid &= dn != nodata
    if not band.GetMaskFlags() & gdal.GMF_ALL_VALID:
        valid &= repair_samples.array(band.GetMaskBand(), window) != 0
    bits = int(band.GetMetadataItem('NBITS', 'IMAGE_STRUCTURE') or native.dtype.itemsize * 8)
    meta = {'dtype': native.dtype.name, 'saturation_dn': (1 << bits) - 1,
            'actual_window': [x, y, right, bottom], 'source_size': size}
    return dn, valid, meta, native.nbytes


def _edge_shape(profile, low, high):
    contrast = high - low
    normalized = (profile - low) / contrast
    crossing = []
    for level in (0.1, 0.9):
        indices = np.flatnonzero((normalized[:-1] < level) & (normalized[1:] >= level))
        if len(indices) != 1:
            return None
        i = indices[0]
        crossing.append(i + (level - normalized[i]) / (normalized[i + 1] - normalized[i]))
    if crossing[1] <= crossing[0]:
        return None
    halo = max(0.0, -float(normalized.min()), float(normalized.max()) - 1.0)
    slopes = np.diff(normalized)
    peaks = np.flatnonzero((slopes[1:-1] >= .16) & (slopes[1:-1] >= slopes[:-2])
                           & (slopes[1:-1] > slopes[2:])) + 1
    split = any(2 <= right - left <= PROFILE_RADIUS
                and np.min(slopes[left+1:right]) < .35 * min(slopes[left], slopes[right])
                for left, right in zip(peaks, peaks[1:]))
    return crossing[1] - crossing[0], halo, split


def _paired_edges(before, after, valid, inside, scale):
    records = []
    radius = PROFILE_RADIUS
    for old, new, ok, roi in ((before, after, valid, inside),
                               (before.T, after.T, valid.T, inside.T)):
        if old.shape[1] < 2 * radius + 1:
            continue
        diff = np.abs(np.diff(old, axis=1))
        core = diff[:, radius:-radius]
        if not core.size:
            continue
        peaks = ((core > 0.07 * scale)
                 & (core >= diff[:, radius-1:-radius-1])
                 & (core > diff[:, radius+1:1-radius]))
        ys, xs = np.nonzero(peaks & roi[:, radius:-radius-1])
        stride = max(1, (len(xs) + 1023) // 1024)
        for y, x in zip(ys[::stride], xs[::stride] + radius):
            sl = slice(x - radius, x + radius + 1)
            if not ok[y, sl].all():
                continue
            pair = [im[y, sl] for im in (old, new)]
            if pair[0][-1] < pair[0][0]:
                pair = [p[::-1] for p in pair]
            plateaus = [(float(np.median(p[:2])), float(np.median(p[-2:]))) for p in pair]
            if any(high - low < 0.25 * scale for low, high in plateaus):
                continue
            if any(max(np.ptp(p[:2]), np.ptp(p[-2:])) > 0.1 * scale for p in pair):
                continue
            shapes = [_edge_shape(p, *levels) for p, levels in zip(pair, plateaus)]
            if all(shape is not None for shape in shapes):
                records.append(shapes)
    return np.asarray(records)


def _metric(values):
    before, after = (float(value) for value in values)
    return {"before": before, "after": after, "delta": after - before}


def _alignment_shift(before, after, stable, scale):
    # Compare the same support for all shifts. A translated stable texture
    # must improve over the zero-offset score before it can veto the window.
    radius = 2
    if min(before.shape) <= 2 * radius:
        return None
    shifts = [(0, 0), *[(d, 0) for d in (-2, -1, 1, 2)], *[(0, d) for d in (-2, -1, 1, 2)]]
    h, w = before.shape
    slices = {shift: np.s_[radius+shift[0]:h-radius+shift[0], radius+shift[1]:w-radius+shift[1]]
              for shift in shifts}
    support = np.logical_and.reduce([stable[sl] for sl in slices.values()])
    ys, xs = np.nonzero(support)
    stride = max(1, (len(xs) + 8191) // 8192)
    ys, xs = ys[::stride] + radius, xs[::stride] + radius
    samples = before[ys, xs]
    if samples.size < 32 or np.ptp(samples) < 0.05 * scale:
        return None
    scores = {}
    for dy, dx in shifts:
        delta = samples - after[ys + dy, xs + dx]
        scores[(dy, dx)] = float(np.mean(np.abs(delta - np.median(delta))))
    shift = min(scores, key=scores.get)
    if scores[shift] < 0.8 * scores[(0, 0)] and scores[(0, 0)] > 0.01 * scale:
        return shift
    return (0, 0)


def _flat_metrics(before, after, valid, inside, scale):
    if min(before.shape) < 3:
        return {}
    centre = valid[1:-1, 1:-1] & inside[1:-1, 1:-1]
    offsets = ((slice(1, -1), slice(None, -2)), (slice(1, -1), slice(2, None)),
               (slice(None, -2), slice(1, -1)), (slice(2, None), slice(1, -1)))
    for sl in offsets:
        centre &= valid[sl] & inside[sl]
    old_neighbours = np.stack([before[sl] for sl in offsets])
    # Coarse texture gate retains alternating stripes while rejecting edges.
    flat = centre & (np.minimum(
        np.abs(old_neighbours[0] - old_neighbours[1]),
        np.abs(old_neighbours[2] - old_neighbours[3])) <= 0.08 * scale)
    if flat.sum() < 32:
        return {}
    residuals = [im[1:-1, 1:-1] - np.mean([im[sl] for sl in offsets], axis=0)
                 for im in (before, after)]
    noise = [np.median(np.abs(r[flat] - np.median(r[flat]))) for r in residuals]
    out = {"hf_mad_dn": _metric(noise)}
    for axis, name in ((1, "row_banding_dn"), (0, "column_banding_dn")):
        flags = flat if axis == 1 else flat.T
        usable = np.flatnonzero(flags.sum(axis=1) >= 8)
        if len(usable) >= 4:
            amplitudes = []
            for r in residuals:
                lines = r if axis == 1 else r.T
                sequence = [np.median(lines[i, flags[i]]) for i in usable]
                amplitudes.append(np.percentile(sequence, 90) - np.percentile(sequence, 10))
            out[name] = {**_metric(amplitudes), "lines": int(len(usable))}
    return out


def _measure(before, after, valid, inside, region_inside):
    common = valid & region_inside
    if common.sum() < 16:
        return {"evidence_gap": "insufficient_valid_pairs"}
    low, high = np.percentile(before[common], [1, 99])
    scale = max(float(high - low), 1.0)
    shift = _alignment_shift(before, after, valid & ~inside, scale)
    if shift and shift != (0, 0):
        return {"evidence_gap": "registration_shift", "shift_yx": list(shift)}
    result = {"valid_pixels": int(common.sum()), "evidence_gaps": [], "dn_range": scale}
    if shift is None:
        result["evidence_gaps"].append("stable_texture_unavailable")
    metrics = result["metrics"] = _flat_metrics(before, after, valid, region_inside, scale)
    edges = _paired_edges(before, after, valid, region_inside, scale)
    result["matched_edges"] = len(edges)
    if len(edges) >= 3:
        widths, halos = np.median(edges[:, :, :2], axis=0).T
        metrics["edge_width_px"] = _metric(widths)
        metrics["edge_halo_fraction"] = _metric(halos)
        metrics["split_edge_fraction"] = _metric(edges[:, :, 2].mean(axis=0))
    else:
        result["evidence_gaps"].append("insufficient_matched_edges")
    gradients, seams, changes, signed_changes, runs = [], [], [], [], []
    noise = metrics.get("hf_mad_dn", {}).get("before", 0)
    threshold = max(2., 0.008 * scale, 2.5 * noise)
    for old, new, sample, mask, roi in ((before, after, valid, inside, region_inside),
                                        (before.T, after.T, valid.T, inside.T, region_inside.T)):
        old_grad, new_grad = np.diff(old, axis=1), np.diff(new, axis=1)
        readable = sample[:, :-1] & sample[:, 1:]
        internal = readable & roi[:, :-1] & roi[:, 1:]
        border = readable & (mask[:, :-1] != mask[:, 1:]) & (roi[:, :-1] | roi[:, 1:])
        gradients.append((np.abs(old_grad[internal]), np.abs(new_grad[internal])))
        old_jump, new_jump = np.abs(old_grad), np.abs(new_grad)
        seams.append((old_jump[border], new_jump[border]))
        added = new_jump - old_jump
        signed = (new_grad - old_grad) * np.where(mask[:, 1:], 1, -1)
        changes.append(added[border])
        signed_changes.append(signed[border & (added > threshold)])
        # Consecutive Mask boundary pairs along the edge, not the ROI frame.
        coordinates = np.argwhere((border & (added > threshold)).T)
        longest = 0
        if coordinates.size:
            steps = np.diff(coordinates, axis=0)
            breaks = np.flatnonzero((steps[:, 0] != 0) | (steps[:, 1] != 1)) + 1
            longest = int(np.diff(np.r_[0, breaks, len(coordinates)]).max())
        runs.append(longest)
    gradients = [np.concatenate(pair) for pair in zip(*gradients)]
    seams = [np.concatenate(pair) for pair in zip(*seams)]
    if gradients[0].size:
        result["gradient_p98"] = _metric([np.percentile(g, 98) for g in gradients])
    if seams[0].size >= 8:
        metrics["mask_boundary_jump_dn"] = _metric([np.median(v) for v in seams])
        added = np.concatenate(changes)
        signed = np.concatenate(signed_changes)
        result["seam"] = {"samples": int(added.size), "new_jump_p50_dn": float(np.median(added)),
                          "new_jump_p95_dn": float(np.percentile(added, 95)),
                          "local_step_dn": float(np.median(signed)) if signed.size else None,
                          "longest_run_px": max(runs), "tolerance_dn": threshold}
    else:
        result["evidence_gaps"].append("insufficient_mask_boundary_pairs")
    interior_shift = _alignment_shift(before, after, common, scale)
    correlation = None
    if interior_shift is not None and gradients[0].size >= 32:
        contrast = [values.astype(np.float64) - np.mean(values) for values in gradients]
        left, right = contrast
        norms = np.sqrt(np.sum(left * left) * np.sum(right * right))
        if norms > 0:
            correlation = float(np.clip(np.sum(left * right) / norms, -1, 1))
    result["structure"] = {"shift_yx": list(interior_shift) if interior_shift is not None else None,
                           "gradient_magnitude_correlation": correlation,
                           "reference": "before_pan", "truth_verified": False}
    if "split_edge_fraction" in metrics:
        result["structure"]["split_edge_fraction"] = metrics["split_edge_fraction"]
    if interior_shift is None:
        result["evidence_gaps"].append("insufficient_structure")
    return result


def _radiometry(before, after, selected, x, y, reference, read):
    path, grid, source = reference
    h, w = before.shape
    nx, ny, nw, nh = grid.window(x, y, w, h)
    if nw * nh < 32:
        return None
    dn, good, meta = read(path, (nx, ny, nx + nw, ny + nh))
    if meta['dtype'] != 'uint16':
        raise ValueError('reference_requires_uint16')
    origin = (grid.origin[0] + nx * grid.scale[0] - x, grid.origin[1] + ny * grid.scale[1] - y)
    good = good & (dn < meta['saturation_dn'])
    cells, pixels, ids, weights = repair_tuning.cell_footprints(dn.shape, grid.scale, origin, selected, good)
    if cells.sum() < 32:
        return None
    from types import SimpleNamespace
    footprint = SimpleNamespace(cells=ids, pixels=pixels, weights=weights,
                                areas=np.bincount(ids, weights=weights))
    old, new = (repair_tuning.cell_means(arr[selected], footprint) for arr in (before, after))
    return source, dn[cells], old, new


def _radiometric_metrics(ref, noise):
    source, reference, old, new = ref
    before, after = old - reference, new - reference
    bias = float(np.median(after))
    ref_range = float(np.diff(np.percentile(reference, [10, 90]))[0])
    tolerance = max(2., .008 * ref_range, 2.5 * noise)
    error = _metric([np.median(np.abs(arr)) for arr in (before, after)])
    spans = _metric([np.diff(np.percentile(arr, [10, 90]))[0] for arr in (old, new)])
    contrast = (ref_range >= 6 * tolerance and
                abs(spans['after'] - ref_range) > max(.25 * ref_range, 3 * tolerance) and
                abs(spans['after'] - ref_range) > abs(spans['before'] - ref_range) + tolerance)
    finding = ('dark_bias' if bias < -tolerance else 'bright_bias' if bias > tolerance else
               'contrast_shift' if contrast else 'radiometry_improved' if error['delta'] < -tolerance
               else 'within_local_tolerance')
    return {'source': source, 'samples': int(reference.size), 'median_bias_dn': bias,
            'mean_bias_dn': float(np.mean(after)), 'before_median_bias_dn': float(np.median(before)),
            'residual_p10_p50_p90_dn': np.percentile(after, [10, 50, 90]).tolist(),
            'median_absolute_error_dn': error,
            'mean_absolute_error_dn': _metric([np.mean(np.abs(before)), np.mean(np.abs(after))]),
            'dynamic_range_dn': spans, 'reference_range_dn': ref_range,
            'tolerance_dn': tolerance, 'interpretation': finding, 'contrast_shift': bool(contrast)}


_RECOMMENDATIONS = {
    'structure_misalignment': 'review_registration_or_sr_inference',
    'edge_duplication': 'review_registration_or_sr_inference',
    'coverage_gap': 'review_candidate_and_mask_geometry',
    'radiometric_bias': 'review_radiometric_match',
    'contrast_mismatch': 'review_radiometric_match',
    'oversharpening': 'review_sr_inference_and_noise',
    'blur_regression': 'review_sr_inference_and_input_resolution',
    'residual_banding': 'review_remaining_stripes',
}


def _interpret(result):
    findings = []
    regressions = []
    improved = False
    metrics = result.get('metrics', {})
    noise = metrics.get('hf_mad_dn', {})
    radiometry = result.get('radiometry')
    if radiometry:
        interpretation = radiometry['interpretation']
        if interpretation in ('dark_bias', 'bright_bias'):
            findings.append('radiometric_bias')
            if (abs(radiometry['median_bias_dn']) - abs(radiometry['before_median_bias_dn'])
                    > radiometry['tolerance_dn']):
                regressions.append('radiometric_bias')
        if radiometry['contrast_shift']:
            findings.append('contrast_mismatch')
            regressions.append('contrast_mismatch')
        improved |= radiometry['median_absolute_error_dn']['delta'] < -radiometry['tolerance_dn']
    width = metrics.get('edge_width_px')
    halo = metrics.get('edge_halo_fraction')
    if width and halo:
        result['sharpness'] = {'edge_width_px': width, 'edge_halo_fraction': halo,
                               'matched_edges': result['matched_edges']}
        # Sub-pixel softening is within SR model variance; require a visible
        # widening before treating it as a regression.
        width_limit = max(.4, .15 * width['before'])
        oversharp = halo['delta'] > .035 or (
            width['delta'] < -width_limit and noise.get('delta', 0) > max(2., noise.get('before', 0) * .5))
        if oversharp:
            findings.append('oversharpening')
            regressions.append('oversharpening')
        if width['delta'] > width_limit:
            findings.append('blur_regression')
            regressions.append('blur_regression')
        improved |= width['delta'] < -width_limit and not oversharp
    # Keep boundary measurements as evidence without turning them into QC findings.
    seam = result.get('seam')
    if seam and (seam['longest_run_px'] >= 8 or
                 (seam['longest_run_px'] >= 4 and seam['new_jump_p95_dn'] > seam['tolerance_dn'])):
        step = seam['local_step_dn']
        seam['interpretation'] = ('dark_seam' if step is not None and step < -seam['tolerance_dn'] else
                                  'bright_seam' if step is not None and step > seam['tolerance_dn'] else
                                  'local_gradient_change')
    elif seam:
        seam['interpretation'] = 'no_new_continuous_jump'
    shift = result.get('shift_yx') or (result.get('structure') or {}).get('shift_yx')
    if shift and shift != [0, 0]:
        findings.append('structure_misalignment')
        regressions.append('structure_misalignment')
    split = metrics.get('split_edge_fraction')
    if split and split['delta'] >= .2:
        findings.append('edge_duplication')
        regressions.append('edge_duplication')
    banding = {}
    for axis in ('row', 'column'):
        metric = metrics.get(f'{axis}_banding_dn')
        if not metric:
            continue
        floor = max(2., .006 * result['dn_range'])
        limit = max(floor, .2 * metric['before'])
        trend = ('reduced' if metric['delta'] < -limit else 'increased' if metric['delta'] > limit
                 else 'unchanged')
        banding[axis] = {**metric, 'trend': trend}
        improved |= trend == 'reduced'
        # Global high-frequency MAD includes the stripes themselves. Use it to
        # confirm directionality, not to set the threshold for a trend change.
        if metric['after'] >= max(floor, 1.25 * noise.get('after', 0)) and trend != 'reduced':
            if 'residual_banding' not in findings:
                findings.append('residual_banding')
            if trend == 'increased' and 'residual_banding' not in regressions:
                regressions.append('residual_banding')
    if banding:
        result['banding'] = banding
    coverage = result.get('coverage') or {}
    if coverage.get('uncovered_pixels', 0) > max(4, .05 * coverage.get('candidate_pixels', 0)):
        findings.append('coverage_gap')
    result['findings'] = findings
    result['regressions'] = regressions
    result['conclusion'] = ('mixed' if improved and regressions else 'regressed' if regressions else
                            'improved' if improved else 'inconclusive')
    result['recommendations'] = [_RECOMMENDATIONS[key] for key in findings]
    return result


def _sample_boxes(box, size):
    x0, y0, x1, y1 = (int(round(value)) for value in box)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(size[0], x1 + 1), min(size[1], y1 + 1)
    if x1 <= x0 or y1 <= y0:
        return []
    edge = WINDOW_EDGE - 2 * (PROFILE_RADIUS + 2)
    cols, rows = (x1 - x0 + edge - 1) // edge, (y1 - y0 + edge - 1) // edge
    indices = dict.fromkeys([0, cols - 1, (rows // 2) * cols + cols // 2,
                             (rows - 1) * cols, rows * cols - 1])
    return [(x0 + col * edge, y0 + row * edge, min(x1, x0 + (col + 1) * edge),
             min(y1, y0 + (row + 1) * edge)) for row, col in (divmod(i, cols) for i in indices)]


def _region_sample(core, candidate, files, size, reference, read, io):
    pad = PROFILE_RADIUS + 2
    x0, y0, x1, y1 = core
    box = (x0 - pad, y0 - pad, x1 + pad, y1 + pad)
    before, valid_before, meta = read(files['backup'], box)
    after, valid_after, other = read(files['output'], box)
    mask, valid_mask, mask_meta = read(files['mask'], box)
    if any(tuple(header['source_size']) != size or header['actual_window'] != meta['actual_window']
           for header in (meta, other, mask_meta)):
        raise ValueError('pan_mask_grid_mismatch')
    if meta['dtype'] != 'uint16' or other['dtype'] != 'uint16':
        raise ValueError('pan_requires_uint16')
    started = perf_counter()
    left, top = meta['actual_window'][:2]
    inside = valid_mask & (mask > 0)
    crop = np.zeros(inside.shape, dtype=bool)
    crop[y0-top:y1-top, x0-left:x1-left] = True
    if candidate.get('points'):
        from PIL import Image, ImageDraw

        polygon = Image.new('1', (crop.shape[1], crop.shape[0]))
        ImageDraw.Draw(polygon).polygon([(x-left, y-top) for x, y in candidate['points']], fill=1)
        crop &= np.asarray(polygon, dtype=bool)
    valid = (valid_before & valid_after & (before < meta['saturation_dn']) & (after < other['saturation_dn']))
    selected = inside & crop
    result = _measure(before, after, valid, inside, selected)
    pixels, covered = int(crop.sum()), int(selected.sum())
    result['coverage'] = {'candidate_pixels': pixels, 'covered_pixels': covered,
                          'uncovered_pixels': pixels - covered, 'scope': 'sampled_candidate'}
    result['window'] = list(core)
    result['new_saturated_pixels'] = int(np.count_nonzero(
        selected & valid_before & (before < meta['saturation_dn']) & (after >= other['saturation_dn'])))
    result['new_invalid_pixels'] = int(np.count_nonzero(selected & valid_before & ~valid_after))
    io['metric_ms'] += (perf_counter() - started) * 1000
    if reference and result.get('evidence_gap') != 'registration_shift':
        started = perf_counter()
        io_before = io['io_ms']
        try:
            low = _radiometry(before, after, valid & selected, left, top, reference, read)
            if low is not None:
                result['radiometry'] = _radiometric_metrics(
                    low, result.get('metrics', {}).get('hf_mad_dn', {}).get('before', 0))
            else:
                result.setdefault('evidence_gaps', []).append('insufficient_reference_cells')
        except (ValueError, OSError):
            result.setdefault('evidence_gaps', []).append('reference_window_unavailable')
        io['metric_ms'] += max(0., (perf_counter() - started) * 1000 - (io['io_ms'] - io_before))
    return _interpret(result)
