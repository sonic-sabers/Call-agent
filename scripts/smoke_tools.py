"""Phase 4 smoke test: list the registry and invoke every tool once.

Runs a realistic ordered flow (search -> quote -> negotiate -> book -> pay ->
settle -> modify -> complain -> escalate -> cancel -> refund) so the stateful
tools have the context they need, then reports ok/error per tool.

    python scripts/smoke_tools.py
"""

from __future__ import annotations

import app.tools  # noqa: F401  (registers all tools)
from app.registry import REGISTRY
from app.session import SessionContext

CI, CO = "2026-07-27", "2026-07-29"

FLOW: list[tuple[str, dict]] = [
    ("greeting", {}),
    ("smalltalk", {}),
    ("get_info", {"property_id": "polo-orchid", "topic": "all"}),
    ("discover_availability", {"city": "Cherrapunji", "check_in": CI, "check_out": CO, "occupancy": 2}),
    ("modify_search", {"occupancy": 2}),
    ("recommend_room", {"property_id": "polo-orchid", "occupancy": 2, "trip_type": "honeymoon"}),
    ("quote_price", {"room_id": "polo-orchid-suite"}),
    ("upsell_ancillary", {}),
    ("negotiate", {"requested_discount_pct": 10}),
    ("apply_offer", {"offer_code": "MONSOON15"}),
    ("loyalty_query", {"guest_id": "guest-riya"}),
    ("create_booking", {
        "room_id": "polo-orchid-suite",
        "guest": {"name": "Riya Sharma", "phone": "+91-98100-11223"},
        "deposit_pct": 50,
    }),
    ("special_request", {"request": "Anniversary cake on arrival"}),
    ("take_payment", {"outcome": "success"}),
    ("pay_balance", {"outcome": "success"}),
    ("modify_booking", {"occupancy": 2}),
    ("complaint", {"issue": "The AC is not working and I'm very angry"}),
    ("escalate_human", {"issue": "AC failure in room", "sentiment": "angry"}),
    ("cancel_booking", {}),
    ("request_refund", {}),
    ("confirm_close", {}),
]


def main() -> None:
    print(f"REGISTRY: {len(REGISTRY.names())} tools registered")
    for spec in REGISTRY.tool_schemas():
        fn = spec["function"]
        print(f"  - {fn['name']:22} : {fn['description'][:60]}...")
    print("\n--- invoking each tool once ---")

    ctx = SessionContext(session_id="smoke")
    exercised = set()
    failures = 0
    for name, args in FLOW:
        res = REGISTRY.dispatch(name, args, ctx)
        exercised.add(REGISTRY.canonical_name(name))
        ok = res.get("ok")
        flag = "OK " if ok else "ERR"
        extra = ""
        if name in ("take_payment", "pay_balance", "create_booking", "cancel_booking"):
            extra = f" [state={res.get('state')} pay={res.get('payment_status','')}]"
        if not ok:
            failures += 1
            extra += f" <{res.get('error')}: {res.get('detail','')}>"
        print(f"  {flag} {name:22}{extra}")

    canonical = set(REGISTRY.names())
    not_exercised = canonical - exercised
    print(f"\ncanonical tools exercised: {len(exercised)} / {len(canonical)}")
    if not_exercised:
        print("NOT exercised:", sorted(not_exercised))
    print(f"failures: {failures}")
    print(f"events emitted this flow: {[e['kind'] for e in ctx.events]}")


if __name__ == "__main__":
    main()
