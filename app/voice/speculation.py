"""Bounded, side-effect-free model prefetch; only an exact final input can claim it."""
from __future__ import annotations
import asyncio
import json
import time
from dataclasses import dataclass
from typing import AsyncIterator, Callable

_END = object()


def _key(messages, schemas):
    return json.dumps([messages, schemas], sort_keys=True, ensure_ascii=False)


@dataclass
class _Draft:
    key: str
    created: float
    queue: asyncio.Queue
    task: asyncio.Task | None = None


class Speculation:
    def __init__(self):
        self._drafts: dict[str, _Draft] = {}

    def cancel(self, session_id):
        draft = self._drafts.pop(session_id, None)
        if draft and draft.task and not draft.task.done():
            draft.task.cancel()

    def start(self, session_id, messages, schemas, factory: Callable[[], AsyncIterator]):
        key = _key(messages, schemas)
        previous = self._drafts.get(session_id)
        if previous and previous.key == key and time.monotonic()-previous.created < 5:
            return
        self.cancel(session_id)
        draft = _Draft(key, time.monotonic(), asyncio.Queue(maxsize=256))
        self._drafts[session_id] = draft

        async def run():
            try:
                async with asyncio.timeout(6):
                    async for event in factory():
                        await draft.queue.put(event)
                await draft.queue.put(_END)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await draft.queue.put(exc)
            finally:
                # Completed, unclaimed drafts must not outlive their call.
                asyncio.get_running_loop().call_later(5, expire)

        def expire():
            if self._drafts.get(session_id) is draft:
                self.cancel(session_id)

        draft.task = asyncio.create_task(run())

    def take(self, session_id, messages, schemas):
        draft = self._drafts.pop(session_id, None)
        if draft is None:
            return None
        if draft.key != _key(messages, schemas) or time.monotonic()-draft.created > 5:
            if draft.task and not draft.task.done(): draft.task.cancel()
            return None

        async def events():
            try:
                while True:
                    event = await draft.queue.get()
                    if event is _END: break
                    if isinstance(event, Exception): raise event
                    yield event
            finally:
                if draft.task and not draft.task.done():
                    draft.task.cancel()
                    await asyncio.gather(draft.task, return_exceptions=True)
        return events()


PREFETCH = Speculation()
