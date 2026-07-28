"""Conversational helpers + complaint / special-request logging."""

from __future__ import annotations

from typing import Any

from app.domain.store import booking_store
from app.registry import Stage, tool
from app.session import SessionContext

# Words that signal a complaint needs a human, not just a log entry.
_ANGRY = (
    "angry", "furious", "worst", "terrible", "unacceptable", "disgusting",
    "refund now", "never again", "horrible", "pathetic", "cheated", "fraud",
    "lawyer", "sue", "not working", "broken", "no ac", "ac not", "leaking",
)


@tool(
    "greeting", Stage.SMALLTALK,
    "Open or reopen the conversation warmly. No side effects.",
    {"type": "object", "properties": {}},
)
def greeting(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    return {
        "ok": True,
        "hint": "Greet warmly in one line, mirror the guest's language, invite the booking need.",
    }


@tool(
    "smalltalk", Stage.SMALLTALK,
    "Handle light off-topic chatter, then steer gently back to helping the guest book.",
    {"type": "object", "properties": {}},
)
def smalltalk(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    return {"ok": True, "hint": "Reply briefly and warmly, then offer to help with a stay."}


@tool(
    "confirm_close", Stage.SMALLTALK,
    "Wrap up the conversation once the guest is done.",
    {"type": "object", "properties": {}},
)
def confirm_close(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    return {"ok": True, "hint": "Thank them warmly and leave the door open for anything else."}


@tool(
    "complaint", Stage.HANDOFF,
    "Log a guest complaint, attach it to the active booking, and decide whether "
    "it needs a human. Use for service issues (e.g. AC not working).",
    {
        "type": "object",
        "properties": {
            "issue": {"type": "string", "description": "The guest's complaint in their words."},
            "booking_id": {"type": "string", "description": "Booking id if known."},
        },
        "required": ["issue"],
    },
    writes=True,
)
def complaint(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    issue = args.get("issue", "")
    lowered = issue.lower()
    needs_escalation = any(w in lowered for w in _ANGRY)
    sentiment = "negative" if needs_escalation else "neutral"

    booking_id = args.get("booking_id") or ctx.active_booking_id
    attached = False
    if booking_id:
        booking = booking_store.get(booking_id)
        if booking:
            note = {"type": "complaint", "issue": issue, "sentiment": sentiment}
            booking.guest.setdefault("_log", []).append(note)
            booking_store.upsert(booking)
            attached = True

    return {
        "ok": True,
        "logged": True,
        "attached_to_booking": attached,
        "sentiment": sentiment,
        "needs_escalation": needs_escalation,
        "needs_human": needs_escalation,
        "hint": (
            "Apologise sincerely first. If needs_escalation, call escalate_human. "
            "Never promise specific compensation yourself."
        ),
    }


@tool(
    "special_request", Stage.BOOKING,
    "Record a special request (e.g. high floor, extra bed, anniversary cake) "
    "and attach it to the booking.",
    {
        "type": "object",
        "properties": {
            "request": {"type": "string", "description": "The special request."},
            "booking_id": {"type": "string", "description": "Booking id if known."},
        },
        "required": ["request"],
    },
    writes=True,
)
def special_request(args: dict[str, Any], ctx: SessionContext) -> dict[str, Any]:
    request = args.get("request", "")
    booking_id = args.get("booking_id") or ctx.active_booking_id
    attached = False
    if booking_id:
        booking = booking_store.get(booking_id)
        if booking:
            requests = booking.guest.setdefault("_requests", [])
            if request not in requests:
                requests.append(request)
            booking_store.upsert(booking)
            attached = True
    elif request and request not in ctx.special_requests:
        ctx.special_requests.append(request)
    return {
        "ok": True,
        "logged": True,
        "attached_to_booking": attached,
        "hint": "Confirm warmly it is noted for the booking; flag that non-standard requests, extra beds, pets, accessibility, and early or late check-in are subject to property confirmation.",
    }
