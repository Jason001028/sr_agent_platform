"""Bounded display tiles and native DN for image-open asset capabilities."""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from functools import partial
import hashlib
import io
import json
from threading import Event, Lock
from typing import Callable, Literal, Optional

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import BaseModel

from backend.pathguard import PathDeniedError
from backend.services.preview_jpg import PreviewError
from backend.services.raster_tone import Display, display_pixels, parse_display, sample_source_stats
from backend.services.raster_window import (
    MAX_OUTPUT, MAX_TILE_BATCH, RasterReadError, RasterUnavailable, RasterWindow, RasterWindowReader,
    json_nodata, raster_revision, set_block_cache,
)

TILE_SIZE = MAX_OUTPUT


class TileSettings(BaseModel):
    workers: Literal[2, 3, 4, 6, 8]
    pending: Literal[16, 32, 48]
    cache: Literal[32, 128, 256, 512]
    gdal: Literal[0, 256, 1024, 2048]


STRETCH_VERSION = "source-tone-u16-stratified-v2"
TILE_RULE = "grid-nearest-area-png-v3"
TILE_HEADERS = ["ETag", "X-SR-Tile", "X-SR-Raster-Window", "X-SR-Tile-Unavailable", "Retry-After"]
CACHE_CONTROL = "private, no-cache"
LOW_PRIORITY = 2
WINDOW_ERRORS = (RasterReadError, RuntimeError, PreviewError, OSError)
_job_disconnects: ContextVar[tuple[Event, ...]] = ContextVar("tile_job_disconnects", default=())
_job_asset: ContextVar[Optional[str]] = ContextVar("tile_job_asset", default=None)
_publish_tile = ContextVar("publish_tile", default=None)


class _TileAbandoned(Exception):
    """No client still needs this job."""

class _StatsPending(Exception):
    def __init__(self, key, source, info, ident):
        self.key, self.source, self.info, self.ident = key, source, info, ident


@dataclass
class _AuxJob:
    result: asyncio.Future
    work: Callable[[Event], object]
    priorities: dict = field(default_factory=dict)
    disconnected: Event = field(default_factory=Event)
    started: bool = False


class _AuxQueue:
    """Event-loop queue. Only admitted, running work reaches the executor."""
    def __init__(self, name, workers):
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.workers = workers
        self.jobs = {}
        self.running = set()
        self.closing = False
        self.scheduled = False

    def join(self, key, consumer, priority, work):
        job = self.jobs.get(key)
        if job is None:
            limit = 8 if priority < LOW_PRIORITY else 6
            if self.closing or len(self.jobs) >= limit:
                raise HTTPException(503, "Tile work queue is full", headers={"Retry-After": "1"})
            job = self.jobs[key] = _AuxJob(asyncio.get_running_loop().create_future(), work)
        self.promote(job, consumer, priority)
        return job

    def promote(self, job, consumer, priority):
        job.priorities[consumer] = priority
        job.disconnected.clear()
        self._schedule()

    def leave(self, key, job, consumer):
        job.priorities.pop(consumer, None)
        if job.priorities:
            return
        job.disconnected.set()
        if not job.started and self.jobs.get(key) is job:
            del self.jobs[key]
            job.result.cancel()

    def _schedule(self):
        if not self.closing and not self.scheduled:
            self.scheduled = True
            asyncio.get_running_loop().call_soon(self._dispatch)

    def _dispatch(self):
        self.scheduled = False
        while not self.closing and len(self.running) < self.workers:
            pending = ((key, job) for key, job in self.jobs.items() if not job.started)
            choice = min(pending, key=lambda pair: min(pair[1].priorities.values()), default=None)
            if choice is None:
                return
            key, job = choice
            if min(job.priorities.values()) >= LOW_PRIORITY and len(self.running) >= max(1, self.workers - 1):
                return
            job.started = True
            self.running.add(asyncio.create_task(self._run(key, job)))

    async def _run(self, key, job):
        try:
            result = await asyncio.get_running_loop().run_in_executor(self.pool, job.work, job.disconnected)
        except _TileAbandoned:
            if job.priorities and not self.closing:
                job.started = False
            else:
                del self.jobs[key]
                job.result.cancel()
        except Exception as exc:
            del self.jobs[key]
            job.result.set_exception(exc)
            job.result.exception()
        else:
            del self.jobs[key]
            job.result.set_result(result)
        finally:
            self.running.remove(asyncio.current_task())
            self._schedule()

    async def close(self):
        self.closing = True
        for key, job in list(self.jobs.items()):
            job.priorities.clear()
            self.leave(key, job, None)
        await asyncio.gather(*self.running)
        await asyncio.to_thread(self.pool.shutdown, wait=True)


def _check_interested(disconnected):
    if disconnected is not None and disconnected.is_set():
        raise _TileAbandoned()


def _check_batch_interest():
    disconnects = _job_disconnects.get()
    if disconnects and all(flag.is_set() for flag in disconnects):
        raise _TileAbandoned()


def tile_window(width, height, level, tx, ty):
    max_level = (max(width, height) - 1).bit_length()
    if not 0 <= level <= max_level or min(tx, ty) < 0:
        raise RasterReadError("Tile level or index is outside the raster")
    step = 1 << level
    span = TILE_SIZE * step
    x, y = tx * span, ty * span
    if x >= width or y >= height:
        raise RasterReadError("Tile index is outside the raster")
    w, h = min(span, width - x), min(span, height - y)
    return x, y, w, h, (w + step - 1) // step, (h + step - 1) // step


@dataclass(eq=False)
class Job:
    result: asyncio.Future
    consumers: dict = field(default_factory=dict)
    started: bool = False
    stats_wait: Optional[tuple] = None
    disconnected: Event = field(default_factory=Event)

    @property
    def priority(self):
        return min(self.consumers.values(), default=LOW_PRIORITY)


class ImageTiles:
    def __init__(self, manager, workers=2, max_pending=32, cache_bytes=32 * 1024**2):
        self.manager = manager
        self.reader = RasterWindowReader()
        # The dispatcher bounds active work. Executor threads start on demand.
        self.pool = ThreadPoolExecutor(max_workers=max(8, workers), thread_name_prefix="sr-tile")
        self.default_workers = workers
        self.gdal_mib = 0
        self.settings_lock = asyncio.Lock()
        self.statistics = _AuxQueue("sr-tile-stats", 1)
        self.metadata = _AuxQueue("sr-tile-meta", 2)
        self.workers = workers
        self.running = set()
        self.low_priority_running = 0
        self.dispatch_scheduled = False
        self.closing = False
        self.max_pending = max_pending
        self.max_stats_per_source = max(1, min(16, max_pending // 2))
        self.jobs = {}
        self.lock = Lock()
        self.tiles = OrderedDict()
        self.tile_bytes = 0
        self.cache_bytes = cache_bytes
        self.stats = OrderedDict()
        self.strip_assets = OrderedDict()
        self.raster_infos = OrderedDict()

    async def close(self):
        self.closing = True
        for job in self.jobs.values():
            if not job.started:
                job.result.cancel()
        await asyncio.gather(*self.running)
        await asyncio.gather(self.statistics.close(), self.metadata.close())
        await asyncio.to_thread(self.pool.shutdown, wait=True, cancel_futures=True)

    async def serve(self, request, key, *, priority=1):
        if self.closing:
            raise HTTPException(503, "Tile service is closing", headers={"Retry-After": "1"})
        if len(key) != 9 or key[1] != "tile":
            return await self._serve_job(request, key, priority)

        ident, _, band, level, tx, ty, display, sampling, validators = key
        with self.lock:
            known = self.raster_infos.get((ident, band))
            hot = known and (validators or self._tile_key(known[0], band, level, tx, ty, display, sampling) in self.tiles)
        validated = False
        if hot:
            fast, validated = await self._check_hot_tile(request, key, known, priority)
            if fast is not None:
                return fast
        if validators and not validated:
            meta = await self._serve_job(request, (ident, "info", band), priority)
            if meta.status_code == 499:
                return meta
            info = json.loads(meta.body)
            try:
                tile_window(info["width"], info["height"], level, tx, ty)
            except RasterReadError as exc:
                raise self._window_error(exc) from exc
            cache_key = self._tile_key(info["rasterVersion"], band, level, tx, ty, display, sampling)
            cached = self._not_modified('"' + self._tile_id(cache_key) + '"', validators)
            if cached is not None:
                return cached
        response = await self._serve_job(request, key[:8], priority)
        if response.status_code == 200 and validators:
            return self._not_modified(response.headers["ETag"], validators) or response
        return response

    async def _serve_job(self, request, key, priority):
        if self.closing:
            raise HTTPException(503, "Tile service is closing", headers={"Retry-After": "1"})
        job = self.jobs.get(key)
        if job is None:
            # Keep admission space as well as an execution slot for visible L0.
            reserve = min(self.workers, self.max_pending - 1)
            limit = self.max_pending if priority == 0 else self.max_pending - reserve
            if sum(item.stats_wait is None for item in self.jobs.values()) >= limit:
                raise HTTPException(503, "Tile queue is full", headers={"Retry-After": "1"})
            job = self.jobs[key] = Job(asyncio.get_running_loop().create_future())
        consumer = object()
        job.consumers[consumer] = priority
        if job.stats_wait:
            _, stats, _ = job.stats_wait
            self.statistics.promote(stats, job, job.priority)
        job.disconnected.clear()
        self._schedule()
        disconnect = asyncio.create_task(self._disconnect(request))
        try:
            await asyncio.wait((disconnect, job.result), return_when=asyncio.FIRST_COMPLETED)
            if disconnect.done() or job.result.cancelled():
                return Response(status_code=499)
            result = job.result.result()
            if isinstance(result, Response):
                return Response(result.body, status_code=result.status_code, headers=dict(result.headers))
            return result
        finally:
            disconnect.cancel()
            del job.consumers[consumer]
            if not job.consumers:
                job.disconnected.set()
                if not job.started and self.jobs.get(key) is job:
                    self.jobs.pop(key)
                    if job.stats_wait:
                        stats_key, stats, callback = job.stats_wait
                        stats.result.remove_done_callback(callback)
                        self.statistics.leave(stats_key, stats, job)
                    job.result.cancel()
            elif job.stats_wait:
                _, stats, _ = job.stats_wait
                self.statistics.promote(stats, job, job.priority)

    async def _check_hot_tile(self, request, key, known, priority):
        group = key[0], key[2], known[0]
        consumer = object()
        job = self.metadata.join(group, consumer, priority, partial(self._validate_hot_source, group))
        disconnect = asyncio.create_task(self._disconnect(request))
        try:
            await asyncio.wait((job.result, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if disconnect.done() or job.result.cancelled():
                return Response(status_code=499), False
            version = job.result.result()
            return (self._hot_tile(key, known, version), True) if version else (None, False)
        finally:
            disconnect.cancel()
            self.metadata.leave(group, job, consumer)

    def snapshot(self):
        return {
            "running": len(self.running),
            "queued": sum(not job.started and job.stats_wait is None for job in self.jobs.values()),
            "waiting_stats": sum(job.stats_wait is not None for job in self.jobs.values()),
            "metadata_admitted": len(self.metadata.jobs),
            "workers": self.workers,
        }

    @staticmethod
    async def _disconnect(request):
        while (await request.receive())["type"] != "http.disconnect":
            pass

    def _schedule(self):
        if not self.closing and not self.dispatch_scheduled:
            self.dispatch_scheduled = True
            asyncio.get_running_loop().call_soon(self._dispatch)

    def _dispatch(self):
        self.dispatch_scheduled = False
        while not self.closing and len(self.running) < self.workers:
            pending = [(key, job) for key, job in self.jobs.items()
                       if not job.started and job.stats_wait is None and not job.result.done()]
            ready = min(pending, key=lambda item: item[1].priority, default=None)
            if ready is None:
                return
            key, job = ready
            # Neighbour warmups and stats share one worker across viewers.
            low_priority = job.priority >= LOW_PRIORITY
            if low_priority and (self.low_priority_running or len(self.running) >= max(1, self.workers - 1)):
                return
            batch = self._batch(key, job, pending)
            for _, item in batch:
                item.started = True
            self.low_priority_running += low_priority
            self.running.add(asyncio.create_task(self._run(batch, job.priority)))

    def _batch(self, key, job, pending):
        # Join already queued horizontal L0 neighbours at the same priority.
        # Start the leading request immediately even when no neighbours are queued.
        if len(key) != 8 or key[1] != "tile" or key[3] != 0:
            return [(key, job)]
        with self.lock:
            if (key[0], key[2]) not in self.strip_assets:
                return [(key, job)]
        candidates = {}
        for other, item in pending:
            if item.priority == job.priority and other[:4] == key[:4] and other[5:8] == key[5:8]:
                candidates.setdefault(other[4], (other, item))
        batch = [(key, job)]
        left = right = key[4]
        while len(batch) < MAX_TILE_BATCH:
            if right + 1 in candidates:
                right += 1
                batch.append(candidates[right])
            elif left - 1 in candidates:
                left -= 1
                batch.append(candidates[left])
            else:
                break
        return batch

    async def _run(self, batch, priority):
        loop = asyncio.get_running_loop()

        def publish(index, result):
            key, job = batch[index]
            loop.call_soon_threadsafe(self._complete_tile, key, job, result)

        def execute():
            keys = [key for key, _ in batch]
            disconnects = tuple(job.disconnected for _, job in batch)
            token = _job_disconnects.set(disconnects)
            asset_token = _job_asset.set(keys[0][0] if len(keys[0]) >= 3 else None)
            publish_token = _publish_tile.set(publish if len(batch) > 1 else None)
            try:
                if len(keys) == 1:
                    _check_interested(disconnects[0])
                    return [self.render(*keys[0])]
                if all(flag.is_set() for flag in disconnects):
                    return [_TileAbandoned() for _ in keys]
                return self._render_tiles(keys[0][0], keys[0][2], [key[3:] for key in keys])
            finally:
                _publish_tile.reset(publish_token)
                _job_asset.reset(asset_token)
                _job_disconnects.reset(token)

        try:
            results = await loop.run_in_executor(self.pool, execute)
        except Exception as exc:
            results = [exc] * len(batch)
        for (key, job), result in zip(batch, results):
            if job.result.done():
                continue
            if isinstance(result, _StatsPending) and job.consumers and not self.closing:
                self._wait_for_stats(key, job, result)
                continue
            if isinstance(result, _TileAbandoned) and job.consumers and not self.closing:
                # A consumer for the same tile arrived after the worker stopped.
                job.started = False
                continue
            self._complete_tile(key, job, result)
        self.low_priority_running -= priority >= LOW_PRIORITY
        self.running.remove(asyncio.current_task())
        self._schedule()

    def _complete_tile(self, key, job, result):
        self.jobs.pop(key)
        if isinstance(result, (_TileAbandoned, _StatsPending)):
            job.result.cancel()
        elif isinstance(result, Exception):
            job.result.set_exception(result)
            job.result.exception()
        else:
            job.result.set_result(result)

    def _wait_for_stats(self, key, job, pending):
        job.started = False
        with self.lock:
            if pending.key in self.stats:
                return
        # Parked jobs have their own budget. Share a source's allowance across bands.
        waiting = [item.stats_wait[0][0] for item in self.jobs.values() if item.stats_wait]
        if len(waiting) >= self.max_pending or waiting.count(pending.key[0]) >= self.max_stats_per_source:
            self._complete_tile(key, job, HTTPException(503, "Tile statistics wait queue is full",
                                                        headers={"Retry-After": "1"}))
            return
        try:
            work = partial(self._compute_stats, pending.key, pending.source, pending.info, pending.ident)
            stats = self.statistics.join(pending.key, job, job.priority, work)
        except HTTPException as exc:
            self.jobs.pop(key)
            job.result.set_exception(exc)
            job.result.exception()
            return
        callback = partial(self._stats_ready, key, job)
        job.stats_wait = pending.key, stats, callback
        stats.result.add_done_callback(callback)

    def _stats_ready(self, key, job, future):
        if self.closing or self.jobs.get(key) is not job:
            return
        job.stats_wait = None
        error = future.exception()
        if error is not None:
            self.jobs.pop(key)
            if isinstance(error, RasterUnavailable):
                error = HTTPException(503, str(error), headers={"X-SR-Tile-Unavailable": "gdal"})
            elif isinstance(error, PathDeniedError):
                error = HTTPException(403, "Source TIFF is outside the preview scope or unavailable")
            elif isinstance(error, WINDOW_ERRORS):
                error = self._window_error(error)
            job.result.set_exception(error)
            job.result.exception()
        self._schedule()

    def _source_stats(self, source, revision, band, info):
        key = revision, band, STRETCH_VERSION
        with self.lock:
            if key in self.stats:
                self.stats.move_to_end(key)
                return self.stats[key]
        ident = _job_asset.get()
        if ident is not None:
            raise _StatsPending(key, source, info, ident)
        return self._compute_stats(key, source, info, None, None)

    def _compute_stats(self, key, source, info, ident, disconnected):
        revision, band, _ = key
        if ident is None:
            result = sample_source_stats(self.reader, source, revision, band, info)
        else:
            checkpoint = partial(_check_interested, disconnected)
            with self.manager.protecting(ident):
                try:
                    checkpoint()
                    _, current, version = self.manager.asset_source(ident)
                    if current != source or raster_revision(current, version, checkpoint=checkpoint) != revision:
                        raise HTTPException(409, "Source changed before statistics read")
                    result = sample_source_stats(self.reader, source, revision, band, info, checkpoint=checkpoint)
                    if raster_revision(source, checkpoint=checkpoint) != revision:
                        raise HTTPException(409, "Source changed during statistics read")
                finally:
                    self.reader.release(source)
        with self.lock:
            self.stats[key] = result
            if len(self.stats) > 32:
                self.stats.popitem(last=False)
        return result

    @staticmethod
    def _tile_key(revision, band, level, tx, ty, display, sampling):
        return revision, band, TILE_RULE, STRETCH_VERSION, display.key, sampling, level, tx, ty

    @staticmethod
    def _tile_id(key):
        return hashlib.sha256(repr(key).encode()).hexdigest()

    def _validate_hot_source(self, group, disconnected):
        ident, _, revision = group
        checkpoint = partial(_check_interested, disconnected)
        checkpoint()
        with self.manager.protecting(ident):
            try:
                _, source, version = self.manager.asset_source(ident)
                return version if raster_revision(source, version, checkpoint=checkpoint) == revision else None
            except (PathDeniedError, *WINDOW_ERRORS):
                return None

    def _hot_tile(self, key, known, version):
        _, _, band, level, tx, ty, display, sampling, validators = key
        revision, info = known
        try:
            tile_window(info.width, info.height, level, tx, ty)
        except RasterReadError as exc:
            raise self._window_error(exc) from exc
        cache_key = self._tile_key(revision, band, level, tx, ty, display, sampling)
        etag = '"' + self._tile_id(cache_key) + '"'
        cached = self._not_modified(etag, validators)
        if cached is not None:
            return cached
        with self.lock:
            value = self.tiles.get(cache_key)
            if value is None:
                return None
            self.tiles.move_to_end(cache_key)
        return self._png_response(*value, version, revision)

    @staticmethod
    def _not_modified(etag, validators):
        if etag in validators or "*" in validators:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": CACHE_CONTROL})

    @staticmethod
    def _png_response(data, headers, version, revision):
        headers = dict(headers, sourceVersion=version, rasterVersion=revision)
        return Response(data, media_type="image/png", headers={
            "X-SR-Tile": json.dumps(headers, separators=(",", ":")),
            "ETag": '"' + headers["id"] + '"',
            "Cache-Control": CACHE_CONTROL,
        })

    def _tile(self, source, revision, band, info, level, tx, ty, display=Display(), sampling="nearest",
              *, result=None, disconnected=None):
        _check_interested(disconnected)
        window = tile_window(info.width, info.height, level, tx, ty)
        area = sampling == "area" and level in (1, 2) and not info.categorical and display.mode != "binary"
        key = self._tile_key(revision, band, level, tx, ty, display, sampling)
        with self.lock:
            if key in self.tiles:
                self.tiles.move_to_end(key)
                return self.tiles[key]
        stats = None if display.mode in ("window", "binary") else self._source_stats(source, revision, band, info)
        _check_interested(disconnected)
        if result is None:
            checkpoint = partial(_check_interested, disconnected) if disconnected is not None else None
            if area:
                result = self.reader.read_area(source, *window, step=1 << level, band=band, revision=revision,
                                               info=info, checkpoint=checkpoint)
            else:
                result = self.reader.read_window(source, *window, band=band, revision=revision,
                                                 grid_step=1 << level, checkpoint=checkpoint)
        _check_interested(disconnected)
        pixels = display_pixels(result.dn, None if area else info.nodata, stats, display,
                                invert=info.photometric == 0)
        _check_interested(disconnected)
        output = io.BytesIO()
        Image.fromarray(pixels).save(output, format="PNG", compress_level=1)
        data = output.getvalue()
        x, y, w, h, ow, oh = window
        metadata = dict(id=self._tile_id(key), x=x, y=y, sourceWidth=w, sourceHeight=h, width=ow,
                        height=oh, level=level, tileX=tx, tileY=ty, band=band,
                        resampling=result.resampling, requestedSampling=sampling, rasterSources=result.sources,
                        displayKey=display.key, stretchVersion=STRETCH_VERSION,
                        dnBytes=result.dn.nbytes, displayBytes=pixels.nbytes, decodedBytes=ow * oh * 4)
        value = data, metadata
        # The caller checks the same revision again before returning cached bytes.
        with self.lock:
            if key not in self.tiles and len(data) <= self.cache_bytes:
                self.tiles[key] = value
                self.tile_bytes += len(data)
                self._trim_tiles()
        return value

    def _trim_tiles(self):
        limit = max(512, self.cache_bytes // 65536)
        while self.tile_bytes > self.cache_bytes or len(self.tiles) > limit:
            _, (removed, _) = self.tiles.popitem(last=False)
            self.tile_bytes -= len(removed)

    def settings(self):
        return dict(workers=self.workers, pending=self.max_pending, cache=self.cache_bytes // 1024**2,
                    gdal=self.gdal_mib, defaultWorkers=self.default_workers)

    async def configure(self, options):
        async with self.settings_lock:
            if options.gdal != self.gdal_mib:
                try:
                    await asyncio.to_thread(set_block_cache, options.gdal)
                except (RasterUnavailable, RuntimeError, OverflowError) as exc:
                    raise HTTPException(503, "GDAL 缓存调整失败") from exc
                self.gdal_mib = options.gdal
            self.workers = options.workers
            self.max_pending = options.pending
            self.max_stats_per_source = min(16, options.pending // 2)
            with self.lock:
                self.cache_bytes = options.cache * 1024**2
                self._trim_tiles()
            self._schedule()
            return self.settings()

    @contextmanager
    def _asset_raster(self, ident, band):
        checkpoint = _check_batch_interest
        checkpoint()
        with self.manager.protecting(ident):
            try:
                meta, source, version = self.manager.asset_source(ident)
            except PathDeniedError as exc:
                raise HTTPException(403, "Source TIFF is outside the preview scope or unavailable") from exc
            checkpoint()
            if source.suffix.lower() not in (".tif", ".tiff"):
                raise HTTPException(415, "Window reads require TIFF")
            revision = raster_revision(source, version, checkpoint=checkpoint)
            try:
                info = self.reader.info(source, band, revision=revision, checkpoint=checkpoint)
                checkpoint()
                with self.lock:
                    asset_band = ident, band
                    self.raster_infos[asset_band] = (revision, info)
                    self.raster_infos.move_to_end(asset_band)
                    if len(self.raster_infos) > 128:
                        self.raster_infos.popitem(last=False)
                    if info.layout == "strip" and info.compression == "NONE" and info.band_count == 1 and info.photometric == 1:
                        self.strip_assets[asset_band] = None
                        self.strip_assets.move_to_end(asset_band)
                        if len(self.strip_assets) > 128:
                            self.strip_assets.popitem(last=False)
                    else:
                        self.strip_assets.pop(asset_band, None)
                yield source, version, revision, info
            except RasterUnavailable as exc:
                raise HTTPException(503, str(exc), headers={"X-SR-Tile-Unavailable": "gdal"}) from exc
            except WINDOW_ERRORS as exc:
                if raster_revision(source, checkpoint=checkpoint) != revision:
                    raise HTTPException(409, "Source changed during window read") from exc
                raise self._window_error(exc) from exc
            finally:
                if meta["uploaded"]:
                    self.reader.release(source)
            if raster_revision(source, checkpoint=checkpoint) != revision:
                raise HTTPException(409, "Source changed during window read")

    @staticmethod
    def _window_error(exc):
        return HTTPException(422, str(exc) if isinstance(exc, RasterReadError) else "TIFF window read failed")

    def _native_spans(self, source, revision, band, info, missing):
        rows = []
        for tx, (window, flag) in sorted(missing.items()):
            if flag is not None and flag.is_set():
                continue
            if not rows or tx != rows[-1][-1][0] + 1:
                rows.append([])
            rows[-1].append((tx, window, flag))
        results = {}
        for row in rows:
            if len(row) < 2:
                continue
            x, y, _, h, *_ = row[0][1]
            end, _, width, *_ = row[-1][1]
            flags = tuple(flag for _, _, flag in row)

            def checkpoint():
                if all(flag is not None and flag.is_set() for flag in flags):
                    raise _TileAbandoned()

            try:
                dn = self.reader.read_native_strip_span(source, x, y, end + width - x, h,
                                                        band=band, revision=revision, checkpoint=checkpoint)
            except _TileAbandoned:
                continue
            except WINDOW_ERRORS:
                continue  # An individual malformed strip/window must not fail its neighbours.
            if dn is None:
                continue
            for tx, (left, top, w, h, _, _), _ in row:
                part = dn[:, left - x:left - x + w]
                results[tx] = RasterWindow(part, (left, top, w, h), info, band, "nearest")
        return results

    def _render_tiles(self, ident, band, requests):
        responses = {}
        missing = {}
        disconnects = _job_disconnects.get() or (None,) * len(requests)
        publish = _publish_tile.get()
        with self._asset_raster(ident, band) as (source, version, revision, info):
            for index, (level, tx, ty, display, sampling) in enumerate(requests):
                try:
                    _check_interested(disconnects[index])
                    window = tile_window(info.width, info.height, level, tx, ty)
                except _TileAbandoned as exc:
                    responses[index] = exc
                    continue
                except RasterReadError as exc:
                    responses[index] = self._window_error(exc)
                    continue
                key = self._tile_key(revision, band, level, tx, ty, display, sampling)
                if len(requests) > 1:
                    with self.lock:
                        if key not in self.tiles:
                            missing[tx] = (window, disconnects[index])
            # Wait on cold statistics before spending I/O on a speculative merged span.
            if missing and requests[0][3].mode not in ("window", "binary"):
                with self.lock:
                    if (revision, band, STRETCH_VERSION) not in self.stats:
                        missing.clear()
            merged = self._native_spans(source, revision, band, info, missing)
            for index, (level, tx, ty, display, sampling) in enumerate(requests):
                if index in responses:
                    continue
                try:
                    data, headers = self._tile(source, revision, band, info, level, tx, ty, display, sampling,
                                                result=merged.get(tx), disconnected=disconnects[index])
                except _TileAbandoned as exc:
                    responses[index] = exc
                    continue
                except _StatsPending as exc:
                    responses[index] = exc
                    continue
                except WINDOW_ERRORS as exc:
                    responses[index] = self._window_error(exc)
                    continue
                responses[index] = self._png_response(data, headers, version, revision)
                if publish and index < len(requests) - 1:
                    if raster_revision(source, checkpoint=_check_batch_interest) != revision:
                        raise HTTPException(409, "Source changed during window read")
                    publish(index, responses[index])
        return [responses[index] for index in range(len(requests))]

    def render(self, ident, kind, band, *coords):
        if kind == "tile":
            return self._render_tile(ident, band, *coords)
        with self._asset_raster(ident, band) as (source, version, revision, info):
            if kind == "raw":
                result = self.reader.read_window(source, *coords, band=band, revision=revision,
                                                 checkpoint=_check_batch_interest)
                dn = result.dn.astype(result.dn.dtype.newbyteorder("<"), copy=False)
                data = dn.tobytes()
                headers = dict(zip(("x", "y", "width", "height"), result.window))
                headers.update(band=band, dtype=dn.dtype.str, noData=json_nodata(info.nodata),
                               dnBytes=len(data))
            elif kind == "stats":
                headers = self._source_stats(source, revision, band, info).summary()
            else:
                headers = asdict(info)
                headers.update(nodata=json_nodata(info.nodata), band=band, tileSize=TILE_SIZE,
                               maxLevel=(max(info.width, info.height) - 1).bit_length(),
                               stretchVersion=STRETCH_VERSION, displayProfiles=True, cacheOnlyPreview=True)
        headers = dict(headers, sourceVersion=version, rasterVersion=revision)
        if kind in ("info", "stats"):
            return JSONResponse(headers, headers={"Cache-Control": "no-store"})
        return Response(data, media_type="application/octet-stream", headers={
            "X-SR-Raster-Window": json.dumps(headers, separators=(",", ":")),
            "Cache-Control": "no-store",
        })

    def _render_tile(self, ident, band, level, tx, ty, display=Display(), sampling="nearest"):
        result, = self._render_tiles(ident, band, [(level, tx, ty, display, sampling)])
        if isinstance(result, Exception):
            raise result
        return result


def add_tile_routes(router, service):
    @router.get("/tile-settings")
    async def tile_settings():
        return JSONResponse(service.settings(), headers={"Cache-Control": "no-store"})

    @router.put("/tile-settings")
    async def configure_tiles(options: TileSettings):
        return await service.configure(options)

    @router.get("/assets/{ident}/tiles")
    async def info(ident: str, request: Request, band: int = Query(1, ge=1)):
        return await service.serve(request, (ident, "info", band))

    @router.get("/assets/{ident}/tiles/stats")
    async def stats(ident: str, request: Request, band: int = Query(1, ge=1)):
        return await service.serve(request, (ident, "stats", band), priority=LOW_PRIORITY)

    @router.get("/assets/{ident}/tiles/{level}/{tile_x}/{tile_y}")
    async def tile(ident: str, level: int, tile_x: int, tile_y: int, request: Request,
                   band: int = Query(1, ge=1), display: str = Query("equal", max_length=2800),
                   sampling: Literal["nearest", "area"] = Query("nearest"),
                   stretchVersion: Optional[str] = Query(None, max_length=80)):
        if stretchVersion is not None and stretchVersion != STRETCH_VERSION:
            raise HTTPException(409, "Tile display version changed")
        try:
            tone = parse_display(display)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        validators = frozenset(tag.strip().removeprefix("W/") for tag in
                               request.headers.get("If-None-Match", "").split(",") if tag.strip())
        prefetch = request.headers.get("X-SR-Tile-Priority") == "prefetch"
        priority = LOW_PRIORITY if prefetch else 0 if level == 0 else 1
        return await service.serve(request, (ident, "tile", band, level, tile_x, tile_y, tone, sampling, validators),
                                   priority=priority)

    @router.get("/assets/{ident}/raw-window")
    async def raw(ident: str, request: Request, x: int = Query(..., ge=0), y: int = Query(..., ge=0),
                  width: int = Query(..., ge=1, le=TILE_SIZE), height: int = Query(..., ge=1, le=TILE_SIZE),
                  band: int = Query(1, ge=1)):
        return await service.serve(request, (ident, "raw", band, x, y, width, height))
