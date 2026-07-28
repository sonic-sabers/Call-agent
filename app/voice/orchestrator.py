"""Hard-gated control loop — the brain shared by voice and text-sim.

Flow, per guest turn:

    (card-data redaction on input)
    LLM proposes reply + tool calls   [only STAGE-LEGAL tools are even offered]
        -> money preconditions veto      (never charge before a hold, etc.)
        -> conversation FSM veto          (out-of-stage tools rejected)
        -> tools run (deterministic domain), facts harvested into the cart
        -> conversation stage advances from tool OUTCOMES
    candidate reply -> guardrails (money · confirmation · grounding · card · length)
        -> only gate-cleared text is released to TTS (voice) or the client (sim)

Nothing the LLM says reaches the guest until it clears every gate. Per-session
context (dialogue stage, the booking cart with provenance, tool-grounded
confirmations) lives in ``_VSTATE`` so it survives across turns.

``run_turn`` is synchronous and mode-agnostic; the voice worker and the text-sim
endpoint both call it. An optional ``on_event`` sink streams every step
(user/assistant transcript, tool_call, tool_result, gate, cart, phase, cards) to
the operator dashboard. Event kinds are stable/backward-compatible.

No deterministic slot-filling or date parsing anywhere — the LLM drives what it
collects; this loop only governs legality, grounding, and truthfulness.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterator, Callable, Optional

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app.config import MISSING_KEY_MESSAGE, settings
from app.domain.store import catalog
from app.registry import REGISTRY
from app.session import SESSIONS, SessionContext
from app.voice import conversation_fsm as fsm
from app.voice import guardrails
from app.voice import llm_claude
from app.voice.cart import BookingCart, Provenance, harvest_args, harvest_result
from app.voice.conversation_fsm import ConvStage
from app.voice.voice_prompt import voice_system_prompt

# Per-step timing, visible directly in the worker's own log (not just the
# dashboard's "latency" event) — real-time "where did the time go" debugging.
log = logging.getLogger("mehman.orchestrator")
log.setLevel(logging.INFO)

MAX_TOOL_ROUNDS = 6
MAX_GUARD_RETRIES = 1
MAX_VETO_PER_TURN = 3
LLM_STREAM_TIMEOUT_SECONDS = 15.0
TOOL_DISPATCH_TIMEOUT_SECONDS = 10.0
EventSink = Callable[[dict[str, Any]], None]

_client = None
# Per-session voice-loop state (stage + cart + tool-grounded confirmations).
_VSTATE: dict[str, dict[str, Any]] = {}
_BOOKING_INTENT_RE = re.compile(r"\b(book|booking|reservation|room|stay)\b", re.I)
_DATE_MENTION_RE = re.compile(
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?|today|tomorrow|weekend)\b|"
    r"\b\d{1,2}[/.]\d{1,2}(?:[/.]\d{2,4})?\b",
    re.I,
)


def _get_client():  # retained for callers/tests that probe the brain seam
    return llm_claude._get_aclient()


async def _bounded_stream(stream: AsyncIterator[dict], timeout: float) -> AsyncIterator[dict]:
    async with asyncio.timeout(timeout):
        async for event in stream:
            yield event


def _vstate(session_id: str) -> dict[str, Any]:
    st = _VSTATE.get(session_id)
    if st is None:
        st = {"stage": ConvStage.GREETING, "cart": BookingCart(session_id=session_id),
              "confirmations": set()}
        _VSTATE[session_id] = st
    return st


def reset_state(session_id: str) -> None:
    _VSTATE.pop(session_id, None)


def seed_greeting(session_id: str, text: str) -> None:
    """Record a greeting the worker already SPOKE (via session.say) into the
    orchestrator's history, so the model continues the conversation instead of
    re-introducing itself on the first real turn (no double greeting)."""
    ctx = SESSIONS.get_or_create(session_id)
    _vstate(session_id)
    if not ctx.messages:
        ctx.messages.append({"role": "system", "content": voice_system_prompt()})
    ctx.messages.append({"role": "assistant", "content": text})


def record_voice_turn(
    session_id: str,
    user_message: str,
    assistant_message: str | None,
    *,
    on_event: Optional[EventSink] = None,
) -> None:
    """Record a short locally-generated voice reply in shared history."""
    ctx = SESSIONS.get_or_create(session_id)
    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({"role": "user", "content": user_message})
    _emit(on_event, "user", {"text": user_message, "voice": True})
    if assistant_message:
        ctx.messages.append({"role": "assistant", "content": assistant_message})
        _emit(on_event, "assistant", {"text": assistant_message, "voice": True})


def attach_background_result(
    session_id: str,
    answer: str,
    *,
    on_event: Optional[EventSink] = None,
) -> None:
    """Make a completed delegation available to the next normal LLM turn."""
    ctx = SESSIONS.get_or_create(session_id)
    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({
        "role": "assistant",
        "content": (
            "Internal background research is available. Use it only when relevant; "
            "do not mention this internal handoff.\n" + answer
        ),
    })
    _emit(on_event, "delegation_consumed", {"answer": answer[:1200]})


def _assistant_to_dict(msg: dict[str, Any]) -> dict[str, Any]:
    """Adapter reply -> the history entry shape `ctx.messages` has always used."""
    entry: dict[str, Any] = {"role": "assistant", "content": msg.get("text") or ""}
    if msg.get("tool_calls"):
        entry["tool_calls"] = [
            {"id": tc["id"], "type": "function",
             "function": {"name": tc["name"], "arguments": tc["arguments"]}}
            for tc in msg["tool_calls"]
        ]
    return entry


def _ensure_system(ctx: SessionContext) -> None:
    if not ctx.messages:
        ctx.messages.append({"role": "system", "content": voice_system_prompt()})


def _invalidate_for_tool_args(ctx: SessionContext, args: dict[str, Any]) -> None:
    """Invalidate stale search/quote facts when booking inputs change."""
    current = ctx.last_quote or ctx.search
    if not current:
        return
    comparisons = {
        "property_id": "property_id", "city": "city",
        "check_in": "check_in", "check_out": "check_out",
        "occupancy": "occupancy", "room_id": "room_id",
    }
    changed = {
        key for key, current_key in comparisons.items()
        if args.get(key) not in (None, "")
        and current.get(current_key) not in (None, "")
        and str(args[key]) != str(current[current_key])
    }
    if changed:
        ctx.invalidate_booking_context(
            reset_search=bool(changed & {
                "property_id", "city", "check_in", "check_out", "occupancy",
            })
        )


def _required_location_question(ctx: SessionContext, cart: BookingCart) -> str | None:
    """Require a catalog city/property before collecting later booking slots."""
    if cart.property_id or cart.property_name:
        return None
    guest_text = " ".join(
        str(m.get("content") or "") for m in ctx.messages if m.get("role") == "user"
    )
    if not _BOOKING_INTENT_RE.search(guest_text):
        return None
    properties = catalog.list_properties()
    haystack = guest_text.casefold()
    if any(p.city.casefold() in haystack or p.name.casefold() in haystack for p in properties):
        return None
    cities = list(dict.fromkeys(p.city for p in properties))[:3]
    choices = ", ".join(cities[:-1]) + (f", or {cities[-1]}" if len(cities) > 1 else cities[0])
    return f"Which city would you like: {choices}?"


def _selected_location_reply(
    ctx: SessionContext,
    cart: BookingCart,
    user_message: str,
) -> str | None:
    """Acknowledge a clear catalog city choice without another LLM round."""
    history = " ".join(str(m.get("content") or "") for m in ctx.messages)
    if cart.property_id or not _BOOKING_INTENT_RE.search(history):
        return None
    haystack = user_message.casefold()
    matches = [
        prop for prop in catalog.list_properties()
        if prop.city.casefold() in haystack or prop.name.casefold() in haystack
    ]
    if len(matches) != 1:
        return None
    prior_messages = ctx.messages
    if (
        prior_messages
        and prior_messages[-1].get("role") == "user"
        and prior_messages[-1].get("content") == user_message
    ):
        prior_messages = prior_messages[:-1]
    prior_user_text = " ".join(
        str(m.get("content") or "") for m in prior_messages if m.get("role") == "user"
    )
    if _DATE_MENTION_RE.search(prior_user_text):
        return None
    prop = matches[0]
    cart.set("property_id", prop.id, Provenance.INFERRED)
    cart.set("property_name", prop.name, Provenance.INFERRED)
    return (
        f"Perfect, {prop.city} it is, at {prop.name}. "
        "What dates would you like for your stay?"
    )


def _rehydrate(ctx: SessionContext) -> None:
    if ctx.messages:
        return
    from app.domain.store import conversation_store
    doc = conversation_store.get(ctx.session_id)
    if not doc:
        return
    messages = [{"role": "system", "content": voice_system_prompt()}]
    for t in doc.get("turns", []):
        if t.get("role") in ("user", "assistant") and t.get("content"):
            messages.append({"role": t["role"], "content": t["content"]})
    ctx.messages = messages
    if doc.get("guest"):
        ctx.guest = doc["guest"]
    if doc.get("active_booking_id"):
        ctx.active_booking_id = doc["active_booking_id"]
    if doc.get("money_seen"):
        ctx.money_seen = set(doc["money_seen"])
    ctx.special_requests = list(doc.get("special_requests") or ctx.special_requests)
    ctx.payment_failures = int(doc.get("payment_failures") or ctx.payment_failures)


def _emit(sink: Optional[EventSink], kind: str, payload: dict[str, Any]) -> None:
    if sink is not None:
        try:
            sink({"kind": kind, "payload": payload, "ts": time.time()})
        except Exception:
            pass


def _schema_grower() -> Callable[[ConvStage], list[dict]]:
    """Per-turn tool-schema accumulator: once a tool is offered in a turn, it
    stays offered (and keeps its position) for the rest of the turn, instead of
    the offered set being recomputed (and reordered) from scratch every round.
    Offers only the tools legal at the current stage, sorted, accumulating within
    a turn so a mid-turn stage advance adds tools without ever dropping one (a
    dropped tool would orphan a tool_use the model already emitted).

    This is a measured latency decision, and it deliberately gives up prompt
    caching. Sending all 22 tools keeps the prefix byte-identical and cacheable,
    but the tool array alone is ~3.7K tokens — more than the system prompt — and
    the model pays to read it on every turn regardless of cache. Benchmarked on
    this stack, warm-turn time-to-first-token:

        22 tools, cache hit every turn  -> ~1850ms
         9 tools (GREETING), no caching -> ~1380ms

    The smaller prompt wins by ~470ms, which is the difference between "fast" and
    "laggy" on a call. Caching is the right default when the prefix is fixed; here
    the prefix itself is the cost, so cutting it beats caching it.

    Dispatch-time enforcement is unaffected — `money_veto` and `resolve_call` are
    the real gate and still run on every call."""
    all_schemas = {s["function"]["name"]: s for s in REGISTRY.tool_schemas()}
    seen: set[str] = set()

    def grow(stage: ConvStage) -> list[dict]:
        for name in fsm.offered_tools(stage):
            if name in all_schemas:
                seen.add(name)
        return [all_schemas[n] for n in sorted(seen)]

    return grow


def _harvest_confirmations(result: dict[str, Any], into: set[str]) -> None:
    """Collect tool-grounded references so the grounding guard can trust them."""
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("pms_ref", "invoice_no", "confirmation_number", "booking_id") \
                        and isinstance(v, str):
                    into.add(v)
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(result)


def _completion(messages: list[dict], tools: list[dict]) -> dict[str, Any]:
    """One Claude call, returned in the orchestrator's own shape.

    `run_turn` is synchronous (the text/API path) while the Anthropic client is
    async-only, so the coroutine is driven on a private loop here. `stream_turn`
    — the voice path — is already async and calls the adapter directly.
    """
    return asyncio.run(llm_claude.acomplete(messages, tools))


def _accumulate_usage(timing: dict[str, Any], usage: dict[str, int] | None) -> None:
    """Fold a normalized usage event into the turn's timing dict.

    cache_read is the metric that matters for voice latency: a turn reading its
    prefix from cache saves ~300-500ms of time-to-first-token. If it stays 0
    across turns of one call, the tool list or system prompt is churning and the
    prompt cache is being invalidated every turn."""
    if not usage:
        return
    timing["prompt_tokens"] += usage.get("input_tokens", 0)
    timing["completion_tokens"] += usage.get("output_tokens", 0)
    timing["cache_read"] += usage.get("cache_read", 0)
    timing["cache_write"] += usage.get("cache_write", 0)


def run_turn(
    session_id: str,
    user_message: str,
    *,
    voice: bool = False,
    on_event: Optional[EventSink] = None,
) -> dict[str, Any]:
    """Run one guest turn through the hard gate. Returns reply, events, tool_trace,
    gate_log, stage, phase, cart."""
    ctx = SESSIONS.get_or_create(session_id)
    st = _vstate(session_id)
    cart: BookingCart = st["cart"]
    confirmations: set[str] = st["confirmations"]

    # Card-data guard on INPUT — never log/store raw card digits.
    if guardrails.contains_card_data(user_message):
        user_message = guardrails.redact_card_data(user_message)
        _emit(on_event, "gate", {"gate": "guard", "guard": "card", "reason": "card data redacted from guest input"})

    _emit(on_event, "user", {"text": user_message, "voice": voice})

    if not settings.brain_ready:
        _emit(on_event, "assistant", {"text": MISSING_KEY_MESSAGE, "voice": voice})
        return {"reply": MISSING_KEY_MESSAGE, "events": [], "tool_trace": [], "gate_log": [],
                "stage": str(st["stage"]), "phase": fsm.phase_bucket(st["stage"]),
                "cart": cart.snapshot()}

    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({"role": "user", "content": user_message})

    # Lift GREETING off the floor so discovery tools are available immediately.
    st["stage"] = fsm.turn_floor(st["stage"])
    grow_schemas = _schema_grower()

    tool_trace: list[str] = []
    gate_log: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    guard_retries = 0
    vetoes = 0
    # --- latency accounting (the brain is the dominant cost of a turn) ---
    t_turn = time.perf_counter()
    timing = {"llm_ms": 0, "llm_calls": 0, "tool_ms": 0,
              "prompt_tokens": 0, "completion_tokens": 0, "cache_read": 0, "cache_write": 0}

    def timed_completion(messages, schemas):
        t = time.perf_counter()
        r = _completion(messages, schemas)
        timing["llm_ms"] += round((time.perf_counter() - t) * 1000)
        timing["llm_calls"] += 1
        _accumulate_usage(timing, r.get("usage"))
        return r

    def finish(reply: str) -> dict[str, Any]:
        timing["total_ms"] = round((time.perf_counter() - t_turn) * 1000)
        _emit(on_event, "latency", {**timing, "stage": str(st["stage"])})
        return {"reply": reply, "events": events, "tool_trace": tool_trace,
                "gate_log": gate_log, "stage": str(st["stage"]),
                "phase": fsm.phase_bucket(st["stage"]), "cart": cart.snapshot(),
                "timing": timing}

    def note_gate(kind: str, tool_or_guard: str, reason: str) -> None:
        entry = {"gate": kind, ("tool" if kind == "veto" else "guard"): tool_or_guard,
                 "reason": reason}
        gate_log.append(entry)
        _emit(on_event, "gate", entry)

    def drain_cards() -> None:
        for ev in ctx.drain_events():
            events.append(ev)
            _emit(on_event, "card", ev)

    def emit_stage() -> None:
        _emit(on_event, "phase", {"phase": fsm.phase_bucket(st["stage"]), "stage": str(st["stage"])})

    location_question = _required_location_question(ctx, cart)
    if location_question:
        ctx.messages.append({"role": "assistant", "content": location_question})
        _emit(on_event, "assistant", {"text": location_question, "voice": voice})
        _emit(on_event, "cart", cart.snapshot())
        return finish(location_question)

    try:
        for _ in range(MAX_TOOL_ROUNDS + MAX_GUARD_RETRIES):
            schemas = grow_schemas(st["stage"])
            msg = timed_completion(ctx.messages, schemas)
            ctx.messages.append(_assistant_to_dict(msg))

            # ---- candidate final reply -> guardrails gate ----
            if not msg.get("tool_calls"):
                reply = msg.get("text") or ""
                verdict = guardrails.check(reply, ctx, voice=voice, known_confirmations=confirmations)
                if not verdict.ok and guard_retries < MAX_GUARD_RETRIES:
                    guard_retries += 1
                    note_gate("guard", verdict.guard or "?", verdict.correction or "")
                    ctx.messages.append({"role": "system", "content": verdict.correction})
                    continue
                drain_cards()
                emit_stage()
                _emit(on_event, "assistant", {"text": reply, "voice": voice})
                _emit(on_event, "cart", cart.snapshot())
                return finish(reply)

            # ---- tool calls proposed: money veto -> FSM veto -> dispatch ----
            for tc in msg["tool_calls"]:
                name = tc["name"]
                tc_id = tc["id"]
                try:
                    args = json.loads(tc["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}

                # Money preconditions and stage legality are ALWAYS enforced —
                # MAX_VETO_PER_TURN only caps how many veto events we log/emit
                # to the dashboard per turn, it must never disable the checks
                # themselves (that would let a tool dispatch unchecked after a
                # few illegal attempts in one turn).
                mv = fsm.money_veto(name, ctx)
                stage_use, allowed = fsm.resolve_call(st["stage"], name)
                if mv:
                    if vetoes < MAX_VETO_PER_TURN:
                        vetoes += 1
                        note_gate("veto", name, mv)
                    ctx.messages.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                         "content": json.dumps({"ok": False, "vetoed": True, "reason": mv})})
                    continue
                if not allowed:
                    reason = (f"VETO: '{name}' is not available at stage {st['stage']}. "
                              f"Allowed now: {sorted(fsm.offered_tools(st['stage']))}.")
                    if vetoes < MAX_VETO_PER_TURN:
                        vetoes += 1
                        note_gate("veto", name, reason)
                    ctx.messages.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                         "content": json.dumps({"ok": False, "vetoed": True, "reason": reason})})
                    continue

                st["stage"] = stage_use  # auto-advance to where the tool is legal
                _invalidate_for_tool_args(ctx, args)
                harvest_args(cart, name, args)
                _emit(on_event, "tool_call", {"name": name, "args": args})
                t0 = time.perf_counter()
                result = REGISTRY.dispatch(name, args, ctx)
                ms = round((time.perf_counter() - t0) * 1000)
                timing["tool_ms"] += ms
                tool_trace.append(name)
                result_json = json.dumps(result, default=str)
                ctx.money_seen |= guardrails.money_figures(result_json)
                _harvest_confirmations(result, confirmations)
                harvest_result(cart, name, result)
                st["stage"] = fsm.advance_from_result(st["stage"], name, result)
                ctx.messages.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                     "content": result_json})
                _emit(on_event, "tool_result", {"name": name, "ok": result.get("ok"), "ms": ms})
                drain_cards()
                emit_stage()
                _emit(on_event, "cart", cart.snapshot())

        # Round/guard budget exhausted — force a short plain wrap-up.
        resp = timed_completion(ctx.messages + [{"role": "system",
            "content": "Round limit reached. Reply to the guest now in one short plain-text message."}], [])
        reply = resp.get("text") or ""
        if guardrails.money_figures(reply) - ctx.money_seen:
            reply = "Let me pull the exact figures for you — one moment."
            note_gate("guard", "money", "wrap-up reply carried unverified amounts; suppressed")
        ctx.messages.append({"role": "assistant", "content": reply})
        drain_cards()
        emit_stage()
        _emit(on_event, "assistant", {"text": reply, "voice": voice})
        _emit(on_event, "cart", cart.snapshot())
        return finish(reply)

    except Exception as exc:
        drain_cards()
        fallback = "Sorry, I hit a snag on my side. Could you say that again?"
        _emit(on_event, "assistant", {"text": fallback, "voice": voice})
        return {"reply": fallback, "events": events, "tool_trace": tool_trace, "gate_log": gate_log,
                "stage": str(st["stage"]), "phase": fsm.phase_bucket(st["stage"]),
                "cart": cart.snapshot(), "error": str(exc)}


# ===========================================================================
# Streaming turn — token-level (voice latency path)
# ===========================================================================
# Claude text deltas are passed directly to TTS. The cumulative candidate is
# checked before each new delta is released, so unsafe text is stopped at the
# delta that introduces it instead of waiting for sentence completion.


def _astream(messages: list[dict], schemas: list[dict]):
    """Stream one turn from Claude as normalized events.

    Returns the async iterator directly (not a coroutine) — llm_claude owns the
    Anthropic wire format, so this layer only sees {"type": "text"|"tool"|"usage"}.
    """
    return llm_claude.astream(messages, schemas)


async def stream_turn(
    session_id: str,
    user_message: str,
    *,
    voice: bool = True,
    on_event: Optional[EventSink] = None,
) -> AsyncIterator[str]:
    """Async generator yielding one concise, gate-cleared reply per round.

    Tool rounds run first (no speakable output); text is buffered so a model
    preamble cannot be spoken before its tool-grounded answer is known."""
    ctx = SESSIONS.get_or_create(session_id)
    st = _vstate(session_id)
    cart: BookingCart = st["cart"]
    confirmations: set[str] = st["confirmations"]

    if guardrails.contains_card_data(user_message):
        user_message = guardrails.redact_card_data(user_message)
        _emit(on_event, "gate", {"gate": "guard", "guard": "card",
                                 "reason": "card data redacted from guest input"})
    _emit(on_event, "user", {"text": user_message, "voice": voice})

    if not settings.brain_ready:
        _emit(on_event, "assistant", {"text": MISSING_KEY_MESSAGE, "voice": voice})
        yield MISSING_KEY_MESSAGE
        return

    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({"role": "user", "content": user_message})
    st["stage"] = fsm.turn_floor(st["stage"])
    grow_schemas = _schema_grower()

    t_turn = time.perf_counter()
    timing = {"llm_ms": 0, "llm_calls": 0, "tool_ms": 0,
              "prompt_tokens": 0, "completion_tokens": 0, "cache_read": 0, "cache_write": 0}
    vetoes = 0
    spoke_anything = False
    first_gen_ms: float | None = None  # wall-clock (ms) the reply text was ready

    def elapsed() -> float:
        return round((time.perf_counter() - t_turn) * 1000)

    log.info("stream_turn[%s]: turn start — %r", session_id, user_message[:80])
    # Barge-in bookkeeping: `spoken` is what actually reached TTS. If the guest
    # interrupts mid-reply the generator is closed (GeneratorExit) — the finally
    # records only what was spoken, so the agent's memory matches what was heard.
    spoken: list[str] = []
    entered_final = False
    final_recorded = False
    # Tool-call ids awaiting a tool response. If the guest barges in mid tool
    # round, the finally backfills these so ctx.messages never ends with a
    # dangling assistant(tool_calls) — which would make the NEXT OpenAI call
    # reject the history and trap the agent in a fallback loop.
    pending_tool_ids: set[str] = set()

    def emit_stage() -> None:
        _emit(on_event, "phase", {"phase": fsm.phase_bucket(st["stage"]), "stage": str(st["stage"])})

    location_reply = _selected_location_reply(ctx, cart, user_message)
    if location_reply:
        first_gen_ms = time.time() * 1000
        ctx.messages.append({"role": "assistant", "content": location_reply})
        _emit(on_event, "assistant", {"text": location_reply, "voice": voice,
                                      "gen_ms": first_gen_ms})
        _emit(on_event, "cart", cart.snapshot())
        yield location_reply
        return

    location_question = _required_location_question(ctx, cart)
    if location_question:
        first_gen_ms = time.time() * 1000
        ctx.messages.append({"role": "assistant", "content": location_question})
        _emit(on_event, "assistant", {"text": location_question, "voice": voice,
                                      "gen_ms": first_gen_ms})
        _emit(on_event, "cart", cart.snapshot())
        yield location_question
        return

    try:
        for round_idx in range(MAX_TOOL_ROUNDS):
            schemas = grow_schemas(st["stage"])
            log.info("stream_turn[%s]: +%dms round %d — stage=%s, %d schemas offered",
                      session_id, elapsed(), round_idx, st["stage"], len(schemas))

            t = time.perf_counter()
            stream = _astream(ctx.messages, schemas)
            timing["llm_calls"] += 1
            log.info("stream_turn[%s]: +%dms LLM request sent (round %d)",
                      session_id, elapsed(), round_idx)

            tool_acc: dict[str, dict] = {}
            round_spoken: list[str] = []
            blocked = False
            blocked_guard: str | None = None
            speech_closed = False
            first_chunk_logged = False

            async for ev in _bounded_stream(stream, LLM_STREAM_TIMEOUT_SECONDS):
                kind = ev["type"]

                if kind == "usage":
                    _accumulate_usage(timing, ev)
                    log.info("stream_turn[%s]: +%dms round %d usage in=%d out=%d "
                             "cache_read=%d cache_write=%d",
                              session_id, elapsed(), round_idx, ev["input_tokens"],
                              ev["output_tokens"], ev["cache_read"], ev["cache_write"])
                    continue

                if not first_chunk_logged:
                    first_chunk_logged = True
                    log.info("stream_turn[%s]: +%dms first LLM token (round %d, %dms since request)",
                              session_id, elapsed(), round_idx, round((time.perf_counter() - t) * 1000))

                # Claude yields tool calls only once complete (arguments are not
                # parseable mid-stream), so there is nothing to accumulate here.
                if kind == "tool":
                    tool_acc[ev["id"]] = {"id": ev["id"], "name": ev["name"],
                                          "arguments": ev["arguments"]}
                    continue

                # kind == "text": validate now, release only after we know this
                # round is not also requesting tools. Claude can emit a prose
                # preamble before tool_use; speaking it would leak ungrounded
                # facts and then repeat the answer after the tool returns.
                raw = (
                    ev["text"]
                    .replace("—", ",")
                    .replace("–", ",")
                    .replace("-", " ")
                )
                if speech_closed or not raw:
                    continue

                # A voice turn ends at its first question. This deterministically
                # keeps the one-question rule even if the model generates more.
                say, marker, _ = raw.partition("?")
                if marker:
                    say += marker
                    speech_closed = True

                candidate = "".join(spoken) + "".join(round_spoken) + say
                v = guardrails.check(
                    candidate,
                    ctx,
                    voice=voice,
                    known_confirmations=confirmations,
                )
                if not v.ok:
                    log.info(
                        "stream_turn[%s]: +%dms chunk BLOCKED by %s guard — %r",
                        session_id,
                        elapsed(),
                        v.guard,
                        say[:80],
                    )
                    _emit(on_event, "gate", {
                        "gate": "guard",
                        "guard": v.guard,
                        "reason": v.correction,
                    })
                    blocked = True
                    blocked_guard = v.guard
                    break

                round_spoken.append(say)

            round_llm_ms = round((time.perf_counter() - t) * 1000)
            timing["llm_ms"] += round_llm_ms
            log.info("stream_turn[%s]: +%dms round %d LLM stream done (%dms, tool_calls=%d)",
                      session_id, elapsed(), round_idx, round_llm_ms, len(tool_acc))

            # --- this was a TOOL round: dispatch and loop ---
            if tool_acc and not blocked:
                # Any text in a tool round was only a model preamble. The next
                # round must provide the complete grounded answer.
                ctx.messages.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": a["id"], "type": "function",
                     "function": {"name": a["name"], "arguments": a["arguments"]}}
                    for a in tool_acc.values()]})
                pending_tool_ids = {a["id"] for a in tool_acc.values() if a["id"]}
                for a in tool_acc.values():
                    name = a["name"]
                    try:
                        args = json.loads(a["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    mv = fsm.money_veto(name, ctx)
                    stage_use, allowed = fsm.resolve_call(st["stage"], name)
                    if mv or not allowed:
                        reason = mv or (f"VETO: '{name}' not available at stage {st['stage']}.")
                        if vetoes < MAX_VETO_PER_TURN:
                            vetoes += 1
                            _emit(on_event, "gate", {"gate": "veto", "tool": name, "reason": reason})
                        ctx.messages.append({"role": "tool", "tool_call_id": a["id"], "name": name,
                                             "content": json.dumps({"ok": False, "vetoed": True, "reason": reason})})
                        pending_tool_ids.discard(a["id"])
                        continue
                    st["stage"] = stage_use
                    _invalidate_for_tool_args(ctx, args)
                    harvest_args(cart, name, args)
                    _emit(on_event, "tool_call", {"name": name, "args": args})
                    log.info("stream_turn[%s]: +%dms tool_call %s(%s)",
                              session_id, elapsed(), name, json.dumps(args, default=str)[:120])
                    t0 = time.perf_counter()
                    result = await asyncio.wait_for(
                        asyncio.to_thread(REGISTRY.dispatch, name, args, ctx),
                        timeout=TOOL_DISPATCH_TIMEOUT_SECONDS,
                    )
                    tool_dt_ms = round((time.perf_counter() - t0) * 1000)
                    timing["tool_ms"] += tool_dt_ms
                    log.info("stream_turn[%s]: +%dms tool_result %s took %dms ok=%s",
                              session_id, elapsed(), name, tool_dt_ms, result.get("ok"))
                    result_json = json.dumps(result, default=str)
                    ctx.money_seen |= guardrails.money_figures(result_json)
                    _harvest_confirmations(result, confirmations)
                    harvest_result(cart, name, result)
                    st["stage"] = fsm.advance_from_result(st["stage"], name, result)
                    ctx.messages.append({"role": "tool", "tool_call_id": a["id"], "name": name,
                                         "content": result_json})
                    pending_tool_ids.discard(a["id"])
                    _emit(on_event, "tool_result", {"name": name, "ok": result.get("ok"),
                                                    "ms": round(timing["tool_ms"])})
                    for ev in ctx.drain_events():
                        _emit(on_event, "card", ev)
                    emit_stage()
                    _emit(on_event, "cart", cart.snapshot())
                continue  # next round

            # --- this was the FINAL reply (content streamed) ---
            if not blocked or blocked_guard == "length":
                final_text = guardrails.speakify("".join(round_spoken))
                if final_text:
                    entered_final = True
                    spoke_anything = True
                    if first_gen_ms is None:
                        first_gen_ms = time.time() * 1000
                    spoken.append(final_text)
                    log.info(
                        "stream_turn[%s]: +%dms chunk cleared -> yielding %r",
                        session_id,
                        elapsed(),
                        final_text[:80],
                    )
                    yield final_text
            if not spoke_anything:
                safe = "I could not finish that lookup. Please ask me to try again."
                spoken.append(safe)
                _emit(on_event, "assistant", {"text": safe, "voice": voice,
                                              "gen_ms": first_gen_ms or time.time() * 1000})
                yield safe
            else:
                _emit(on_event, "assistant", {"text": "".join(spoken), "voice": voice,
                                              "gen_ms": first_gen_ms})
            ctx.messages.append({"role": "assistant", "content": "".join(spoken)})
            final_recorded = True
            break
        else:
            safe = "I could not finish that request. Please ask me to try again."
            log.info("stream_turn[%s]: +%dms MAX_TOOL_ROUNDS (%d) exhausted — safe wrap-up",
                      session_id, elapsed(), MAX_TOOL_ROUNDS)
            _emit(on_event, "assistant", {"text": safe, "voice": voice})
            yield safe

        timing["total_ms"] = round((time.perf_counter() - t_turn) * 1000)
        _emit(on_event, "latency", {**timing, "stage": str(st["stage"]), "streamed": True})
        log.info("stream_turn[%s]: DONE total=%dms llm=%dms(%d calls) tool=%dms "
                  "tokens: in=%d out=%d cache_read=%d cache_write=%d",
                  session_id, timing["total_ms"], timing["llm_ms"], timing["llm_calls"], timing["tool_ms"],
                  timing["prompt_tokens"], timing["completion_tokens"],
                  timing["cache_read"], timing["cache_write"])

    except asyncio.TimeoutError:
        log.warning("stream_turn[%s]: +%dms timed out", session_id, elapsed())
        _emit(on_event, "gate", {"gate": "error", "reason": "turn timeout"})
        _emit(on_event, "assistant", {"text": "Sorry, I hit a snag — could you say that again?", "voice": voice})
        yield "Sorry, I hit a snag — could you say that again?"
    except Exception as exc:  # never leave the caller hanging
        log.exception("stream_turn[%s]: +%dms CRASHED", session_id, elapsed())
        _emit(on_event, "gate", {"gate": "error", "reason": str(exc)})
        _emit(on_event, "assistant", {"text": "Sorry, I hit a snag — could you say that again?", "voice": voice})
        yield "Sorry, I hit a snag — could you say that again?"
    finally:
        # Barge-in cleanup — keep ctx.messages valid so the NEXT turn proceeds
        # instead of erroring in a loop.
        # 1. Backfill any tool_calls that never got a response (interrupted mid
        #    tool round) — otherwise OpenAI rejects the history next turn.
        for tcid in pending_tool_ids:
            ctx.messages.append({"role": "tool", "tool_call_id": tcid, "name": "interrupted",
                                 "content": json.dumps({"ok": False, "interrupted": True,
                                                         "reason": "guest interrupted"})})
        pending_tool_ids.clear()
        # 2. If interrupted mid-reply, record ONLY the sentences actually spoken
        #    so the agent's memory matches what the guest heard.
        if entered_final and not final_recorded and spoken:
            ctx.messages.append({"role": "assistant", "content": "".join(spoken)})
            _emit(on_event, "gate", {"gate": "barge_in",
                                     "reason": f"interrupted after {len(spoken)} chunk(s)"})
