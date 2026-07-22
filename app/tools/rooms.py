"""Room recommendation based on occupancy, trip type, and features."""

from __future__ import annotations

from typing import Any

from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext

# Which room features suit which trip type (keyword match on room feature/name).
_TRIP_PREFERENCES = {
    "honeymoon": ("deck", "tub", "suite", "pool", "valley", "view", "candle"),
    "family": ("cottage", "lawn", "suite", "family"),
    "business": ("work", "desk", "club", "executive", "lounge", "city"),
    "solo": ("view", "deck", "estate", "garden"),
}


@tool(
    "recommend_room", Stage.DISCOVERY,
    "Suggest the best-fit room for a guest given occupancy, trip type "
    "(honeymoon/family/business/solo) and any view preference. Returns one "
    "recommendation with a one-line reason. Never disparages cheaper rooms.",
    {
        "type": "object",
        "properties": {
            "property_id": {"type": "string", "description": "Property to recommend within."},
            "occupancy": {"type": "integer", "minimum": 1},
            "trip_type": {
                "type": "string",
                "enum": ["honeymoon", "family", "business", "solo"],
            },
            "current_room_id": {
                "type": "string",
                "description": "The room the guest is currently on, if suggesting an upgrade.",
            },
        },
        "required": ["property_id"],
    },
    aliases=("suggest_room",),
)
def recommend_room(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    property_id = args.get("property_id", "")
    rooms = catalog.rooms_for_property(property_id)
    if not rooms:
        return {"ok": False, "error": "not_found", "detail": "No rooms for that property."}

    occupancy = int(args.get("occupancy") or ctx.search.get("occupancy") or 2)
    trip_type = args.get("trip_type") or (ctx.guest or {}).get("trip_type") or "solo"
    prefs = _TRIP_PREFERENCES.get(trip_type, ())

    def score(room) -> tuple[int, int]:
        fits = room.max_occupancy >= occupancy
        hay = f"{room.name} {room.feature} {room.description}".lower()
        pref_hits = sum(1 for p in prefs if p in hay)
        # Prefer rooms that fit occupancy, then match trip prefs, then mid-tier.
        return (1 if fits else 0, pref_hits)

    candidates = [r for r in rooms if r.max_occupancy >= occupancy] or rooms
    best = max(candidates, key=score)

    # Law 3: one upgrade nudge maximum. If this recommendation is a step UP from
    # the guest's current room, it counts as the nudge — and only once.
    current = catalog.get_room(args["current_room_id"]) if args.get("current_room_id") else None
    is_upgrade = bool(current and best.display_order > current.display_order and best.id != current.id)
    if is_upgrade and ctx.upgrade_nudge_used:
        # Already nudged once. Affirm their current choice; do not push again.
        return {
            "ok": True,
            "property_id": property_id,
            "nudge_allowed": False,
            "recommended_room_id": current.id,
            "room_name": current.name,
            "reason": "the guest's current choice is a great one",
            "hint": "You've already suggested an upgrade once. Affirm their choice warmly "
                    "('Perfect choice, let me hold that for you') and move on — no second nudge.",
        }
    if is_upgrade:
        ctx.upgrade_nudge_used = True

    reasons = {
        "honeymoon": f"the {best.feature.lower()} makes it a lovely pick for a honeymoon",
        "family": f"it comfortably holds {best.max_occupancy} with {best.feature.lower()}",
        "business": f"the {best.feature.lower()} suits a work trip",
        "solo": f"the {best.feature.lower()} is a treat for a solo stay",
    }
    return {
        "ok": True,
        "property_id": property_id,
        "nudge_allowed": True,
        "is_upgrade_nudge": is_upgrade,
        "recommended_room_id": best.id,
        "room_name": best.name,
        "feature": best.feature,
        "max_occupancy": best.max_occupancy,
        "reason": reasons.get(trip_type, f"the {best.feature.lower()} stands out"),
        "hint": "Present as a suggestion, not a hard sell; never disparage the cheaper room. "
                "If declined, affirm the choice and move on.",
    }
