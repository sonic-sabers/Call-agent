"""Phase 10 golden-path acceptance tests — the PRD's worked conversations,
driven through the tools deterministically so the demo can't silently regress.

  A. Honeymoon booking: two options -> value-first (hold rate + breakfast +
     late checkout) -> 50/50 split -> confirmed -> post-book candlelight dinner
     added to the check-in balance.
  B. Mid-stay complaint: angry AC failure -> escalate_human with correct
     sentiment/context, and no compensation promised by the agent.
  C. Saga: payment succeeds but the PMS write fails -> consistent retry-queued
     state, never desynced.
"""

import app.tools  # noqa: F401
from app.domain.mocks import OPS_ALERTS, controls
from app.domain.pricing import quote
from app.domain.store import booking_store
from app.registry import REGISTRY
from app.session import SessionContext

CI, CO = "2026-07-27", "2026-07-29"  # 2 weekday nights at Polo Orchid
RIYA = {"name": "Riya Sharma", "phone": "+91-98100-11223"}


def d(name, args, ctx):
    return REGISTRY.dispatch(name, args, ctx)


# ---------------------------------------------------------------------------
# Scenario A — honeymoon booking
# ---------------------------------------------------------------------------

def test_scenario_a_honeymoon_booking():
    ctx = SessionContext(session_id="A")
    ctx.guest = {**RIYA, "trip_type": "honeymoon", "loyalty_tier": "gold"}

    # Enquiry -> availability with at least two room options.
    avail = d("discover_availability",
              {"city": "Cherrapunji", "check_in": CI, "check_out": CO, "occupancy": 2}, ctx)
    assert avail["ok"] and avail["count"] >= 2

    # Two options quoted: Deluxe and the honeymoon Suite.
    q_deluxe = d("quote_price", {"room_id": "polo-orchid-deluxe"}, ctx)
    q_suite = d("quote_price", {"room_id": "polo-orchid-suite"}, ctx)
    assert q_deluxe["ok"] and q_suite["ok"]
    assert q_suite["quote"]["grand_total_paise"] != q_deluxe["quote"]["grand_total_paise"]

    # Value-first negotiation: hold the rate, add perks (breakfast + late checkout).
    neg = d("negotiate", {"room_id": "polo-orchid-suite", "requested_discount_pct": 10}, ctx)
    assert neg["recommended"] == "perks"

    perks = ["polo-orchid-breakfast", "polo-orchid-late-checkout"]
    # Book the suite at the held rate with the perks, split 50/50.
    booked = d("create_booking", {
        "room_id": "polo-orchid-suite", "guest": RIYA,
        "upsells": perks, "deposit_pct": 50,
    }, ctx)
    assert booked["ok"] and booked["payment_kind"] == "split"

    # Independent pricing check: suite + breakfast + late checkout.
    expected_at_book = quote("polo-orchid", "polo-orchid-suite", CI, CO, 2, upsells=perks)
    assert booked["quote"]["grand_total_paise"] == expected_at_book.grand_total_paise
    # 50/50 split is exact.
    bk = booking_store.get(booked["booking_id"])
    assert bk.payment_schedule["deposit_paise"] == expected_at_book.grand_total_paise // 2
    assert bk.payment_schedule["deposit_paise"] + bk.payment_schedule["balance_paise"] \
        == expected_at_book.grand_total_paise

    # Pay the deposit -> confirmed (deposit), balance scheduled.
    pay = d("take_payment", {"outcome": "success"}, ctx)
    assert pay["payment_status"] == "success"
    bk = booking_store.get(bk.id)
    assert bk.state == "BalanceScheduled"
    assert bk.pms_ref is not None  # confirmed on PMS

    # Post-book upsell: candlelight dinner added to the check-in balance.
    add = d("modify_booking", {"add_upsells": ["polo-orchid-candlelight"]}, ctx)
    assert add["ok"]
    bk = booking_store.get(bk.id)

    all_perks = perks + ["polo-orchid-candlelight"]
    expected_final = quote("polo-orchid", "polo-orchid-suite", CI, CO, 2, upsells=all_perks)
    assert bk.quote["grand_total_paise"] == expected_final.grand_total_paise
    # Deposit unchanged; the dinner lands on the balance.
    assert bk.payment_schedule["deposit_paise"] == expected_at_book.grand_total_paise // 2
    assert bk.payment_schedule["balance_paise"] == \
        expected_final.grand_total_paise - bk.payment_schedule["deposit_paise"]

    # State progression across the whole scenario.
    states = [e.state for e in bk.status_history]
    assert states[:6] == [
        "Enquired", "Quoted", "HoldPlaced", "DepositPending", "DepositPaid", "BalanceScheduled",
    ]


# ---------------------------------------------------------------------------
# Scenario B — mid-stay complaint -> handoff
# ---------------------------------------------------------------------------

def test_scenario_b_ac_complaint_handoff():
    ctx = SessionContext(session_id="B")
    ctx.guest = {**RIYA, "loyalty_tier": "gold"}
    ctx.messages = [
        {"role": "user", "content": "The AC in our room is not working and it's boiling!"},
    ]

    comp = d("complaint", {"issue": "AC not working in the room, guest very angry"}, ctx)
    assert comp["ok"]
    assert comp["sentiment"] == "negative"
    assert comp["needs_escalation"] is True

    esc = d("escalate_human", {"issue": "AC failure in room", "sentiment": "angry"}, ctx)
    assert esc["ok"]
    ho = esc["handoff"]
    assert ho["sentiment"] == "angry"
    assert ho["issue"]
    assert ho["guest"]["name"] == "Riya Sharma"           # full context carried
    assert any("AC" in m["content"] for m in ho["recent_messages"])
    # The agent must NOT promise compensation — that's the manager's call.
    assert "not" in esc["hint"].lower() and "compensation" in esc["hint"].lower()


# ---------------------------------------------------------------------------
# Scenario C — payment succeeds, PMS write fails, no desync
# ---------------------------------------------------------------------------

def test_scenario_c_payment_ok_pms_fails_stays_consistent():
    ctx = SessionContext(session_id="C")
    controls.pms_fail_next = True

    booked = d("create_booking", {
        "room_id": "polo-orchid-deluxe", "check_in": CI, "check_out": CO,
        "occupancy": 2, "guest": RIYA, "deposit_pct": 100,
    }, ctx)
    pay = d("take_payment", {"outcome": "success"}, ctx)

    # Charge landed; PMS did not; guest told the truth; state consistent.
    assert pay["payment_status"] == "success"
    assert pay["pms_written"] is False
    assert "within 15 minutes" in pay["guest_message"]
    bk = booking_store.get(booked["booking_id"])
    assert bk.state == "FullySettled"       # charge is real, so state advanced
    assert bk.pms_ref is None               # but no PMS record yet
    assert bk.retry_queued is True          # and a retry is queued
    assert any(a["kind"] == "pms_write_failed" for a in OPS_ALERTS)

    # The queued retry resolves it — now fully consistent.
    retry = d("retry_confirmation", {"booking_id": bk.id}, ctx)
    assert retry["pms_written"] is True
    bk = booking_store.get(bk.id)
    assert bk.pms_ref is not None
    assert bk.retry_queued is False
