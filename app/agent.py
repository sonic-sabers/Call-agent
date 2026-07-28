"""OpenAI tool-calling loop.

Sends system prompt + conversation + tool specs to OpenAI. When the model asks
for tool calls, dispatches them through the shared REGISTRY, appends the results,
and loops until the model returns a final message (capped to avoid runaway).
Conversation + booking context is kept per session in SESSIONS.
"""

from __future__ import annotations

import json
import re
from typing import Any

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app.config import MISSING_KEY_MESSAGE, settings
from app.registry import REGISTRY
from app.session import SESSIONS, SessionContext
from app.system_prompt import SYSTEM_PROMPT

MAX_TOOL_ROUNDS = 6

# Law 1 guard: money must come from tools, never the model's own arithmetic.
# We track every rupee figure tools return and reject any figure in a reply that
# a tool didn't produce, forcing the model to re-derive it via a tool.
_MONEY_RE = re.compile(r"(?:rs\.?|₹|inr)\s*([\d][\d,]*)", re.I)
_MONEY_CORRECTION = (
    "STOP: your last reply stated a rupee amount that no tool returned this "
    "conversation. You must never calculate or estimate money yourself. Call "
    "quote_price (or the relevant pricing tool) to get the exact figure, then "
    "restate using ONLY amounts a tool returned. Do not invent or round money."
)


def _money_figures(text: str) -> set[str]:
    """Normalised rupee amounts in a string (digits only, commas stripped)."""
    return {m.group(1).replace(",", "").lstrip("0") or "0" for m in _MONEY_RE.finditer(text or "")}

_client = None


def _get_client():
    """Lazily construct the OpenAI client so the app boots without a key."""
    global _client
    if _client is None:
        from openai import OpenAI

        _client = OpenAI(api_key=settings.openai_api_key)
    return _client


def _rehydrate(ctx: SessionContext) -> None:
    """Rebuild an empty in-memory session from the stored conversation so a
    page refresh (or a server restart) doesn't lose messages or context."""
    if ctx.messages:
        return
    from app.domain.store import conversation_store  # lazy to avoid import cycle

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
    ctx.special_requests = list(doc.get("special_requests") or ctx.special_requests)
    ctx.payment_failures = int(doc.get("payment_failures") or ctx.payment_failures)
    ctx.upgrade_nudge_used = doc.get("upgrade_nudge_used", ctx.upgrade_nudge_used)


def _ensure_system(ctx: SessionContext) -> None:
    if not ctx.messages:
        ctx.messages.append({"role": "system", "content": SYSTEM_PROMPT})


def _assistant_to_dict(msg: Any) -> dict[str, Any]:
    """Normalise an OpenAI assistant message into a history-safe dict."""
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


def run_agent(session_id: str, user_message: str) -> dict[str, Any]:
    """Run one guest turn. Returns {reply, events, tool_trace}."""
    ctx = SESSIONS.get_or_create(session_id)

    if not settings.openai_ready:
        return {"reply": MISSING_KEY_MESSAGE, "events": [], "tool_trace": []}

    _rehydrate(ctx)
    _ensure_system(ctx)
    ctx.messages.append({"role": "user", "content": user_message})

    tool_trace: list[str] = []
    money_corrections = 0
    try:
        client = _get_client()
        for _ in range(MAX_TOOL_ROUNDS):
            resp = client.chat.completions.create(
                model=settings.openai_model,
                messages=ctx.messages,
                tools=REGISTRY.tool_schemas(),
                tool_choice="auto",
                temperature=0.4,
            )
            msg = resp.choices[0].message
            ctx.messages.append(_assistant_to_dict(msg))

            if not getattr(msg, "tool_calls", None):
                reply = msg.content or ""
                # Law 1 guard: every rupee figure in the reply must have come
                # from a tool. If not, force one re-derivation via a tool.
                unverified = _money_figures(reply) - ctx.money_seen
                if unverified and money_corrections < 1:
                    money_corrections += 1
                    ctx.messages.append({"role": "system", "content": _MONEY_CORRECTION})
                    continue
                return {
                    "reply": reply,
                    "events": ctx.drain_events(),
                    "tool_trace": tool_trace,
                    "unverified_amounts": sorted(unverified),
                }

            # Dispatch every requested tool call and feed results back.
            for tc in msg.tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                result = REGISTRY.dispatch(name, args, ctx)
                tool_trace.append(name)
                result_json = json.dumps(result, default=str)
                ctx.money_seen |= _money_figures(result_json)  # record tool figures
                ctx.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": name,
                    "content": result_json,
                })

        # Hit the round cap — ask the model to wrap up in plain text.
        resp = client.chat.completions.create(
            model=settings.openai_model,
            messages=ctx.messages + [{
                "role": "system",
                "content": "Round limit reached. Reply to the guest now in plain text.",
            }],
            temperature=0.4,
        )
        reply = resp.choices[0].message.content or ""
        ctx.messages.append({"role": "assistant", "content": reply})
        return {"reply": reply, "events": ctx.drain_events(), "tool_trace": tool_trace}

    except Exception as exc:  # never leak a stack trace to the guest
        return {
            "reply": "Sorry, I hit a snag on my side. Could you try that again?",
            "events": ctx.drain_events(),
            "tool_trace": tool_trace,
            "error": str(exc),
        }
