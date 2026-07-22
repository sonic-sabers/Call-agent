"""upsell_ancillary: ranked, guest-aware ancillary suggestions."""

from __future__ import annotations

from typing import Any

from app.domain.models import format_inr
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext

_REASONS = {
    "honeymoon": "a romantic touch for the honeymoon",
    "family": "handy for a family trip",
    "business": "convenient for a work trip",
    "solo": "a nice add for a solo stay",
}


@tool(
    "upsell_ancillary", Stage.UPSELL,
    "Return a ranked list of ancillary add-ons tailored to the guest, each with "
    "price, a reason for THIS guest, a confidence score, timing (at_quote / "
    "post_book / pre_arrival), and availability. Surface at most the top one or "
    "two, tastefully.",
    {
        "type": "object",
        "properties": {
            "property_id": {"type": "string", "description": "Property (defaults to last search/quote)."},
            "trip_type": {
                "type": "string",
                "enum": ["honeymoon", "family", "business", "solo"],
                "description": "Guest trip type (defaults to the resolved guest).",
            },
            "timing": {
                "type": "string",
                "enum": ["at_quote", "post_book", "pre_arrival"],
                "description": "Optional: only return add-ons suited to this moment.",
            },
        },
    },
    aliases=("get_upsell_options", "suggest_addons"),
)
def upsell_ancillary(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    lq = ctx.last_quote or {}
    property_id = (
        args.get("property_id") or lq.get("property_id") or ctx.search.get("property_id")
    )
    if not property_id:
        return {"ok": False, "error": "invalid", "detail": "No property in context."}

    trip_type = args.get("trip_type") or (ctx.guest or {}).get("trip_type") or "solo"
    timing_filter = args.get("timing")

    ranked: list[dict[str, Any]] = []
    for item in catalog.upsells_for_property(property_id):
        if timing_filter and item.timing != timing_filter:
            continue
        targeted = trip_type in item.tags
        # Confidence: targeted add-ons rank high; broadly-useful ones mid.
        if targeted and len(item.tags) <= 2:
            confidence = 0.9      # niche + matches this guest
        elif targeted:
            confidence = 0.7
        else:
            confidence = 0.4
        ranked.append(
            {
                "id": item.id,
                "name": item.name,
                "description": item.description,
                "price": format_inr(item.price_paise),
                "price_paise": item.price_paise,
                "unit": item.unit,
                "timing": item.timing,
                "reason_for_this_guest": _REASONS.get(trip_type, "a nice add to the stay")
                if targeted else "popular with most guests",
                "confidence": confidence,
                "availability_ok": True,  # mock: ancillaries always available
            }
        )

    ranked.sort(key=lambda x: x["confidence"], reverse=True)
    return {
        "ok": True,
        "property_id": property_id,
        "trip_type": trip_type,
        "items": ranked,
        "hint": "Offer at most the top one or two. One nudge; if declined, warmly move on.",
    }
