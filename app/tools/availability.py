"""Availability discovery and search refinement."""

from __future__ import annotations

from typing import Any

from app.domain.models import format_inr
from app.domain.pricing import PricingError, _validate_dates
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import STAY_PROPS


def _search(ctx: SessionContext, args: dict[str, Any]) -> dict[str, Any]:
    check_in = args.get("check_in") or ctx.search.get("check_in")
    check_out = args.get("check_out") or ctx.search.get("check_out")
    occupancy = args.get("occupancy") or ctx.search.get("occupancy") or 2
    property_id = args.get("property_id") or ctx.search.get("property_id")
    city = args.get("city") or ctx.search.get("city")

    if not (check_in and check_out):
        return {"ok": False, "error": "invalid", "detail": "check_in and check_out are required."}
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
        "property_id": property_id, "city": city,
    }
    results = [
        {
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
        }
        for r in sorted(rows, key=lambda x: (x["property_name"], x["display_order"]))
    ]
    ctx.emit("availability", {"check_in": check_in, "check_out": check_out,
                              "occupancy": int(occupancy), "rooms": results})
    return {
        "ok": True,
        "check_in": check_in, "check_out": check_out, "occupancy": int(occupancy),
        "count": len(results), "rooms": results,
        "note": "Room charges only; call quote_price for the full total with GST.",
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
