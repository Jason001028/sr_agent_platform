"""Bounded production-day discovery. Only read existing small JPEGs for screening."""
import base64
import hashlib
import re
import io
import json
import secrets
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event

from backend.agent import turn_stop
from backend import pathguard as guard
from backend.api import paths
from backend.services import scene_search as scenes

_active = {}


def stop(token):
    event = _active.get(token)
    if event is None:
        return False
    event.set()
    return True


def production_day(value):
    if value in ("today", "yesterday"):
        return datetime.now(timezone(timedelta(hours=8))).date() - timedelta(days=int(value == "yesterday"))
    return date.fromisoformat(value)


def day_directory(day, *, allow_missing=False):
    template = guard.scene_path_template().replace("\\", "/")
    suffix = "/{sat}/{mid}/{name}"
    if not template.endswith(suffix) or not all(k in template for k in ("{y}", "{m}", "{d}")):
        raise ValueError("生产检索需要年/月/日/卫星/段/景目录模板")
    folder = template[:-len(suffix)].format(y=f"{day.year:04}", m=f"{day.month:02}", d=f"{day.day:02}")
    return guard.ensure_allowed(guard.to_posix_array_path(folder), kind="any" if allow_missing else "dir")


def image_sources(source):
    folder = source.parent
    stems = [folder.name + "_thumb", source.stem + "_thumb"]
    if folder.name.endswith("_PAN"):
        stems.append("PAN_thumb")
    stems.append(folder.name)
    root = Path(os.environ["SR_SCENES_ROOT"]) if os.getenv("SR_SCENES_ROOT") else None
    files = [folder / (stem + ".jpg") for stem in dict.fromkeys(stems)]
    files.append(paths.preview_jpg_for(source, root))
    for jpg in files:
        if jpg.is_file() and not jpg.is_symlink() and 0 < jpg.stat().st_size <= 8 * 1024 * 1024:
            yield jpg


def thumbnail(source):
    return next(image_sources(source), None)


def enhance(img):
    import numpy as np
    from PIL import Image
    img.thumbnail((512, 512))
    pixels = np.asarray(img.convert("L"))
    valid = (pixels > 0) & (pixels < 255)
    if valid.sum() < pixels.size * .05:
        raise ValueError("有效灰度不足")
    lo, hi = np.percentile(pixels[valid], (2, 98))
    if hi - lo < 2:
        raise ValueError("灰度无有效层次")
    if hi - lo < 180:
        pixels = np.clip((pixels.astype("float32") - lo) * (255 / (hi - lo)), 0, 255).astype("uint8")
        if hi - lo < 40:
            try:
                import cv2
            except ImportError:
                pass
            else:
                enhanced = cv2.createCLAHE(clipLimit=1.6, tileGridSize=(8, 8)).apply(pixels)
                pixels = np.where(valid, enhanced, pixels).astype("uint8")
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def jpeg(source):
    from PIL import Image
    from backend.services.preview_cache import tmp_preview_path
    files = list(image_sources(source))
    info = [(str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in [source] + files]
    key = repr(("collection-gray-v1", info))
    cache = tmp_preview_path(key, create=False)
    try:
        return cache.read_bytes()
    except OSError:
        pass
    for path in files:
        try:
            with Image.open(path, formats=["JPEG"]) as img:
                if img.width * img.height > 8192 ** 2:
                    continue
                img.draft("L", (512, 512))
                raw = enhance(img)
            break
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            continue
    else:
        # Only use an existing reduced overview, never decode the full PAN raster.
        try:
            from osgeo import gdal
            dataset = gdal.Open(str(source), gdal.GA_ReadOnly)
            band = dataset.GetRasterBand(1)
            for i in reversed(range(band.GetOverviewCount())):
                small = band.GetOverview(i)
                if max(small.XSize, small.YSize) <= 1024:
                    import numpy as np
                    values = small.ReadAsArray()
                    levels = values[values > 0]
                    if levels.size and levels.max() > levels.min():
                        scale = 253 / float(levels.max() - levels.min())
                        raw = enhance(Image.fromarray(np.clip((values.astype(float) - levels.min()) * scale + 1, 0, 254).astype("uint8")))
                        break
            else:
                raise ValueError("无可用金字塔")
        except (ImportError, AttributeError, RuntimeError, ValueError, OSError) as exc:
            raise ValueError("没有可辨识的缩略图") from exc
    try:
        cache = tmp_preview_path(key)
        tmp = cache.with_suffix("." + secrets.token_hex(6))
        tmp.write_bytes(raw)
        tmp.replace(cache)
    except OSError:
        pass
    return raw


def candidates(folder, satellite, product, query, excluded, stop_event, stats, emit):
    visited = 0

    def children(parent):
        nonlocal visited
        entries = []
        for p in parent.iterdir():
            visited += 1
            if visited > 50000:
                raise ValueError("当日目录过大，请指定卫星缩小范围")
            if stop_event.is_set():
                break
            if not p.is_symlink() and p.is_dir() and (not hasattr(p, "is_junction") or not p.is_junction()):
                entries.append(p)
        return sorted(entries)

    emit("scanning")
    for sat in children(folder):
        if stop_event.is_set():
            return
        if satellite.upper() not in sat.name.upper():
            continue
        stats["satellites"] += 1
        stats["satellite"] = sat.name
        emit("scanning")
        for mid in children(sat):
            if stop_event.is_set():
                return
            if not mid.name.startswith(sat.name + "_") or not mid.name.endswith("_L1_" + product):
                continue
            stats["segments"] += 1
            if stats["segments"] % 25 == 0:
                emit("scanning")
            for leaf in children(mid):
                if stop_event.is_set():
                    return
                if (guard.scene_name_layers(leaf.name) != (sat.name, mid.name)
                        or query.casefold() not in leaf.name.casefold()):
                    continue
                if scenes.dir_key(leaf) in excluded:
                    stats["excluded"] += 1
                    continue
                source = scenes.input_scene_path(leaf)
                if source and not source.is_symlink() and guard.is_within(source, folder):
                    yield source


def classify(chat, batch, criterion):
    blocks = [{"type": "text", "text": "依次判断每张遥感缩略图是否符合：" + criterion +
               "。仅输出 JSON 数组，每图按顺序返回 [编号,是否符合,地物短词]。"
               '判断用 true/false/null（不确定），地物最多6字。不解释。示例：[[1,true,"农田"],[2,false,"城市"],[3,null,""]]。'}]
    for index, (_, image) in enumerate(batch, 1):
        blocks.extend([{"type": "text", "text": str(index)}, {"type": "image_url",
                       "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}}])
    raw = chat([{"role": "user", "content": blocks}])
    data = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(data, list) or len(data) != len(batch):
        raise ValueError("视觉结果数量不匹配")
    for i, item in enumerate(data, 1):
        if isinstance(item, list) and len(item) == 3 and isinstance(item[2], str):
            item = data[i-1] = dict(index=item[0], match=item[1], landcover=item[2])
        if (not isinstance(item, dict) or type(item.get("index")) is not int or item["index"] != i or "match" not in item
                or type(item["match"]) not in (bool, type(None))):
            raise ValueError("视觉结果编号或判断无效")
    return data


def feedback_sources(feedback, params, excluded, cancelled, stats):
    for row in feedback["results"]:
        if cancelled.is_set():
            break
        name = row["name"]
        day = guard.parse_scene_date(name)
        if not day or (params.get("satellite") or "").upper() not in name.split("_")[0].upper():
            continue
        product = (params.get("product") or row.get("imgType") or "PAN").upper()
        for stem, _ in guard.scene_name_products(name, product):
            if not stem.upper().endswith("_" + product):
                continue
            for path in guard.infer_scene_paths(stem, day):
                folder = guard.ensure_allowed(path)
                if scenes.dir_key(folder) in excluded:
                    stats["excluded"] += 1
                    break
                src = scenes.input_scene_path(folder)
                if src and not src.is_symlink():
                    excluded.add(scenes.dir_key(folder))
                    yield src
                    break


def _scene_key(directory):
    # Production run (field 7) can change without a new acquisition.
    fields = re.split(r"[_\s]+", directory.name.upper())
    if (len(fields) == 9 and fields[6].isdigit() and fields[-1] in ("PAN", "MSS")
            and guard.scene_name_layers(directory.name)):
        return tuple(fields[:6] + fields[7:])
    return scenes.dir_key(directory)


def collect(params, hidden, workspace, root, progress=None, chat=None, feedback=None):
    day = production_day(params["production_date"]) if feedback is None else None
    product = params.get("product", "PAN").upper()
    criterion = params.get("visual_criterion", "").strip()
    if product not in ("PAN", "MSS"):
        raise ValueError("仅支持 PAN 或 MSS")
    if criterion and (not chat or params.get("vision") == "off"):
        raise ValueError("未启用视觉分析，无法确认地物")
    target = int(params.get("limit", 5 if criterion else 20))
    budget = min(100, max(target, 50)) if criterion else target
    if not 1 <= target <= budget <= 500:
        raise ValueError("视觉筛选最多 100 景，普通检索最多 500 景")
    started = time.monotonic()
    stats = dict(day=day.isoformat() if day else feedback["date"], satellites=0, segments=0,
                 excluded=0, visual=bool(criterion), loaded=0, batches=0, fallback=False)
    excluded = set(hidden)
    seen_scenes = set()
    seen_previews = set()
    token, cancelled = secrets.token_urlsafe(22), turn_stop.current.get() or Event()
    rows, selected = [], []
    error = None

    def emit(phase, row=None):
        if progress:
            progress(dict(phase="collection", state=phase, token=token, row=row,
                          checked=len(rows), matched=len(selected), target=target, **stats))

    _active[token] = cancelled
    try:
        emit("searching")
        items = (workspace or {}).get("items") or []
        if params.get("import_cards") and items:
            stats["workspace"] = len(items)
            emit("deduplicating")
            for item in items:
                if cancelled.is_set():
                    break
                try:
                    directory = paths.scene_id_to_abs(item["scene_id"], root).parent
                    excluded.add(scenes.dir_key(directory))
                    seen_scenes.add(_scene_key(directory))
                except (OSError, guard.PathDeniedError, KeyError):
                    continue
        emit("locating")
        if feedback is not None:
            stats["feedback"] = feedback["count"]
            emit("scanning")
            sources = feedback_sources(feedback, params, excluded, cancelled, stats)
        else:
            sources = candidates(day_directory(day), params.get("satellite") or "", product,
                                 params.get("query") or "", excluded, cancelled, stats, emit)
        if params.get("random_order"):
            pool = list(sources)
            secrets.SystemRandom().shuffle(pool)
            sources = iter(pool)
        batch_size = 4 if criterion else 1
        while not cancelled.is_set() and len(rows) < budget and len(selected) < target:
            batch = []
            src = None
            while len(batch) < batch_size and len(rows) < budget and len(selected) < target:
                src = next(sources, None)
                if src is None or cancelled.is_set():
                    break
                key = _scene_key(src.parent)
                if key in seen_scenes:
                    stats["excluded"] += 1
                    continue
                sid = paths.scene_id_abs(src)
                row = dict(scene_id=sid, name=src.parent.name, state="matched",
                           thumbnail_url=f"/api/scenes/{sid}/collection-thumb" if thumbnail(src) else None)
                rows.append(row)
                if not criterion:
                    seen_scenes.add(key)
                    selected.append(row)
                    emit("matched", row.copy())
                    break
                row.update(state="loading", thumbnail_url=None)
                emit("loading_thumbnail", row.copy())
                try:
                    image = jpeg(src)
                except (OSError, ValueError, SyntaxError):
                    row.update(state="missing", thumbnail_url=None, reason="缩略图缺失或灰度不可辨识")
                    emit("missing", row.copy())
                    continue
                # Reserve within the batch too, before the model sees either copy.
                seen_scenes.add(key)
                digest = hashlib.sha256(image).digest()
                if digest in seen_previews:
                    stats["excluded"] += 1
                    row.update(state="rejected", reason="缩略图内容重复，已跳过")
                    emit("rejected", row.copy())
                    continue
                seen_previews.add(digest)
                row["thumbnail_url"] = f"/api/scenes/{sid}/collection-thumb"
                stats["loaded"] += 1
                batch.append((row, image))
            if cancelled.is_set() or (src is None and not batch):
                break
            if not batch:
                continue
            for row, _ in batch:
                row.update(state="analyzing")
                emit("analyzing", row.copy())
            if cancelled.is_set():
                break
            try:
                try:
                    stats["batches"] += 1
                    emit("classifying")
                    decisions = classify(chat, batch, criterion)
                except Exception as exc:
                    if len(batch) == 1 or not (isinstance(exc, (ValueError, TypeError)) or
                                               getattr(exc, "status_code", None) in (400, 422)):
                        raise
                    batch_size = 1
                    stats["fallback"] = True
                    emit("fallback")
                    decisions = []
                    remaining = target - len(selected)
                    for pair in batch:
                        if cancelled.is_set() or not remaining:
                            break
                        stats["batches"] += 1
                        emit("classifying")
                        decisions.append(classify(chat, [pair], criterion)[0])
                        if decisions[-1]["match"] is True:
                            remaining -= 1
            except Exception as exc:
                if not cancelled.is_set():
                    error = "视觉模型不可用或返回格式无效：" + type(exc).__name__
                break
            for index, (row, _) in enumerate(batch):
                if cancelled.is_set():
                    break
                if index >= len(decisions):
                    row.update(state="rejected", reason="已达到目标，未继续分析")
                    emit("rejected", row.copy())
                    continue
                decision = decisions[index]
                state = {True: "matched", False: "rejected", None: "uncertain"}[decision["match"]]
                label = decision.get("landcover")
                if isinstance(label, str) and 0 < len(label.strip()) <= 6:
                    row["landcover"] = label.strip()
                row.update(state=state, reason=str(decision.get("reason") or "")[:80])
                if state == "matched" and len(selected) >= target:
                    state = "rejected"
                    row.update(state=state, reason="符合条件，已满额跳过")
                if state == "matched":
                    selected.append(row)
                emit(state, row.copy())
            if src is None:
                break
    finally:
        _active.pop(token, None)
    for row in rows:
        if row["state"] in ("loading", "analyzing"):
            row.update(state="uncertain", reason=error or "已停止")
            emit("uncertain", row.copy())
    terminal = ("cancelled" if cancelled.is_set() else "failed" if error else
                "target_reached" if len(selected) >= target else
                "budget_reached" if len(rows) >= budget else "exhausted")
    stats["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    emit(terminal)
    trace = dict(**stats, state=terminal, checked=len(rows), matched=len(selected), target=target,
                 rows=rows, note=error, done=True, phase="collection")
    return dict(collection_trace=trace, scope="library" if day else "repair_visual", source="production",
                production_date=day.isoformat() if day else None,
                repair_date=feedback["date"] if feedback else None,
                count=len(selected), scanned=len(rows), results=selected, stopped=cancelled.is_set(),
                missing=sum(r["state"] == "missing" for r in rows),
                uncertain=sum(r["state"] == "uncertain" for r in rows),
                budget_reached=len(rows) >= budget and len(selected) < target, warning=error,
                import_cards=params.get("import_cards") is True, criterion=criterion,
                note="仅统计已匹配数量。卡片由在线 Viewer 追加，以界面回执为准。")
