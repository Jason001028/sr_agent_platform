"""Bounded pre-publication QC for production GF PAN repair."""
import base64
from io import BytesIO
import json
import os
from pathlib import Path
import re
from time import perf_counter

import numpy as np

from SR_code.variants import repair_sr, repair_samples as samples, repair_tuning as tune
from SR_code.variants import repair_effect_metrics as effect

VERSION = "gf-pan-quality.v1"
ADVISORY = {"contrast_mismatch", "oversharpening", "flat_noise", "residual_banding"}
TUNABLE = {"radiometric_bias", "blur_regression", "clipping", "radiometric_error"}


def journal_path(config):
    receipt = repair_sr.receipt_path(Path(config))
    return receipt.with_name(receipt.name.replace("_SRREPAIR_", "_SRQUALITY_", 1))


def save(path, record):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(record, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(str(temporary), str(path))


def classify(samples, gaps):
    findings, advisories = [], []
    for row in samples:
        for key in row["findings"]:
            advisory = key in ADVISORY
            if key == "radiometric_bias" and row.get("radiometry"):
                dn = row["radiometry"]
                advisory = abs(dn["median_bias_dn"]) <= 1.25 * dn["tolerance_dn"]
            entries = advisories if advisory else findings
            entries.append({"type": key, "severity": "low" if advisory else "high",
                            "region_id": row["region_id"], "window": row["window"]})
    verdict = "FAILED" if findings else "INCONCLUSIVE" if gaps or not samples else "PASSED"
    tunable = bool(findings) and not gaps and all(row["type"] in TUNABLE for row in findings)
    return {"verdict": verdict, "findings": findings, "advisories": advisories, "evidence_gaps": gaps,
            "repairability": "POSTPROCESS_CANDIDATE" if tunable else "NONE",
            "calibration": "adaptive_native_dn", "samples": samples}


def _preview_box(core, size):
    """Keep narrow mask fragments visible in context without enlarging the QC sample."""
    x0, y0, x1, y1 = core
    edge = min(effect.WINDOW_EDGE, max(96, x1 - x0, y1 - y0))
    w, h = min(edge, size[0]), min(edge, size[1])
    x = min(max(0, (x0 + x1 - w) // 2), size[0] - w)
    y = min(max(0, (y0 + y1 - h) // 2), size[1] - h)
    return x, y, x + w, y + h


def _thumbnails(before, after, valid):
    from PIL import Image

    lo, hi = np.percentile(before[valid], [2, 98])
    # Same native-DN mapping for both crops, including flat water.
    span = max(float(hi - lo), 64.)
    lo -= (span - (hi - lo)) / 2
    images = {}
    for role, pixels in (("pan", before), ("nosr", after)):
        mapped = np.where(valid, np.clip((pixels - lo) * (255 / span), 0, 255), 0)
        image = Image.fromarray(mapped.astype(np.uint8))
        image.thumbnail((160, 160))
        stream = BytesIO()
        image.save(stream, "PNG", optimize=True)
        images[role] = "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii")
    return images


def _assess(files, regions, size, reference, read, metrics, compensation):
    started = perf_counter()
    samples, gaps, evidence = [], [], None
    windows = 0
    for region in regions:
        points = region.get("points")
        box = region.get("bbox")
        if not box and points:
            xs, ys = zip(*points)
            box = [min(xs), min(ys), max(xs), max(ys)]
        boxes = effect._sample_boxes(box, size) if box and len(box) == 4 else []
        if not boxes or windows >= effect.MAX_WINDOWS:
            gaps.append("region_sampling_unavailable")
            continue
        region_count = len(samples)
        for core in boxes[:effect.MAX_WINDOWS - windows]:
            windows += 1
            row = effect._region_sample(core, region, files, size, reference, read, metrics)
            row["region_id"] = region.get("candidate_id")
            if region.get("mask_domain") and "coverage_gap" in row["findings"]:
                row["findings"].remove("coverage_gap")
            if region.get("mask_domain") and not row["coverage"]["covered_pixels"]:
                continue
            if not row.get("valid_pixels") or not row.get("radiometry"):
                gaps.append("missing_native_dn_reference")
            if not row.get("metrics") and not row.get("seam"):
                gaps.append("missing_spatial_evidence")
            noise = row.get("metrics", {}).get("hf_mad_dn")
            if noise and noise["delta"] > max(3., noise["before"] * .75):
                row["findings"].append("flat_noise")
            gradient = row.get("gradient_p98")
            bands = (row.get("banding") or {}).values()
            if (gradient and gradient["before"] >= max(8., 5 * ((noise or {}).get("before", 0)))
                    and gradient["after"] < .35 * gradient["before"]
                    and not any(axis["trend"] == "reduced" for axis in bands)):
                row["findings"].append("structure_loss")
            radiometry = row.get("radiometry")
            if radiometry:
                error = radiometry["median_absolute_error_dn"]
                if error["after"] > 3 * radiometry["tolerance_dn"] and error["delta"] > radiometry["tolerance_dn"]:
                    row["findings"].append("radiometric_error")
            if row["new_saturated_pixels"]:
                row["findings"].append("clipping")
            if row["new_invalid_pixels"]:
                row["findings"].append("invalid_dn")
            samples.append(row)
            blocking = bool(classify([row], [])["findings"])
            if evidence and (evidence["finding"] or not blocking):
                continue
            preview = _preview_box(core, size)
            before, valid, _ = read(files["backup"], preview)
            after, after_valid, _ = read(files["output"], preview)
            inside = np.s_[core[1]-preview[1]:core[3]-preview[1], core[0]-preview[0]:core[2]-preview[0]]
            if (valid[inside] & after_valid[inside]).any():
                evidence = {"region_id": row["region_id"], "bbox": list(preview),
                            "finding": blocking,
                            "images": _thumbnails(before, after, valid & after_valid)}
        if len(samples) == region_count:
            gaps.append("region_without_eligible_samples")
    clipped = compensation["brightness_clipped_low"] + compensation["brightness_clipped_high"]
    if clipped:
        samples.append({"region_id": None, "window": None, "findings": ["clipping"],
                        "clipped_pixels": clipped})
    result = classify(samples, list(dict.fromkeys(gaps)))
    result["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
    result["windows"] = windows
    return result, evidence


def _recommend(gdal, model, files, reference, qc, read, current, pivot):
    model_ds = repair_sr._open(gdal, model)
    pan_ds = repair_sr._open(gdal, files["backup"])
    if repair_sr._size(model_ds) != repair_sr._size(pan_ds):
        model_ds = pan_ds = None
        return {"reason": "raw_model_grid_mismatch"}
    model_band, pan_band = model_ds.GetRasterBand(1), pan_ds.GetRasterBand(1)
    nodata = tuple(v for v in (pan_band.GetNoDataValue(), model_band.GetNoDataValue()) if v is not None)
    upper = (1 << int(pan_band.GetMetadataItem("NBITS", "IMAGE_STRUCTURE") or 16)) - 1
    path, grid, _ = reference
    windows = []
    read_bytes = 0
    for row in qc["samples"][:tune.MAX_SAMPLE_WINDOWS]:
        if not row.get("window"):
            continue
        x, y, right, bottom = row["window"]
        before, valid, meta = read(files["backup"], (x-1, y-1, right+1, bottom+1))
        mask, mask_valid, _ = read(files["mask"], (x-1, y-1, right+1, bottom+1))
        left, top, end_x, end_y = meta["actual_window"]
        raw = samples.array(model_band, (left, top, end_x-left, end_y-top))
        read_bytes += raw.nbytes
        selected = valid & mask_valid & (mask > 0) & np.isfinite(raw)
        for code in nodata:
            selected &= raw != code
        pixels = np.where(selected, raw, before)
        flags = valid.astype(np.uint8) * samples.VALID
        flags[selected] |= samples.MASK | samples.SELECTED
        detail = np.zeros_like(pixels, dtype=np.float64)
        if selected.any():
            detail[selected] = samples.sharpen_detail(pixels, flags, selected)
        nx, ny, nw, nh = grid.window(left + 1, top + 1, pixels.shape[1] - 2, pixels.shape[0] - 2)
        if nw * nh < 32:
            continue
        dn, good, ref_meta = read(path, (nx, ny, nx + nw, ny + nh))
        origin = (grid.origin[0] + nx * grid.scale[0] - left - 1,
                  grid.origin[1] + ny * grid.scale[1] - top - 1)
        dn = np.where(good & (dn < ref_meta["saturation_dn"]), dn, np.nan)
        window = tune.make_window(pixels, flags, detail, dn, grid.scale, origin)
        if window is not None:
            windows.append(window)
    if len(windows) < 2:
        return {"reason": "insufficient_raw_model_samples", "logical_model_bytes": read_bytes}
    params, improved, scores = tune.optimize(
        [w for i, w in enumerate(windows) if i % 4], windows[::4], current, pivot, upper, nodata)
    return {"params": params if improved else None, "scores": scores,
            "windows": len(windows), "logical_model_bytes": read_bytes}


def assess_candidate(gdal, path, record, body, nosr, mask, model, candidate, compensation, recompose,
                     *, verification):
    """Read frozen reference windows once and consume each stage before it runs."""
    files = {"backup": body, "output": candidate, "mask": mask}
    metrics = {"io_ms": 0., "metric_ms": 0., "read_pixels": 0,
               "native_payload_bytes": 0, "gdal_logical_dn_bytes": 0}
    record["sampling"] = metrics
    record["extra_llm_calls"] = 0
    record["state"] = "qc1_started"
    record.setdefault("started_stages", []).append("qc1_started")
    save(path, record)
    stage_started = perf_counter()
    regions = record["regions"] or compensation.get("quality_mask_samples", [])
    datasets = {}
    try:
        datasets = {source: repair_sr._open(gdal, source) for source in (body, nosr, mask, candidate)}
        size = repair_sr._size(datasets[body])
        known_pair = (nosr == body.parent / "PAN_ori.tif" and body.name == "PAN.tif"
                      and bool(re.match(r"(?:JX)?GF07[A-Z0-9]*_", body.parent.name, re.IGNORECASE)))
        grid = tune.reference_grid(datasets[body], datasets[nosr], known_gf07_pair=known_pair, gdal=gdal)
        reference = nosr, grid, "existing_reference_grid"
        fixed_windows = {}

        def read(source, box):
            key = source, tuple(box)
            if key in fixed_windows:
                return fixed_windows[key]
            started = perf_counter()
            dn, valid, meta, amount = effect.read_gdal_window(datasets[source], box, gdal)
            metrics["gdal_logical_dn_bytes"] += amount
            metrics["read_pixels"] += dn.size
            metrics["io_ms"] += (perf_counter() - started) * 1000
            result = dn, valid, meta
            if source != candidate:
                fixed_windows[key] = result
            return result

        record["qc1"], record["evidence"] = _assess(files, regions, size, reference, read, metrics, compensation)
        # The tuned copy relies on the full base comparison. Join before any
        # adjustment or successful verdict, even if QC finished first.
        wait_started = perf_counter()
        verification.result()
        metrics["verification_wait_ms"] = round((perf_counter() - wait_started) * 1000, 2)
        if record["qc1"]["repairability"] == "POSTPROCESS_CANDIDATE":
            record["state"] = "auto_repair_started"
            record.setdefault("started_stages", []).append("auto_repair_started")
            record["auto_repair"] = {"outcome": "STARTED"}
            save(path, record)
            started = perf_counter()
            current = tuple(compensation[key] for key in
                            ("repair_brightness_dn", "repair_sharpness_pct", "repair_contrast_pct"))
            attempt = _recommend(gdal, model, files, reference, record["qc1"], read,
                                 current, compensation["quality_contrast_pivot"])
            record["auto_repair"] = attempt
            if attempt.get("params"):
                datasets.pop(candidate)
                candidate, compensation = recompose(attempt["params"])
                files["output"] = candidate
                attempt["recomposition_io"] = compensation.get("quality_recomposition_io")
                datasets[candidate] = repair_sr._open(gdal, candidate)
            attempt["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
            attempt["outcome"] = "UNSUPPORTED" if attempt.get("reason") else "UNRESOLVED"
            if attempt.get("params"):
                record["state"] = "qc2_started"
                record.setdefault("started_stages", []).append("qc2_started")
                save(path, record)
                stage_started = perf_counter()
                record["qc2"], record["evidence"] = _assess(
                    files, regions, size, reference, read, metrics, compensation)
                if record["evidence"]:
                    record["evidence"]["version"] = "tuned"
                if record["qc2"]["verdict"] == "PASSED":
                    attempt["outcome"] = "IMPROVED"
    except (ValueError, OSError, RuntimeError) as exc:
        record["assessment_error"] = str(exc)
        stage = record["state"]
        if stage in {"qc1_started", "qc2_started"}:
            record[stage[:3]] = {**classify([], ["reference_or_raster_unavailable"]),
                                 "elapsed_ms": round((perf_counter() - stage_started) * 1000, 2)}
        elif stage == "auto_repair_started":
            record["auto_repair"].update(outcome="BLOCKED")
    finally:
        # Windows cannot unlink or publish a TIFF while a GDAL dataset owns it.
        datasets.clear()
    verdict = (record.get("qc2") or record.get("qc1") or {}).get("verdict")
    passed = not record.get("assessment_error") and verdict == "PASSED"
    if not passed and not record.get("evidence"):
        try:
            ds = repair_sr._open(gdal, body)
            for region in regions[:3]:
                box = region.get("bbox")
                boxes = effect._sample_boxes(box, repair_sr._size(ds)) if box and len(box) == 4 else []
                if not boxes:
                    continue
                preview = _preview_box(boxes[0], repair_sr._size(ds))
                dn, valid, meta, amount = effect.read_gdal_window(ds, preview, gdal)
                metrics["gdal_logical_dn_bytes"] += amount
                if valid.any():
                    record["evidence"] = {"kind": "baseline", "region_id": region.get("candidate_id"),
                                          "bbox": meta["actual_window"], "images": _thumbnails(dn, dn, valid)}
                    break
        except (ValueError, OSError, RuntimeError):
            pass
    record["state"] = "quality_passed" if passed else "quality_rejected"
    save(path, record)
    return passed, compensation
