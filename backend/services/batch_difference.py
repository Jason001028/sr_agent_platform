"""Batch adapter to the SAME difference/geometry core as /api/diff/analyze.

Reads stripped TIFFs through the existing bounded reader. Only two common-grid
float arrays are retained; raw source buffers are limited by window_rows.
No viewer PNGs, full-resolution arrays, files or SR submissions here.
"""
import logging
from pathlib import Path
import time

import numpy as np

from backend.services import adaptive_polygon, image_diff, batch_contracts as contracts, preview_jpg
from backend.services.auto_mask_geometry import GeometryBudget, MAX_BATCH_REGIONS, bind_auto_mask, supplement_auto_mask
from backend.services.tour_identity import image_identity
from backend.services.spatial_identity import resource_identity

# Same relative aspect tolerance as frontend/lib/flicker.ts and tourCompare.ts.
# Production PAN/NOSR resolutions are not necessarily integer multiples.
PAN_NOSR_ASPECT_TOLERANCE = 0.01


def _check_grid_aspect(width, height, rw, rh):
    # Rounding either axis during production resampling must not reject a pair.
    cross_pan, cross_nosr = width * rh, height * rw
    deviation = abs(cross_pan - cross_nosr) / max(cross_pan, cross_nosr)
    if deviation > PAN_NOSR_ASPECT_TOLERANCE:
        raise contracts.DetectionError(
            f"PAN/NOSR 网格比例不一致：PAN {width}×{height}，NOSR {rw}×{rh}，"
            f"宽高比偏差 {deviation:.3%}，超过 {PAN_NOSR_ASPECT_TOLERANCE:.0%} 容差")


def sample_grid(path, width, height, shape, config):
    from backend.services import batch_detector as reader
    gh, gw = shape
    layout = reader._read_strip_layout(path, width, height)
    rows = min(reader._window_rows(config, width), max(1, (1 << 22) // width))
    fy = np.clip((np.arange(gh) + .5) * height / gh - .5, 0, height-1)
    fx = np.clip((np.arange(gw) + .5) * width / gw - .5, 0, width-1)
    if config.get("categorical"):
        # Scene labels must not bleed across boundaries through bilinear DN sampling.
        fy, fx = np.floor(fy + .5), np.floor(fx + .5)
    y0, x0 = np.floor(fy).astype(int), np.floor(fx).astype(int)
    y1, x1 = np.minimum(y0+1, height-1), np.minimum(x0+1, width-1)
    wx, wy = fx-x0, fy-y0
    samples = [np.empty((gh, gw), np.float32), np.empty((gh, gw), np.float32)]
    validity = [np.empty((gh, gw), bool), np.empty((gh, gw), bool)]
    start = 0
    for block in reader._iter_windows(path, layout, width, height, rows):
        if config.get("cancel_check"):
            config["cancel_check"]()
        end = start + len(block)
        for n, desired in enumerate((y0, y1)):
            indexes = np.flatnonzero((desired >= start) & (desired < end))
            if not len(indexes):
                continue
            left = block[(desired[indexes]-start)[:, None], x0].astype(np.float32)
            right = block[(desired[indexes]-start)[:, None], x1].astype(np.float32)
            lv, rv = np.isfinite(left), np.isfinite(right)
            nd = layout.get("nodata")
            if nd is not None and np.isfinite(nd):
                lv &= left != nd; rv &= right != nd
            valid = lv & (rv | (wx == 0))
            samples[n][indexes] = np.where(valid, np.nan_to_num(left)*(1-wx) + np.nan_to_num(right)*wx, 0)
            validity[n][indexes] = valid
        start = end
    if start != height:
        raise contracts.DetectionError("源 TIFF 行数与头信息不一致")
    valid = validity[0] & (validity[1] | (wy[:, None] == 0))
    result = samples[0]*(1-wy[:, None]) + samples[1]*wy[:, None]
    return np.where(valid, result, 0).astype(np.float32), valid


def validate_pair(target, reference, *, target_role="pan"):
    from backend.services import batch_detector as reader
    width, height = contracts.image_size(target)
    rw, rh = contracts.image_size(reference)
    pan, pi = reader._probe_image(target, "PAN", width, height)
    nosr, ni = reader._probe_image(reference, "NOSR", rw, rh)
    reader._check_reference_grid(pi, ni, width, height)
    if pan.parent.resolve() != nosr.parent.resolve():
        raise contracts.DetectionError("PAN/NOSR 不属于同一生产场景")
    _check_grid_aspect(width, height, rw, rh)
    identities = [image_identity(p, pan.parent.as_posix(), role) for p, role in ((pan,target_role),(nosr,"nosr"))]
    for frozen, actual in zip((target, reference), identities):
        old = frozen.get("tourIdentity") or {}
        if old and (old.get("role") != actual["role"] or old.get("sequence") != actual["sequence"]):
            raise contracts.DetectionError("冻结的 PAN/NOSR 配对身份不一致")
        if not frozen.get("revision") or actual["sourceRevision"] != frozen["revision"]:
            raise contracts.DetectionError("PAN/NOSR 缺少冻结版本或版本已变化")
        if resource_identity(Path(frozen["path"]))["image_key"]!=frozen.get("image_key"):
            raise contracts.DetectionError("PAN/NOSR 资源身份与冻结输入不一致")
    x, y = [i.get("registration") for i in identities]
    if bool(x) != bool(y):
        raise contracts.DetectionError("PAN/NOSR 配准信息不对称，需人工核对")
    if x and (x["crs"] != y["crs"] or x["orientation"] != y["orientation"]
              or not np.allclose(x["extent"], y["extent"], rtol=0, atol=1e-8)):
        raise contracts.DetectionError("PAN/NOSR 空间范围或方向不一致")
    # Existing production contract explicitly allows tagless same-sequence,
    # proportional PAN/NOSR grids; record that assumption, never invent CRS.
    return pan, nosr, (width,height), (rw,rh), bool(x)


WORKBENCH_SSIM = "workbench-ssim.v1"


def _pan_candidate(polygon, image_id):
    source = next((s for s in polygon["source_polygons"] if s["image_id"] == image_id), None)
    if (polygon["coverage_ratio"] == polygon["supersample_coverage_ratio"] == 1
            and source and source["drawable"] and source["coverage_ratio"] == 1):
        return source, None
    reason = source.get("reason") if source else "adaptive_enclosure_failed"
    return None, {"region_id": polygon["region_id"], "reason": reason or "coverage_or_degeneracy",
                  "diagnostics": polygon.get("diagnostics", [])}


def _fill_ranked(result, order, fit, bind, image_id, limit, check, budget):
    """Fill slots by detector rank, never by count of split polygon parts."""
    required = min(limit, len(order))
    accepted, failures = [], []
    covered, failed, selected = set(), {}, set()
    cursor = 0
    while True:
        if check:
            check()
        requested = []
        while cursor < len(order) and len(selected) + len(requested) < required:
            rank = order[cursor]
            cursor += 1
            if rank in covered:
                selected.add(rank)
            elif rank not in failed:
                requested.append(rank)
        if not requested and cursor:
            break
        if budget:
            budget.mark("geometry")
        auto = fit(requested)
        result["autoMask"] = auto
        bind(result)
        parts = []
        for polygon in auto["polygons"]:
            ranks = {r["raw"] for r in polygon["region_ranks"]}
            parts.append((polygon, ranks))
            _, error = _pan_candidate(polygon, image_id)
            if error:
                failure = {**error, "region_ranks": polygon["region_ranks"]}
                failures.append(failure)
                for rank in ranks:
                    failed.setdefault(rank, failure)
        # A failed partition invalidates every sibling of the same region.
        for polygon, ranks in parts:
            if not ranks.intersection(failed):
                covered.update(ranks)
                accepted.append(polygon)
        selected.update(covered.intersection(requested))
        if (len(selected) >= required or auto["truncated"] or cursor >= len(order)
                or (budget and time.monotonic() >= budget.deadline)):
            break
    missing = required - len(selected)
    rejected = [failed[r] for r in order if r in failed][:max(0, missing - auto["unprocessed_regions"])]
    pending = missing - len(rejected)
    positions = {rank: i for i, rank in enumerate(order)}
    accepted.sort(key=lambda p: min(positions[r["raw"]] for r in p["region_ranks"]))
    for index, polygon in enumerate(accepted, 1):
        polygon["rank"] = index
    auto.update(polygons=accepted, total_regions=required, processed_regions=required-missing,
                selected_raw_ranks=sorted(selected), unprocessed_regions=pending,
                strategy_skipped=result["regionAccounting"]["eligible"]-required,
                truncated=bool(pending), refill_failures=failures, rejected=rejected)
    return auto


def analyze_workbench(pan, nosr, specs, options=None, *, root=None, check=None,
                      geometry_top_k=None,
                      preview_div=preview_jpg.LEGACY_PREVIEW_DIV, max_edge=image_diff.DEFAULT_MAX_EDGE):
    """The whole-scene workbench SSIM calculation, independent of viewer zoom."""
    from backend.api import paths

    options = options or {}
    budget = options.get("_geometry_budget")
    arrays = []
    if options.get("classifySsim") is True and options.get("maxEdge") == 1024:
        max_edge = 1024
    shape = image_diff.common_grid_shape(*[
        (spec["sourceHeight"], spec["sourceWidth"]) for spec in specs
    ], max_edge=image_diff.resolve_max_edge(max_edge))
    classify = options.get("classifySsim") is True
    native_gradient = None
    if classify:
        from backend.services.ssim_defects import read_grid
        shape = tuple(min(value, *(spec[key] for spec in specs))
                      for value, key in zip(shape, ("sourceHeight", "sourceWidth")))
    for side, path, spec in zip(("a", "b"), (pan, nosr), specs):
        if check:
            check()
        if budget:
            budget.mark(f"preview_prepare_{side}")
        if preview_jpg.source_revision(path) != spec.get("sourceRevision"):
            raise contracts.DetectionError("PAN/NOSR 源版本已变化，请重新分析")
        if classify:
            dn, valid, gradient = read_grid(path, spec["sourceWidth"], spec["sourceHeight"],
                                             shape, check, native=side == "a")
            arrays.append((dn, valid))
            if side == "a":
                native_gradient = gradient
            continue
        timing = options.get("_io_timing")
        if timing is not None:
            prepared = timing.get("preview", (0.0, None))[0]
            started = time.monotonic()
            timing["preview"] = (prepared, started)
        try:
            preview = preview_jpg.ensure_preview_jpg(
                path, paths.preview_jpg_for(path, root or paths.scenes_root()),
                div=preview_div)
        finally:
            if timing is not None:
                elapsed = time.monotonic() - started
                timing["preview"] = (prepared + elapsed, None)
        if timing is not None:
            logging.getLogger(__name__).info(
                "batch_preview image=%s side=%s div=%s status=%s seconds=%.3f",
                spec["id"], side, preview_div, preview.get("status"), elapsed)
        if check:
            check()
        if budget:
            budget.mark(f"preview_decode_{side}")
        arrays.append(image_diff.load_gray_image(preview["path"], shape=shape))
    if check:
        check()
    (a, va), (b, vb) = arrays
    step = max(1, a.size // 100_000)
    # Match Viewer jointRange, including its advance to the next valid sample.
    if va.all() and vb.all():
        indices = np.arange(0, a.size, step)
    else:
        common = np.flatnonzero(va & vb)
        if not common.size:
            raise contracts.DetectionError("PAN/NOSR 没有共同有效像素")
        sampled = []
        index = 0
        while index < common.size:
            pixel = common[index]
            sampled.append(pixel)
            index = int(np.searchsorted(common, pixel + step))
        indices = sampled
    values = np.sort(np.concatenate((a.flat[indices], b.flat[indices])))
    lo, hi = (float(values[int(q * (len(values) - 1))]) for q in (.01, .99))
    if hi - lo < 1e-6:
        lo, hi = float(values[0]), float(values[-1])
    if hi - lo < 1e-6:
        lo, hi = 0., 1.

    def quantize(gray):
        return np.floor(np.clip((gray.astype(np.float64) - lo) / (hi - lo), 0, 1) * 255 + .5).astype(np.float32) / 255

    def bind(result, labels=None):
        gh, gw = shape
        for side, spec in zip(("A", "B"), specs):
            result[f"image{side}"] = {**{key: spec.get(key) for key in (
                "id", "name", "sourceWidth", "sourceHeight", "thumbWidth", "thumbHeight")},
                "gridWidth": gw, "gridHeight": gh}
        result["analysisGrid"]["mode"] = "preview"
        bind_auto_mask(result, specs, cancel_check=check, budget=budget, labels=labels)

    def select(result, order, fit, labels):
        return _fill_ranked(result, order, fit, lambda current: bind(current, labels),
                            specs[0]["id"], geometry_top_k, check, budget)

    supplement_evidence = []
    result = image_diff.analyze_arrays(
        a if classify else quantize(a), b if classify else quantize(b), valid_a=va, valid_b=vb,
        classify_ssim=classify, native_gradient=native_gradient,
        method="ssim", sensitivity=options.get("sensitivity", "standard"),
        threshold=options.get("threshold"), min_area_px=options.get("minAreaPx", 64),
        blur=options.get("blur", True), open_kernel=options.get("openKernel", 5),
        close_kernel=options.get("closeKernel", 7), ssim_window=options.get("ssimWindow", 7),
        ssim_gaussian=options.get("ssimGaussian", False),
        source="preview", auto_mask=True, auto_mask_geometry_policy=adaptive_polygon.POLICY,
        debug_morphology=options.get("debugMorphology") is True,
        tone_priority=options.get('toneWeight', False) is True, tone_grid=(a, b), cancel_check=check,
        geometry_budget=budget, geometry_selector=select if geometry_top_k else None,
        auto_mask_evidence_sink=supplement_evidence.append if not classify and options.get("supplementStrongSsim") is True else None,
        warnings=["原始 DN 面积采样，分类仅放行模糊，已禁用高亮补画。" if classify else f"整景 SSIM 使用服务端 1/{preview_div} 档预览灰度。"])
    if not geometry_top_k:
        bind(result)
    if supplement_evidence:
        if budget:
            budget.mark("strong_ssim_supplement")
        strategy = options.get("_strong_strategy")
        profiles = {}
        for name in ([strategy] if strategy else ["fine", "balanced", "efficient"]):
            supplement_auto_mask(result, *supplement_evidence[0], cancel_check=check, budget=budget,
                                 strategy=name, viewer=not strategy)
            profiles[name] = result["autoMask"]["supplemental"]
        if not strategy:
            result["autoMask"]["supplemental"] = profiles["fine"]
            result["autoMask"]["highlightProfiles"] = profiles
    for path, spec in zip((pan, nosr), specs):
        if preview_jpg.source_revision(path) != spec["sourceRevision"]:
            raise contracts.DetectionError("检测期间源影像被替换")
    if check:
        check()
    return result


def detect(target, reference, base, config):
    started = time.perf_counter()
    strategy = str(config.get("mask_draw_strategy") or "fine").strip().lower()
    if strategy not in ("fine", "balanced", "efficient"):
        raise contracts.DetectionError("mask_draw_strategy 只支持 fine、balanced、efficient")
    version_policy = None
    if config.get("method") == "smart":
        from backend.services.blur_detection import VERSION
        frozen = config.get("version", VERSION)
        if frozen not in (VERSION,"smart-compare-0.1-experimental","smart-compare-0.2-experimental"):
            raise contracts.DetectionError("不支持的冻结 LTD 版本，请重新导入清单")
        version_policy = {"requested":frozen,"executed":VERSION,"policy":"exact" if frozen==VERSION else "experimental-upgrade-human-review-required"}
    pan, nosr, (w,h), (rw,rh), registered = validate_pair(target, reference)
    workbench = config.get("version") == WORKBENCH_SSIM and config.get("method") == "ssim"
    if workbench:
        specs = [{"id": ref["image_key"], "sourceRevision": ref["revision"],
                  "sourceWidth": width, "sourceHeight": height}
                 for ref, (width, height) in zip((target, reference), ((w, h), (rw, rh)))]
        timing = config.get("_io_timing")
        if timing is None:
            timing = {}
        phases = []
        deadline = (timing.get("started_at") or time.monotonic()) + config.get("_execution_seconds", 120)

        def mark(phase):
            phases.append((phase, time.perf_counter()))
            if phase == "difference":
                # Preview generation has its own worker budget. Decoding and
                # normalization still count towards the execution deadline.
                budget.deadline = deadline + timing.get("preview", (0, None))[0]

        budget = GeometryBudget(deadline, mark=mark, response_reserve=0, batch=True)
        div = config.get("preview_div", preview_jpg.LEGACY_PREVIEW_DIV)
        edge = config.get("max_edge", image_diff.DEFAULT_MAX_EDGE)
        try:
            result = analyze_workbench(
                pan, nosr, specs, {"_io_timing": timing, "_geometry_budget": budget,
                                   "classifySsim": config.get("classify_ssim", False),
                                   "toneWeight": bool(config.get("tone_weight")),
                                   "supplementStrongSsim": True,
                                   "_strong_strategy": strategy,
                                   "minAreaPx": config.get("min_area_px", 64)},
                preview_div=div, max_edge=edge, check=config.get("cancel_check"),
                geometry_top_k=None if strategy == "fine" else 5)
        finally:
            mark("end")
            durations = [(name, round((end - begin) * 1000))
                         for (name, begin), (_, end) in zip(phases, phases[1:])]
            if timing is not None:
                timing["phases_ms"] = durations
            logging.getLogger(__name__).info(
                "batch_diff image=%s div=%s max_edge=%s phases_ms=%s",
                target["image_key"], div, edge, durations)
        gw, gh = result["imageA"]["gridWidth"], result["imageA"]["gridHeight"]
    else:
        max_edge = image_diff.resolve_max_edge(config.get("max_edge", 2048))
        if config.get("method") == "smart":
            max_edge = min(2048, max_edge)
        shape = image_diff.common_grid_shape((h,w),(rh,rw),max_edge)
        a, va = sample_grid(pan,w,h,shape,config)
        b, vb = sample_grid(nosr,rw,rh,shape,config)
        result = image_diff.analyze_arrays(a,b,valid_a=va,valid_b=vb,
            method=config.get("method","absdiff"), sensitivity=config.get("sensitivity","standard"),
            reference_side="B", smart_options=config.get("smart_options"),
            threshold=config.get("threshold"), min_area_px=config.get("min_area_px",64),
            blur=config.get("blur",True), open_kernel=config.get("open_kernel",5),
            close_kernel=config.get("close_kernel",7), ssim_window=config.get("ssim_window",7),
            ssim_gaussian=config.get("ssim_gaussian",False), source="source-grid",
            auto_mask=True, auto_mask_limit=MAX_BATCH_REGIONS, auto_mask_margin=config.get("margin","standard"),
            auto_mask_geometry_policy=adaptive_polygon.POLICY,
            tone_priority=True if config.get('method') == 'ssim' and config.get('tone_weight') else None,
            scale_a=(w/shape[1], h/shape[0]), scale_b=(rw/shape[1], rh/shape[0]))
        gh, gw = shape
        for key, ref in (("imageA",target),("imageB",reference)):
            width,height=contracts.image_size(ref)
            result[key]={"id":ref["image_key"],"sourceWidth":width,"sourceHeight":height,"gridWidth":gw,"gridHeight":gh}
        result["analysisGrid"]["mode"]="preview"  # affine grid convention; input is REAL DN, not preview JPG
        bind_auto_mask(result, ({"sourceRevision":target["revision"]},{"sourceRevision":reference["revision"]}))
    auto=result["autoMask"]
    tone = {}
    weights = None
    if config.get('tone_weight') and result.get('weightedDifferenceMap'):
        tone = {'tone_weight': True, 'tone_weight_version': 'ssim-weighted-p90.v1',
                'weightedDifferenceMap': result['weightedDifferenceMap'],
                'tone_weight_semantics': 'weighted_p90_ranking; binaryMask and mask eligibility unchanged'}
    elif config.get('tone_weight') and not workbench:
        from backend.services.repair_tone import weight_map,VERSION as TONE_VERSION
        weights=weight_map(a,b,va&vb)
        difference,_=image_diff.decode_gray_png(result['differenceMap'])
        tone={'tone_weight':True,'tone_weight_version':TONE_VERSION,
            'weightedDifferenceMap':image_diff._b64_png(np.rint(np.clip(difference*weights,0,1)*255).astype(np.uint8)),
            'tone_weight_semantics':'display_and_ranking_only; binaryMask and mask eligibility unchanged'}
    candidates=[]; rejected=list(auto.get("rejected", []))
    supplement = auto.get("supplemental", {})
    extra = supplement.get("polygons", [])
    new_regions = sum(p["new_region"] for p in extra)
    drawn = auto["polygons"] + extra
    for p in drawn:
        source, error = _pan_candidate(p, target["image_key"])
        if error:
            rejected.append(error)
            continue
        candidates.append({"candidate_id":p["region_id"],"kind":"polygon","points":source["points"],
                           "label":"difference", "rasterizer":adaptive_polygon.POLICY,
                           "rank":p.get("rank")})
        if p.get('region_ranks'):
            candidates[-1]['region_ranks'] = p['region_ranks']
        if weights is not None:
            x, y, right, bottom = p.get("analysis_partition") or p["analysis_bounds"]
            valid = va[y:bottom, x:right] & vb[y:bottom, x:right]
            candidates[-1]["score"] = float(weights[y:bottom, x:right][valid].mean()) if valid.any() else 1.
    if weights is not None:
        candidates.sort(key=lambda candidate: candidate["score"], reverse=True)
    strategy_skipped = max(0, auto.get("strategy_skipped", 0) - (len(extra) - new_regions))
    budget_skipped = []
    if strategy != "fine" and workbench:
        base["diagnostics"].append({"code": "mask_draw_strategy", "strategy": strategy,
                                    "selected": len(candidates), "skipped": strategy_skipped})
    elif strategy != "fine" and candidates:
        # Rank is the shared detector score (difference magnitude x area^0.65
        # x sensor priority). The raster mask is the union of the selected
        # polygons, so overlapping regions are merged by construction.
        limit = 5
        if candidates[0].get('region_ranks'):
            rank_key = 'weighted' if config.get('tone_weight') else 'raw'
            ranks = sorted({r[rank_key] for c in candidates for r in c['region_ranks']})
            chosen = set(ranks[:limit])
            selected_regions = len(chosen)
            ordered = sorted(candidates, key=lambda c: min(r[rank_key] for r in c['region_ranks']))
            candidates = [c for c in ordered if any(r[rank_key] in chosen for r in c['region_ranks'])]
        else:
            ordered = sorted(candidates, key=lambda c: (c.get("rank") is None, c.get("rank") or 0))
            candidates = ordered[:limit]
            selected_regions = len(candidates)
        strategy_skipped = len(ordered) - len(candidates)
        if strategy == "efficient" and selected_regions == limit:
            budget_skipped = [r for r in rejected if r["reason"] == "source_export_budget"]
            rejected = [r for r in rejected if r["reason"] != "source_export_budget"]
            strategy_skipped += len(budget_skipped)
        base["diagnostics"].append({"code": "mask_draw_strategy", "strategy": strategy,
                                    "selected": len(candidates), "skipped": strategy_skipped})
    for ref in (target,reference):
        if (preview_jpg.source_revision(Path(ref["path"])) != ref["revision"]
                or resource_identity(Path(ref["path"]))["image_key"]!=ref["image_key"]):
            raise contracts.DetectionError("检测期间源影像被替换")
    # A geometry can merge detector regions or split one region into multiple
    # masks. Count the resulting work units plus regions omitted by the budget.
    budget_omitted = auto["unprocessed_regions"]
    counts={"total":len(candidates)+len(rejected)+budget_omitted+strategy_skipped,"processed":len(candidates),
            "unprocessed":len(rejected)+budget_omitted,
            "rejected":rejected,
            "region_budget":MAX_BATCH_REGIONS,"budget_exhausted":auto["truncated"]}
    if supplement:
        counts["draw_routes"] = {"primary": len(candidates) - len(extra), "strong": len(extra),
                                 "stop_reason": supplement["stop_reason"]}
    if strategy != "fine" or workbench:
        counts["strategy_skipped"]=strategy_skipped
    if auto.get("projection_unfinished"):
        counts["projection_unfinished"] = auto["projection_unfinished"]
    if auto["total_regions"] > MAX_BATCH_REGIONS:
        counts["over_region_limit"] = auto["total_regions"] - MAX_BATCH_REGIONS
    if budget_skipped:
        counts["source_budget_skipped"] = budget_skipped
    if auto.get("refill_failures"):
        counts["refill_failures"] = auto["refill_failures"]
    if "selected_raw_ranks" in auto:
        counts["selected_raw_ranks"] = auto["selected_raw_ranks"]
    return contracts.validate_detection_result({**base,"provenance":"real","detector_name":"shared-difference",
        "detector_version":"1.1.1","candidates":candidates,"candidate_accounting":counts,
        "source_revision":target["revision"],
        "requires_geometry_review":config.get("method") == "smart" or any(p["needs_review"] for p in drawn),
        "geometry_diagnostics":[{k:p[k] for k in ("region_id","vertex_count","coverage_ratio","supersample_coverage_ratio","buffer_px","buffer_space","needs_review","diagnostics","area_ratio","holes","fallback")} for p in drawn],
        "analysis":{"source":WORKBENCH_SSIM if workbench else "real-dn-grid","size":[gw,gh],"parameters":result["parameters"],**tone,
                    **({"detected_regions":result["regionAccounting"]["eligible"] + new_regions} if workbench else {}),
                    "differenceMap":result["differenceMap"],"validityMap":result["validityMap"],
                    "grid_to_pan":auto["sources"][0]["transform"],"grid_to_nosr":auto["sources"][1]["transform"],
                    "coverage_scope":"projected_analysis_pixel_centres","downsampled":gw<w or gh<h,
                    "parameter_version":auto["parameter_version"],"registration":"geotiff" if registered else "production-proportional-grid",
                    "valid_ratio":result["coverage"]["validRatio"],"region_accounting":result["regionAccounting"],"elapsed_ms":round((time.perf_counter()-started)*1000,2),
                    **({"algorithmVersion":result["algorithmVersion"], "scoreSemantics":result["scoreSemantics"],
                        "regionDiagnostics":result["regionDiagnostics"], "maskAvailability":result["maskAvailability"],
                        "sensorProfile":result["sensorProfile"], "calibrationStatus":result["calibrationStatus"],
                        "analysisPrecision":result["analysisPrecision"], "filterReasons":result["filterReasons"],
                        "versionPolicy":version_policy,
                        "normalization":result["normalization"], "sourceIdentity":{"pan":target["image_key"], "nosr":reference["image_key"]}}
                       if config.get("method") == "smart" else {})},
        "diagnostics":[*base["diagnostics"],{"code":"candidate_accounting",**counts}]},mode=config.get("execution_mode"))
