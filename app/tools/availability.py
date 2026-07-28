"""Availability discovery and search refinement."""

from __future__ import annotations

from typing import Any

from app.domain.models import format_inr
from app.domain.pricing import PricingError, _validate_dates
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import STAY_PROPS, resolve_stay_party


def _search(ctx: SessionContext, args: dict[str, Any]) -> dict[str, Any]:
    check_in = args.get("check_in") or ctx.search.get("check_in")
    check_out = args.get("check_out") or ctx.search.get("check_out")
    try:
        occupancy, adults, children, rooms_count = resolve_stay_party(args, ctx)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": "invalid", "detail": str(exc)}
    if rooms_count != 1:
        return {"ok": False, "error": "multiple_rooms_unsupported", "needs_human": True,
                "detail": "Multiple rooms need a duty manager to confirm together."}
    property_id = args.get("property_id") or ctx.search.get("property_id")
    city = args.get("city") or ctx.search.get("city")

    if not (check_in and check_out):
        return {
            "ok": False,
            "error": "invalid",
            "detail": (
                "I need both a full check-in date and a full check-out date. "
                "Ask the guest to repeat the complete date range; do not guess."
            ),
        }
    if not (property_id or city):
        return {"ok": False, "error": "invalid", "detail": "Provide a city or a property_id."}
    try:
        _validate_dates(check_in, check_out)
    except PricingError as exc:
        return {"ok": False, "error": "invalid", "detail": str(exc)}

    rows = catalog.available_rooms(
        check_in=check_in, check_out=check_out, occupancy=int(occupancy),
        property_id=property_id, city=city,
    )
    ctx.search = {
        "check_in": check_in, "check_out": check_out, "occupancy": int(occupancy),
        "adults": adults, "children": children, "rooms_count": rooms_count,
        "property_id": property_id, "city": city,
    }
    # Lead with the higher-value rooms (revenue-first), not the cheapest — but
    # don't over-anchor on an oversized unit that would scare the guest off.
    # The recommended lead per property is the priciest RIGHT-SIZED room (fits
    # occupancy without being much bigger). Cheaper rooms stay in the list as a
    # fallback the agent offers only if the guest is price-sensitive.
    occ = int(occupancy)
    recommended_ids: dict[str, str] = {}  # property_id -> lead room_id
    for pid in {r["property_id"] for r in rows}:
        prop_rows = [r for r in rows if r["property_id"] == pid]
        right_sized = [r for r in prop_rows if r["max_occupancy"] <= occ + 1] or prop_rows
        lead = max(right_sized, key=lambda x: x["room_subtotal_paise"])
        recommended_ids[pid] = lead["room_id"]

    def sort_key(x):
        is_rec = x["room_id"] == recommended_ids.get(x["property_id"])
        return (x["property_name"], 0 if is_rec else 1, -x["room_subtotal_paise"])

    results = []
    for r in sorted(rows, key=sort_key):
        results.append({
            "property_id": r["property_id"],
            "property_name": r["property_name"],
            "room_id": r["room_id"],
            "room_name": r["room_name"],
            "feature": r["feature"],
            "nights": r["nights"],
            "room_subtotal": format_inr(r["room_subtotal_paise"]),
            "room_subtotal_paise": r["room_subtotal_paise"],
            "rooms_left": r["rooms_left"],
            "last_room": r["rooms_left"] == 1,
            "recommended": r["room_id"] == recommended_ids.get(r["property_id"]),
        })
    ctx.emit("availability", {"check_in": check_in, "check_out": check_out,
                              "occupancy": int(occupancy), "adults": adults,
                              "children": children, "rooms_count": rooms_count,
                              "rooms": results})
    return {
        "ok": True,
        "check_in": check_in, "check_out": check_out, "occupancy": int(occupancy),
        "adults": adults, "children": children, "rooms_count": rooms_count,
        "count": len(results), "rooms": results,
        "note": "Rooms are ordered high-value first; the 'recommended' one is the "
                "lead to present. Don't volunteer the cheapest room — offer a "
                "lower option only if the guest asks or balks at price. "
                "Room charges only; call quote_price for the full total with GST.",
    }


@tool(
    "discover_availability", Stage.DISCOVERY,
    "Find available rooms for a city or property, dates, and occupancy. Returns "
    "each room with the summed room charge (before GST) and rooms left.",
    {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "City name, e.g. 'Cherrapunji'."},
            "property_id": {"type": "string", "description": "Specific property id."},
            **STAY_PROPS,
        },
        "required": ["check_in", "check_out"],
    },
    aliases=("check_room_availability", "search_rooms"),
)
def discover_availability(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    return _search(ctx, args)


@tool(
    "modify_search", Stage.DISCOVERY,
    "Change dates, occupancy, city, or property on the current search and "
    "re-query. Unspecified fields keep their previous value.",
    {
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "property_id": {"type": "string"},
            **STAY_PROPS,
        },
    },
    aliases=("change_search", "update_search"),
)
def modify_search(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    return _search(ctx, args)
