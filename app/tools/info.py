"""Read-only property information: amenities, policies, area, timings."""

from __future__ import annotations

from typing import Any

from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext


@tool(
    "get_info", Stage.INFO,
    "Answer factual questions about a property: amenities, policies (pets, "
    "smoking, drinking age), area highlights, check-in/out times, or the "
    "cancellation policy. Reads the catalog only.",
    {
        "type": "object",
        "properties": {
            "property_id": {
                "type": "string",
                "description": "Property id, e.g. 'polo-orchid', 'polo-towers', 'saffron-villa'.",
            },
            "topic": {
                "type": "string",
                "enum": ["amenities", "policies", "area", "timings",
                         "cancellation", "directions", "all"],
                "description": "Which slice of info to return. Defaults to 'all'. "
                               "Use 'directions' for address + a Google Maps link.",
            },
        },
        "required": ["property_id"],
    },
    aliases=("get_property_details", "get_hotel_info", "get_directions"),
)
def get_info(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    prop = catalog.get_property(args.get("property_id", ""))
    if prop is None:
        return {"ok": False, "error": "not_found", "detail": "Unknown property."}
    topic = args.get("topic", "all")

    base = {"property_id": prop.id, "name": prop.name, "city": prop.city, "state": prop.state}
    directions = {
        "address": prop.address,
        "maps_url": prop.maps_url,
        "getting_there": list(prop.area_highlights),
    }
    blocks = {
        "amenities": {"amenities": list(prop.amenities)},
        "policies": {"policies": prop.policies},
        "area": {"area_highlights": list(prop.area_highlights)},
        "timings": {"check_in_time": prop.check_in_time, "check_out_time": prop.check_out_time},
        "cancellation": {"cancellation_policy": prop.cancellation_policy},
        "directions": {"directions": directions},
    }
    if topic == "all":
        payload = {**base}
        for b in blocks.values():
            payload.update(b)
    else:
        payload = {**base, **blocks.get(topic, {})}

    # Surface a directions card the UI can render with a Maps button.
    if topic in ("directions", "all") and prop.maps_url:
        ctx.emit("directions", {
            "property_name": prop.name,
            "address": prop.address,
            "maps_url": prop.maps_url,
            "check_in_time": prop.check_in_time,
            "check_out_time": prop.check_out_time,
        })
    return {"ok": True, **payload}
