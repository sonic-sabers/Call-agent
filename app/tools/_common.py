"""Shared helpers for tool handlers. Keeps each handler thin."""

from __future__ import annotations

from typing import Any, Optional

from app.domain.models import Quote, format_inr
from app.domain.store import catalog
from app.session import SessionContext


def serialize_quote(q: Quote) -> dict[str, Any]:
    """Quote as a dict with both paise (authoritative) and formatted rupee
    strings, so the agent can quote human numbers without doing any math."""
    prop = catalog.get_property(q.property_id)
    room = catalog.get_room(q.room_id)
    return {
        "property_id": q.property_id,
        "property_name": prop.name if prop else q.property_id,
        "room_id": q.room_id,
        "room_name": room.name if room else q.room_id,
        "check_in": q.check_in,
        "check_out": q.check_out,
        "nights": q.nights,
        "occupancy": q.occupancy,
        "currency": q.currency,
        "night_lines": [
            {"date": n.date, "rate": format_inr(n.rate_paise), "rate_paise": n.rate_paise}
            for n in q.night_lines
        ],
        "room_subtotal": format_inr(q.room_subtotal_paise),
        "room_subtotal_paise": q.room_subtotal_paise,
        "offer_code": q.offer_code,
        "offer_discount": format_inr(q.offer_discount_paise),
        "offer_discount_paise": q.offer_discount_paise,
        "upsell_lines": [
            {
                "id": u.id,
                "name": u.name,
                "quantity": u.quantity,
                "unit": u.unit,
                "total": format_inr(u.total_paise),
                "total_paise": u.total_paise,
            }
            for u in q.upsell_lines
        ],
        "upsell_subtotal": format_inr(q.upsell_subtotal_paise),
        "upsell_subtotal_paise": q.upsell_subtotal_paise,
        "taxable": format_inr(q.taxable_paise),
        "gst_rate_pct": q.gst_rate_pct,
        "gst": format_inr(q.gst_paise),
        "gst_paise": q.gst_paise,
        "grand_total": format_inr(q.grand_total_paise),
        "grand_total_paise": q.grand_total_paise,
    }


def resolve_stay_party(args: dict[str, Any], ctx: SessionContext) -> tuple[int, int | None, int | None, int]:
    """Resolve legacy total occupancy or adult/child fields."""
    adults_raw = args.get("adults", ctx.search.get("adults"))
    children_raw = args.get("children", ctx.search.get("children"))
    rooms_raw = args.get("rooms_count", ctx.search.get("rooms_count", 1))
    rooms_count = int(rooms_raw or 1)
    if adults_raw is not None:
        adults = int(adults_raw)
        children = int(children_raw or 0)
        if adults < 1 or children < 0:
            raise ValueError("Adults must be at least 1 and children cannot be negative.")
        return adults + children, adults, children, rooms_count
    occupancy = int(args.get("occupancy") or ctx.search.get("occupancy") or 2)
    return occupancy, None, None, rooms_count


def resolve_guest(ctx: SessionContext, args: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Resolve a guest from explicit id/phone or the session; cache on ctx."""
    guest = None
    if args.get("guest_id"):
        g = catalog.get_guest(args["guest_id"])
        guest = _guest_dict(g) if g else None
    elif args.get("phone"):
        g = catalog.find_guest_by_phone(args["phone"])
        guest = _guest_dict(g) if g else None
    if guest is None and ctx.guest:
        guest = ctx.guest
    if guest:
        ctx.guest = guest
    return guest


def _guest_dict(g) -> dict[str, Any]:
    return {
        "id": g.id,
        "name": g.name,
        "phone": g.phone,
        "email": g.email,
        "loyalty_tier": g.loyalty_tier,
        "loyalty_points": g.loyalty_points,
        "trip_type": g.trip_type,
        "notes": g.notes,
        "past_stays": g.past_stays,
    }


# Reusable JSON-schema fragments for stay parameters.
STAY_PROPS = {
    "check_in": {"type": "string", "description": "Check-in date, ISO YYYY-MM-DD."},
    "check_out": {"type": "string", "description": "Check-out date, ISO YYYY-MM-DD."},
    "occupancy": {"type": "integer", "description": "Number of guests.", "minimum": 1},
    "adults": {"type": "integer", "description": "Number of adult guests; use with children.", "minimum": 1},
    "children": {"type": "integer", "description": "Number of child guests; ask their ages before promising an extra bed.", "minimum": 0},
    "rooms_count": {"type": "integer", "description": "Number of rooms. One room is supported; multiple rooms need a duty manager.", "minimum": 1},
}
