"""Paired repair measurements on bounded pixel windows."""
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter

import numpy as np

from backend.services import evidence_raster, fine_tune, preview_jpg, repair_auto_tune
from backend.services.tour_identity import image_identity

from SR_code.variants.repair_effect_metrics import (
    PROFILE_RADIUS, WINDOW_EDGE, MAX_WINDOWS, _measure, _sample_boxes, _region_sample, _RECOMMENDATIONS,
    read_gdal_window,
)
VERSION = "paired-dn.v3"


def _reference_grid(pan, nosr):
    p, n = (image_identity(path, pan.parent.as_posix(), role)
            for path, role in ((pan, 'pan'), (nosr, 'nosr')))
    pi, ni = (preview_jpg.probe_tiff(path) for path in (pan, nosr))
    for info in (pi, ni):
        if (info['bits'], info['sample_format'], info['spp']) != (16, 1, 1):
            raise ValueError('reference_requires_uint16')
    known_pair = repair_auto_tune.known_gf07_pair(pan, nosr)
    size = n['width'], n['height']
    rp, rn = p.get('registration'), n.get('registration')
    try:
        import osgeo.gdal  # Optional production raster runtime.
    except ImportError:
        if rp and rn and rp['crs'] == rn['crs'] and rp['orientation'] == rn['orientation']:
            x, bottom, right, y = rp['extent']
            nx, nb, nr, ny = rn['extent']
            cell = np.asarray(((right - x) / p['width'], (y - bottom) / p['height']))
            scale = np.asarray(((nr - nx) / n['width'], (ny - nb) / n['height'])) / cell
            origin = np.asarray((nx - x, y - ny)) / cell
            if (np.all((scale >= 1) & (scale <= 4)) and np.any(scale > 1)
                    and np.all(np.abs(origin) <= 2 * scale)
                    and np.all(np.abs(origin + scale * size - (p['width'], p['height'])) <= 2 * scale)):
                return repair_auto_tune.ReferenceGrid(tuple(scale), tuple(origin), size), 'geotiff_affine'
        if known_pair and (p['width'], p['height']) == (2 * size[0], 2 * size[1]) and not (rp or rn):
            for path in (pan, nosr):
                big, endian, offset = preview_jpg._parse_tiff_header(path)
                scalars, arrays = preview_jpg._read_ifd(path, big, endian, offset)
                if {33550, 33922, 34264, 34735, 50844, 42112} & (scalars.keys() | arrays.keys()):
                    raise ValueError('reference_geometry_requires_gdal')
            return repair_auto_tune.ReferenceGrid((2., 2.), (0., 0.), size), 'gf07_presc_pair'
        raise ValueError('reference_grid_unverified')
    with fine_tune.raster(pan) as pds, fine_tune.raster(nosr) as nds:
        grid = repair_auto_tune.reference_grid(pds, nds, known_gf07_pair=known_pair)
    return grid, 'existing_reference_grid'


def _read(path, box, stack, datasets, io):
    started = perf_counter()
    try:
        dn, valid, meta = evidence_raster.read_window(path, box)
    except evidence_raster.EvidenceError as exc:
        if str(exc) != 'unsupported_format':
            raise
        try:
            from osgeo import gdal
        except ImportError:
            raise exc
        if path not in datasets:
            datasets[path] = stack.enter_context(fine_tune.raster(path))
        dn, valid, meta, native_bytes = read_gdal_window(datasets[path], box, gdal)
        io['gdal_logical_dn_bytes'] += native_bytes
    else:
        io['native_payload_bytes'] += meta['read_bytes']
    io['read_pixels'] += dn.size
    io['io_ms'] += (perf_counter() - started) * 1000
    return dn, valid, meta


def _conclusion(statuses):
    if 'mixed' in statuses or ('improved' in statuses and 'regressed' in statuses):
        return 'mixed'
    if 'regressed' in statuses:
        return 'regressed'
    if 'improved' in statuses:
        return 'improved'
    return 'inconclusive'


def assess_repair_effect(item_id, job_id, binding):
    """Use the verified Job binding and a fixed budget of paired DN windows."""
    started = perf_counter()
    if str(job_id) != binding['job_id']:
        raise ValueError('effect assessment Job mismatch')
    files = {role: Path(binding[role]['path']) for role in ('backup', 'output', 'mask', 'nosr')
             if role in binding}
    signatures = {role: evidence_raster.signature(path) for role, path in files.items()}
    for role, path in files.items():
        revision = binding[role].get('revision')
        if revision and preview_jpg.source_revision(path) != revision:
            raise ValueError('effect_source_changed')
    io = {'windows': 0, 'read_pixels': 0, 'native_payload_bytes': 0, 'gdal_logical_dn_bytes': 0,
          'window_edge_limit_px': WINDOW_EDGE, 'window_count_limit': MAX_WINDOWS,
          'io_ms': 0., 'metric_ms': 0.}
    report = {'version': VERSION, 'item_id': item_id, 'job_id': str(job_id),
              'mask_sha256': binding['mask']['sha256'], 'fingerprint': binding.get('fingerprint'),
              'output_revision': binding['output'].get('revision'), 'status': 'measured',
              'regions': [], 'calibration': 'experimental_adaptive', 'sampling': io,
              'units': {'radiometry': 'DN', 'edge_width': 'PAN px', 'edge_halo': 'fraction',
                        'seam': 'DN', 'banding': 'DN'}}
    metadata_started = perf_counter()
    header = preview_jpg.probe_tiff(files['output'])
    size = header['W'], header['H']
    reference = None
    if 'nosr' in files:
        try:
            grid, source = _reference_grid(files['output'], files['nosr'])
            reference = files['nosr'], grid, source
        except (ValueError, OSError, RuntimeError, preview_jpg.PreviewError):
            pass
    report['reference'] = reference[2] if reference else 'unverified_or_unavailable'
    io['io_ms'] += (perf_counter() - metadata_started) * 1000
    with ExitStack() as stack:
        datasets = {}

        def read(path, box):
            return _read(path, box, stack, datasets, io)

        for candidate in binding['regions']:
            box = candidate.get('bbox')
            if not box and candidate.get('points'):
                xs, ys = zip(*candidate['points'])
                box = [min(xs), min(ys), max(xs), max(ys)]
            region = {'region_id': candidate['candidate_id'], 'bbox': box}
            report['regions'].append(region)
            windows = _sample_boxes(box, size) if box and len(box) == 4 else []
            measured, gaps = [], []
            if not reference:
                gaps.append('radiometry_reference_unverified')
            for core in windows[:MAX_WINDOWS - io['windows']]:
                io['windows'] += 1
                try:
                    sample = _region_sample(core, candidate, files, size, reference, read, io)
                except (ValueError, OSError, RuntimeError, preview_jpg.PreviewError) as exc:
                    gaps.append(str(exc) if isinstance(exc, evidence_raster.EvidenceError)
                                else 'native_window_unavailable')
                    continue
                measured.append(sample)
                gaps.extend(sample.get('evidence_gaps', []))
                if sample.get('evidence_gap'):
                    gaps.append(sample['evidence_gap'])
            if not measured:
                gaps.append('sampling_budget_or_unreadable_windows' if windows else 'missing_window')
            else:
                # Keep a compact representative measurement and the evidence location of every risk.
                primary = max(measured, key=lambda row: (bool(row['findings']), len(row['findings']),
                                                          row.get('valid_pixels', 0)))
                region.update({k: v for k, v in primary.items() if k not in {
                    'findings', 'regressions', 'conclusion', 'evidence_gaps', 'recommendations'}})
                region['valid_pixels'] = sum(row.get('valid_pixels', 0) for row in measured)
                for dimension in ('radiometry', 'sharpness', 'seam', 'structure', 'banding'):
                    if dimension not in region:
                        evidence = next((row[dimension] for row in measured if dimension in row), None)
                        if evidence is not None:
                            region[dimension] = evidence
            findings = list(dict.fromkeys(key for row in measured for key in row['findings']))
            regressions = list(dict.fromkeys(key for row in measured for key in row['regressions']))
            region.update(conclusion=_conclusion({row['conclusion'] for row in measured}),
                          findings=findings, regressions=regressions, evidence_gaps=list(dict.fromkeys(gaps)),
                          recommendations=[_RECOMMENDATIONS[key] for key in findings],
                          windows=[{'bbox': row['window'], 'findings': row['findings'],
                                    'conclusion': row['conclusion']} for row in measured])
            if measured:
                pixels, covered = [sum(row['coverage'][key] for row in measured)
                                   for key in ('candidate_pixels', 'covered_pixels')]
                region['coverage'] = {'candidate_pixels': pixels, 'covered_pixels': covered,
                                      'uncovered_pixels': pixels - covered,
                                      'scope': 'sampled_candidate' if len(windows) != 1 else 'candidate'}
    if any(evidence_raster.signature(path) != signatures[role] for role, path in files.items()):
        raise ValueError('effect_source_changed')
    regions = report['regions']
    counts = {status: sum(row['conclusion'] == status for row in regions)
              for status in ('improved', 'regressed', 'mixed', 'inconclusive')}
    findings = {key for row in regions for key in row['findings']}
    valid = sum(bool(row.get('valid_pixels') or row['findings']) for row in regions)
    report['summary'] = {**counts, 'conclusion': _conclusion({k for k, count in counts.items() if count}),
                         'evaluated_regions': len(regions), 'valid_regions': valid,
                         'primary_findings': [key for key in _RECOMMENDATIONS if key in findings],
                         'priority_regions': [row['region_id'] for row in regions if row['findings']][:8]}
    report['counts'] = counts
    if not valid:
        report.update(status='blocked', evidence_gap='no_measurable_region' if regions else 'missing_region_geometry')
    io['elapsed_ms'] = (perf_counter() - started) * 1000
    return report
