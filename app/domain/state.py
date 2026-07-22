"""Booking lifecycle state machine.

Encodes the PRD lifecycle as an enum + an allowed-transition map. ``transition``
raises on illegal moves and appends to the booking's status history so the demo
can show a transparent audit trail (Law 2: money and inventory never silently
out of sync).

Also models the two payment shapes:
  - full payment (deposit_pct = 100)
  - split (deposit now + balance scheduled, with reminders at T-3, T-1, arrival)
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Optional

from app.domain.models import Booking, PaymentSchedule, StatusEvent


class BookingState(StrEnum):
    ENQUIRED = "Enquired"
    QUOTED = "Quoted"
    HOLD_PLACED = "HoldPlaced"
    DEPOSIT_PENDING = "DepositPending"
    DEPOSIT_PAID = "DepositPaid"
    BALANCE_SCHEDULED = "BalanceScheduled"
    BALANCE_PAID = "BalancePaid"
    FULLY_SETTLED = "FullySettled"
    PAYMENT_FAILED = "PaymentFailed"
    ABANDONED = "Abandoned"
    HOLD_RELEASED = "HoldReleased"
    CANCELLED = "Cancelled"
    REFUND_FLOW = "RefundFlow"
    NO_SHOW = "NoShow"


S = BookingState

# Allowed transitions. A move not listed here raises IllegalTransition.
ALLOWED: dict[BookingState, frozenset[BookingState]] = {
    S.ENQUIRED: frozenset({S.QUOTED, S.ABANDONED}),
    S.QUOTED: frozenset({S.QUOTED, S.HOLD_PLACED, S.ABANDONED}),
    S.HOLD_PLACED: frozenset(
        {
            S.DEPOSIT_PENDING,   # split path: deposit requested
            S.DEPOSIT_PAID,      # split path: deposit charged
            S.FULLY_SETTLED,     # full-payment path: charged in one go
            S.PAYMENT_FAILED,
            S.HOLD_RELEASED,
            S.ABANDONED,
            S.CANCELLED,
        }
    ),
    S.DEPOSIT_PENDING: frozenset(
        {S.DEPOSIT_PAID, S.PAYMENT_FAILED, S.HOLD_RELEASED, S.ABANDONED, S.CANCELLED}
    ),
    S.DEPOSIT_PAID: frozenset({S.BALANCE_SCHEDULED, S.CANCELLED, S.REFUND_FLOW}),
    S.BALANCE_SCHEDULED: frozenset(
        {S.BALANCE_PAID, S.PAYMENT_FAILED, S.CANCELLED, S.REFUND_FLOW, S.NO_SHOW}
    ),
    S.BALANCE_PAID: frozenset({S.FULLY_SETTLED, S.REFUND_FLOW}),
    S.FULLY_SETTLED: frozenset({S.CANCELLED, S.REFUND_FLOW, S.NO_SHOW}),
    # A failed charge can be retried (back to a paid state on success) or abandoned.
    S.PAYMENT_FAILED: frozenset(
        {
            S.DEPOSIT_PAID,
            S.FULLY_SETTLED,
            S.DEPOSIT_PENDING,
            S.HOLD_PLACED,
            S.HOLD_RELEASED,
            S.ABANDONED,
            S.CANCELLED,
        }
    ),
    # Recoverable dead-ends: guest can re-engage and start a fresh quote.
    S.ABANDONED: frozenset({S.QUOTED}),
    S.HOLD_RELEASED: frozenset({S.QUOTED}),
    # Terminal-ish.
    S.CANCELLED: frozenset({S.REFUND_FLOW}),
    S.REFUND_FLOW: frozenset({S.CANCELLED}),
    S.NO_SHOW: frozenset({S.REFUND_FLOW}),
}

# States from which nothing further meaningful happens without re-engagement.
TERMINAL: frozenset[BookingState] = frozenset({S.CANCELLED, S.NO_SHOW})


class IllegalTransition(Exception):
    """Raised when a booking is moved along an edge that does not exist."""

    def __init__(self, frm: BookingState, to: BookingState) -> None:
        super().__init__(f"Illegal transition: {frm} -> {to}")
        self.frm = frm
        self.to = to


def can_transition(frm: BookingState, to: BookingState) -> bool:
    return to in ALLOWED.get(frm, frozenset())


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def transition(booking: Booking, to_state: BookingState, reason: str = "") -> Booking:
    """Move a booking to ``to_state`` or raise ``IllegalTransition``.

    On success, updates ``booking.state``, appends a ``StatusEvent`` to the
    history, and stamps ``updated_at``.
    """
    frm = BookingState(booking.state)
    to = BookingState(to_state)
    if not can_transition(frm, to):
        raise IllegalTransition(frm, to)
    now = _now_iso()
    booking.state = to.value
    booking.status_history.append(StatusEvent(state=to.value, at=now, reason=reason))
    booking.updated_at = now
    return booking


# ---------------------------------------------------------------------------
# Payment shapes
# ---------------------------------------------------------------------------

def build_payment_schedule(
    total_paise: int,
    *,
    deposit_pct: int = 100,
    check_in: Optional[str] = None,
) -> PaymentSchedule:
    """Build a full or split payment schedule with exact integer paise math.

    deposit_pct == 100 -> full payment now.
    deposit_pct < 100  -> split: deposit now, balance due at arrival, with
    reminders at T-3, T-1, and arrival. The balance is the remainder so
    deposit + balance == total exactly (no rounding drift).
    """
    if not 1 <= deposit_pct <= 100:
        raise ValueError("deposit_pct must be between 1 and 100")

    if deposit_pct == 100:
        return PaymentSchedule(
            kind="full",
            total_paise=total_paise,
            deposit_paise=total_paise,
            balance_paise=0,
            deposit_pct=100,
            reminders=[],
            balance_due_date=None,
        )

    deposit = total_paise * deposit_pct // 100  # floor; remainder goes to balance
    balance = total_paise - deposit
    reminders = _balance_reminders(check_in)
    return PaymentSchedule(
        kind="split",
        total_paise=total_paise,
        deposit_paise=deposit,
        balance_paise=balance,
        deposit_pct=deposit_pct,
        reminders=reminders,
        balance_due_date=check_in,
    )


def _balance_reminders(check_in: Optional[str]) -> list[str]:
    """Reminder dates for the balance: T-3, T-1, and arrival (check-in)."""
    if not check_in:
        return ["T-3", "T-1", "arrival"]
    ci = date.fromisoformat(check_in)
    return [
        (ci - timedelta(days=3)).isoformat(),
        (ci - timedelta(days=1)).isoformat(),
        ci.isoformat(),
    ]
