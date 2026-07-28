"""Room recommendation based on occupancy, trip type, and features."""

from __future__ import annotations

from typing import Any

from app.domain.models import format_inr
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import resolve_stay_party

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

    try:
        occupancy, _adults, _children, rooms_count = resolve_stay_party(args, ctx)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": "invalid", "detail": str(exc)}
    if rooms_count != 1:
        return {"ok": False, "error": "multiple_rooms_unsupported", "needs_human": True,
                "detail": "Multiple rooms need a duty manager to confirm together."}
    trip_type = args.get("trip_type") or (ctx.guest or {}).get("trip_type") or "solo"
    prefs = _TRIP_PREFERENCES.get(trip_type, ())

    fitting = [r for r in rooms if r.max_occupancy >= occupancy] or rooms

    def score(room) -> tuple[int, int]:
        hay = f"{room.name} {room.feature} {room.description}".lower()
        pref_hits = sum(1 for p in prefs if p in hay)
        # Revenue-aware: prefer trip-fit, then the higher-value room. This anchors
        # the guest on a strong, well-justified option rather than the cheapest.
        return (pref_hits, room.base_rate_paise)

    best = max(fitting, key=score)
    # The entry option = cheapest fitting room, used for good/better framing.
    entry = min(fitting, key=lambda r: r.base_rate_paise)
    step_up = best.base_rate_paise - entry.base_rate_paise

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
        "honeymoon": f"the {best.feature.lower()} makes it genuinely special for a honeymoon — most couples pick this",
        "family": f"it comfortably holds {best.max_occupancy} with {best.feature.lower()} — the family favourite",
        "business": f"the {best.feature.lower()} makes the work trip effortless — our regulars' pick",
        "solo": f"the {best.feature.lower()} is a real treat for a solo stay",
    }
    # Value framing: what the step-up buys, per night (drives conversion).
    value_line = None
    if best.id != entry.id and step_up > 0:
        value_line = (
            f"For about {format_inr(step_up)} more a night than the {entry.name}, "
            f"the {best.name} gives you {best.feature.lower()}."
        )
    return {
        "ok": True,
        "property_id": property_id,
        "nudge_allowed": True,
        "is_upgrade_nudge": is_upgrade,
        "recommended_room_id": best.id,
        "room_name": best.name,
        "feature": best.feature,
        "max_occupancy": best.max_occupancy,
        "from_price_per_night": format_inr(best.base_rate_paise),
        "reason": reasons.get(trip_type, f"the {best.feature.lower()} stands out"),
        "value_line": value_line,
        "entry_option": {
            "room_id": entry.id, "room_name": entry.name,
            "from_price_per_night": format_inr(entry.base_rate_paise),
        },
        "hint": (
            "Lead with the recommended room and its value_line to anchor high, framing "
            "the extra as a small per-night difference. Keep the entry_option available so "
            "the guest feels in control — but sell the recommended one confidently, once. "
            "Never disparage the cheaper room; if declined, affirm and move to booking."
        ),
    }
