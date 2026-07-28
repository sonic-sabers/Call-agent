"""Payment tools: take_payment (deposit or full) and pay_balance.

Runs the hold -> charge -> PMS-write saga. On a successful charge but failed
PMS write, we NEVER lose the money-inventory link (Law 2): the charge stands,
a retry is queued, and the guest is told the truth. A booking is only confirmed
after a successful charge (Law 5).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.config import settings
from app.domain.mocks import PMSWriteError, controls, gateway, ops_alert, pms
from app.domain.models import Booking, StatusEvent, format_inr
from app.domain.state import S, transition
from app.domain.store import booking_store, catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools.booking import (
    alternatives_for,
    amount_due_paise,
    is_hold_expired,
    load_booking,
    refresh_hold,
)

_OUTCOME_ENUM = ["success", "failure", "abandon"]


def _confirmation(booking: Booking) -> dict[str, Any]:
    """Confirmation object with the breakdown and a GST invoice stub."""
    q = booking.quote
    return {
        "booking_id": booking.id,
        "pms_ref": booking.pms_ref,
        "property_id": booking.property_id,
        "room_id": booking.room_id,
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "guest_name": booking.guest.get("name"),
        "grand_total": format_inr(q.get("grand_total_paise", 0)),
        "invoice": {
            "room_subtotal": format_inr(q.get("room_subtotal_paise", 0)),
            "offer_discount": format_inr(q.get("offer_discount_paise", 0)),
            "upsell_subtotal": format_inr(q.get("upsell_subtotal_paise", 0)),
            "gst_rate_pct": q.get("gst_rate_pct"),
            "gst": format_inr(q.get("gst_paise", 0)),
            "grand_total": format_inr(q.get("grand_total_paise", 0)),
            "invoice_no": f"INV-{booking.id.upper()}",
            "issued_at": datetime.now().isoformat(timespec="seconds"),
        },
    }


def _write_pms_or_queue(booking: Booking, ctx: SessionContext) -> dict[str, Any]:
    """Attempt the PMS write. On failure, queue a retry and stay consistent."""
    try:
        booking.pms_ref = pms.write_booking(booking.booking_key, booking.to_dict())
        booking.retry_queued = False
        return {"pms_ok": True}
    except PMSWriteError:
        # Charge already succeeded — keep the state, queue a retry, tell the truth.
        booking.retry_queued = True
        ops_alert("pms_write_failed", f"Charge landed but PMS write failed for {booking.id}; retry queued.")
        ctx.emit("pms_retry", {"booking_id": booking.id})
        return {
            "pms_ok": False,
            "retry_queued": True,
            "guest_message": "Payment received. Your confirmation arrives within 15 minutes.",
        }


@tool(
    "take_payment", Stage.PAYMENT,
    "Charge the deposit (split) or full amount for a held booking via a mock "
    "payment link, then write the confirmed booking to the PMS. On success the "
    "booking moves forward and a confirmation is issued. Never confirms without "
    "a successful charge.",
    {
        "type": "object",
        "properties": {
            "booking_id": {"type": "string"},
            "outcome": {
                "type": "string", "enum": _OUTCOME_ENUM,
                "description": "Demo control to force the gateway result. Defaults to configured.",
            },
        },
    },
    writes=True,
    aliases=("charge_payment", "collect_payment", "create_payment_link"),
)
def take_payment(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No held booking to charge."}
    if booking.state not in (S.HOLD_PLACED, S.DEPOSIT_PENDING, S.PAYMENT_FAILED):
        if booking.state == S.BALANCE_SCHEDULED:
            return {"ok": False, "error": "use_pay_balance",
                    "detail": "Deposit already paid; use pay_balance for the balance."}
        return {"ok": False, "error": "invalid",
                "detail": f"Booking is {booking.state}; nothing to charge now."}

    # --- pre-charge guards: never take money for a room we can't write ------
    # 1. Hold expired mid-flow: re-check availability transparently.
    if is_hold_expired(booking):
        if catalog.is_room_available(booking.room_id, booking.check_in, booking.check_out):
            refresh_hold(booking)
            booking_store.upsert(booking)
            ctx.emit("hold_refreshed", {"booking_id": booking.id,
                                        "hold_expires_at": booking.hold_expires_at})
        else:
            transition(booking, S.HOLD_RELEASED, reason="hold expired, room gone")
            booking_store.upsert(booking)
            alts = alternatives_for(booking)
            ctx.emit("hold_released", {"booking_id": booking.id, "alternatives": alts})
            return {"ok": True, "payment_status": "hold_expired", "booking_id": booking.id,
                    "state": booking.state, "alternatives": alts,
                    "hint": "Apologise the hold lapsed and the room went; offer an alternative."}

    # 2. Concurrent booking took the last room (detected before charging).
    concurrent = controls.concurrent_last_room or not catalog.is_room_available(
        booking.room_id, booking.check_in, booking.check_out
    )
    if concurrent:
        controls.concurrent_last_room = False
        ops_alert("concurrent_last_room", f"Last room gone before charge for {booking.id}.")
        transition(booking, S.HOLD_RELEASED, reason="concurrent booking took last room")
        booking_store.upsert(booking)
        alts = alternatives_for(booking)
        ctx.emit("concurrent_conflict", {"booking_id": booking.id, "alternatives": alts})
        return {
            "ok": True, "payment_status": "room_gone", "booking_id": booking.id,
            "state": booking.state, "alternatives": alts,
            "goodwill": "Offer a goodwill gesture (e.g. free breakfast or an upgrade at the same rate).",
            "hint": "Apologise sincerely, offer the nearest alternative plus goodwill. No charge was made.",
        }

    is_split = (booking.payment_schedule or {}).get("kind") == "split"
    amount = amount_due_paise(booking)
    purpose = "deposit" if is_split else "full_payment"

    if (
        booking.pending_payment_url
        and booking.pending_payment_purpose == purpose
        and booking.pending_payment_amount_paise == amount
    ):
        return {
            "ok": True,
            "payment_status": "awaiting_payment",
            "booking_id": booking.id,
            "state": booking.state,
            "payment_url": booking.pending_payment_url,
            "amount": format_inr(amount),
            "hint": "Reuse this payment link and wait for the gateway confirmation.",
        }

    link = gateway.create_link(booking.id, amount, purpose)
    booking.pending_payment_ref = link.ref
    booking.pending_payment_url = link.url
    booking.pending_payment_amount_paise = amount
    booking.pending_payment_purpose = purpose
    booking_store.upsert(booking)

    # Real Razorpay mode: issue the link and STOP. The booking is NOT confirmed
    # until Razorpay's webhook reports payment (reconcile_paid). We only simulate
    # when a demo outcome is explicitly forced (e.g. the ⚙ control panel).
    awaiting = settings.razorpay_ready and not args.get("outcome")
    ctx.emit("payment_link", {"booking_id": booking.id, "url": link.url,
                              "amount": format_inr(amount), "purpose": purpose,
                              "awaiting": awaiting})
    if awaiting:
        booking_store.upsert(booking)  # stays HoldPlaced / DepositPending
        return {
            "ok": True, "payment_status": "awaiting_payment", "booking_id": booking.id,
            "state": booking.state, "payment_url": link.url, "amount": format_inr(amount),
            "hint": "Share this Razorpay link and ask the guest to pay. Do NOT say the "
                    "booking is confirmed yet — it confirms automatically once Razorpay "
                    "reports the payment.",
        }

    result = gateway.charge(link.ref, args.get("outcome"))

    if result.status == "failed":
        ctx.payment_failures += 1
        booking.pending_payment_ref = None
        booking.pending_payment_url = None
        booking.pending_payment_amount_paise = None
        booking.pending_payment_purpose = None
        transition(booking, S.PAYMENT_FAILED, reason="gateway declined")
        booking_store.upsert(booking)
        ctx.emit("payment_failed", {"booking_id": booking.id})
        return {"ok": True, "payment_status": "failed", "booking_id": booking.id,
                "state": booking.state,
                "needs_human": ctx.payment_failures >= 2,
                "hint": (
                    "Reassure the guest, keep the hold, and offer to retry the link. "
                    "If this is the second failure, call escalate_human."
                    if ctx.payment_failures >= 2 else
                    "Reassure the guest, keep the hold, and offer to retry the link."
                )}

    if result.status == "abandoned":
        # Hold stays alive to its limit; send a gentle nudge with a FRESH link.
        # Actual release happens when the hold lapses (release_expired_holds /
        # the pre-charge expiry guard on the next attempt).
        fresh = gateway.create_link(booking.id, amount, purpose)
        booking.pending_payment_ref = fresh.ref
        booking.pending_payment_url = fresh.url
        booking.pending_payment_amount_paise = amount
        booking.pending_payment_purpose = purpose
        booking_store.upsert(booking)
        ctx.emit("payment_abandoned", {"booking_id": booking.id,
                                       "fresh_link": fresh.url,
                                       "hold_expires_at": booking.hold_expires_at})
        return {"ok": True, "payment_status": "abandoned", "booking_id": booking.id,
                "state": booking.state, "fresh_link": fresh.url,
                "hold_expires_at": booking.hold_expires_at,
                "hint": "Send a gentle nudge with the fresh link; the room is held until it expires."}

    # --- success --------------------------------------------------------
    booking.pending_payment_ref = None
    booking.pending_payment_url = None
    booking.pending_payment_amount_paise = None
    booking.pending_payment_purpose = None
    if is_split:
        transition(booking, S.DEPOSIT_PAID, reason="deposit charged")
    else:
        transition(booking, S.FULLY_SETTLED, reason="full payment charged")

    pms_result = _write_pms_or_queue(booking, ctx)
    if pms_result["pms_ok"]:
        ctx.payment_failures = 0

    if is_split and pms_result["pms_ok"]:
        transition(booking, S.BALANCE_SCHEDULED, reason="balance scheduled")
    booking_store.upsert(booking)

    confirmation = _confirmation(booking) if pms_result["pms_ok"] else None
    if confirmation:
        ctx.emit("booking_confirmed", confirmation)

    resp: dict[str, Any] = {
        "ok": True, "payment_status": "success", "booking_id": booking.id,
        "state": booking.state, "amount_charged": format_inr(amount),
        "pms_written": pms_result["pms_ok"],
    }
    if pms_result["pms_ok"]:
        resp["confirmation"] = confirmation
        if is_split:
            sched = booking.payment_schedule
            resp["balance_due"] = format_inr(sched["balance_paise"])
            resp["balance_due_date"] = sched.get("balance_due_date")
            resp["reminders"] = sched.get("reminders")
    else:
        resp.update(pms_result)  # retry_queued + truthful guest_message
    return resp


@tool(
    "pay_balance", Stage.PAYMENT,
    "Settle a scheduled balance on a split-payment booking. On success the "
    "booking is fully settled.",
    {
        "type": "object",
        "properties": {
            "booking_id": {"type": "string"},
            "outcome": {"type": "string", "enum": _OUTCOME_ENUM,
                        "description": "Demo control to force the gateway result."},
        },
    },
    writes=True,
    aliases=("settle_balance", "pay_remaining"),
)
def pay_balance(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No booking with a balance."}
    balance_retry = (
        booking.state == S.PAYMENT_FAILED
        and any(event.state == S.BALANCE_SCHEDULED for event in booking.status_history[:-1])
    )
    if booking.state != S.BALANCE_SCHEDULED and not balance_retry:
        return {"ok": False, "error": "invalid",
                "detail": f"No scheduled balance to settle (state {booking.state})."}

    amount = (booking.payment_schedule or {}).get("balance_paise", 0)
    if (
        booking.pending_payment_url
        and booking.pending_payment_purpose == "balance"
        and booking.pending_payment_amount_paise == amount
    ):
        return {
            "ok": True,
            "payment_status": "awaiting_payment",
            "booking_id": booking.id,
            "state": booking.state,
            "payment_url": booking.pending_payment_url,
            "amount": format_inr(amount),
        }
    link = gateway.create_link(booking.id, amount, "balance")
    booking.pending_payment_ref = link.ref
    booking.pending_payment_url = link.url
    booking.pending_payment_amount_paise = amount
    booking.pending_payment_purpose = "balance"
    booking_store.upsert(booking)
    ctx.emit("payment_link", {"booking_id": booking.id, "url": link.url,
                              "amount": format_inr(amount), "purpose": "balance"})
    result = gateway.charge(link.ref, args.get("outcome"))

    if result.status != "paid":
        ctx.payment_failures += 1
        booking.pending_payment_ref = None
        booking.pending_payment_url = None
        booking.pending_payment_amount_paise = None
        booking.pending_payment_purpose = None
        if booking.state == S.BALANCE_SCHEDULED:
            transition(booking, S.PAYMENT_FAILED, reason="balance charge failed")
        else:
            booking.updated_at = datetime.now().isoformat(timespec="seconds")
            booking.status_history.append(StatusEvent(
                state=booking.state, at=booking.updated_at, reason="balance retry failed"
            ))
        booking_store.upsert(booking)
        return {"ok": True, "payment_status": result.status, "booking_id": booking.id,
                "state": booking.state, "needs_human": ctx.payment_failures >= 2,
                "hint": "Offer one retry. If this is the second failure, call escalate_human."}

    booking.pending_payment_ref = None
    booking.pending_payment_url = None
    booking.pending_payment_amount_paise = None
    booking.pending_payment_purpose = None
    ctx.payment_failures = 0
    transition(booking, S.BALANCE_PAID, reason="balance charged")
    pms.write_booking(booking.booking_key, booking.to_dict())  # idempotent update
    transition(booking, S.FULLY_SETTLED, reason="fully settled")
    booking_store.upsert(booking)
    ctx.emit("fully_settled", {"booking_id": booking.id})
    return {"ok": True, "payment_status": "success", "booking_id": booking.id,
            "state": booking.state, "amount_charged": format_inr(amount),
            "confirmation": _confirmation(booking)}


@tool(
    "retry_confirmation", Stage.PAYMENT,
    "Retry a queued PMS write for a paid booking whose confirmation is pending "
    "(the charge already succeeded). On success the confirmation is issued.",
    {"type": "object", "properties": {"booking_id": {"type": "string"}}},
    writes=True,
    aliases=("retry_pms_write",),
)
def retry_confirmation(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking = load_booking(ctx, args)
    if booking is None:
        return {"ok": False, "error": "not_found", "detail": "No booking to retry."}
    if not booking.retry_queued:
        return {"ok": False, "error": "invalid", "detail": "No confirmation is pending."}

    result = _write_pms_or_queue(booking, ctx)
    if not result["pms_ok"]:
        booking_store.upsert(booking)
        return {"ok": True, "pms_written": False, "retry_queued": True,
                "booking_id": booking.id, **result}

    # PMS write finally landed. Advance a split deposit and issue confirmation.
    if (booking.payment_schedule or {}).get("kind") == "split" and booking.state == S.DEPOSIT_PAID:
        transition(booking, S.BALANCE_SCHEDULED, reason="balance scheduled (post-retry)")
    booking_store.upsert(booking)
    confirmation = _confirmation(booking)
    ctx.emit("booking_confirmed", confirmation)
    return {"ok": True, "pms_written": True, "booking_id": booking.id,
            "state": booking.state, "confirmation": confirmation}


def reconcile_paid(booking_id: str) -> bool:
    """Mark a booking paid from a real gateway (Razorpay) webhook. Idempotent,
    money-safe: writes to the PMS and advances state; no-op if already settled."""
    booking = booking_store.get(booking_id)
    if booking is None:
        return False
    is_split = (booking.payment_schedule or {}).get("kind") == "split"
    if booking.state in (S.HOLD_PLACED, S.DEPOSIT_PENDING, S.PAYMENT_FAILED):
        booking.pending_payment_ref = None
        booking.pending_payment_url = None
        booking.pending_payment_amount_paise = None
        booking.pending_payment_purpose = None
        transition(booking, S.DEPOSIT_PAID if is_split else S.FULLY_SETTLED,
                   reason="paid via Razorpay (webhook)")
        try:
            booking.pms_ref = pms.write_booking(booking.booking_key, booking.to_dict())
            booking.retry_queued = False
        except PMSWriteError:
            booking.retry_queued = True
            ops_alert("pms_write_failed", f"webhook charge for {booking.id}; retry queued")
        if is_split and not booking.retry_queued:
            transition(booking, S.BALANCE_SCHEDULED, reason="balance scheduled")
        booking_store.upsert(booking)
        return True
    return False


def release_expired_holds() -> list[str]:
    """Sweep unpaid bookings whose hold has lapsed and release them.

    A background job in production; here a callable the demo/tests can invoke.
    Money-safe: only ever touches holds that never took a payment.
    """
    released: list[str] = []
    for booking in booking_store.list():
        if is_hold_expired(booking):
            try:
                transition(booking, S.HOLD_RELEASED, reason="hold expired (swept)")
            except Exception:
                continue
            booking_store.upsert(booking)
            ops_alert("hold_released", f"Expired hold released for {booking.id}.")
            released.append(booking.id)
    return released
