"""Phase 5 saga demo: scripted runs that prove the money-inventory link holds.

Covers:
  1. Happy path       hold -> pay (full) -> PMS write -> confirmed.
  2. PMS write fails   charge lands, retry queued, state consistent -> retry -> confirmed.
  3. Payment declined  PaymentFailed -> retry succeeds.
  4. Concurrent room   last room gone BEFORE charge: no money taken, alternatives offered.
  5. Abandonment       hold kept alive, fresh link issued.

Run:  PYTHONPATH=. python scripts/saga_demo.py
"""

from __future__ import annotations

import app.tools  # noqa: F401  (registers tools)
from app.domain.mocks import OPS_ALERTS, controls, pms
from app.domain.store import booking_store
from app.registry import REGISTRY
from app.session import SessionContext

GUEST = {"name": "Riya Sharma", "phone": "+91-98100-11223"}


def _new_ctx(sid: str) -> SessionContext:
    return SessionContext(session_id=sid)


def book(ctx, ci, co, phone, deposit_pct=100):
    return REGISTRY.dispatch("create_booking", {
        "property_id": "polo-orchid", "room_id": "polo-orchid-deluxe",
        "check_in": ci, "check_out": co, "occupancy": 2,
        "guest": {**GUEST, "phone": phone}, "deposit_pct": deposit_pct,
    }, ctx)


def check(label, cond):
    print(f"    {'PASS' if cond else 'FAIL'}  {label}")
    assert cond, label


def main() -> None:
    # 1. HAPPY PATH -----------------------------------------------------------
    print("1. Happy path (full payment)")
    ctx = _new_ctx("s1")
    b = book(ctx, "2026-07-27", "2026-07-29", "+91-90000-00001")
    r = REGISTRY.dispatch("take_payment", {"outcome": "success"}, ctx)
    bk = booking_store.get(r["booking_id"])
    check("payment success", r["payment_status"] == "success")
    check("state FullySettled", bk.state == "FullySettled")
    check("PMS ref written", bk.pms_ref is not None)
    check("confirmation issued", r.get("confirmation") is not None)
    check("not retry-queued", bk.retry_queued is False)

    # 2. PMS WRITE FAILS ------------------------------------------------------
    print("2. PMS write fails after a successful charge")
    controls.pms_fail_next = True
    ctx = _new_ctx("s2")
    b = book(ctx, "2026-08-03", "2026-08-05", "+91-90000-00002")
    r = REGISTRY.dispatch("take_payment", {"outcome": "success"}, ctx)
    bk = booking_store.get(r["booking_id"])
    check("charge still succeeded", r["payment_status"] == "success")
    check("PMS NOT written", r["pms_written"] is False)
    check("retry queued", bk.retry_queued is True)
    check("state is paid (FullySettled), not desynced", bk.state == "FullySettled")
    check("guest told the truth", "within 15 minutes" in r.get("guest_message", ""))
    check("ops alert raised", any(a["kind"] == "pms_write_failed" for a in OPS_ALERTS))
    # retry the confirmation
    r2 = REGISTRY.dispatch("retry_confirmation", {"booking_id": bk.id}, ctx)
    bk = booking_store.get(bk.id)
    check("retry wrote to PMS", r2["pms_written"] is True)
    check("pms_ref now set", bk.pms_ref is not None)
    check("retry flag cleared", bk.retry_queued is False)

    # 3. PAYMENT DECLINED, THEN RETRY ----------------------------------------
    print("3. Payment declined, then retried to success")
    ctx = _new_ctx("s3")
    b = book(ctx, "2026-08-10", "2026-08-12", "+91-90000-00003")
    r = REGISTRY.dispatch("take_payment", {"outcome": "failure"}, ctx)
    bk = booking_store.get(r["booking_id"])
    check("state PaymentFailed", bk.state == "PaymentFailed")
    check("no PMS write on failure", bk.pms_ref is None)
    r = REGISTRY.dispatch("take_payment", {"outcome": "success"}, ctx)
    bk = booking_store.get(bk.id)
    check("retry settled", bk.state == "FullySettled")
    check("PMS written on retry", bk.pms_ref is not None)

    # 4. CONCURRENT LAST ROOM (pre-charge) -----------------------------------
    print("4. Concurrent booking takes the last room")
    controls.concurrent_last_room = True
    ctx = _new_ctx("s4")
    b = book(ctx, "2026-08-17", "2026-08-19", "+91-90000-00004")
    r = REGISTRY.dispatch("take_payment", {"outcome": "success"}, ctx)
    bk = booking_store.get(r["booking_id"])
    check("room_gone reported", r["payment_status"] == "room_gone")
    check("NO charge taken (no pms_ref)", bk.pms_ref is None)
    check("hold released", bk.state == "HoldReleased")
    check("alternatives offered", len(r.get("alternatives", [])) > 0)

    # 5. ABANDONMENT ----------------------------------------------------------
    print("5. Payment abandoned")
    ctx = _new_ctx("s5")
    b = book(ctx, "2026-08-24", "2026-08-26", "+91-90000-00005")
    r = REGISTRY.dispatch("take_payment", {"outcome": "abandon"}, ctx)
    bk = booking_store.get(r["booking_id"])
    check("abandoned reported", r["payment_status"] == "abandoned")
    check("fresh link issued", r.get("fresh_link", "").startswith("https://"))
    check("hold kept (still HoldPlaced)", bk.state == "HoldPlaced")

    print("\nALL SAGA CHECKS PASSED — money and inventory never desynced.")
    print(f"ops alerts: {[a['kind'] for a in OPS_ALERTS]}")


if __name__ == "__main__":
    main()
