"""negotiate: value-first bargaining that respects floor and ceiling (Law 4)."""

from __future__ import annotations

from typing import Any

from app.domain.models import format_inr
from app.domain.store import catalog
from app.registry import Stage, tool
from app.session import SessionContext

# A discount at or below this is a "small give" the agent may auto-approve.
# Kept deliberately small: discounts are a last resort, perks come first.
AUTO_APPROVE_PCT = 3


def _perk_bundle(property_id: str, nights: int) -> dict[str, Any]:
    """A value-add bundle (breakfast + late checkout) to hold rate with."""
    items, value = [], 0
    for item in catalog.upsells_for_property(property_id):
        if "breakfast" in item.id or "late-checkout" in item.id:
            qty = nights if item.unit == "per_night" else 1
            total = item.price_paise * qty
            value += total
            items.append({"id": item.id, "name": item.name, "value": format_inr(total)})
    return {"items": items, "value_paise": value, "value": format_inr(value)}


@tool(
    "negotiate", Stage.NEGOTIATION,
    "Handle a discount request value-first. Prefer HOLDING the rate and adding "
    "perks (breakfast, late checkout); only offer a bounded discount if pushed. "
    "Any discount respects the room's floor price and the agent's ceiling. "
    "Small gives are auto-approved; larger ones need a human.",
    {
        "type": "object",
        "properties": {
            "room_id": {"type": "string", "description": "Room being negotiated (defaults to last quote)."},
            "requested_discount_pct": {
                "type": "number",
                "description": "Discount the guest is asking for, in percent.",
            },
        },
    },
    aliases=("handle_discount", "bargain"),
)
def negotiate(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    lq = ctx.last_quote or {}
    room_id = args.get("room_id") or lq.get("room_id")
    room = catalog.get_room(room_id) if room_id else None
    if room is None:
        return {"ok": False, "error": "invalid", "detail": "Get a quote first so I know the room."}

    nights = lq.get("nights") or len(ctx.search.get("nights", [])) or 1
    room_subtotal = lq.get("room_subtotal_paise")
    if room_subtotal is None:
        room_subtotal = room.base_rate_paise * nights

    ceiling = room.agent_discount_ceiling_pct
    floor_subtotal = room.floor_rate_paise * nights

    perk = _perk_bundle(room.property_id, nights)

    requested = float(args.get("requested_discount_pct") or 0)
    # Bound the ask by the ceiling first.
    allowed_pct = min(requested, ceiling) if requested else min(ceiling, AUTO_APPROVE_PCT)

    discounted_subtotal = room_subtotal - round(room_subtotal * allowed_pct / 100)
    floor_hit = discounted_subtotal < floor_subtotal
    if floor_hit:
        # Clamp to the floor: never go below it.
        discounted_subtotal = floor_subtotal
        effective_pct = round((room_subtotal - floor_subtotal) / room_subtotal * 100, 1)
    else:
        effective_pct = round(allowed_pct, 1)

    discount_paise = room_subtotal - discounted_subtotal
    approval = "auto" if effective_pct <= AUTO_APPROVE_PCT else "needs_human"

    ctx.negotiation_used = True
    return {
        "ok": True,
        "room_id": room.id,
        "room_name": room.name,
        "strategy": "value_first",
        "recommended": "perks",
        "perk_bundle": perk,
        "discount_option": {
            "requested_pct": requested,
            "ceiling_pct": ceiling,
            "effective_pct": effective_pct,
            "floor_respected": True,
            "floor_hit": floor_hit,
            "discount": format_inr(discount_paise),
            "discount_paise": discount_paise,
            "new_room_subtotal": format_inr(discounted_subtotal),
            "new_room_subtotal_paise": discounted_subtotal,
            "approval": approval,
        },
        "hint": (
            "Lead with the perk bundle to hold the rate. Only offer the discount "
            "if the guest insists. If approval is 'needs_human', say you'll check "
            "with the team rather than confirming it outright."
        ),
    }
