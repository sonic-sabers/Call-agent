"""loyalty_query: tier, points, past stays, and the tier perk."""

from __future__ import annotations

from typing import Any

from app.registry import Stage, tool
from app.session import SessionContext
from app.tools._common import resolve_guest

# Tier perks (mock). Applied as a warm gesture, not a priced discount.
_TIER_PERKS = {
    "platinum": "Complimentary room upgrade (subject to availability) + guaranteed late checkout",
    "gold": "Complimentary breakfast for two + early check-in when available",
    "silver": "Welcome drink and a room on a higher floor when available",
}


@tool(
    "loyalty_query", Stage.LOYALTY,
    "Look up a guest's loyalty tier, points, and past stays, and surface the "
    "perk their tier earns. Identify the guest by guest_id or phone.",
    {
        "type": "object",
        "properties": {
            "guest_id": {"type": "string", "description": "Known guest id."},
            "phone": {"type": "string", "description": "Guest phone number."},
        },
    },
    aliases=("check_loyalty", "get_loyalty"),
)
def loyalty_query(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    guest = resolve_guest(ctx, args)
    if guest is None:
        return {"ok": False, "error": "not_found",
                "detail": "No matching guest; treat as a new guest."}

    tier = guest.get("loyalty_tier")
    perk = _TIER_PERKS.get(tier or "", "Enrol to start earning perks on future stays")
    return {
        "ok": True,
        "guest_id": guest.get("id"),
        "name": guest.get("name"),
        "loyalty_tier": tier,
        "loyalty_points": guest.get("loyalty_points", 0),
        "past_stays": guest.get("past_stays", []),
        "tier_perk": perk,
        "hint": "Acknowledge their status warmly; offer the perk as a gesture, not a hard price cut.",
    }
