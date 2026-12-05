"""Application-owned, bounded work queue; waiting callers consume no threads.

One executing raster job is intentional: a single preview can use hundreds of
MB. Four interactive jobs may pass a background job, then background gets a turn.
Cancellation detaches a caller, never releases capacity held by native work.
"""
import asyncio
import logging
import time
from collections import deque, OrderedDict
from concurrent.futures import ThreadPoolExecutor, Future

from fastapi import HTTPException, Response

log = logging.getLogger(__name__)


class WorkCapacityError(HTTPException):
    """Admission failure, never an image-quality or execution failure."""
    def __init__(self, detail="预览与分析队列已满，请稍后重试"):
        super().__init__(503, detail, headers={"Retry-After": "2"})


class WorkFuture(Future):
    """Batch ownership: cancel removes queued work; running work cannot cancel."""
    def __init__(self):
        super().__init__()
        self.queued_at = time.monotonic()
        self.started_at = None


async def until_disconnect(request, operation, on_disconnect=None):
    async def disconnected():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    work = asyncio.create_task(operation)
    disconnect = asyncio.create_task(disconnected())
    try:
        await asyncio.wait((work, disconnect), return_when=asyncio.FIRST_COMPLETED)
        return work.result() if work.done() else Response(status_code=499)
    finally:
        if not work.done() and on_disconnect is not None:
            on_disconnect()
        work.cancel()
        disconnect.cancel()
        await asyncio.gather(work, disconnect, return_exceptions=True)


class HeavyWork:
    def __init__(self, limit=32):
        self.limit = limit
        self.queues = (deque(), deque(), deque())
        self.inflight = {}
        self.preview_waiters = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="raster")
        self.reader = ThreadPoolExecutor(max_workers=2, thread_name_prefix="preview-cache")
        self.read_slots = asyncio.Semaphore(2)
        self.resolver = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scene-resolve")
        self.resolve_slots = asyncio.Semaphore(2)
        self.scorer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="raster-score")
        self.score_slots = asyncio.Semaphore(1)
        self.score_admitted = 0
        self.read_admitted = 0
        self.resolve_admitted = 0
        self.preview_aliases = OrderedDict()
        self.drain = None
        self.closed = False
        self.active = 0
        self.deduplicated = 0
        self.completed = 0
        self.failed = 0
        self.states = OrderedDict()
        self.loop_delay_ms = 0.0
        self.loop = None

    async def read(self, fn, *args):
        return await self._read(self.reader, self.read_slots, "read_admitted", fn, args)

    async def resolve(self, fn, *args):
        return await self._read(self.resolver, self.resolve_slots, "resolve_admitted", fn, args)

    async def score(self, fn, *args):
        if self.score_admitted >= 2:
            raise WorkCapacityError('智能调参正在计算，请稍后重试')
        return await self._read(self.scorer, self.score_slots, "score_admitted", fn, args)

    async def _read(self, executor, slots, counter, fn, args):
        admitted = getattr(self, counter)
        if self.closed or admitted >= self.limit:
            raise WorkCapacityError("影像读取队列已满，请稍后重试")
        setattr(self, counter, admitted + 1)
        try:
            async with slots:
                # Keep the slot until native I/O exits even if the caller leaves.
                task = asyncio.get_running_loop().run_in_executor(executor, fn, *args)
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.shield(task)
                    raise
        finally:
            setattr(self, counter, getattr(self, counter) - 1)

    def track_preview(self, alias, key):
        self.preview_aliases[alias] = key
        self.preview_aliases.move_to_end(alias)
        while len(self.preview_aliases) > 256:
            self.preview_aliases.popitem(last=False)

    def preview_progress(self, alias):
        return self.states.get(self.preview_aliases.get(alias), "checking")

    async def run(self, fn, *args, key=None, background=False, evidence=False, _ticket=None,
                  cancel_unobserved=False, ownership=None):
        self.loop = asyncio.get_running_loop()
        if _ticket is not None and _ticket.cancelled():
            return None
        if self.closed:
            raise WorkCapacityError("重任务调度正在关闭")
        if key is not None and key in self.inflight:
            self.deduplicated += 1
            future = self.inflight[key]
            if not cancel_unobserved:
                self.preview_waiters.pop(future, None)
            return await self._wait(key, future)
        if sum(map(len, self.queues)) >= self.limit:
            raise WorkCapacityError()
        future = asyncio.get_running_loop().create_future()
        if ownership is not None:
            ownership.__enter__()
            future.add_done_callback(lambda _: ownership.__exit__(None, None, None))
        if cancel_unobserved:
            self.preview_waiters[future] = 0
        # A disconnected sole caller must not produce an unobserved exception.
        future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        if key is not None:
            self.inflight[key] = future
            self.states[key] = "queued"
            while len(self.states) > 128:
                self.states.popitem(last=False)
        self.queues[2 if evidence else int(background)].append((fn, args, key, future, time.monotonic(), _ticket))
        if self.drain is None or self.drain.done():
            self.drain = asyncio.create_task(self._drain())
        return await self._wait(key, future)

    async def _wait(self, key, future):
        if future in self.preview_waiters:
            self.preview_waiters[future] += 1
        try:
            return await asyncio.shield(future)
        finally:
            if future in self.preview_waiters:
                self.preview_waiters[future] -= 1
                if not self.preview_waiters[future]:
                    self.preview_waiters.pop(future)
                    for queue in self.queues:
                        job = next((job for job in queue if job[3] is future), None)
                        if job is not None:
                            queue.remove(job)
                            self.inflight.pop(key, None)
                            self.states.pop(key, None)
                            future.cancel()
                            break

    async def preview_request(self, request, fn, *args, key, ownership=None):
        return await until_disconnect(request, self.run(fn, *args, key=key,
                                      cancel_unobserved=True, ownership=ownership))

    async def _drain(self):
        streak = 0
        while any(self.queues):
            bg = bool(self.queues[1]) and (not self.queues[0] or streak >= 4)
            priority = int(bg) if self.queues[0] or self.queues[1] else 2
            fn, args, key, future, queued, ticket = self.queues[priority].popleft()
            if ticket is not None and not ticket.set_running_or_notify_cancel():
                future.cancel()
                continue
            streak = 0 if bg else streak + 1
            started = time.monotonic()
            self.active = 1
            if key is not None:
                self.states[key] = "running"
            try:
                def execute():
                    if ticket is not None:
                        ticket.started_at = time.monotonic()
                    return fn(*args)
                result = await asyncio.get_running_loop().run_in_executor(self.executor, execute)
            except Exception as exc:
                self.failed += 1
                if key is not None:
                    self.states[key] = "failed"
                future.set_exception(exc)
            else:
                self.completed += 1
                if key is not None:
                    self.states[key] = "ready"
                future.set_result(result)
            finally:
                self.active = 0
                if key is not None:
                    self.inflight.pop(key, None)
                log.info("raster_work wait_ms=%.0f run_ms=%.0f background=%s queued=%d",
                         (started-queued)*1000, (time.monotonic()-started)*1000,
                         bg, sum(map(len, self.queues)))

    def snapshot(self):
        return dict(active=self.active, queued=sum(map(len, self.queues)),
                    capacity=1, queue_limit=self.limit, deduplicated=self.deduplicated,
                    completed=self.completed, failed=self.failed)

    async def monitor(self):
        self.loop = asyncio.get_running_loop()
        while True:
            start = time.monotonic()
            await asyncio.sleep(1)
            self.loop_delay_ms = max(0, (time.monotonic() - start - 1) * 1000)

    def background_executor(self):
        """Executor-shaped bridge for the existing fenced Batch producer.

        Its monitor keeps its own executor; only raster detection and mask
        verification enter this queue. No thread is allocated while waiting.
        """
        owner = self
        class Adapter:
            def submit(self, fn, *args):
                ticket = WorkFuture()
                async def dispatch():
                    try:
                        result = await owner.run(fn, *args, background=True, _ticket=ticket)
                    except asyncio.CancelledError:
                        ticket.cancel()
                    except Exception as exc:
                        if not ticket.cancelled():
                            ticket.set_exception(exc)
                    else:
                        if not ticket.cancelled():
                            ticket.set_result(result)
                def cancelled(f):
                    if f.cancelled():
                        owner.loop.call_soon_threadsafe(owner._remove_ticket, ticket)
                ticket.add_done_callback(cancelled)
                asyncio.run_coroutine_threadsafe(dispatch(), owner.loop)
                return ticket

            def shutdown(self, **kwargs):
                pass  # Application lifespan owns HeavyWork and drains it.
        return Adapter()

    def _remove_ticket(self, ticket):
        for queue in self.queues:
            for job in list(queue):
                if job[-1] is ticket:
                    queue.remove(job)
                    job[3].cancel()
                    return

    async def close(self):
        self.closed = True
        if self.drain is not None:
            await asyncio.shield(self.drain)
        self.executor.shutdown(wait=True)
        self.reader.shutdown(wait=True)
        self.resolver.shutdown(wait=True)
        self.scorer.shutdown(wait=True)
