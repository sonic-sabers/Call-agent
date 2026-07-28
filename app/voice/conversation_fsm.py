"""Conversation-stage FSM — the *veto* half of the hard gate.

The booking-lifecycle FSM in ``domain/state.py`` governs a booking once money is
involved. This machine governs the *conversation*: which tools the agent may call
at each dialogue stage (per-stage legality) and which stage transitions are legal.
The LLM is only *offered* the tools legal for where the conversation is; if it
still proposes an out-of-stage call, the orchestrator vetoes it before dispatch.

Two safety layers, by design:

  * **Stage legality** (this module) — focuses the agent: discovery tools during
    discovery, upsell tools while upselling, etc. Non-money tools auto-advance the
    stage when the model legitimately jumps forward (e.g. quotes straight after a
    search), so the agent is never starved.
  * **Money preconditions** (``money_veto``) — the hard, non-negotiable rule: never
    place a hold without a quote, never charge without a live hold, never settle a
    balance that isn't scheduled. These are gated on real booking/session state,
    not on the dialogue stage, so they hold no matter how the conversation flows.

No deterministic slot-filling or date parsing lives here — the LLM drives what it
collects; this module only governs legality and stage.
"""

from __future__ import annotations

from collections import deque
from enum import StrEnum
from typing import Any, Optional

from app.domain.state import S
from app.registry import REGISTRY


class ConvStage(StrEnum):
    GREETING = "GREETING"
    INTENT_DISCOVERY = "INTENT_DISCOVERY"
    COLLECTING_STAY_DETAILS = "COLLECTING_STAY_DETAILS"
    CHECKING_AVAILABILITY = "CHECKING_AVAILABILITY"
    PRESENTING_OPTIONS = "PRESENTING_OPTIONS"
    ROOM_SELECTED = "ROOM_SELECTED"
    OFFERING_UPSELL = "OFFERING_UPSELL"
    COLLECTING_GUEST_DETAILS = "COLLECTING_GUEST_DETAILS"
    REVIEWING_BOOKING = "REVIEWING_BOOKING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CREATING_HOLD = "CREATING_HOLD"
    AWAITING_PAYMENT = "AWAITING_PAYMENT"
    PAYMENT_CONFIRMED = "PAYMENT_CONFIRMED"
    BOOKING_CONFIRMED = "BOOKING_CONFIRMED"
    MODIFYING_BOOKING = "MODIFYING_BOOKING"
    CANCELLING_BOOKING = "CANCELLING_BOOKING"
    NO_AVAILABILITY_RECOVERY = "NO_AVAILABILITY_RECOVERY"
    HUMAN_HANDOFF = "HUMAN_HANDOFF"
    FAILED = "FAILED"


# Tools legal in EVERY stage (info + safety valves + chitchat).
_ALWAYS = {"get_info", "escalate_human", "greeting", "smalltalk", "confirm_close",
           "complaint", "special_request", "loyalty_query"}

# Money-gated writes: NEVER offered/allowed by stage alone — always additionally
# gated on booking/session preconditions by ``money_veto``.
MONEY_GATED = {"create_booking", "take_payment", "pay_balance"}

_STAGE_TOOLS: dict[ConvStage, set[str]] = {
    ConvStage.GREETING: set(),
    ConvStage.INTENT_DISCOVERY: {"discover_availability"},
    ConvStage.COLLECTING_STAY_DETAILS: {"discover_availability", "modify_search",
                                        "recommend_room"},
    ConvStage.CHECKING_AVAILABILITY: {"discover_availability", "modify_search"},
    ConvStage.PRESENTING_OPTIONS: {"discover_availability", "modify_search", "recommend_room",
                                   "quote_price", "apply_offer", "negotiate"},
    # A quote already exists once ROOM_SELECTED is reached, so create_booking is
    # legal from here through AWAITING_CONFIRMATION — money_veto (needs a live
    # quote) and the tool's own guest-detail check are the real gates, not the
    # dialogue stage; see money_veto's docstring. Without this, nothing ever
    # sets the stage to CREATING_HOLD and a hold could never be placed.
    ConvStage.ROOM_SELECTED: {"quote_price", "apply_offer", "negotiate", "recommend_room",
                              "upsell_ancillary", "create_booking"},
    ConvStage.OFFERING_UPSELL: {"upsell_ancillary", "quote_price", "apply_offer", "negotiate",
                                "create_booking"},
    ConvStage.COLLECTING_GUEST_DETAILS: {"quote_price", "create_booking"},
    ConvStage.REVIEWING_BOOKING: {"quote_price", "apply_offer", "create_booking"},
    ConvStage.AWAITING_CONFIRMATION: {"create_booking"},
    ConvStage.CREATING_HOLD: {"create_booking"},
    ConvStage.AWAITING_PAYMENT: {"take_payment", "pay_balance", "retry_confirmation"},
    ConvStage.PAYMENT_CONFIRMED: {"retry_confirmation"},
    ConvStage.BOOKING_CONFIRMED: {"modify_booking", "cancel_booking", "request_refund",
                                  "upsell_ancillary"},
    ConvStage.MODIFYING_BOOKING: {"modify_booking", "quote_price", "discover_availability"},
    ConvStage.CANCELLING_BOOKING: {"cancel_booking", "request_refund"},
    ConvStage.NO_AVAILABILITY_RECOVERY: {"discover_availability", "modify_search",
                                         "recommend_room", "quote_price"},
    ConvStage.HUMAN_HANDOFF: set(),
    ConvStage.FAILED: set(),
}

_FLOW: dict[ConvStage, set[ConvStage]] = {
    ConvStage.GREETING: {ConvStage.INTENT_DISCOVERY},
    ConvStage.INTENT_DISCOVERY: {ConvStage.COLLECTING_STAY_DETAILS, ConvStage.MODIFYING_BOOKING,
                                 ConvStage.CANCELLING_BOOKING},
    ConvStage.COLLECTING_STAY_DETAILS: {ConvStage.CHECKING_AVAILABILITY},
    ConvStage.CHECKING_AVAILABILITY: {ConvStage.PRESENTING_OPTIONS,
                                      ConvStage.NO_AVAILABILITY_RECOVERY},
    ConvStage.PRESENTING_OPTIONS: {ConvStage.ROOM_SELECTED, ConvStage.COLLECTING_STAY_DETAILS,
                                   ConvStage.NO_AVAILABILITY_RECOVERY},
    ConvStage.ROOM_SELECTED: {ConvStage.OFFERING_UPSELL, ConvStage.COLLECTING_GUEST_DETAILS},
    ConvStage.OFFERING_UPSELL: {ConvStage.COLLECTING_GUEST_DETAILS},
    ConvStage.COLLECTING_GUEST_DETAILS: {ConvStage.REVIEWING_BOOKING},
    ConvStage.REVIEWING_BOOKING: {ConvStage.AWAITING_CONFIRMATION,
                                  ConvStage.COLLECTING_STAY_DETAILS},
    ConvStage.AWAITING_CONFIRMATION: {ConvStage.CREATING_HOLD, ConvStage.REVIEWING_BOOKING},
    ConvStage.CREATING_HOLD: {ConvStage.AWAITING_PAYMENT, ConvStage.NO_AVAILABILITY_RECOVERY,
                              ConvStage.FAILED},
    ConvStage.AWAITING_PAYMENT: {ConvStage.PAYMENT_CONFIRMED, ConvStage.FAILED,
                                 ConvStage.NO_AVAILABILITY_RECOVERY},
    ConvStage.PAYMENT_CONFIRMED: {ConvStage.BOOKING_CONFIRMED},
    ConvStage.BOOKING_CONFIRMED: {ConvStage.MODIFYING_BOOKING, ConvStage.CANCELLING_BOOKING,
                                  ConvStage.OFFERING_UPSELL},
    ConvStage.MODIFYING_BOOKING: {ConvStage.REVIEWING_BOOKING, ConvStage.BOOKING_CONFIRMED},
    ConvStage.CANCELLING_BOOKING: {ConvStage.BOOKING_CONFIRMED, ConvStage.FAILED},
    ConvStage.NO_AVAILABILITY_RECOVERY: {ConvStage.COLLECTING_STAY_DETAILS,
                                         ConvStage.CHECKING_AVAILABILITY,
                                         ConvStage.PRESENTING_OPTIONS, ConvStage.FAILED},
    ConvStage.HUMAN_HANDOFF: set(),
    ConvStage.FAILED: {ConvStage.INTENT_DISCOVERY},
}


def legal_tools(stage: ConvStage) -> set[str]:
    """Tools legal in exactly this stage (plus the always-on set)."""
    return _ALWAYS | _STAGE_TOOLS.get(stage, set())


def can_advance(frm: ConvStage, to: ConvStage) -> bool:
    if to == ConvStage.HUMAN_HANDOFF and frm != ConvStage.HUMAN_HANDOFF:
        return True  # a human is always reachable
    return to in _FLOW.get(frm, set())


def advance(frm: ConvStage, to: ConvStage) -> ConvStage:
    if not can_advance(frm, to):
        raise ValueError(f"illegal conversation transition {frm} -> {to}")
    return to


def _forward_closure(stage: ConvStage) -> list[ConvStage]:
    """All stages reachable forward from ``stage`` along _FLOW (BFS, incl. self)."""
    seen, order, q = {stage}, [stage], deque([stage])
    while q:
        for nxt in _FLOW.get(q.popleft(), set()):
            if nxt not in seen:
                seen.add(nxt); order.append(nxt); q.append(nxt)
    return order


def offered_tools(stage: ConvStage) -> set[str]:
    """Tools to expose to the LLM at this stage: everything legal here plus the
    non-money tools of the immediately reachable stages, so a natural jump
    forward (search → quote → upsell) isn't blocked. Money-gated writes are
    exposed ONLY in their own stage (and still pass ``money_veto``)."""
    tools = set(legal_tools(stage))
    for nxt in _FLOW.get(stage, set()):
        tools |= legal_tools(nxt) - MONEY_GATED
    return tools


def resolve_call(stage: ConvStage, tool_name: str) -> tuple[ConvStage, bool]:
    """Where a proposed tool should run. Returns (stage_to_use, allowed).

    Legal in the current stage → run here. Legal in a forward-reachable stage
    (non-money) → auto-advance there and run. Otherwise → not allowed (veto).
    Money-gated tools are only ever legal in their own stage."""
    canon = REGISTRY.canonical_name(tool_name)
    if canon in legal_tools(stage):
        return stage, True
    if canon not in MONEY_GATED:
        for nxt in _forward_closure(stage):
            if canon in _STAGE_TOOLS.get(nxt, set()):
                return nxt, True
    return stage, False


# Deterministic *state-machine* transitions from tool OUTCOMES (not slot-filling):
# which stage the conversation is in after a tool succeeds.
def advance_from_result(stage: ConvStage, tool_name: str, result: dict[str, Any]) -> ConvStage:
    canon = REGISTRY.canonical_name(tool_name)
    ok = bool(result.get("ok"))
    nxt: Optional[ConvStage] = None
    if canon in ("discover_availability", "modify_search") and ok:
        nxt = ConvStage.PRESENTING_OPTIONS if result.get("count") else ConvStage.NO_AVAILABILITY_RECOVERY
    elif canon == "quote_price" and ok:
        nxt = ConvStage.ROOM_SELECTED
    elif canon == "upsell_ancillary" and ok:
        nxt = ConvStage.OFFERING_UPSELL
    elif canon == "create_booking" and ok:
        nxt = ConvStage.AWAITING_PAYMENT
    elif canon in ("take_payment", "pay_balance") and result.get("payment_status") == "success":
        nxt = ConvStage.PAYMENT_CONFIRMED
    elif canon == "escalate_human" and ok:
        nxt = ConvStage.HUMAN_HANDOFF
    elif canon == "modify_booking" and ok:
        nxt = ConvStage.MODIFYING_BOOKING
    elif canon in ("cancel_booking", "request_refund") and ok:
        nxt = ConvStage.CANCELLING_BOOKING
    if nxt is None:
        return stage
    # Allow the direct hop, or a jump when the machine legitimately skips a
    # transient stage (e.g. straight to PRESENTING_OPTIONS).
    if can_advance(stage, nxt) or nxt in _forward_closure(stage):
        return nxt
    return stage


def turn_floor(stage: ConvStage) -> ConvStage:
    """At the start of a guest turn, lift GREETING/INTENT_DISCOVERY to
    COLLECTING_STAY_DETAILS so discovery tools are available from turn one."""
    if stage in (ConvStage.GREETING, ConvStage.INTENT_DISCOVERY):
        return ConvStage.COLLECTING_STAY_DETAILS
    return stage


# --- money preconditions (hard gate, independent of dialogue stage) ---------
_PAID_STATES = {S.DEPOSIT_PAID, S.BALANCE_SCHEDULED, S.BALANCE_PAID, S.FULLY_SETTLED}
_CHARGEABLE = {S.HOLD_PLACED, S.DEPOSIT_PENDING, S.PAYMENT_FAILED}


def _active_booking(ctx: Any):
    if not getattr(ctx, "active_booking_id", None):
        return None
    from app.domain.store import booking_store
    return booking_store.get(ctx.active_booking_id)


def money_veto(tool_name: str, ctx: Any) -> Optional[str]:
    """Return why a money-gated tool may not run now, or None. Enforced before
    dispatch regardless of the dialogue stage."""
    canon = REGISTRY.canonical_name(tool_name)
    booking = _active_booking(ctx)

    if canon == "take_payment":
        if booking is None:
            return ("VETO: no booking hold exists yet. Place a hold via create_booking "
                    "(after a quote and the guest's name + phone) BEFORE any payment.")
        if booking.state in _PAID_STATES and booking.state != S.PAYMENT_FAILED:
            if booking.state == S.BALANCE_SCHEDULED:
                return "VETO: deposit already paid; use pay_balance for the balance."
            return f"VETO: this booking is already paid ({booking.state}); nothing to charge."

    if canon == "pay_balance":
        if booking is None:
            return "VETO: no booking exists, so there is no balance to settle."
        if booking.state != S.BALANCE_SCHEDULED:
            return f"VETO: no scheduled balance to settle (booking is {booking.state})."

    if canon == "create_booking":
        if not (ctx.last_quote or ctx.search):
            return ("VETO: no room/dates/price established yet. Run discover_availability "
                    "and quote_price first, then hold once the guest agrees with name + phone.")
    return None


# Coarse label for the dashboard lifecycle rail (maps 20 stages → 6 buckets).
_PHASE_BUCKET = {
    ConvStage.GREETING: "greeting", ConvStage.INTENT_DISCOVERY: "discovering",
    ConvStage.COLLECTING_STAY_DETAILS: "discovering", ConvStage.CHECKING_AVAILABILITY: "discovering",
    ConvStage.NO_AVAILABILITY_RECOVERY: "discovering",
    ConvStage.PRESENTING_OPTIONS: "discovering", ConvStage.ROOM_SELECTED: "quoted",
    ConvStage.OFFERING_UPSELL: "quoted", ConvStage.COLLECTING_GUEST_DETAILS: "quoted",
    ConvStage.REVIEWING_BOOKING: "quoted", ConvStage.AWAITING_CONFIRMATION: "quoted",
    ConvStage.CREATING_HOLD: "holding", ConvStage.AWAITING_PAYMENT: "holding",
    ConvStage.PAYMENT_CONFIRMED: "paid",
    ConvStage.BOOKING_CONFIRMED: "confirmed", ConvStage.MODIFYING_BOOKING: "confirmed",
    ConvStage.CANCELLING_BOOKING: "confirmed",
    ConvStage.HUMAN_HANDOFF: "discovering", ConvStage.FAILED: "greeting",
}


def phase_bucket(stage: ConvStage) -> str:
    return _PHASE_BUCKET.get(stage, "greeting")
