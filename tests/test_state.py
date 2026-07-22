"""Phase 2 tests: legal transitions succeed, illegal ones raise; payment shapes."""

import pytest

from app.domain.models import Booking
from app.domain.state import (
    ALLOWED,
    BookingState,
    IllegalTransition,
    S,
    build_payment_schedule,
    can_transition,
    transition,
)


def _fresh_booking(state: BookingState = S.ENQUIRED) -> Booking:
    return Booking(
        id="bk-test",
        booking_key="key-test",
        property_id="polo-orchid",
        room_id="polo-orchid-deluxe",
        guest={"name": "Test Guest"},
        check_in="2026-07-24",
        check_out="2026-07-26",
        occupancy=2,
        quote={},
        state=state.value,
    )


# --- happy path: full split lifecycle ---------------------------------------

def test_full_split_lifecycle_is_legal():
    b = _fresh_booking()
    path = [
        S.QUOTED,
        S.HOLD_PLACED,
        S.DEPOSIT_PENDING,
        S.DEPOSIT_PAID,
        S.BALANCE_SCHEDULED,
        S.BALANCE_PAID,
        S.FULLY_SETTLED,
    ]
    for to in path:
        transition(b, to, reason="test")
    assert b.state == S.FULLY_SETTLED
    # Status history records every hop, in order, with timestamps.
    assert [e.state for e in b.status_history] == [s.value for s in path]
    assert all(e.at for e in b.status_history)


def test_full_payment_path_is_legal():
    b = _fresh_booking(S.QUOTED)
    transition(b, S.HOLD_PLACED)
    transition(b, S.FULLY_SETTLED, reason="full payment charged")
    assert b.state == S.FULLY_SETTLED


# --- illegal moves -----------------------------------------------------------

@pytest.mark.parametrize(
    "frm,to",
    [
        (S.ENQUIRED, S.FULLY_SETTLED),   # can't settle before quoting/holding
        (S.QUOTED, S.DEPOSIT_PAID),      # must place a hold first
        (S.HOLD_PLACED, S.BALANCE_PAID), # no balance without a deposit
        (S.CANCELLED, S.FULLY_SETTLED),  # cancelled is terminal (only refund)
        (S.NO_SHOW, S.QUOTED),           # no-show does not re-quote
        (S.FULLY_SETTLED, S.HOLD_PLACED),
    ],
)
def test_illegal_transitions_raise(frm, to):
    b = _fresh_booking(frm)
    with pytest.raises(IllegalTransition):
        transition(b, to)
    # State is unchanged after a rejected move.
    assert b.state == frm.value


def test_payment_failed_can_retry_or_abandon():
    b = _fresh_booking(S.QUOTED)
    transition(b, S.HOLD_PLACED)
    transition(b, S.PAYMENT_FAILED, reason="gateway declined")
    # Retry to success is legal.
    assert can_transition(S.PAYMENT_FAILED, S.FULLY_SETTLED)
    transition(b, S.FULLY_SETTLED, reason="retry succeeded")
    assert b.state == S.FULLY_SETTLED


def test_every_transition_target_is_a_valid_state():
    # Guard against typos in the ALLOWED map.
    valid = set(BookingState)
    for frm, tos in ALLOWED.items():
        assert frm in valid
        assert tos <= valid


# --- payment shapes ----------------------------------------------------------

def test_full_payment_schedule():
    sched = build_payment_schedule(2_240_000, deposit_pct=100)
    assert sched.kind == "full"
    assert sched.deposit_paise == 2_240_000
    assert sched.balance_paise == 0
    assert sched.reminders == []


def test_split_payment_schedule_is_exact():
    total = 2_240_000  # Rs. 22,400
    sched = build_payment_schedule(total, deposit_pct=50, check_in="2026-07-24")
    assert sched.kind == "split"
    assert sched.deposit_paise == 1_120_000
    assert sched.balance_paise == 1_120_000
    # No rounding drift: deposit + balance == total, exactly.
    assert sched.deposit_paise + sched.balance_paise == total
    # Reminders at T-3, T-1, arrival.
    assert sched.reminders == ["2026-07-21", "2026-07-23", "2026-07-24"]
    assert sched.balance_due_date == "2026-07-24"


def test_split_odd_amount_has_no_drift():
    # An odd total must still split with deposit + balance == total.
    total = 999_999
    sched = build_payment_schedule(total, deposit_pct=30, check_in="2026-08-01")
    assert sched.deposit_paise + sched.balance_paise == total
    assert sched.deposit_paise == 999_999 * 30 // 100
