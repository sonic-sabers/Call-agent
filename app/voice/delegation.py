"""In-process background delegation for the cascade voice worker."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable

from app.domain.store import catalog
from app.voice import llm_claude

log = logging.getLogger("mehman.delegation")

DELEGATE_MODEL = os.getenv("CLAUDE_DELEGATE_MODEL") or llm_claude.CLAUDE_MODEL
DELEGATE_MAX_TOKENS = int(os.getenv("CLAUDE_DELEGATE_MAX_TOKENS", "384"))
DELEGATE_TIMEOUT_SECONDS = float(os.getenv("CLAUDE_DELEGATE_TIMEOUT_SECONDS", "20"))
DELEGATE_MAX_RETRIES = max(0, int(os.getenv("CLAUDE_DELEGATE_MAX_RETRIES", "1")))
DELEGATE_MAX_CONCURRENT = int(os.getenv("CLAUDE_DELEGATE_MAX_CONCURRENT", "4"))
_DELEGATE_TRIGGER = re.compile(
    r"\b(explore|research|compare|look into|find out|more about|tell me more|"
    r"nearby|places?|attractions?|sightseeing|locations? around|details? around|"
    r"festivals?|events?|celebrations?|what(?:'s| is) happening|"
    r"things? to do|must[ -]?see|itinerary|activities|restaurants?|local food|"
    r"day trips?|recommend(?:ed|ation)? (?:places?|activities|attractions)|"
    r"visit (?:the )?northeast)\b",
    re.I,
)
_RECOMMEND_TRIGGER = re.compile(
    r"\b(?:what|where|which|can you|could you|please)?\s*"
    r"(?:would you )?(?:recommend|suggest)|\bbest options?\b",
    re.I,
)
_HOTEL_SELECTION_RE = re.compile(
    r"\b(room|suite|cottage|villa|property|hotel|rate|price|booking)\b",
    re.I,
)
_BOOKING_CONTEXT_RE = re.compile(
    r"\b(room|suite|cottage|villa|property|hotel|booking|check[ -]?in|"
    r"check[ -]?out|date|gate|step|airport)\b|\d",
    re.I,
)
_CATALOG_INFO_RE = re.compile(
    r"\b(amenit(?:y|ies)|facilit(?:y|ies)|rooms?|suites?|cottages?|"
    r"villas?|properties?|hotels?|rates?|prices?|booking details?)\b",
    re.I,
)
_EXTERNAL_INFO_RE = re.compile(
    r"\b(nearby|places?|attractions?|sightseeing|festivals?|events?|"
    r"celebrations?|things? to do|must[ -]?see|restaurants?|local food|"
    r"day trips?)\b",
    re.I,
)
_CANCEL_TRIGGER = re.compile(r"\b(cancel|stop|forget it|never mind)\b", re.I)
_STATUS_TRIGGER = re.compile(
    r"\b(what did you find|any update|did you find|are you done|the result|status)\b",
    re.I,
)

_DELEGATE_SYSTEM = """\
You are the background research assistant for a hotel phone agent.
Use the supplied catalog for hotel facts and web search for current external
information such as festivals, events, weather, and nearby attractions. Do not
invent prices, availability, policies, distances, amenities, or event dates.
Resolve relative dates such as "next weekend" from current_date before searching.
When asked what days to recommend and about nearby festivals, search the selected
destination and travel window, recommend exact dates, and explain the strongest
verified reason in one natural answer. Mention an event only when reliable web
sources support its date, and do not include events outside the requested travel
window. Do not add weather or unrelated attractions unless asked. Give a concise
useful briefing in at most 45 words with at most one question. Never ask a list
of clarifying questions. Never say "Missing
information" or recommend asking another agent. If reliable current information
is unavailable, say that briefly and offer a useful next step. Use the recent
conversation to resolve pronouns and likely misheard region names. If the caller
already selected a destination, answer for it and do not list unrelated properties.
For a festival or event question, answer only with the recommended in-window
dates, one verified event, and one short reason, then stop.
For places, activities, food, itineraries, or day trips, give the two or three
best relevant options with one short verified reason each. Rank the options when
the caller asks what is best. Only state travel times, opening hours, prices, or
current availability when web sources support them. Do not state prices in a
background research answer; hotel prices must come from the booking tools.
For any broad destination recommendation, compare the relevant catalog
destinations with one differentiator each, then ask only which experience the
caller prefers.
""".strip()


class DelegationStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class DelegationTask:
    task_id: str
    session_id: str
    question: str
    context: str = ""
    status: DelegationStatus = DelegationStatus.QUEUED
    progress: int = 0
    attempt: int = 0
    answer: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class DelegationResult:
    task_id: str
    question: str
    answer: str


EventSink = Callable[[dict[str, Any]], None]


class BackgroundDelegator:
    """One active read-only task per voice session.

    ponytail: in-memory state and an asyncio task are enough for the MVP; use a
    durable queue/task store when work must survive worker restarts.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, DelegationTask] = {}
        self._active: dict[str, str] = {}
        self._ready: dict[str, str] = {}
        self._latest: dict[str, str] = {}
        self._failure_notified: set[str] = set()
        self._handles: dict[str, asyncio.Task] = {}
        self._sinks: dict[str, EventSink | None] = {}
        self._slots = asyncio.Semaphore(max(1, DELEGATE_MAX_CONCURRENT))

    @staticmethod
    def should_delegate(question: str) -> bool:
        if _CATALOG_INFO_RE.search(question) and not _EXTERNAL_INFO_RE.search(question):
            return False
        if _HOTEL_SELECTION_RE.search(question) and _RECOMMEND_TRIGGER.search(question):
            return False
        if _BOOKING_CONTEXT_RE.search(question) and _RECOMMEND_TRIGGER.search(question):
            return False
        return bool(_DELEGATE_TRIGGER.search(question) or _RECOMMEND_TRIGGER.search(question))

    @staticmethod
    def should_cancel(question: str) -> bool:
        return bool(_CANCEL_TRIGGER.search(question))

    @staticmethod
    def should_check_progress(question: str) -> bool:
        return bool(_STATUS_TRIGGER.search(question))

    def start(
        self,
        session_id: str,
        question: str,
        *,
        context: str = "",
        on_event: EventSink | None = None,
    ) -> DelegationTask | None:
        if session_id in self._active or session_id in self._ready:
            return None
        task = DelegationTask(
            task_id=f"delegate-{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            question=question,
            context=context,
        )
        self._tasks[task.task_id] = task
        self._active[session_id] = task.task_id
        self._latest[session_id] = task.task_id
        self._sinks[task.task_id] = on_event
        handle = asyncio.create_task(self._run(task))
        self._handles[task.task_id] = handle
        self._emit(task, "delegation_started")
        return task

    def take_result(self, session_id: str) -> DelegationResult | None:
        task_id = self._ready.pop(session_id, None)
        if task_id is None:
            return None
        task = self._tasks.get(task_id)
        if not task or task.status != DelegationStatus.COMPLETED or not task.answer:
            return None
        self._emit(task, "delegation_consumed")
        return DelegationResult(task.task_id, task.question, task.answer)

    async def wait(self, task_id: str) -> DelegationTask | None:
        """Wait for one task without consuming its result."""
        handle = self._handles.get(task_id)
        if handle:
            await asyncio.shield(handle)
        return self._tasks.get(task_id)

    def take_failure(self, session_id: str) -> DelegationTask | None:
        task_id = self._latest.get(session_id)
        task = self._tasks.get(task_id) if task_id else None
        if not task or task.status != DelegationStatus.FAILED or task_id in self._failure_notified:
            return None
        self._failure_notified.add(task.task_id)
        return task

    def cancel(self, session_id: str) -> bool:
        task_id = self._active.pop(session_id, None)
        if task_id is None:
            return False
        task = self._tasks[task_id]
        task.status = DelegationStatus.CANCELLED
        task.error = "cancelled by caller"
        self._emit(task, "delegation_cancelled")
        handle = self._handles.get(task_id)
        if handle and not handle.done():
            handle.cancel()
        return True

    def has_active(self, session_id: str) -> bool:
        return session_id in self._active

    def status(self, session_id: str) -> DelegationTask | None:
        task_id = self._active.get(session_id) or self._ready.get(session_id) or self._latest.get(session_id)
        return self._tasks.get(task_id) if task_id else None

    def reset(self, session_id: str) -> None:
        task_id = self._active.get(session_id)
        if task_id:
            handle = self._handles.get(task_id)
            if handle and not handle.done():
                handle.cancel()
        self._active.pop(session_id, None)
        self._ready.pop(session_id, None)
        self._latest.pop(session_id, None)
        removed = {
            task_id for task_id, task in self._tasks.items()
            if task.session_id == session_id
        }
        self._failure_notified.difference_update(removed)
        for task_id, task in list(self._tasks.items()):
            if task.session_id == session_id:
                self._handles.pop(task_id, None)
                self._sinks.pop(task_id, None)
                self._tasks.pop(task_id, None)

    async def _run(self, task: DelegationTask) -> None:
        try:
            async with self._slots:
                task.status = DelegationStatus.RUNNING
                task.progress = 10
                self._emit(task, "delegation_progress", phase="started")

                facts = await asyncio.to_thread(self._catalog_facts)
                task.progress = 35
                self._emit(task, "delegation_progress", phase="facts_ready")

                for attempt in range(1, DELEGATE_MAX_RETRIES + 2):
                    task.attempt = attempt
                    try:
                        task.status = DelegationStatus.RUNNING
                        task.progress = 45
                        self._emit(task, "delegation_progress", phase="model_started")
                        response = await asyncio.wait_for(
                            llm_claude.acomplete(
                                [
                                    {"role": "system", "content": _DELEGATE_SYSTEM},
                                    {"role": "user", "content": json.dumps({
                                        "current_date": dt.date.today().isoformat(),
                                        "question": task.question,
                                        "recent_conversation": task.context,
                                        "catalog_facts": facts,
                                    }, ensure_ascii=False)},
                                ],
                                [],
                                model=DELEGATE_MODEL,
                                max_tokens=DELEGATE_MAX_TOKENS,
                                web_search=True,
                            ),
                            timeout=DELEGATE_TIMEOUT_SECONDS,
                        )
                        answer = (response.get("text") or "").strip()
                        if not answer:
                            raise RuntimeError("delegate returned no answer")
                        task.answer = answer
                        task.progress = 100
                        task.status = DelegationStatus.COMPLETED
                        self._ready[task.session_id] = task.task_id
                        self._emit(task, "delegation_completed")
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        task.error = str(exc)[:240]
                        if attempt > DELEGATE_MAX_RETRIES:
                            task.status = DelegationStatus.FAILED
                            self._emit(task, "delegation_failed")
                            log.warning("delegation[%s] failed: %s", task.task_id, exc)
                            return
                        task.status = DelegationStatus.RETRYING
                        task.progress = 55
                        self._emit(task, "delegation_progress", phase="retrying")
                        await asyncio.sleep(min(1.0, 0.25 * attempt))
        except asyncio.CancelledError:
            if task.status != DelegationStatus.CANCELLED:
                task.status = DelegationStatus.CANCELLED
                task.error = "worker task cancelled"
                self._emit(task, "delegation_cancelled")
            raise
        finally:
            if self._active.get(task.session_id) == task.task_id:
                self._active.pop(task.session_id, None)
            self._handles.pop(task.task_id, None)

    @staticmethod
    def _catalog_facts() -> list[dict[str, Any]]:
        return [
            {
                "property_id": prop.id,
                "property_name": prop.name,
                "city": prop.city,
                "state": prop.state,
                "area_highlights": list(prop.area_highlights),
                "amenities": list(prop.amenities),
            }
            for prop in catalog.list_properties()
        ]

    def _emit(self, task: DelegationTask, kind: str, **extra: Any) -> None:
        sink = self._sinks.get(task.task_id)
        if sink is None:
            return
        payload = {
            "task_id": task.task_id,
            "status": task.status.value,
            "progress": task.progress,
            "attempt": task.attempt,
        }
        if task.error:
            payload["error"] = task.error
        if task.answer and kind == "delegation_completed":
            payload["answer"] = task.answer[:1200]
        payload.update(extra)
        try:
            sink({"kind": kind, "payload": payload})
        except Exception:
            log.exception("delegation event failed: %s", kind)


DELEGATOR = BackgroundDelegator()
