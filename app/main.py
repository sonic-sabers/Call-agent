"""FastAPI entrypoint: health check, static front end, and (later) /chat."""

from __future__ import annotations

import hashlib
import hmac
import json as _json
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import run_agent
from app.config import settings
from app.domain.mocks import controls
from app.domain.models import format_inr
from app.domain.store import booking_store, catalog, conversation_store
from app.session import SESSIONS, SessionContext
from app.tools.escalation import open_handoffs, resolve_handoff
from services.api.server import app as voice_app
from services.stt_playground.server import app as stt_playground_app
from app.housr.api import router as housr_router

# States that mean money has actually been collected (a real, confirmed booking).
_PAID_STATES = {"DepositPaid", "BalanceScheduled", "BalancePaid", "FullySettled"}

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

app = FastAPI(title="Mehman Reservation Agent", version="0.1.0")
app.include_router(housr_router)


class ChatIn(BaseModel):
    message: str
    session_id: str = "default"
    guest_id: str | None = None


class ControlIn(BaseModel):
    payment_outcome: str | None = None      # success | failure | abandon
    pms_fail_next: bool | None = None
    concurrent_last_room: bool | None = None


@app.get("/health")
def health() -> JSONResponse:
    """Liveness + which brain is wired to each channel.

    The two channels deliberately run different models: WhatsApp/text goes
    through the OpenAI loop in ``app/agent.py``, while the voice path runs on
    Claude (``app/voice/llm_claude.py``) for time-to-first-token. Both are
    reported so a missing key is obvious per-channel rather than app-wide."""
    from app.voice import llm_claude

    return JSONResponse(
        {
            "status": "ok",
            # WhatsApp / text channel
            "openai_ready": settings.openai_ready,
            "model": settings.openai_model,
            # Voice channel
            "voice_brain": llm_claude.describe(),
            "voice_brain_ready": settings.brain_ready,
            "persistence": settings.persistence,
            "razorpay": "test" if settings.razorpay_ready else "mock",
        }
    )


def _persist_conversation(ctx: SessionContext) -> None:
    """Store the human-readable transcript of a session so it shows live in the
    dashboard. System prompt and raw tool-call plumbing are excluded."""
    turns = [
        {"role": m["role"], "content": m["content"]}
        for m in ctx.messages
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    if not turns:
        return
    now = datetime.now().isoformat(timespec="seconds")
    last = turns[-1]
    doc = {
        "session_id": ctx.session_id,
        "guest_id": ctx.guest_id,
        "guest": ctx.guest,                       # full snapshot for rehydration
        "guest_name": (ctx.guest or {}).get("name"),
        "guest_phone": (ctx.guest or {}).get("phone"),
        "turns": turns,
        "message_count": len(turns),
        "last_role": last["role"],
        "last_message": last["content"][:280],
        "active_booking_id": ctx.active_booking_id,
        "money_seen": sorted(ctx.money_seen),      # keep the money guard consistent
        "special_requests": ctx.special_requests,
        "payment_failures": ctx.payment_failures,
        "upgrade_nudge_used": ctx.upgrade_nudge_used,
        "updated_at": now,
    }
    existing = conversation_store.get(ctx.session_id)
    created = existing.get("started_at") if existing else now
    doc["started_at"] = created
    conversation_store.put(ctx.session_id, doc, created_at=created, updated_at=now)


@app.post("/chat")
def chat(body: ChatIn) -> JSONResponse:
    """Run one guest turn through the agent; return reply + UI events."""
    ctx = SESSIONS.get_or_create(body.session_id)
    if body.guest_id:
        ctx.guest_id = body.guest_id
    result = run_agent(body.session_id, body.message)
    _persist_conversation(ctx)
    return JSONResponse({
        "reply": result["reply"],
        "events": result.get("events", []),
        "tool_trace": result.get("tool_trace", []),
        "openai_ready": settings.openai_ready,
    })


@app.get("/conversations")
def conversations() -> JSONResponse:
    """Every conversation, newest first — for the live dashboard."""
    convos = sorted(
        conversation_store.list(),
        key=lambda c: c.get("updated_at") or "", reverse=True,
    )
    return JSONResponse({"conversations": convos, "count": len(convos)})


@app.get("/conversations/{session_id}")
def conversation(session_id: str) -> JSONResponse:
    """One conversation's transcript — used by the chat UI to rehydrate on load."""
    doc = conversation_store.get(session_id)
    return JSONResponse(doc or {"session_id": session_id, "turns": []})


@app.post("/demo/control")
def demo_control(body: ControlIn) -> JSONResponse:
    """Flip the demo levers (force payment outcome, PMS failure, concurrency)."""
    if body.payment_outcome in ("success", "failure", "abandon"):
        controls.payment_outcome = body.payment_outcome  # type: ignore[assignment]
    if body.pms_fail_next is not None:
        controls.pms_fail_next = body.pms_fail_next
    if body.concurrent_last_room is not None:
        controls.concurrent_last_room = body.concurrent_last_room
    return JSONResponse({
        "payment_outcome": controls.payment_outcome,
        "pms_fail_next": controls.pms_fail_next,
        "concurrent_last_room": controls.concurrent_last_room,
    })


@app.post("/reset")
def reset(body: ChatIn) -> JSONResponse:
    """Clear a session's conversation + booking context (fresh demo run)."""
    SESSIONS.reset(body.session_id)
    return JSONResponse({"ok": True, "session_id": body.session_id})


@app.post("/razorpay/webhook")
async def razorpay_webhook(request: Request) -> JSONResponse:
    """Reconcile a real Razorpay payment. Verifies the signature when a webhook
    secret is configured, then marks the referenced booking paid."""
    from app.tools.payment import reconcile_paid

    raw = await request.body()
    secret = settings.razorpay_webhook_secret
    if secret:
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        got = request.headers.get("X-Razorpay-Signature", "")
        if not hmac.compare_digest(expected, got):
            return JSONResponse({"ok": False, "error": "bad_signature"}, status_code=400)

    try:
        payload = _json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)

    event = payload.get("event", "")
    if event in ("payment_link.paid", "payment.captured", "order.paid"):
        entity = (payload.get("payload", {}).get("payment_link")
                  or payload.get("payload", {}).get("payment") or {}).get("entity", {})
        notes = entity.get("notes") or {}
        booking_id = notes.get("booking_id")
        if not booking_id and entity.get("reference_id"):
            booking_id = str(entity["reference_id"]).split(":")[0]
        if booking_id:
            reconcile_paid(booking_id)
            return JSONResponse({"ok": True, "reconciled": booking_id})
    return JSONResponse({"ok": True, "ignored": event})


class ResolveIn(BaseModel):
    handoff_id: str
    manager: str = "Duty Manager"


@app.get("/handoffs")
def handoffs() -> JSONResponse:
    """The duty-manager queue: escalations with full context, newest first."""
    return JSONResponse({"handoffs": list(reversed(open_handoffs()))})


@app.post("/handoffs/resolve")
def handoffs_resolve(body: ResolveIn) -> JSONResponse:
    """A manager takes over a handoff."""
    ok = resolve_handoff(body.handoff_id, body.manager)
    return JSONResponse({"ok": ok, "handoff_id": body.handoff_id})


@app.get("/")
def index() -> FileResponse:
    """Serve the WhatsApp-style chat shell."""
    return FileResponse(WEB_DIR / "index.html")


@app.get("/manager")
def manager() -> FileResponse:
    """Serve the mock duty-manager console."""
    return FileResponse(WEB_DIR / "manager.html")


def _amount_paid_paise(b) -> int:
    """How much has actually been collected for a booking, given its state."""
    sched = b.payment_schedule or {}
    grand = (b.quote or {}).get("grand_total_paise", 0)
    if b.state in ("FullySettled", "BalancePaid"):
        return grand
    if b.state in ("DepositPaid", "BalanceScheduled"):
        return sched.get("deposit_paise", 0)
    return 0


def _booking_row(b) -> dict:
    prop = catalog.get_property(b.property_id)
    room = catalog.get_room(b.room_id)
    q = b.quote or {}
    sched = b.payment_schedule or {}
    paid = _amount_paid_paise(b)
    grand = q.get("grand_total_paise", 0)
    upsells = [
        {"name": u.get("name"), "amount": format_inr(u.get("total_paise", 0)),
         "amount_paise": u.get("total_paise", 0)}
        for u in (b.upsells or [])
    ]
    return {
        "id": b.id,
        "guest_name": (b.guest or {}).get("name", "—"),
        "guest_phone": (b.guest or {}).get("phone", ""),
        "property_name": prop.name if prop else b.property_id,
        "room_name": room.name if room else b.room_id,
        "check_in": b.check_in,
        "check_out": b.check_out,
        "nights": q.get("nights"),
        "occupancy": b.occupancy,
        "state": b.state,
        "is_confirmed": b.state in _PAID_STATES,
        "payment_kind": sched.get("kind"),
        "grand_total": format_inr(grand),
        "grand_total_paise": grand,
        "collected": format_inr(paid),
        "collected_paise": paid,
        "outstanding": format_inr(max(0, grand - paid)),
        "balance_due_date": sched.get("balance_due_date"),
        "upsells": upsells,
        "upsell_total": format_inr(q.get("upsell_subtotal_paise", 0)),
        "upsell_total_paise": q.get("upsell_subtotal_paise", 0),
        "pms_ref": b.pms_ref,
        "retry_queued": b.retry_queued,
        "created_at": b.created_at,
    }


@app.get("/bookings")
def bookings() -> JSONResponse:
    """Ops feed: every booking with its state, money, and upsells taken."""
    rows = [_booking_row(b) for b in booking_store.list()]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)

    confirmed = [r for r in rows if r["is_confirmed"]]
    collected = sum(r["collected_paise"] for r in rows)
    upsell_rev = sum(r["upsell_total_paise"] for r in confirmed)
    with_upsell = sum(1 for r in confirmed if r["upsells"])
    attach = round(with_upsell / len(confirmed) * 100) if confirmed else 0

    summary = {
        "total_bookings": len(rows),
        "confirmed": len(confirmed),
        "collected": format_inr(collected),
        "gross_booking_value": format_inr(sum(r["grand_total_paise"] for r in confirmed)),
        "upsell_revenue": format_inr(upsell_rev),
        "upsell_attach_rate_pct": attach,
    }

    # --- revenue by property (confirmed bookings) ---------------------------
    prop_agg: dict[str, dict] = {}
    for r in rows:
        p = prop_agg.setdefault(r["property_name"], {
            "property_name": r["property_name"], "bookings": 0, "confirmed": 0,
            "collected_paise": 0, "booking_value_paise": 0, "upsell_revenue_paise": 0,
            "with_upsell": 0,
        })
        p["bookings"] += 1
        if r["is_confirmed"]:
            p["confirmed"] += 1
            p["collected_paise"] += r["collected_paise"]
            p["booking_value_paise"] += r["grand_total_paise"]
            p["upsell_revenue_paise"] += r["upsell_total_paise"]
            if r["upsells"]:
                p["with_upsell"] += 1
    by_property = sorted(
        (
            {
                "property_name": p["property_name"],
                "bookings": p["bookings"],
                "confirmed": p["confirmed"],
                "collected": format_inr(p["collected_paise"]),
                "booking_value": format_inr(p["booking_value_paise"]),
                "upsell_revenue": format_inr(p["upsell_revenue_paise"]),
                "collected_paise": p["collected_paise"],
                "attach_rate_pct": round(p["with_upsell"] / p["confirmed"] * 100)
                if p["confirmed"] else 0,
            }
            for p in prop_agg.values()
        ),
        key=lambda x: x["collected_paise"], reverse=True,
    )

    # --- upsell performance (taken on confirmed bookings) -------------------
    ups_agg: dict[str, dict] = {}
    for r in confirmed:
        for u in r["upsells"]:
            a = ups_agg.setdefault(u["name"], {"name": u["name"], "count": 0, "revenue_paise": 0})
            a["count"] += 1
            a["revenue_paise"] += u["amount_paise"]
    upsell_breakdown = sorted(
        (
            {
                "name": a["name"],
                "count": a["count"],
                "take_rate_pct": round(a["count"] / len(confirmed) * 100) if confirmed else 0,
                "revenue": format_inr(a["revenue_paise"]),
                "revenue_paise": a["revenue_paise"],
            }
            for a in ups_agg.values()
        ),
        key=lambda x: x["revenue_paise"], reverse=True,
    )

    return JSONResponse({
        "summary": summary,
        "bookings": rows,
        "by_property": by_property,
        "upsell_breakdown": upsell_breakdown,
    })


@app.get("/bookings/{booking_id}")
def booking_status(booking_id: str) -> JSONResponse:
    """Single booking's live status — polled by the chat while awaiting payment."""
    b = booking_store.get(booking_id)
    if b is None:
        return JSONResponse({"found": False})
    return JSONResponse({"found": True, **_booking_row(b)})


@app.get("/dashboard")
def dashboard() -> FileResponse:
    """Serve the bookings/ops dashboard."""
    return FileResponse(WEB_DIR / "dashboard.html")


# The voice product (console, LiveKit token, event bus, text-sim) lives at
# /voice; "/" stays the WhatsApp-style text chat above.
app.mount("/voice", voice_app)
app.mount("/stt", stt_playground_app)

# Static assets (app.js, styles.css, images). Mounted last so "/" stays custom.
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
