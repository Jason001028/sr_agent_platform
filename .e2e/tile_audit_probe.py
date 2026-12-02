"""Opt-in timing for the isolated image-open fixture."""
from collections import deque
from contextvars import ContextVar
from itertools import count
from threading import local
from time import perf_counter

import psutil
from PIL import Image

from backend.services import image_tiles
from backend.services.raster_window import SparseStrips, _gdal


def install(app):
    service = app.state.image_open.tiles
    state = local()
    history = deque(maxlen=8192)
    queued = {}
    ids = count(1)
    current_request = ContextVar("tile_audit_request", default=None)

    def measured(owner, attribute, metric, only=None):
        original = getattr(owner, attribute)

        def wrapper(*args, **kwargs):
            trace = getattr(state, "trace", None)
            if trace is None or (only and not only(*args, **kwargs)):
                return original(*args, **kwargs)
            start = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                trace[metric] = trace.get(metric, 0) + (perf_counter() - start) * 1000
                if metric == "png_encode_ms":
                    trace["png_encodes"] = trace.get("png_encodes", 0) + 1

        setattr(owner, attribute, wrapper)

    measured(service.reader, "_open_dataset", "dataset_open_ms")
    measured(service.manager, "asset_source", "asset_source_ms")
    measured(image_tiles, "raster_revision", "raster_revision_ms")
    measured(SparseStrips, "read", "sparse_read_ms")
    measured(_gdal().Band, "ReadAsArray", "rasterio_ms")
    measured(service.reader, "read_window", "window_call_ms")
    measured(service.reader, "read_area", "window_call_ms")
    measured(service, "_source_stats", "stats_ms")
    measured(image_tiles, "sample_source_stats", "stats_sample_ms")
    measured(image_tiles, "display_pixels", "stretch_ms")
    measured(Image.Image, "save", "png_encode_ms", lambda *args, **kwargs: kwargs.get("format") == "PNG")
    tile = service._tile

    def tile_timed(*args, **kwargs):
        trace = getattr(state, "trace", None)
        if trace is None:
            return tile(*args, **kwargs)
        before = trace.get("png_encodes", 0)
        result = tile(*args, **kwargs)
        trace.setdefault("cache_hit", []).append(trace.get("png_encodes", 0) == before)
        return result

    service._tile = tile_timed
    submit = service.pool.submit

    def submit_timed(fn, *args):
        batch = dispatch.get()

        def work():
            state.trace = batch
            started = perf_counter()
            batch["worker_start"] = started
            try:
                results = fn(*args)
                responses = results if isinstance(results, list) else [results]
                batch["statuses"] = [getattr(item, "status_code", None) for item in responses]
                return results
            finally:
                handles = getattr(service.reader.local, "handles", {})
                batch["dataset_cache_size"] = len(handles)
                batch["worker_ms"] = (perf_counter() - started) * 1000
                state.trace = None

        return submit(work)

    dispatch = ContextVar("tile_audit_batch")
    service.pool.submit = submit_timed
    run = service._run
    serve = service.serve
    serve_job = service._serve_job
    schedule = service._schedule

    def schedule_timed():
        request = current_request.get()
        if request is not None and "marker" not in request:
            key = request["key"]
            job = service.jobs[key]
            marker = queued.get(id(job))
            if marker is None:
                marker = queued[id(job)] = {
                    "id": next(ids), "arrived": request["arrived"], "kind": key[1],
                    "tile": key[3:6] if key[1] == "tile" else None,
                }
            request.update(marker=marker, job=job)
        schedule()

    service._schedule = schedule_timed

    async def run_timed(batch, background):
        trace = {"jobs": [queued[id(job)] for _, job in batch],
                 "active_tile_requests": sum(job.started for job in service.jobs.values())}
        token = dispatch.set(trace)
        try:
            await run(batch, background)
        finally:
            dispatch.reset(token)
            started = trace.pop("worker_start", None)
            completed = []
            for (key, job), marker in zip(batch, trace["jobs"]):
                if service.jobs.get(key) is job:
                    marker["prior_dispatches"] = marker.get("prior_dispatches", 0) + 1
                    continue
                queued.pop(id(job), None)
                marker["server_queue_ms"] = (started - marker.pop("arrived")) * 1000 if started else None
                completed.append(marker)
            if completed:
                trace["jobs"] = completed
                history.append(trace)

    async def serve_timed(request, key, **kwargs):
        record = {"key": key, "arrived": perf_counter()}
        token = current_request.set(record)
        try:
            response = await serve(request, key, **kwargs)
            if "marker" not in record:
                marker = {"id": next(ids), "kind": key[1], "tile": key[3:6]}
                record["marker"] = marker
                history.append({"jobs": [marker], "metadata_lane_ms": (perf_counter() - record["arrived"]) * 1000,
                                "statuses": [response.status_code]})
            response.headers["X-Tile-Audit-Job"] = str(record["marker"]["id"])
            return response
        finally:
            current_request.reset(token)

    async def serve_job_timed(request, key, priority):
        parent = current_request.get()
        record = {"key": key, "arrived": perf_counter()}
        token = current_request.set(record)
        try:
            return await serve_job(request, key, priority)
        finally:
            current_request.reset(token)
            if parent is not None and "marker" in record:
                parent["marker"] = record["marker"]
            job = record.get("job")
            if job and not job.started and not job.consumers:
                queued.pop(id(job), None)

    service._run = run_timed
    service.serve = serve_timed
    service._serve_job = serve_job_timed

    @app.get("/fixture/tile-audit")
    async def snapshot(after: int = 0):
        process = psutil.Process()
        with service.lock:
            png_bytes = service.tile_bytes
            png_entries = len(service.tiles)
        return {
            "pid": process.pid, "rss": process.memory_info().rss, "threads": process.num_threads(),
            "handles": process.num_handles() if hasattr(process, "num_handles") else process.num_fds(),
            "gdal": _gdal().VersionInfo("RELEASE_NAME"), "gdal_cache_used": _gdal().GetCacheUsed(),
            "png_bytes": png_bytes, "png_entries": png_entries, "jobs": len(service.jobs),
            "heavy": app.state.heavy_work.snapshot(),
            "samples": [row for row in history.copy() if any(j["id"] > after for j in row["jobs"])],
        }
