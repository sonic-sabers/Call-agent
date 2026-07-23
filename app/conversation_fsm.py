"""Conversation-level state machine — the *veto* half of the hard gate.

The booking lifecycle FSM in ``domain/state.py`` governs a booking once it
exists. This module governs the *conversation*: what the agent is allowed to
DO next given where the guest is. The LLM proposes tool calls; this FSM vetoes
any that are illegal for the current conversation phase before they run.

Two responsibilities:

  1. ``phase(ctx)`` — derive a coarse conversation phase from session + booking
     state (GREETING -> DISCOVERING -> QUOTED -> HOLDING -> PAID -> CONFIRMED).
     The dashboard renders this so an operator sees where every caller is.

  2. ``veto(tool_name, ctx)`` — return a human-readable reason a proposed tool
     call must NOT run yet, or ``None`` if it's allowed. The money-critical
     rule lives here: you can never charge a guest before a hold exists
     (Law 2/5). This runs *before* dispatch, so an out-of-order LLM proposal is
     stopped, corrected, and re-planned rather than executed.

Vetoes are deliberately conservative: they only block moves that would be
unsafe or nonsensical (charging with no booking, settling a balance that isn't
scheduled). Ordinary conversational freedom — re-quoting, jumping back to
discovery, upselling at any point — is never blocked.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Optional

from app.domain.state import S

# Booking states that mean money has actually been collected.
_PAID_STATES = {
    S.DEPOSIT_PAID, S.BALANCE_SCHEDULED, S.BALANCE_PAID, S.FULLY_SETTLED,
}
# Booking states where a live hold exists and a charge is legal.
_CHARGEABLE_STATES = {S.HOLD_PLACED, S.DEPOSIT_PENDING, S.PAYMENT_FAILED}


class Phase(StrEnum):
    GREETING = "greeting"
    DISCOVERING = "discovering"
    QUOTED = "quoted"
    HOLDING = "holding"          # hold placed, awaiting payment
    PAID = "paid"                # money collected, confirmation pending/split
    CONFIRMED = "confirmed"      # fully settled or deposit-paid + PMS written


def _active_booking(ctx: Any):
    """The booking this conversation is currently working on, if any."""
    if not getattr(ctx, "active_booking_id", None):
        return None
    from app.domain.store import booking_store  # lazy: avoid import cycle
    return booking_store.get(ctx.active_booking_id)


def phase(ctx: Any) -> Phase:
    """Coarse conversation phase for the operator dashboard."""
    booking = _active_booking(ctx)
    if booking is not None:
        state = booking.state
        if state in (S.FULLY_SETTLED, S.BALANCE_PAID):
            return Phase.CONFIRMED
        if state in _PAID_STATES and not booking.retry_queued:
            return Phase.CONFIRMED
        if state in _PAID_STATES:
            return Phase.PAID
        if state in _CHARGEABLE_STATES:
            return Phase.HOLDING
    if ctx.last_quote:
        return Phase.QUOTED
    if ctx.search:
        return Phase.DISCOVERING
    return Phase.GREETING


def veto(tool_name: str, ctx: Any) -> Optional[str]:
    """Return why ``tool_name`` may not run now, or None if it's allowed.

    The correction string is fed back to the model so it re-plans the legal
    next step — it is never spoken to the guest verbatim.
    """
    booking = _active_booking(ctx)

    # --- Law 5 / Law 2: never charge without a live hold -------------------
    if tool_name in ("take_payment", "charge_payment", "collect_payment",
                     "create_payment_link"):
        if booking is None:
            return ("VETO: no booking hold exists yet. You must call "
                    "create_booking to place a hold (after a quote and the "
                    "guest's name + phone) BEFORE taking any payment. Never "
                    "charge a guest without a held booking.")
        if booking.state in _PAID_STATES and booking.state != S.PAYMENT_FAILED:
            if booking.state == S.BALANCE_SCHEDULED:
                return ("VETO: the deposit is already paid; use pay_balance to "
                        "settle the remaining balance, not take_payment.")
            return ("VETO: this booking is already paid "
                    f"({booking.state}); there is nothing to charge now.")

    # --- pay_balance only when a balance is actually scheduled -------------
    if tool_name in ("pay_balance", "settle_balance", "pay_remaining"):
        if booking is None:
            return ("VETO: no booking exists, so there is no balance to settle. "
                    "Place a hold and take the deposit first.")
        if booking.state != S.BALANCE_SCHEDULED:
            return ("VETO: no scheduled balance to settle (booking is "
                    f"{booking.state}). Only call pay_balance after a split "
                    "deposit has been paid and a balance scheduled.")

    # --- create_booking needs something to price ---------------------------
    if tool_name in ("create_booking", "place_hold", "make_reservation"):
        if not (ctx.last_quote or ctx.search):
            return ("VETO: you have not established a room, dates, or price yet. "
                    "Run discover_availability and quote_price first, then place "
                    "the hold once the guest agrees and you have their name + phone.")

    return None
