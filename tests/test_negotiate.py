"""Phase 9 verification: value-first negotiation + the one-upgrade-nudge rule."""

import app.tools  # noqa: F401  (registers tools)
from app.domain.pricing import quote
from app.registry import REGISTRY
from app.session import SessionContext
from app.tools.negotiate import negotiate
from app.tools.rooms import recommend_room


def _ctx_with_quote(room_id="polo-orchid-suite"):
    ctx = SessionContext(session_id="neg")
    q = quote("polo-orchid", room_id, "2026-07-27", "2026-07-29", 2)
    ctx.last_quote = q.to_dict()
    return ctx, q


# --- value-first negotiation -------------------------------------------------

def test_negotiation_leads_with_perks():
    ctx, _ = _ctx_with_quote()
    r = negotiate({"requested_discount_pct": 8}, ctx)
    assert r["ok"]
    assert r["strategy"] == "value_first"
    assert r["recommended"] == "perks"
    # Perk bundle is real (breakfast + late checkout) with a computed value.
    ids = {i["id"] for i in r["perk_bundle"]["items"]}
    assert any("breakfast" in i for i in ids)
    assert any("late-checkout" in i for i in ids)
    assert r["perk_bundle"]["value_paise"] > 0


def test_discount_never_exceeds_ceiling():
    ctx, _ = _ctx_with_quote()  # suite ceiling = 10%
    r = negotiate({"requested_discount_pct": 40}, ctx)  # guest asks a lot
    assert r["discount_option"]["effective_pct"] <= r["discount_option"]["ceiling_pct"] == 10


def test_discount_never_below_floor():
    # Invariant across every room + a huge ask: discounted subtotal >= floor.
    from app.domain.store import catalog
    for room in catalog.rooms.values():
        ctx = SessionContext(session_id="neg")
        try:
            q = quote(room.property_id, room.id, "2026-07-27", "2026-07-29",
                      min(2, room.max_occupancy))
        except Exception:
            continue
        ctx.last_quote = q.to_dict()
        r = negotiate({"room_id": room.id, "requested_discount_pct": 90}, ctx)
        floor_subtotal = room.floor_rate_paise * q.nights
        assert r["discount_option"]["new_room_subtotal_paise"] >= floor_subtotal
        assert r["discount_option"]["floor_respected"] is True


def test_approval_ladder():
    ctx, _ = _ctx_with_quote()
    small = negotiate({"requested_discount_pct": 4}, ctx)
    assert small["discount_option"]["approval"] == "auto"
    big = negotiate({"requested_discount_pct": 10}, ctx)
    assert big["discount_option"]["approval"] == "needs_human"


# --- one upgrade nudge maximum (Law 3) --------------------------------------

def test_one_upgrade_nudge_then_affirm():
    ctx = SessionContext(session_id="nudge")
    # First upgrade suggestion (from Deluxe up to a honeymoon suite) is allowed.
    first = recommend_room(
        {"property_id": "polo-orchid", "trip_type": "honeymoon",
         "current_room_id": "polo-orchid-deluxe"}, ctx)
    assert first["nudge_allowed"] is True
    assert first["is_upgrade_nudge"] is True
    assert ctx.upgrade_nudge_used is True

    # Second upgrade attempt is refused — affirm the current choice instead.
    second = recommend_room(
        {"property_id": "polo-orchid", "trip_type": "honeymoon",
         "current_room_id": "polo-orchid-deluxe"}, ctx)
    assert second["nudge_allowed"] is False
    assert second["recommended_room_id"] == "polo-orchid-deluxe"


def test_non_upgrade_recommendation_is_not_a_nudge():
    ctx = SessionContext(session_id="nonudge")
    # No current room -> it's an initial recommendation, not an upgrade nudge.
    r = recommend_room({"property_id": "polo-towers", "trip_type": "business"}, ctx)
    assert r["nudge_allowed"] is True
    assert r.get("is_upgrade_nudge") is False
    assert ctx.upgrade_nudge_used is False
