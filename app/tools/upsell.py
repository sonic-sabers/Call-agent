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
        # Rank by likelihood of actually selling: blend guest-fit (confidence)
        # with the item's baseline conversion. Cheap, universal add-ons win.
        sell_score = round(0.5 * confidence + 0.5 * item.conversion, 3)
        # Expected revenue = how likely to sell x how much it earns. This is what
        # actually grows the bill, and can favour a mid-priced item over a cheap one.
        fit = min(1.0, item.conversion + (0.1 if targeted else 0))
        expected_value_paise = round(fit * item.price_paise)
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
                "conversion": item.conversion,
                "sell_score": sell_score,
                "expected_value": format_inr(expected_value_paise),
                "expected_value_paise": expected_value_paise,
                "availability_ok": True,  # mock: ancillaries always available
            }
        )

    ranked.sort(key=lambda x: x["sell_score"], reverse=True)

    # Low-resistance opener: highest-converting at_quote item (usually breakfast).
    # An easy "yes" that warms the guest up and lifts the bill with no friction.
    pre_book = [i for i in ranked if i["timing"] == "at_quote"]
    pre_book_pick = pre_book[0] if pre_book else None

    # Revenue pick: the add-on with the highest EXPECTED revenue (likelihood x
    # price) — the one worth steering toward once the easy yes is in.
    revenue_pick = max(ranked, key=lambda x: x["expected_value_paise"]) if ranked else None

    return {
        "ok": True,
        "property_id": property_id,
        "trip_type": trip_type,
        "items": ranked,
        "pre_book_pick": pre_book_pick,
        "revenue_pick": revenue_pick,
        "hint": (
            "Sell to grow the bill with low resistance: open with the pre_book_pick "
            "(usually breakfast) as an easy one-line yes BEFORE booking. Once they've "
            "said yes to something, offer the revenue_pick (highest expected value) as "
            "the 'make it special' add — framed per-night or as a small daily amount. "
            "At most one or two nudges; if declined, drop it warmly and close the booking."
        ),
    }
