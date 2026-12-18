"""Cooperative cancellation scoped to one foreground chat worker."""
import asyncio
from contextvars import ContextVar

active = {}
current = ContextVar("chat_stop", default=None)


def stopped():
    event = current.get()
    return event is not None and event.is_set()


async def interruptible(request):
    if current.get() is None:
        return await request
    task = asyncio.create_task(request)
    try:
        while not stopped():
            done, _ = await asyncio.wait([task], timeout=0.1)
            if done:
                return task.result()
        raise InterruptedError("已停止当前回合")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
