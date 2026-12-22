"""LTD source orchestration, using existing bounded TIFF readers."""
from pathlib import Path
import time
import base64
import io

import numpy as np
from PIL import Image

from backend.services import image_diff, batch_difference, preview_jpg, scene_search
from backend.services.spatial_identity import resource_identity
from backend.services.tour_identity import image_identity
from backend.pathguard import PathDeniedError


def source_roi(raw, width, height, *, max_edge=None):
    """Strict source-pixel xywh and true rectangle intersection (no shifted ROI)."""
    if not isinstance(raw, dict) or any(type(raw.get(k)) is not int for k in ("x", "y", "w", "h")):
        raise image_diff.DiffError("ROI 必须是整数 xywh")
    x, y, w, h = (raw[k] for k in ("x", "y", "w", "h"))
    if min(w, h) < 3 or (max_edge is not None and max(w, h) > max_edge):
        raise image_diff.DiffError("原图精检 ROI 边长需为 3–2048；请缩小框选范围后重试" if max_edge else "补扫 ROI 边长至少为 3")
    right, bottom = min(width, x+w), min(height, y+h)
    left, top = max(0, x), max(0, y)
    if min(right-left, bottom-top) < 3:
        raise image_diff.DiffError("ROI 在影像范围外或过小")
    return left, top, right, bottom


def prepare_pair(body, resolve):
    specs = [body.get("image_a"), body.get("image_b")]
    if any(not isinstance(s, dict) or not s.get("sceneId") for s in specs):
        raise image_diff.DiffError("LTD原始 DN 分析需要两张可访问盘阵影像")
    paths = [Path(resolve(s["sceneId"])).resolve() for s in specs]
    if paths[0].parent != paths[1].parent or paths[0] == paths[1]:
        raise image_diff.DiffError("PAN/NOSR 必须是同一场景的不同影像")
    directory = paths[0].parent
    pan = scene_search.body_path(directory)
    if pan is None:
        # Existing RC production convention also works without a metadata XML.
        pan = directory / "PAN.tif"
    pan = pan.resolve()
    nosr_names = {p.resolve() for p in scene_search.nosr_candidates(directory, pan)}
    nosr_names.add((directory / (directory.name + "_NOSR.tif")).resolve())
    target = pan
    if pan not in paths:
        ori = scene_search.kf_ori_candidates(directory, pan)
        target = next((path for path in paths if path in ori), pan)
    if target not in paths or not any(p in nosr_names for p in paths if p != target):
        raise image_diff.DiffError("LTD仅接受经场景命名契约确认的 PAN 本体与 NOSR")
    target_role = "pan" if target == pan else "ori"
    reference_side = "B" if paths[0] == target else "A"
    refs = []
    for path, spec in zip(paths, specs):
        info = preview_jpg.probe_tiff(path)
        revision = preview_jpg.source_revision(path)
        if not spec.get("sourceRevision") or spec["sourceRevision"] != revision:
            raise image_diff.DiffError("影像修订缺失或已改变，请重新加载影像")
        role = target_role if path == target else "nosr"
        refs.append({"path": str(path), "width": info["W"], "height": info["H"],
                     "revision": revision, "image_key": resource_identity(path)["image_key"],
                     "tourIdentity": image_identity(path, directory.as_posix(), role)})
    try:
        primary, reference = refs if reference_side == "B" else refs[::-1]
        batch_difference.validate_pair(primary, reference, target_role=target_role)
    except ValueError as e:
        raise image_diff.DiffError(str(e)) from e
    return specs, paths, refs, reference_side


def assert_revisions(paths, refs):
    for path, ref in zip(paths, refs):
        if preview_jpg.source_revision(path) != ref["revision"] or resource_identity(path)["image_key"] != ref["image_key"]:
            raise image_diff.DiffError("分析期间源影像发生变化，请重新分析")


def load_scene_masks(body, resolve, refs, shape, window=None):
    supplied = {} if body.get("sceneMasks") is None else body["sceneMasks"]
    if not isinstance(supplied, dict) or set(supplied)-{"cloud","water","shadow"}:
        raise image_diff.DiffError("sceneMasks 仅支持 cloud/water/shadow 来源引用")
    masks = {}
    for name, spec in supplied.items():
        body.get("_cancel_check", lambda: None)()
        masks[name] = {"registered":False,"status":"unverified-source"}
        if not isinstance(spec, dict) or not spec.get("sceneId") or not spec.get("sourceRevision"):
            continue
        try:
            path = Path(resolve(spec["sceneId"]))
            identity = image_identity(path,path.parent.as_posix(),name)
            expected = refs[0]["tourIdentity"].get("registration")
            actual = identity.get("registration")
            if identity["sourceRevision"] != spec["sourceRevision"] or not expected or not actual:
                continue
            if actual["crs"] != expected["crs"] or not np.allclose(actual["extent"],expected["extent"],rtol=0,atol=1e-8) or actual["orientation"] != expected["orientation"]:
                continue
            width,height = identity["width"],identity["height"]
            if window:
                aw,ah=refs[0]["width"],refs[0]["height"]
                x0,y0,x1,y1=window
                rect = (int(np.floor(x0*width/aw)), int(np.floor(y0*height/ah)),
                        int(np.ceil(x1*width/aw)), int(np.ceil(y1*height/ah)))
                if max(rect[2]-rect[0], rect[3]-rect[1]) > 4096:
                    masks[name]["status"] = "unverified-window-budget"
                    continue
                a,v,_,actual_rect=image_diff.read_source_window(path,*rect,max_edge=4096)
                # Nearest categorical sample at the SAME PAN pixel centres.
                yy = (np.arange(shape[0])+.5)*(y1-y0)/shape[0]+y0
                xx = (np.arange(shape[1])+.5)*(x1-x0)/shape[1]+x0
                iy = np.clip(np.floor(yy*height/ah).astype(int)-actual_rect[1],0,a.shape[0]-1)
                ix = np.clip(np.floor(xx*width/aw).astype(int)-actual_rect[0],0,a.shape[1]-1)
                a,v = a[iy[:,None],ix[None,:]],v[iy[:,None],ix[None,:]]
            else:
                a,v=batch_difference.sample_grid(path,width,height,shape,
                    {"categorical":True,"cancel_check":body.get("_cancel_check",lambda:None)})
            if not v.all() or preview_jpg.source_revision(path) != spec["sourceRevision"]:
                masks[name]["status"]="unverified-invalid-pixels-or-revision"
                continue
            masks[name]={"registered":True,"sourceIdentity":resource_identity(path)["image_key"],"mask":a>0}
        except (OSError,ValueError,KeyError,PathDeniedError):
            masks[name]["status"]="unverified-read-failed"
        body.get("_cancel_check", lambda: None)()
    return masks


def bind_metadata(result, specs, refs, reference_side, *, windows=None, cancel_check=None, geometry_budget=None):
    g = result["analysisGrid"]
    from backend.services.auto_mask_geometry import bind_auto_mask
    bind_auto_mask(result, specs, source_windows=windows, cancel_check=cancel_check, budget=geometry_budget)
    result["sourceIdentity"] = {"referenceSide": reference_side,
        "images": [{"id": s.get("id"), "sceneId": s.get("sceneId"), "revision": r["revision"],
                    "resource": r["image_key"], "role": r["tourIdentity"]["role"]} for s, r in zip(specs, refs)],
        "registration": "geotiff" if refs[0]["tourIdentity"].get("registration") else "production-proportional-grid"}
    if result["sourceIdentity"]["registration"] == "production-proportional-grid":
        result["warnings"].append("无可靠 GeoTIFF 全幅配准证据；使用已核对同景 PAN/NOSR 的生产比例网格约定，仍需人工核对空间对齐。")
    for region in result["regions"]:
        x, y, w, h = region["bbox"]
        if windows:
            ox, oy, right, bottom = windows[0]
            sx, sy = (right-ox)/g["width"], (bottom-oy)/g["height"]
        else:
            sx, sy = g["scaleA"]
            # Grid ROI coordinates are local to the cropped output, while the
            # scale still refers to the full common grid.
            ox, oy = g["origin"][0]*sx, g["origin"][1]*sy
        region["sourceBboxA"] = [ox+x*sx, oy+y*sy, w*sx, h*sy]
        region["sourceIdentity"] = result["sourceIdentity"]
        region["maskEligible"] = bool(region.get("maskEligible", True) and windows and sx == 1 and sy == 1)
    if result.get("method") == "smart":
        for p in result.get("autoMask", {}).get("polygons", []):
            seeds = p.get("analysis_member_seeds", p.get("analysis_seeds", [p.get("analysis_seed")]))
            p["candidate_ids"] = [r["id"] for r in result["regions"] if r.get("componentSeed") in seeds]
            p["needs_review"] = True
            p["diagnostics"].append("experimental-smart-candidate-human-review-required")
    return result


def _mask(result):
    return np.asarray(Image.open(io.BytesIO(base64.b64decode(result["binaryMask"].split(",", 1)[1])))) > 0


def compare_results(results):
    masks = {name: _mask(value) for name, value in results.items() if "error" not in value}
    overlaps = []
    for a, b in (("absdiff", "ssim"), ("absdiff", "smart"), ("ssim", "smart")):
        if a not in masks or b not in masks:
            overlaps.append({"methods": [a, b], "status": "unavailable", "iou": None, "onlyA": None, "onlyB": None})
            continue
        union = int((masks[a] | masks[b]).sum())
        overlaps.append({"methods": [a, b], "iou": float((masks[a] & masks[b]).sum()/union) if union else 1.,
                         "onlyA": int((masks[a] & ~masks[b]).sum()), "onlyB": int((masks[b] & ~masks[a]).sum())})
    summary = []
    for k, v in results.items():
        if k not in masks:
            summary.append({"method": k, "status": "failed", "error": v["error"], "elapsedMs": v["elapsedMs"],
                            "regions": 0, "areaPixels": 0, "coverage": 0})
            continue
        summary.append({"method": k, "regions": v["regionAccounting"]["eligible"], "areaPixels": int(masks[k].sum()),
         "coverage": float(masks[k].sum()/max(v["coverage"]["validPixels"], 1)), "elapsedMs": v["elapsedMs"],
         "status": "completed"})
    return {"execution": "sequential-shared-input-bounded", "summary": summary, "overlaps": overlaps,
         "smartUniquePixels": int((masks["smart"] & ~masks["absdiff"] & ~masks["ssim"]).sum()) if len(masks) == 3 else None,
         "results": {k: v for k, v in results.items() if k in masks}}


def analyze_grid(body, resolve):
    started = time.perf_counter()
    from backend.services.blur_detection import config_from_dict
    try:
        config_from_dict(body.get("smartOptions"))
    except (TypeError, ValueError) as exc:
        raise image_diff.DiffError(str(exc)) from exc
    specs, paths, refs, reference_side = prepare_pair(body, resolve)
    edge = min(2048, image_diff.resolve_max_edge(body.get("maxEdge")))
    shape = image_diff.common_grid_shape((refs[0]["height"], refs[0]["width"]),
                                         (refs[1]["height"], refs[1]["width"]), edge)
    check = body.get("_cancel_check", lambda: None)
    arrays = [batch_difference.sample_grid(p, r["width"], r["height"], shape, {"cancel_check":check}) for p, r in zip(paths, refs)]
    scene_masks=load_scene_masks(body,resolve,refs,shape)
    methods = ("absdiff", "ssim", "smart") if body.get("compare") is True else (body.get("method", "smart"),)
    results = {}
    for method in methods:
        check()
        method_started = time.perf_counter()
        try:
            result = image_diff.analyze_arrays(arrays[0][0], arrays[1][0], valid_a=arrays[0][1], valid_b=arrays[1][1],
            method=method, sensitivity=body.get("sensitivity", "standard"), threshold=body.get("threshold"),
            min_area_px=body.get("minAreaPx", 64), open_kernel=body.get("openKernel", 5), close_kernel=body.get("closeKernel", 7),
            blur=body.get("blur", True), ssim_window=body.get("ssimWindow", 7), ssim_gaussian=body.get("ssimGaussian", False),
            source="source-grid", auto_mask=body.get("autoMask") is True,
            debug_morphology=body.get("debugMorphology") is True,
            auto_mask_geometry_policy=body.get("autoMaskGeometryPolicy"),
            tone_priority=body.get('toneWeight') if type(body.get('toneWeight')) is bool else None,
            cancel_check=check,
            geometry_budget=body.get('_geometry_budget'),
            smart_options=body.get("smartOptions"), reference_side=reference_side,
            scene_masks=scene_masks,
            scale_a=(refs[0]["width"]/shape[1], refs[0]["height"]/shape[0]),
            scale_b=(refs[1]["width"]/shape[1], refs[1]["height"]/shape[0]), roi=body.get("roi"))
        except Exception as exc:
            check()
            if len(methods) == 1:
                if not isinstance(exc,(ValueError,TypeError)): raise
                raise image_diff.DiffError(str(exc)) from exc
            results[method] = {"error": str(exc)[:1000], "errorClass":type(exc).__name__,"elapsedMs": round((time.perf_counter()-method_started)*1000, 2)}
            continue
        for side, spec, ref in zip(("A", "B"), specs, refs):
            result["image"+side] = {**spec, "sourceWidth": ref["width"], "sourceHeight": ref["height"],
                                   "gridWidth": shape[1], "gridHeight": shape[0]}
            result["image"+side].pop("grayPng", None)
        # Existing affine convention for a whole source grid; source remains real DN.
        result["analysisGrid"]["mode"] = "preview"
        result["operation"] = "difference-localization"
        if body.get("roi"):
            result["analysisGrid"].update(fullWidth=shape[1], fullHeight=shape[0],
                scopeX=result["analysisGrid"]["origin"][0], scopeY=result["analysisGrid"]["origin"][1])
        bind_metadata(result, specs, refs, reference_side, cancel_check=check,
                      geometry_budget=body.get('_geometry_budget'))
        results[method] = result
        check()
    assert_revisions(paths, refs)
    requested = body.get("method", "smart")
    successful = [key for key, value in results.items() if "error" not in value]
    if not successful:
        raise image_diff.DiffError("三算法均未完成：" + "; ".join(f"{k}: {v['error']}" for k,v in results.items()))
    selected = dict(results[requested if requested in successful else successful[0]])
    if len(results) > 1:
        selected["comparison"] = compare_results(results)
        selected["comparison"].update(requestedMethod=requested, status="completed" if len(successful)==3 else "partial")
    selected["totalElapsedMs"] = round((time.perf_counter()-started)*1000, 2)
    return selected


def analyze_roi(body, resolve):
    """Native DN refinement with context halo; never silently downsample a ROI."""
    from backend.services.blur_detection import config_from_dict
    specs, paths, refs, reference_side = prepare_pair(body, resolve)
    if reference_side != "B":
        raise image_diff.DiffError("原图精检请将 PAN 本体选为 A、NOSR 选为 B，确保按目标 PAN 原始尺度分析")
    body.get("_cancel_check", lambda: None)()
    try:
        cfg = config_from_dict(body.get("smartOptions"))
    except (TypeError, ValueError) as exc:
        raise image_diff.DiffError(str(exc)) from exc
    roi = body.get("roi")
    if not isinstance(roi, dict):
        raise image_diff.DiffError("原图精检需要 ROI")
    aw, ah = refs[0]["width"], refs[0]["height"]
    x0, y0, x1, y1 = source_roi(roi, aw, ah, max_edge=2048)
    opening = image_diff._odd_kernel(body.get("openKernel", 5), 3, "开运算核")
    closing = image_diff._odd_kernel(body.get("closeKernel", 7), 3, "闭运算核")
    halo = cfg.window + 2 + 2 * (opening + closing)
    context = (max(0, x0-halo), max(0, y0-halo), min(aw, x1+halo), min(ah, y1+halo))
    a, va, _, rect_a = image_diff.read_source_window(paths[0], *context, max_edge=4096)
    bw, bh = refs[1]["width"], refs[1]["height"]
    rect_b_request = (int(np.floor(context[0]*bw/aw)), int(np.floor(context[1]*bh/ah)),
                      int(np.ceil(context[2]*bw/aw)), int(np.ceil(context[3]*bh/ah)))
    b, vb, _, rect_b = image_diff.read_source_window(paths[1], *rect_b_request, max_edge=4096)
    # Pixel-centre mapping uses actual source window offsets, not blind resize.
    from scipy.ndimage import map_coordinates
    yy = (np.arange(a.shape[0])+rect_a[1]+.5)*bh/ah - .5 - rect_b[1]
    xx = (np.arange(a.shape[1])+rect_a[0]+.5)*bw/aw - .5 - rect_b[0]
    gy, gx = np.meshgrid(yy, xx, indexing="ij")
    weights = map_coordinates(vb.astype(float), [gy, gx], order=1, mode="nearest")
    b = map_coordinates(np.where(vb, b, 0), [gy, gx], order=1, mode="nearest") / np.maximum(weights, 1e-12)
    vb = weights >= 1-1e-6
    crop = {"x": x0-rect_a[0], "y": y0-rect_a[1], "w": x1-x0, "h": y1-y0}
    result = image_diff.analyze_arrays(a, b, valid_a=va, valid_b=vb, method="smart", roi=crop,
        source="source-roi", auto_mask=body.get("autoMask") is True,
        debug_morphology=body.get("debugMorphology") is True,
        auto_mask_geometry_policy=body.get("autoMaskGeometryPolicy"),
        smart_options=body.get("smartOptions"), reference_side=reference_side,
        scene_masks=load_scene_masks(body,resolve,refs,a.shape,window=rect_a),
        evidence_sink=body.get("_native_sink"),
        sensitivity=body.get("sensitivity", "standard"), threshold=body.get("threshold"),
        min_area_px=body.get("minAreaPx", 64), open_kernel=body.get("openKernel", 5), close_kernel=body.get("closeKernel", 7),
        scale_a=(1., 1.), scale_b=(bw/aw, bh/ah))
    for side, spec, ref in zip(("A", "B"), specs, refs):
        result["image"+side] = {**spec, "sourceWidth": ref["width"], "sourceHeight": ref["height"],
                               "gridWidth": x1-x0, "gridHeight": y1-y0}
        result["image"+side].pop("grayPng", None)
    result["operation"] = "difference-localization"
    result["analysisGrid"].update(mode="source", origin=[x0, y0], sourceRoi=[x0, y0, x1-x0, y1-y0],
                                   imageASource=[aw, ah], imageBSource=[bw, bh])
    windows = ((x0, y0, x1, y1), (x0*bw/aw, y0*bh/ah, x1*bw/aw, y1*bh/ah))
    bind_metadata(result, specs, refs, reference_side, windows=windows)
    result["analysisPrecision"].update(textureHalo=result["analysisPrecision"]["halo"],halo=halo,contextWindow=list(rect_a))
    body.get("_cancel_check", lambda: None)()
    assert_revisions(paths, refs)
    return result


def analyze_native_scan(body, resolve):
    """Bounded native-scale supplement, max-pooling evidence onto shared grid.

    Every tile is read with context halo through analyze_roi. At most 64 tiles
    per request; a larger scene needs an explicit smaller source ROI. The
    returned heat grid is a conservative overview and cannot be a precise mask.
    """
    started = time.perf_counter()
    from backend.services.blur_detection import config_from_dict
    try: config_from_dict(body.get("smartOptions"))
    except (TypeError,ValueError) as exc: raise image_diff.DiffError(str(exc)) from exc
    specs, paths, refs, side = prepare_pair(body, resolve)
    if side != "B":
        raise image_diff.DiffError("原始尺度补扫请将 PAN 本体选为 A、NOSR 选为 B")
    aw, ah = refs[0]["width"], refs[0]["height"]
    roi = body.get("roi") if body.get("roi") is not None else {"x":0,"y":0,"w":aw,"h":ah}
    x, y, right, bottom = source_roi(roi, aw, ah)
    w, h = right-x, bottom-y
    tile = 512
    count = int(np.ceil(w/tile)*np.ceil(h/tile))
    if min(w,h) < 3 or count > 64:
        raise image_diff.DiffError("原始尺度补扫最多 64 个 512² 块；请缩小当前视野 ROI")
    edge = min(2048,image_diff.resolve_max_edge(body.get("maxEdge")))
    scale = min(1.,edge/max(w,h))
    gh,gw = max(3,round(h*scale)),max(3,round(w*scale))
    pooled = None
    pooled_reference = np.zeros((gh,gw), np.float32)
    pooled_target = np.zeros((gh,gw), np.float32)
    pooled_masks = {name: np.zeros((gh,gw),bool) for name in ("cloud","water","shadow")}
    mask_states = {name: [] for name in pooled_masks}
    options = {**(body.get("smartOptions") or {})}
    if options.get("calibrationScale") is None:
        options["calibrationScale"] = 1.
    check = body.get("_cancel_check",lambda:None)
    for ty in range(y,y+h,tile):
        for tx in range(x,x+w,tile):
            check()
            # A final <3px sliver shares the previous tile's context/core.
            left,top = min(tx,x+w-3),min(ty,y+h-3)
            tw,th = min(tile,x+w-left),min(tile,y+h-top)
            def collect(evidence, reference, target):
                nonlocal pooled
                fields = ("score","varianceRatio","textureLoss","referenceVariance","targetVariance","informative","validity")
                if pooled is None:
                    pooled = {k:v for k,v in evidence.items() if not isinstance(v,np.ndarray) and k != "sceneMasks"}
                    pooled.update({k:np.zeros((gh,gw),dtype=evidence[k].dtype) for k in fields})
                yy = np.minimum(gh-1,((np.arange(th)+top-y+.5)*gh/h).astype(int))
                xx = np.minimum(gw-1,((np.arange(tw)+left-x+.5)*gw/w).astype(int))
                bins = np.broadcast_to(yy[:,None]*gw+xx[None,:],(th,tw)).ravel()
                valid = evidence["validity"].ravel()
                scores = evidence["score"].ravel()
                previous = pooled["score"].ravel()[bins].copy()
                previous_valid = pooled["validity"].ravel()[bins].copy()
                np.maximum.at(pooled["score"].ravel(),bins[valid],scores[valid])
                # Carry evidence, DN and validity from the SAME native pixel
                # that won the maximum. Never resample validity a second time.
                eligible = valid & ((scores>previous) | ~previous_valid) & (scores==pooled["score"].ravel()[bins])
                indexes = np.flatnonzero(eligible)
                unique, first = np.unique(bins[indexes],return_index=True)
                chosen = indexes[first]
                for key in fields:
                    if key != "score": pooled[key].ravel()[unique] = evidence[key].ravel()[chosen]
                pooled_reference.ravel()[unique] = reference.ravel()[chosen]
                pooled_target.ravel()[unique] = target.ravel()[chosen]
                for name in mask_states:
                    mask_states[name].append(evidence["maskAvailability"][name])
                    source_mask = evidence.get("sceneMasks",{}).get(name)
                    pooled_masks[name].ravel()[unique] = source_mask.ravel()[chosen] if source_mask is not None else False
            try:
                analyze_roi({**body,"roi":{"x":left,"y":top,"w":tw,"h":th},
                             "autoMask":False,"debugMorphology":False,"smartOptions":options,"_native_sink":collect},resolve)
            except image_diff.DiffError as exc:
                if "没有共同有效像素" not in str(exc): raise
                for states in mask_states.values(): states.append("unverified-no-valid-pixels")
    check()
    if pooled is None: raise image_diff.DiffError("补扫范围没有共同有效像素")
    pooled["maskAvailability"] = {name: states[0] if len(set(states))==1 else "partial-unverified" for name,states in mask_states.items()}
    pooled["sceneMasks"] = {name:mask for name,mask in pooled_masks.items() if all(s.startswith("available") for s in mask_states[name])}
    result=image_diff.analyze_arrays(pooled_target,pooled_reference,valid_a=pooled["validity"],valid_b=pooled["validity"],
        method="smart",reference_side=side,source="source-tiled",smart_options=options,smart_evidence=pooled,
        auto_mask=body.get("autoMask") is True,
        debug_morphology=body.get("debugMorphology") is True,
        auto_mask_geometry_policy=body.get("autoMaskGeometryPolicy"),min_area_px=body.get("minAreaPx",64),
        threshold=body.get("threshold"),sensitivity=body.get("sensitivity","standard"),
        open_kernel=body.get("openKernel",5),close_kernel=body.get("closeKernel",7),scale_a=(w/gw,h/gh))
    for key,spec,r in zip(("imageA","imageB"),specs,refs):
        result[key]={**spec,"sourceWidth":r["width"],"sourceHeight":r["height"],"gridWidth":gw,"gridHeight":gh}
    result["operation"]="difference-localization"
    result["analysisGrid"].update(mode="source",origin=[x,y],sourceRoi=[x,y,w,h],imageASource=[aw,ah],
                                   imageBSource=[refs[1]["width"],refs[1]["height"]])
    bind_metadata(result,specs,refs,side,windows=((x,y,x+w,y+h),
        (x*refs[1]["width"]/aw,y*refs[1]["height"]/ah,(x+w)*refs[1]["width"]/aw,(y+h)*refs[1]["height"]/ah)))
    for r in result["regions"]:
        r["maskEligible"]=False
        if options.get("frequencyReview"):
            r["diagnostics"]["frequency"] = {"status":"native-roi-review-required","experimental":True}
    result["analysisPrecision"].update(nativeRefined=False,nativeScanned=True,tiles=count,
        overviewAggregation="max",evidenceStatistics="native-max-representative-pixels; area-in-overview-grid",sourcePixelsScanned=w*h)
    result["analysisPrecision"]["validitySemantics"] = "overview-cell-has-native-valid-support"
    result["sceneMaskCoverage"] = {name:{"tiles":len(states),"availableTiles":sum(s.startswith("available") for s in states),
        "statuses":{s:states.count(s) for s in set(states)}} for name,states in mask_states.items()}
    result["analysisPrecision"]["sceneMaskStatus"] = "aggregated-all-tiles"
    result["warnings"].append("原始尺度补扫采用带 Halo 的重叠上下文和最大值概览投影；概览候选仍需原图 ROI 精检，非精确掩码。")
    result["elapsedMs"]=round((time.perf_counter()-started)*1000)
    assert_revisions(paths,refs)
    return result
