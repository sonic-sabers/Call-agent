"""Output guardrails — the last gate before a reply is spoken (or sent).

The orchestrator's flow is: LLM proposes -> conversation FSM vetoes illegal
tool calls -> guardrails validate the final text -> TTS speaks it. This module
is that final validation. Each guardrail either PASSES the text, REWRITES it
(safe, mechanical fixes like trimming for voice), or REJECTS it with a
correction the model must act on before anything is spoken.

Guardrails here (all deterministic, no LLM):

  * money_guard        — Law 1: every rupee figure spoken must have come from a
                          tool this conversation. Ported from the original agent
                          loop; the single most important guard.
  * confirmation_guard — Law 5: never say a booking is "confirmed"/"booked" text
                          unless a payment has actually succeeded (checked against
                          live booking state, not the model's word).
  * voice_length_guard — spoken replies must be short. Long, list-heavy text that
                          reads fine on WhatsApp is unbearable over voice, so we
                          flag over-long replies back to the model to re-say
                          briefly. Only active in voice mode.

A guardrail result is (ok, text, correction). ok=False means: do not speak;
feed ``correction`` back to the model as a system turn and let it retry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from app.domain.state import S

# --- money figures ----------------------------------------------------------
# Matches "Rs 1,500", "₹1500", "INR 2,00,000" — the shapes the agent emits.
_MONEY_RE = re.compile(r"(?:rs\.?|₹|inr)\s*([\d][\d,]*)", re.I)

_MONEY_CORRECTION = (
    "STOP: your last reply stated a rupee amount that no tool returned this "
    "conversation. You must never calculate or estimate money yourself. Call "
    "quote_price (or the relevant pricing tool) to get the exact figure, then "
    "restate using ONLY amounts a tool returned. Do not invent or round money."
)

# Words that assert a done deal. If the model uses them the booking had better
# actually be paid — otherwise it is lying to the guest (Law 5).
_CONFIRM_RE = re.compile(
    r"\b(booking (?:is )?confirmed|you're (?:all )?booked|"
    r"reservation (?:is )?confirmed|confirmed and paid|"
    r"successfully booked|you are booked)\b",
    re.I,
)
_CONFIRM_CORRECTION = (
    "STOP: your last reply told the guest the booking is confirmed, but no "
    "successful payment has been recorded for it. A hold is NOT a confirmation "
    "(Law 5). Either take payment first, or reword to say the room is held and "
    "payment is the next step. Never say 'confirmed'/'booked' before payment."
)

_PAID_STATES = {S.DEPOSIT_PAID, S.BALANCE_SCHEDULED, S.BALANCE_PAID, S.FULLY_SETTLED}

# Voice replies longer than this (characters) are too long to speak well.
VOICE_MAX_CHARS = 420
_LENGTH_CORRECTION = (
    "Your reply is too long to speak aloud. Re-say it in at most two short "
    "sentences — the single most useful thing plus one clear next step. Drop "
    "lists and detail; the guest is on a voice call, not reading a screen."
)


@dataclass
class GuardResult:
    ok: bool
    text: str
    correction: Optional[str] = None
    guard: Optional[str] = None   # which guard fired (for the dashboard)


def money_figures(text: str) -> set[str]:
    """Normalised rupee amounts in a string (digits only, commas stripped)."""
    return {
        m.group(1).replace(",", "").lstrip("0") or "0"
        for m in _MONEY_RE.finditer(text or "")
    }


def _active_booking(ctx: Any):
    if not getattr(ctx, "active_booking_id", None):
        return None
    from app.domain.store import booking_store
    return booking_store.get(ctx.active_booking_id)


def check(text: str, ctx: Any, *, voice: bool) -> GuardResult:
    """Run every guardrail in order. First failure short-circuits with the
    correction to feed back to the model."""
    # 1. Money guard (Law 1) — hardest rule, checked first.
    unverified = money_figures(text) - ctx.money_seen
    if unverified:
        return GuardResult(False, text, _MONEY_CORRECTION, guard="money")

    # 2. Confirmation guard (Law 5) — only if the text claims a done deal.
    if _CONFIRM_RE.search(text or ""):
        booking = _active_booking(ctx)
        paid = booking is not None and booking.state in _PAID_STATES
        if not paid:
            return GuardResult(False, text, _CONFIRM_CORRECTION, guard="confirmation")

    # 3. Voice length guard — spoken output only.
    if voice and len(text or "") > VOICE_MAX_CHARS:
        return GuardResult(False, text, _LENGTH_CORRECTION, guard="length")

    return GuardResult(True, text, None, None)
