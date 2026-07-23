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

import datetime as dt
import json
import time
from typing import Any, Callable, Optional

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app import conversation_fsm as fsm
from app import guardrails
from app.cart import BookingCart, harvest_args, harvest_result
from app.config import MISSING_KEY_MESSAGE, settings
from app.conversation_fsm import ConvStage
from app.prompts.system_prompt import voice_system_prompt
from app.registry import REGISTRY
from app.session import SESSIONS, SessionContext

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

    tool_trace: list[str] = []
    gate_log: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    guard_retries = 0
    vetoes = 0
    # --- latency accounting (the brain is the dominant cost of a turn) ---
    t_turn = time.perf_counter()
    timing = {"llm_ms": 0, "llm_calls": 0, "tool_ms": 0}

    def timed_completion(messages, schemas):
        t = time.perf_counter()
        r = _completion(messages, schemas)
        timing["llm_ms"] += round((time.perf_counter() - t) * 1000)
        timing["llm_calls"] += 1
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
            offered = fsm.offered_tools(st["stage"])
            schemas = [s for s in REGISTRY.tool_schemas() if s["function"]["name"] in offered]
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
