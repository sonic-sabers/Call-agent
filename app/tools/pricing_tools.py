"""quote_price: the ONLY source of money the agent may state (Law 1)."""

from __future__ import annotations

from typing import Any

from app.domain.pricing import PricingError, quote
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import STAY_PROPS, serialize_quote


@tool(
    "quote_price", Stage.BOOKING,
    "Produce the authoritative, itemised price for a stay: per-night rates, "
    "room subtotal, any offer, upsell lines, GST, and grand total. The agent "
    "may ONLY state numbers returned here. Unspecified stay fields fall back to "
    "the current search.",
    {
        "type": "object",
        "properties": {
            "property_id": {"type": "string"},
            "room_id": {"type": "string"},
            **STAY_PROPS,
            "offer_code": {"type": "string", "description": "Optional promo code."},
            "upsells": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional upsell ids to include in the total.",
            },
        },
        "required": ["room_id"],
    },
    aliases=("check_room_prices", "get_quote", "create_booking_quote"),
)
def quote_price(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    property_id = args.get("property_id") or ctx.search.get("property_id")
    check_in = args.get("check_in") or ctx.search.get("check_in")
    check_out = args.get("check_out") or ctx.search.get("check_out")
    occupancy = int(args.get("occupancy") or ctx.search.get("occupancy") or 2)
    room_id = args.get("room_id")

    # If property not given, infer from the room.
    if not property_id and room_id:
        from app.domain.store import catalog
        room = catalog.get_room(room_id)
        property_id = room.property_id if room else None

    if not (property_id and room_id and check_in and check_out):
        return {"ok": False, "error": "invalid",
                "detail": "Need property_id/room_id and check_in/check_out."}

    try:
        q = quote(
            property_id, room_id, check_in, check_out, occupancy,
            offer_code=args.get("offer_code"),
            upsells=args.get("upsells") or [],
        )
    except PricingError as exc:
        return {"ok": False, "error": "pricing_error", "detail": str(exc)}

    payload = serialize_quote(q)
    ctx.last_quote = q.to_dict()
    ctx.emit("quote", payload)
    return {"ok": True, "quote": payload}
