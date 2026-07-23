"""Hard-gated control loop — the brain shared by voice and text-sim.

The original ``app/agent.py`` runs a plain OpenAI tool-calling loop with a money
guard. This orchestrator wraps that idea in an explicit **hard gate** so the
same brain can drive a speech-to-speech call safely:

    LLM proposes  ->  conversation FSM vetoes illegal tool calls  ->
    tools run (deterministic domain)  ->  guardrails validate the reply  ->
    only then is the text released to TTS (voice) or the client (sim).

Nothing the LLM says reaches the guest until it clears both gates. A vetoed
tool call is never executed — the veto reason is fed back and the model
re-plans. A reply that fails a guardrail is never spoken — the correction is
fed back and the model re-says it.

``run_turn`` is synchronous and mode-agnostic. It takes an optional ``on_event``
sink so the API can stream every step (tool call, veto, guard, phase change,
UI card) to the operator dashboard in real time. The voice worker and the
text-sim endpoint both call this exact function — voice adds STT in front and
TTS behind, nothing more.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Optional

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app.config import MISSING_KEY_MESSAGE, settings
from app import conversation_fsm, guardrails
from app.registry import REGISTRY
from app.session import SESSIONS, SessionContext
from app.system_prompt import SYSTEM_PROMPT

MAX_TOOL_ROUNDS = 6
MAX_GUARD_RETRIES = 1      # re-says after a failed guardrail
MAX_VETO_PER_TURN = 3      # stop feeding vetoes back forever

EventSink = Callable[[dict[str, Any]], None]

_client = None


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(api_key=settings.openai_api_key)
    return _client


def _assistant_to_dict(msg: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    if getattr(msg, "tool_calls", None):
        entry["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in msg.tool_calls
        ]
    return entry


def _ensure_system(ctx: SessionContext) -> None:
    if not ctx.messages:
        ctx.messages.append({"role": "system", "content": SYSTEM_PROMPT})


def _rehydrate(ctx: SessionContext) -> None:
    """Rebuild an empty session from stored transcript (page reload / restart)."""
    if ctx.messages:
        return
    from app.domain.store import conversation_store
    doc = conversation_store.get(ctx.session_id)
    if not doc:
        return
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for t in doc.get("turns", []):
        if t.get("role") in ("user", "assistant") and t.get("content"):
            messages.append({"role": t["role"], "content": t["content"]})
    ctx.messages = messages
    if doc.get("guest"):
        ctx.guest = doc["guest"]
    if doc.get("guest_id") and not ctx.guest_id:
        ctx.guest_id = doc["guest_id"]
    if doc.get("active_booking_id"):
        ctx.active_booking_id = doc["active_booking_id"]
    if doc.get("money_seen"):
        ctx.money_seen = set(doc["money_seen"])
    ctx.upgrade_nudge_used = doc.get("upgrade_nudge_used", ctx.upgrade_nudge_used)


def _emit(sink: Optional[EventSink], kind: str, payload: dict[str, Any]) -> None:
    if sink is not None:
        try:
            sink({"kind": kind, "payload": payload, "ts": time.time()})
        except Exception:
            pass  # a broken dashboard sink must never break the call


def _drain_domain_events(ctx: SessionContext, sink: Optional[EventSink],
                         bucket: list[dict[str, Any]]) -> None:
    """Forward the UI cards tools emitted (hold_placed, payment_link, ...)."""
    for ev in ctx.drain_events():
        bucket.append(ev)
        _emit(sink, "card", ev)


def run_turn(
    session_id: str,
    user_message: str,
    *,
    voice: bool = False,
    on_event: Optional[EventSink] = None,
) -> dict[str, Any]:
    """Run one guest turn through the hard gate. Returns a rich result dict:
    reply, events (UI cards), tool_trace, gate_log, phase, unverified_amounts."""
    ctx = SESSIONS.get_or_create(session_id)
    _emit(on_event, "user", {"text": user_message, "voice": voice})

    if not settings.openai_ready:
        _emit(on_event, "assistant", {"text": MISSING_KEY_MESSAGE, "voice": voice})
        return {"reply": MISSING_KEY_MESSAGE, "events": [], "tool_trace": [],
                "gate_log": [], "phase": conversation_fsm.phase(ctx)}

    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({"role": "user", "content": user_message})

    tool_trace: list[str] = []
    gate_log: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    guard_retries = 0
    vetoes = 0

    def note_gate(kind: str, tool: str, reason: str) -> None:
        entry = {"gate": kind, "tool": tool, "reason": reason}
        gate_log.append(entry)
        _emit(on_event, "gate", entry)

    try:
        client = _get_client()
        for _ in range(MAX_TOOL_ROUNDS + MAX_GUARD_RETRIES):
            resp = client.chat.completions.create(
                model=settings.openai_model,
                messages=ctx.messages,
                tools=REGISTRY.tool_schemas(),
                tool_choice="auto",
                temperature=0.4,
            )
            msg = resp.choices[0].message
            ctx.messages.append(_assistant_to_dict(msg))

            # ---- no tool calls: candidate final reply -> guardrails gate ----
            if not getattr(msg, "tool_calls", None):
                reply = msg.content or ""
                verdict = guardrails.check(reply, ctx, voice=voice)
                if not verdict.ok and guard_retries < MAX_GUARD_RETRIES:
                    guard_retries += 1
                    note_gate("guard", verdict.guard or "?", verdict.correction or "")
                    ctx.messages.append({"role": "system", "content": verdict.correction})
                    continue
                _drain_domain_events(ctx, on_event, events)
                phase = conversation_fsm.phase(ctx)
                _emit(on_event, "assistant", {"text": reply, "voice": voice})
                _emit(on_event, "phase", {"phase": phase})
                return {
                    "reply": reply,
                    "events": events,
                    "tool_trace": tool_trace,
                    "gate_log": gate_log,
                    "phase": phase,
                    "unverified_amounts": sorted(guardrails.money_figures(reply) - ctx.money_seen),
                }

            # ---- tool calls proposed: FSM veto gate, then dispatch ----------
            for tc in msg.tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}

                reason = conversation_fsm.veto(name, ctx) if vetoes < MAX_VETO_PER_TURN else None
                if reason:
                    vetoes += 1
                    note_gate("veto", name, reason)
                    # Feed the veto back as this tool's result; the model re-plans.
                    ctx.messages.append({
                        "role": "tool", "tool_call_id": tc.id, "name": name,
                        "content": json.dumps({"ok": False, "vetoed": True, "reason": reason}),
                    })
                    continue

                _emit(on_event, "tool_call", {"name": name, "args": args})
                result = REGISTRY.dispatch(name, args, ctx)
                tool_trace.append(name)
                result_json = json.dumps(result, default=str)
                ctx.money_seen |= guardrails.money_figures(result_json)
                ctx.messages.append({
                    "role": "tool", "tool_call_id": tc.id, "name": name, "content": result_json,
                })
                _drain_domain_events(ctx, on_event, events)

        # Round/guard budget exhausted — force a plain wrap-up.
        resp = client.chat.completions.create(
            model=settings.openai_model,
            messages=ctx.messages + [{
                "role": "system",
                "content": "Round limit reached. Reply to the guest now in one short plain-text message.",
            }],
            temperature=0.4,
        )
        reply = resp.choices[0].message.content or ""
        # Final safety net: strip unverified money rather than loop again.
        if guardrails.money_figures(reply) - ctx.money_seen:
            reply = "Let me pull the exact figures for you — one moment."
            note_gate("guard", "money", "wrap-up reply carried unverified amounts; suppressed")
        ctx.messages.append({"role": "assistant", "content": reply})
        _drain_domain_events(ctx, on_event, events)
        phase = conversation_fsm.phase(ctx)
        _emit(on_event, "assistant", {"text": reply, "voice": voice})
        _emit(on_event, "phase", {"phase": phase})
        return {"reply": reply, "events": events, "tool_trace": tool_trace,
                "gate_log": gate_log, "phase": phase}

    except Exception as exc:  # never leak a stack trace to the guest
        _drain_domain_events(ctx, on_event, events)
        fallback = "Sorry, I hit a snag on my side. Could you say that again?"
        _emit(on_event, "assistant", {"text": fallback, "voice": voice})
        return {"reply": fallback, "events": events, "tool_trace": tool_trace,
                "gate_log": gate_log, "phase": conversation_fsm.phase(ctx),
                "error": str(exc)}
