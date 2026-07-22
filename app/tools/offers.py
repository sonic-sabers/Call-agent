"""apply_offer: validate a promo code and return the re-priced quote."""

from __future__ import annotations

from typing import Any

from app.domain.pricing import PricingError, quote
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import serialize_quote


@tool(
    "apply_offer", Stage.NEGOTIATION,
    "Validate a promo code against the current stay and return the adjusted "
    "quote. If the code doesn't apply, returns a clear reason (no silent no-op).",
    {
        "type": "object",
        "properties": {
            "offer_code": {"type": "string", "description": "The promo code to apply."},
            "room_id": {"type": "string", "description": "Room id (defaults to the last quote)."},
        },
        "required": ["offer_code"],
    },
    aliases=("redeem_promo", "apply_promo_code"),
)
def apply_offer(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    code = args.get("offer_code", "")
    offer = catalog.get_offer(code)
    if offer is None:
        return {"ok": False, "error": "unknown_offer", "detail": f"No such offer: {code}"}

    lq = ctx.last_quote or {}
    room_id = args.get("room_id") or lq.get("room_id")
    property_id = lq.get("property_id") or ctx.search.get("property_id")
    check_in = lq.get("check_in") or ctx.search.get("check_in")
    check_out = lq.get("check_out") or ctx.search.get("check_out")
    occupancy = lq.get("occupancy") or ctx.search.get("occupancy") or 2
    upsells = [u["id"] for u in lq.get("upsell_lines", [])]

    if not (property_id and room_id and check_in and check_out):
        return {"ok": False, "error": "invalid",
                "detail": "Get a quote first so I know the room and dates."}

    try:
        q = quote(property_id, room_id, check_in, check_out, int(occupancy),
                  offer_code=code, upsells=upsells)
    except PricingError as exc:
        return {"ok": False, "error": "offer_not_applicable", "detail": str(exc)}

    payload = serialize_quote(q)
    ctx.last_quote = q.to_dict()
    ctx.emit("quote", payload)
    return {
        "ok": True,
        "offer_code": offer.code,
        "offer_name": offer.name,
        "quote": payload,
    }
