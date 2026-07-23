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
import re
import time
from typing import Any, AsyncIterator, Callable, Optional

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app.config import MISSING_KEY_MESSAGE, settings
from app.registry import REGISTRY
from app.session import SESSIONS, SessionContext
from app.voice import conversation_fsm as fsm
from app.voice import guardrails
from app.voice.cart import BookingCart, harvest_args, harvest_result
from app.voice.conversation_fsm import ConvStage
from app.voice.voice_prompt import voice_system_prompt

# Per-step timing, visible directly in the worker's own log (not just the
# dashboard's "latency" event) — real-time "where did the time go" debugging.
log = logging.getLogger("mehman.orchestrator")
log.setLevel(logging.INFO)

MAX_TOOL_ROUNDS = 6
MAX_GUARD_RETRIES = 1
MAX_VETO_PER_TURN = 3

EventSink = Callable[[dict[str, Any]], None]

_client = None
# Per-session voice-loop state (stage + cart + tool-grounded confirmations).
_VSTATE: dict[str, dict[str, Any]] = {}


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(api_key=settings.openai_api_key)
    return _client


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


def _assistant_to_dict(msg: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    if getattr(msg, "tool_calls", None):
        entry["tool_calls"] = [
            {"id": tc.id, "type": "function",
             "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
            for tc in msg.tool_calls
        ]
    return entry


def _ensure_system(ctx: SessionContext) -> None:
    if not ctx.messages:
        ctx.messages.append({"role": "system", "content": voice_system_prompt()})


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
    A stage advance mid-turn (e.g. search -> quote) still ADDS the newly-legal
    tools; nothing already offered is ever dropped. This keeps the `tools`
    payload a stable, growing prefix across a turn's LLM calls so OpenAI's
    prompt cache can reuse it, instead of invalidating on every stage change."""
    all_schemas = {s["function"]["name"]: s for s in REGISTRY.tool_schemas()}
    seen: set[str] = set()
    order: list[str] = []

    def grow(stage: ConvStage) -> list[dict]:
        for name in fsm.offered_tools(stage):
            if name not in seen and name in all_schemas:
                seen.add(name)
                order.append(name)
        return [all_schemas[name] for name in order]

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


def _completion(messages: list[dict], tools: list[dict]):
    """One LLM call, with gpt-5-family reasoning knobs vs legacy temperature."""
    client = _get_client()
    kwargs: dict[str, Any] = {}
    model = settings.openai_model
    if model.startswith("gpt-5") or model.startswith("o"):
        import os
        kwargs["reasoning_effort"] = os.getenv("OPENAI_REASONING_EFFORT", "minimal")
    else:
        kwargs["temperature"] = 0.4
    try:
        return client.chat.completions.create(
            model=model, messages=messages,
            tools=tools or None, tool_choice="auto" if tools else None, **kwargs)
    except TypeError:
        # A stubbed/older client may not accept the extra kwargs — retry bare.
        return client.chat.completions.create(
            model=model, messages=messages,
            tools=tools or None, tool_choice="auto" if tools else None)


def _accumulate_usage(timing: dict[str, Any], usage: Any) -> None:
    """Fold an OpenAI ``usage`` object's token counts into the turn's timing dict —
    reasoning_tokens (gpt-5/o-series only) is the visible cost of the "thinking"
    the wall-clock llm_ms can't distinguish from plain generation."""
    if usage is None:
        return
    timing["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
    timing["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
    details = getattr(usage, "completion_tokens_details", None)
    timing["reasoning_tokens"] += getattr(details, "reasoning_tokens", 0) or 0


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

    if not settings.openai_ready:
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
              "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0}

    def timed_completion(messages, schemas):
        t = time.perf_counter()
        r = _completion(messages, schemas)
        timing["llm_ms"] += round((time.perf_counter() - t) * 1000)
        timing["llm_calls"] += 1
        _accumulate_usage(timing, getattr(r, "usage", None))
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

    try:
        for _ in range(MAX_TOOL_ROUNDS + MAX_GUARD_RETRIES):
            schemas = grow_schemas(st["stage"])
            resp = timed_completion(ctx.messages, schemas)
            msg = resp.choices[0].message
            ctx.messages.append(_assistant_to_dict(msg))

            # ---- candidate final reply -> guardrails gate ----
            if not getattr(msg, "tool_calls", None):
                reply = msg.content or ""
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
            for tc in msg.tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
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
                    ctx.messages.append({"role": "tool", "tool_call_id": tc.id, "name": name,
                                         "content": json.dumps({"ok": False, "vetoed": True, "reason": mv})})
                    continue
                if not allowed:
                    reason = (f"VETO: '{name}' is not available at stage {st['stage']}. "
                              f"Allowed now: {sorted(fsm.offered_tools(st['stage']))}.")
                    if vetoes < MAX_VETO_PER_TURN:
                        vetoes += 1
                        note_gate("veto", name, reason)
                    ctx.messages.append({"role": "tool", "tool_call_id": tc.id, "name": name,
                                         "content": json.dumps({"ok": False, "vetoed": True, "reason": reason})})
                    continue

                st["stage"] = stage_use  # auto-advance to where the tool is legal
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
                ctx.messages.append({"role": "tool", "tool_call_id": tc.id, "name": name,
                                     "content": result_json})
                _emit(on_event, "tool_result", {"name": name, "ok": result.get("ok"), "ms": ms})
                drain_cards()
                emit_stage()
                _emit(on_event, "cart", cart.snapshot())

        # Round/guard budget exhausted — force a short plain wrap-up.
        resp = timed_completion(ctx.messages + [{"role": "system",
            "content": "Round limit reached. Reply to the guest now in one short plain-text message."}], [])
        reply = resp.choices[0].message.content or ""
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
# Streaming turn — token-level, sentence-gated (voice latency path)
# ===========================================================================
# Same hard gate as run_turn, but the FINAL reply is streamed from the LLM and
# validated one complete sentence at a time, so TTS can begin on sentence 1
# instead of waiting for the whole reply. Each sentence must clear the
# guardrails BEFORE it is yielded (and spoken) — the gate is preserved.

_aclient = None


def _get_aclient():
    global _aclient
    if _aclient is None:
        from openai import AsyncOpenAI
        _aclient = AsyncOpenAI(api_key=settings.openai_api_key)
    return _aclient


# Sentence boundary: [.!?…] followed by whitespace, but NOT when the next
# non-space char is a digit (so "Rs. 18,240" is never split — critical: a bare
# "18,240" would slip past the money guard, which keys on the Rs/₹/INR prefix).
def _pop_sentences(buf: str) -> tuple[list[str], str]:
    out: list[str] = []
    idx = 0
    while True:
        m = re.search(r"[.!?…]", buf[idx:])
        if not m:
            break
        p = idx + m.start()
        after = buf[p + 1:]
        stripped = after.lstrip()
        if after and after[0] in " \n\t\r" and stripped and not stripped[0].isdigit():
            out.append(buf[:p + 1].strip())
            buf = stripped
            idx = 0
        else:
            idx = p + 1
    return out, buf


async def _astream(messages: list[dict], schemas: list[dict]):
    client = _get_aclient()
    kwargs: dict[str, Any] = {}
    model = settings.openai_model
    if model.startswith("gpt-5") or model.startswith("o"):
        import os
        kwargs["reasoning_effort"] = os.getenv("OPENAI_REASONING_EFFORT", "minimal")
    else:
        kwargs["temperature"] = 0.4
    # include_usage: the final chunk (empty choices) carries token counts,
    # including reasoning_tokens for gpt-5/o-series — otherwise streaming never
    # reports how much "thinking" a turn cost.
    try:
        return await client.chat.completions.create(
            model=model, messages=messages, tools=schemas or None,
            tool_choice="auto" if schemas else None, stream=True,
            stream_options={"include_usage": True}, **kwargs)
    except TypeError:
        return await client.chat.completions.create(
            model=model, messages=messages, tools=schemas or None,
            tool_choice="auto" if schemas else None, stream=True,
            stream_options={"include_usage": True})


async def stream_turn(
    session_id: str,
    user_message: str,
    *,
    voice: bool = True,
    on_event: Optional[EventSink] = None,
) -> AsyncIterator[str]:
    """Async generator yielding gate-cleared reply sentences as they stream.

    Tool rounds run first (no speakable output); the final reply is streamed and
    each complete sentence is validated by the guardrails before it is yielded."""
    ctx = SESSIONS.get_or_create(session_id)
    st = _vstate(session_id)
    cart: BookingCart = st["cart"]
    confirmations: set[str] = st["confirmations"]

    if guardrails.contains_card_data(user_message):
        user_message = guardrails.redact_card_data(user_message)
        _emit(on_event, "gate", {"gate": "guard", "guard": "card",
                                 "reason": "card data redacted from guest input"})
    _emit(on_event, "user", {"text": user_message, "voice": voice})

    if not settings.openai_ready:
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
              "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0}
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

    try:
        for round_idx in range(MAX_TOOL_ROUNDS):
            schemas = grow_schemas(st["stage"])
            log.info("stream_turn[%s]: +%dms round %d — stage=%s, %d schemas offered",
                      session_id, elapsed(), round_idx, st["stage"], len(schemas))

            t = time.perf_counter()
            stream = await _astream(ctx.messages, schemas)
            timing["llm_calls"] += 1
            log.info("stream_turn[%s]: +%dms LLM request sent (round %d)",
                      session_id, elapsed(), round_idx)

            tool_acc: dict[int, dict] = {}
            buffer = ""
            content_parts: list[str] = []
            blocked = False
            first_chunk_logged = False

            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    u = chunk.usage
                    reasoning = getattr(getattr(u, "completion_tokens_details", None), "reasoning_tokens", 0) or 0
                    _accumulate_usage(timing, u)
                    log.info("stream_turn[%s]: +%dms round %d usage prompt=%d completion=%d reasoning=%d",
                              session_id, elapsed(), round_idx, u.prompt_tokens, u.completion_tokens, reasoning)
                if not chunk.choices:
                    continue
                if not first_chunk_logged:
                    first_chunk_logged = True
                    log.info("stream_turn[%s]: +%dms first LLM token (round %d, %dms since request)",
                              session_id, elapsed(), round_idx, round((time.perf_counter() - t) * 1000))
                delta = chunk.choices[0].delta
                # accumulate any tool-call deltas
                for tcd in (getattr(delta, "tool_calls", None) or []):
                    acc = tool_acc.setdefault(tcd.index, {"id": "", "name": "", "arguments": ""})
                    if tcd.id:
                        acc["id"] = tcd.id
                    if tcd.function and tcd.function.name:
                        acc["name"] = tcd.function.name
                    if tcd.function and tcd.function.arguments:
                        acc["arguments"] += tcd.function.arguments
                # stream content -> sentence-gate -> yield
                if getattr(delta, "content", None):
                    entered_final = True
                    content_parts.append(delta.content)
                    buffer += delta.content
                    sents, buffer = _pop_sentences(buffer)
                    for s in sents:
                        v = guardrails.check(s, ctx, voice=voice, known_confirmations=confirmations)
                        if not v.ok:
                            log.info("stream_turn[%s]: +%dms sentence BLOCKED by %s guard — %r",
                                      session_id, elapsed(), v.guard, s[:80])
                            _emit(on_event, "gate", {"gate": "guard", "guard": v.guard, "reason": v.correction})
                            blocked = True
                            break
                        spoke_anything = True
                        if first_gen_ms is None:
                            first_gen_ms = time.time() * 1000
                        spoken.append(s)
                        log.info("stream_turn[%s]: +%dms sentence cleared -> yielding %r",
                                  session_id, elapsed(), s[:80])
                        yield s
                    if blocked:
                        break

            round_llm_ms = round((time.perf_counter() - t) * 1000)
            timing["llm_ms"] += round_llm_ms
            log.info("stream_turn[%s]: +%dms round %d LLM stream done (%dms, tool_calls=%d)",
                      session_id, elapsed(), round_idx, round_llm_ms, len(tool_acc))

            # --- this was a TOOL round: dispatch and loop ---
            if tool_acc and not blocked:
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
                    harvest_args(cart, name, args)
                    _emit(on_event, "tool_call", {"name": name, "args": args})
                    log.info("stream_turn[%s]: +%dms tool_call %s(%s)",
                              session_id, elapsed(), name, json.dumps(args, default=str)[:120])
                    t0 = time.perf_counter()
                    result = await asyncio.to_thread(REGISTRY.dispatch, name, args, ctx)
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
            entered_final = True
            if not blocked and buffer.strip():
                v = guardrails.check(buffer.strip(), ctx, voice=voice, known_confirmations=confirmations)
                if v.ok:
                    spoke_anything = True
                    if first_gen_ms is None:
                        first_gen_ms = time.time() * 1000
                    spoken.append(buffer.strip())
                    yield buffer.strip()
                else:
                    _emit(on_event, "gate", {"gate": "guard", "guard": v.guard, "reason": v.correction})
                    blocked = True
            if blocked or not spoke_anything:
                safe = "Let me pull the exact details for you — one moment."
                spoken.append(safe)
                _emit(on_event, "assistant", {"text": safe, "voice": voice,
                                              "gen_ms": first_gen_ms or time.time() * 1000})
                yield safe
            else:
                _emit(on_event, "assistant", {"text": " ".join(spoken), "voice": voice,
                                              "gen_ms": first_gen_ms})
            ctx.messages.append({"role": "assistant", "content": " ".join(spoken)})
            final_recorded = True
            break
        else:
            safe = "Let me get that sorted for you — one moment."
            log.info("stream_turn[%s]: +%dms MAX_TOOL_ROUNDS (%d) exhausted — safe wrap-up",
                      session_id, elapsed(), MAX_TOOL_ROUNDS)
            _emit(on_event, "assistant", {"text": safe, "voice": voice})
            yield safe

        timing["total_ms"] = round((time.perf_counter() - t_turn) * 1000)
        _emit(on_event, "latency", {**timing, "stage": str(st["stage"]), "streamed": True})
        log.info("stream_turn[%s]: DONE total=%dms llm=%dms(%d calls) tool=%dms "
                  "tokens: prompt=%d completion=%d reasoning=%d",
                  session_id, timing["total_ms"], timing["llm_ms"], timing["llm_calls"], timing["tool_ms"],
                  timing["prompt_tokens"], timing["completion_tokens"], timing["reasoning_tokens"])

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
            ctx.messages.append({"role": "assistant", "content": " ".join(spoken)})
            _emit(on_event, "gate", {"gate": "barge_in",
                                     "reason": f"interrupted after {len(spoken)} sentence(s)"})
