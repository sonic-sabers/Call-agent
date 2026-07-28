"""Booking lifecycle tools: create (hold), modify, cancel, request refund.

create_booking places a time-boxed hold and is idempotent by booking_key, so a
retry never double-writes (Law 2). Payment and the PMS write happen in
payment.py (Phase 5 hardens the saga). A booking is NEVER confirmed here without
payment (Law 5) — create_booking only ever reaches a hold / deposit-pending.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Optional

from app.domain.models import Booking, StatusEvent, format_inr
from app.domain.pricing import PricingError, quote, split_quote
from app.domain.state import BookingState, S, transition
from app.domain.store import booking_store, catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import STAY_PROPS, resolve_stay_party, serialize_quote

HOLD_MINUTES = 15


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _hold_expiry() -> str:
    return (datetime.now() + timedelta(minutes=HOLD_MINUTES)).isoformat(timespec="seconds")


def _booking_key(property_id: str, room_id: str, ci: str, co: str, phone: str) -> str:
    raw = f"{property_id}|{room_id}|{ci}|{co}|{phone}"
    return "bkey_" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def load_booking(ctx: SessionContext, args: dict[str, Any]) -> Optional[Booking]:
    booking_id = args.get("booking_id") or ctx.active_booking_id
    return booking_store.get(booking_id) if booking_id else None


def amount_due_paise(booking: Booking) -> int:
    """What the next charge should be, given the booking's state + schedule."""
    sched = booking.payment_schedule or {}
    state = booking.state
    if state == S.BALANCE_SCHEDULED:
        return sched.get("balance_paise", 0)
    if sched.get("kind") == "split":
        return sched.get("deposit_paise", 0)
    return sched.get("total_paise", booking.quote.get("grand_total_paise", 0))


def is_hold_expired(booking: Booking) -> bool:
    """True if a time-boxed hold has lapsed and no payment has landed yet."""
    if not booking.hold_expires_at:
        return False
    if booking.state not in (S.HOLD_PLACED, S.DEPOSIT_PENDING, S.PAYMENT_FAILED):
        return False  # deposit/full already paid — the hold no longer gates us
    try:
        return datetime.now() > datetime.fromisoformat(booking.hold_expires_at)
    except ValueError:
        return False


def refresh_hold(booking: Booking) -> None:
    booking.hold_expires_at = _hold_expiry()
    booking.status_history.append(
        StatusEvent(state=booking.state, at=_now_iso(), reason="hold refreshed")
    )


def alternatives_for(booking: Booking, limit: int = 3) -> list[dict[str, Any]]:
    """Nearest alternatives at the same property for the same dates."""
    rows = catalog.available_rooms(
        check_in=booking.check_in, check_out=booking.check_out,
        occupancy=booking.occupancy, property_id=booking.property_id,
    )
    alts = [r for r in rows if r["room_id"] != booking.room_id][:limit]
    return [
        {"room_id": r["room_id"], "room_name": r["room_name"],
         "feature": r["feature"], "room_subtotal": format_inr(r["room_subtotal_paise"]),
         "rooms_left": r["rooms_left"]}
        for r in alts
    ]


@tool(
    "create_booking", Stage.BOOKING,
    "Place a time-boxed hold (15 min) on a room and capture guest details. "
    "Re-prices authoritatively, checks availability, and is idempotent by "
    "booking key. Sets up full or split payment (deposit_pct < 100 = split). "
    "Does NOT confirm the booking — payment comes next.",
    {
        "type": "object",
        "properties": {
            "property_id": {"type": "string"},
            "room_id": {"type": "string"},
            **STAY_PROPS,
            "guest": {
                "type": "object",
                "description": "Guest details: name and phone required, email optional.",
                "properties": {
                    "name": {"type": "string"},
                    "phone": {"type": "string"},
                    "email": {"type": "string"},
                },
                "required": ["name", "phone"],
            },
            "offer_code": {"type": "string"},
            "upsells": {"type": "array", "items": {"type": "string"}},
            "deposit_pct": {
                "type": "integer",
                "description": "Deposit percentage now. 100 = full payment; e.g. 50 = split.",
                "minimum": 1, "maximum": 100,
            },
        },
        "required": ["room_id", "guest"],
    },
    writes=True,
    aliases=("place_hold", "make_reservation"),
)
def create_booking(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    lq = ctx.last_quote or {}
    room_id = args.get("room_id") or lq.get("room_id")
    property_id = args.get("property_id") or lq.get("property_id")
    check_in = args.get("check_in") or lq.get("check_in") or ctx.search.get("check_in")
    check_out = args.get("check_out") or lq.get("check_out") or ctx.search.get("check_out")
    try:
        party_ctx = SessionContext(ctx.session_id, search={**ctx.search, **lq})
        occupancy, adults, children, rooms_count = resolve_stay_party(args, party_ctx)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": "invalid", "detail": str(exc)}
    if rooms_count != 1:
        return {"ok": False, "error": "multiple_rooms_unsupported", "needs_human": True,
                "detail": "Multiple rooms need a duty manager to confirm together."}
    offer_code = args.get("offer_code") or lq.get("offer_code")
    upsells = args.get("upsells") or [u["id"] for u in lq.get("upsell_lines", [])]
    deposit_pct = int(args.get("deposit_pct") or 100)

    if not room_id:
        room = None
    else:
        room = catalog.get_room(room_id)
        if room and not property_id:
            property_id = room.property_id

    guest = dict(args.get("guest") or {})
    if ctx.special_requests:
        guest["_requests"] = list(dict.fromkeys(
            list(guest.get("_requests") or []) + ctx.special_requests
        ))
    if not (guest.get("name") and guest.get("phone")):
        return {"ok": False, "error": "need_guest_details",
                "detail": "I need the guest's name and phone to hold the room."}
    if not (property_id and room_id and check_in and check_out):
        return {"ok": False, "error": "invalid",
                "detail": "Need a room and dates (get a quote first)."}

    # Authoritative re-quote (Law 1) — the source of truth for money.
    try:
        q = quote(property_id, room_id, check_in, check_out, occupancy,
                  offer_code=offer_code, upsells=upsells)
    except PricingError as exc:
        return {"ok": False, "error": "pricing_error", "detail": str(exc)}

    # Availability re-check at hold time (concurrent booking guard).
    if not catalog.is_room_available(room_id, check_in, check_out):
        return {"ok": False, "error": "sold_out",
                "detail": f"{q.room_id} is no longer available for those dates.",
                "hint": "Apologise and offer the nearest alternative via discover_availability."}

    # Idempotency: same key + still active -> return the existing hold.
    key = _booking_key(property_id, room_id, check_in, check_out, guest["phone"])
    existing = booking_store.get_by_key(key)
    if existing and existing.state not in (S.CANCELLED, S.HOLD_RELEASED, S.ABANDONED):
        if ctx.special_requests:
            requests = existing.guest.setdefault("_requests", [])
            requests.extend(r for r in ctx.special_requests if r not in requests)
            booking_store.upsert(existing)
            ctx.special_requests = []
        ctx.active_booking_id = existing.id
        return {"ok": True, "idempotent_replay": True, "booking_id": existing.id,
                "state": existing.state, "hold_expires_at": existing.hold_expires_at,
                "amount_due": format_inr(amount_due_paise(existing)),
                "amount_due_paise": amount_due_paise(existing)}

    schedule = split_quote(q, deposit_pct, check_in=check_in)
    now = _now_iso()
    booking = Booking(
        id="bk_" + uuid.uuid4().hex[:10],
        booking_key=key,
        property_id=property_id,
        room_id=room_id,
        guest=guest,
        check_in=check_in,
        check_out=check_out,
        occupancy=occupancy,
        adults=adults,
        children=children,
        rooms_count=rooms_count,
        quote=q.to_dict(),
        state=S.ENQUIRED.value,
        status_history=[StatusEvent(state=S.ENQUIRED.value, at=now, reason="created")],
        payment_schedule=schedule.to_dict(),
        hold_expires_at=_hold_expiry(),
        upsells=[{"id": u.id, "name": u.name, "total_paise": u.total_paise} for u in q.upsell_lines],
        created_at=now,
        updated_at=now,
    )
    transition(booking, S.QUOTED, reason="quote assembled")
    transition(booking, S.HOLD_PLACED, reason=f"{HOLD_MINUTES}-min hold placed")
    if schedule.kind == "split":
        transition(booking, S.DEPOSIT_PENDING, reason=f"{deposit_pct}% deposit requested")

    booking_store.upsert(booking)
    ctx.active_booking_id = booking.id
    ctx.special_requests = []
    if guest:
        ctx.guest = {**(ctx.guest or {}), **guest}

    due = amount_due_paise(booking)
    ctx.emit("hold_placed", {
        "booking_id": booking.id, "state": booking.state,
        "hold_expires_at": booking.hold_expires_at,
        "room_name": serialize_quote(q)["room_name"],
        "grand_total": format_inr(q.grand_total_paise),
        "amount_due": format_inr(due), "payment_kind": schedule.kind,
    })
    return {
        "ok": True,
        "booking_id": booking.id,
        "state": booking.state,
        "hold_expires_at": booking.hold_expires_at,
        "payment_kind": schedule.kind,
        "deposit_pct": deposit_pct,
        "amount_due": format_inr(due),
        "amount_due_paise": due,
        "quote": serialize_quote(q),
        "hint": "Room is held. Take payment next; never confirm before payment succeeds.",
    }


@tool(
    "modify_booking", Stage.BOOKING,
    "Change dates, room, or occupancy on an existing booking, or ADD upsells "
    "(e.g. a post-book candlelight dinner). Re-prices via the engine. On a "
    "split booking whose deposit is paid, added upsells land on the balance due "
    "at check-in — the deposit already paid never changes.",
    {
        "type": "object",
        "properties": {
            "booking_id": {"type": "string"},
            "room_id": {"type": "string"},
            **STAY_PROPS,
            "add_upsells": {
                "type": "array", "items": {"type": "string"},
                "description": "Upsell ids to add to the existing booking.",
            },
        },
    },
    writes=True,
    aliases=("change_booking", "update_booking"),
)
def modify_booking(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No booking to modify."}
    if booking.state in (S.CANCELLED, S.NO_SHOW):
        return {"ok": False, "error": "invalid", "detail": f"Booking is {booking.state}."}

    room_id = args.get("room_id") or booking.room_id
    room = catalog.get_room(room_id)
    property_id = room.property_id if room else booking.property_id
    check_in = args.get("check_in") or booking.check_in
    check_out = args.get("check_out") or booking.check_out
    try:
        party_ctx = SessionContext(
            ctx.session_id,
            search={"occupancy": booking.occupancy, "adults": booking.adults,
                    "children": booking.children, "rooms_count": booking.rooms_count},
        )
        occupancy, adults, children, rooms_count = resolve_stay_party(args, party_ctx)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": "invalid", "detail": str(exc)}
    if rooms_count != 1:
        return {"ok": False, "error": "multiple_rooms_unsupported", "needs_human": True,
                "detail": "Multiple rooms need a duty manager to confirm together."}
    # Merge existing + newly added upsells (dedup, preserve order).
    upsells = [u["id"] for u in booking.upsells]
    for uid in args.get("add_upsells") or []:
        if uid not in upsells:
            upsells.append(uid)

    try:
        q = quote(property_id, room_id, check_in, check_out, occupancy,
                  offer_code=booking.quote.get("offer_code"), upsells=upsells)
    except PricingError as exc:
        return {"ok": False, "error": "pricing_error", "detail": str(exc)}

    if not catalog.is_room_available(room_id, check_in, check_out):
        return {
            "ok": False,
            "error": "sold_out",
            "detail": f"{room_id} is no longer available for those dates.",
            "hint": "Offer the nearest available room or ask for different dates.",
        }

    booking.room_id = room_id
    booking.property_id = property_id
    booking.check_in = check_in
    booking.check_out = check_out
    booking.occupancy = occupancy
    booking.adults = adults
    booking.children = children
    booking.rooms_count = rooms_count
    booking.quote = q.to_dict()
    booking.upsells = [
        {"id": u.id, "name": u.name, "total_paise": u.total_paise} for u in q.upsell_lines
    ]

    # If a deposit is already paid, keep it fixed and push the delta to balance.
    sched = booking.payment_schedule or {}
    balance_note = None
    if sched.get("kind") == "split" and booking.state in (S.DEPOSIT_PAID, S.BALANCE_SCHEDULED):
        deposit = sched.get("deposit_paise", 0)
        sched["total_paise"] = q.grand_total_paise
        sched["balance_paise"] = q.grand_total_paise - deposit
        booking.payment_schedule = sched
        balance_note = format_inr(sched["balance_paise"])

    booking.updated_at = _now_iso()
    booking.status_history.append(StatusEvent(state=booking.state, at=booking.updated_at, reason="modified"))
    booking_store.upsert(booking)

    ctx.last_quote = q.to_dict()
    payload = serialize_quote(q)
    ctx.emit("quote", payload)
    resp = {"ok": True, "booking_id": booking.id, "state": booking.state, "quote": payload}
    if balance_note is not None:
        resp["balance_due"] = balance_note
        resp["balance_due_paise"] = sched["balance_paise"]
        resp["hint"] = "Added to the balance due at check-in; the paid deposit is unchanged."
    return resp


# Cancellation windows per property: days-before-check-in -> charge fraction.
def _cancellation_charge_paise(booking: Booking) -> tuple[int, str]:
    total = booking.quote.get("grand_total_paise", 0)
    try:
        days_out = (date.fromisoformat(booking.check_in) - date.today()).days
    except ValueError:
        days_out = 99
    one_night = booking.quote.get("night_lines", [{}])[0].get("rate_paise", 0)
    pid = booking.property_id

    if pid == "saffron-villa":
        if days_out < 2:
            return total, "Within 48h / no-show: full stay charged."
        if days_out < 7:
            return total // 2, "Within 7 days: 50% charged."
        return 0, "Free cancellation (7+ days out)."
    # Resort 72h, city hotel 48h -> one night within window, else free.
    window = 3 if pid == "polo-orchid" else 2
    if days_out < window:
        return one_night, f"Within {window*24}h: one night charged."
    return 0, "Free cancellation."


@tool(
    "cancel_booking", Stage.BOOKING,
    "Cancel a booking, applying the property's cancellation policy to compute "
    "any charge, and move it to Cancelled.",
    {"type": "object", "properties": {"booking_id": {"type": "string"}}},
    writes=True,
    aliases=("cancel_reservation",),
)
def cancel_booking(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No booking to cancel."}
    if booking.state in (S.CANCELLED, S.NO_SHOW):
        return {"ok": False, "error": "invalid", "detail": f"Booking already {booking.state}."}

    charge, reason = _cancellation_charge_paise(booking)
    paid = (booking.payment_schedule or {}).get("deposit_paise", 0) \
        if booking.state in (S.DEPOSIT_PAID, S.BALANCE_SCHEDULED) else 0
    if booking.state in (S.FULLY_SETTLED, S.BALANCE_PAID):
        paid = booking.quote.get("grand_total_paise", 0)
    refund = max(0, paid - charge)

    transition(booking, S.CANCELLED, reason=reason)
    booking_store.upsert(booking)
    ctx.emit("cancelled", {"booking_id": booking.id, "charge": format_inr(charge),
                           "refund": format_inr(refund), "reason": reason})
    return {
        "ok": True, "booking_id": booking.id, "state": booking.state,
        "cancellation_charge": format_inr(charge), "cancellation_charge_paise": charge,
        "refund_due": format_inr(refund), "refund_due_paise": refund, "policy": reason,
    }


@tool(
    "request_refund", Stage.BOOKING,
    "Start a refund flow for a cancelled or disputed booking. Estimates the "
    "refund after any cancellation charge and moves the booking to RefundFlow.",
    {"type": "object", "properties": {"booking_id": {"type": "string"}}},
    writes=True,
    aliases=("start_refund",),
)
def request_refund(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No booking for a refund."}
    try:
        transition(booking, S.REFUND_FLOW, reason="refund requested")
    except Exception:
        return {"ok": False, "error": "invalid",
                "detail": f"Cannot start a refund from state {booking.state}."}
    charge, reason = _cancellation_charge_paise(booking)
    paid = booking.quote.get("grand_total_paise", 0) \
        if booking.state != S.DEPOSIT_PAID else (booking.payment_schedule or {}).get("deposit_paise", 0)
    refund = max(0, paid - charge)
    booking_store.upsert(booking)
    ctx.emit("refund_flow", {"booking_id": booking.id, "refund": format_inr(refund)})
    return {"ok": True, "booking_id": booking.id, "state": booking.state,
            "estimated_refund": format_inr(refund), "estimated_refund_paise": refund,
            "policy": reason}
