"""escalate_human: package full context and hand off on the same thread."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.domain.models import format_inr
from app.domain.store import booking_store, catalog, handoff_store
from app.registry import Stage, tool
from app.session import SessionContext

# Duty-manager queue, persisted (Neon/Supabase or SQLite) so it survives restarts.


def open_handoffs() -> list[dict[str, Any]]:
    return handoff_store.list()


def resolve_handoff(handoff_id: str, manager: str = "Duty Manager") -> bool:
    h = handoff_store.get(handoff_id)
    if h and h.get("status") == "open":
        h["status"] = "taken"
        h["taken_by"] = manager
        h["taken_at"] = datetime.now().isoformat(timespec="seconds")
        handoff_store.put(handoff_id, h, created_at=h.get("handed_off_at", ""),
                          updated_at=h["taken_at"])
        return True
    return False


@tool(
    "escalate_human", Stage.HANDOFF,
    "Hand the conversation to a human duty manager with full context (guest, "
    "room, booking value, sentiment, issue) so nothing is repeated. Use for "
    "angry guests, compensation decisions, or anything beyond the agent's remit.",
    {
        "type": "object",
        "properties": {
            "issue": {"type": "string", "description": "What needs a human, in brief."},
            "sentiment": {
                "type": "string",
                "enum": ["neutral", "frustrated", "angry"],
                "description": "Detected guest sentiment.",
            },
            "booking_id": {"type": "string", "description": "Booking id if there is one."},
        },
        "required": ["issue"],
    },
    writes=True,
    aliases=("handoff", "transfer_to_human"),
)
def escalate_human(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    booking_id = args.get("booking_id") or ctx.active_booking_id
    booking = booking_store.get(booking_id) if booking_id else None

    room_name = None
    booking_value = None
    if booking:
        room = catalog.get_room(booking.room_id)
        room_name = room.name if room else booking.room_id
        total = (booking.quote or {}).get("grand_total_paise")
        booking_value = format_inr(total) if total is not None else None

    context = {
        "id": "ho_" + uuid.uuid4().hex[:8],
        "session_id": ctx.session_id,
        "guest": ctx.guest or (booking.guest if booking else None),
        "booking_id": booking_id,
        "property_id": booking.property_id if booking else ctx.search.get("property_id"),
        "room": room_name,
        "booking_value": booking_value,
        "sentiment": args.get("sentiment", "frustrated"),
        "issue": args.get("issue", ""),
        "recent_messages": [
            {"role": m["role"], "content": m.get("content", "")}
            for m in ctx.messages if m["role"] in ("user", "assistant") and m.get("content")
        ][-6:],
        "status": "open",
        "handed_off_at": datetime.now().isoformat(timespec="seconds"),
    }
    handoff_store.put(context["id"], context,
                      created_at=context["handed_off_at"],
                      updated_at=context["handed_off_at"])
    ctx.emit("handoff", context)
    return {
        "ok": True,
        "handoff": context,
        "hint": (
            "Tell the guest warmly you're bringing in the duty manager on this "
            "same chat. Apologise; do NOT promise specific compensation — that's "
            "the manager's call."
        ),
    }
