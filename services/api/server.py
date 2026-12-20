"""Mehman Voice — API service.

The hub of the voice product. It:

  * mints LiveKit access tokens for the browser mic client            (GET /token)
  * runs a WebSocket event bus the operator dashboard subscribes to    (WS  /ws)
  * ingests live events posted by the voice worker and fans them out   (POST /ingest)
  * runs the text-sim fallback through the SAME hard-gate orchestrator  (POST /sim/chat)
  * flips the demo payment levers                                       (POST /demo/control)
  * serves the ops feeds (bookings, revenue, conversations) + dashboard

The voice worker (separate process) streams its events here via /ingest; the
text-sim path streams the identical event shapes directly. Both share the same
booking store, so every dashboard panel is consistent regardless of channel.

Run from the repo root:
    uvicorn services.api.server:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import io
import sys
import time
import wave
from collections import deque
from pathlib import Path

# Repo root on path so `app.*` imports resolve when run as services.api.server.
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from datetime import datetime  # noqa: E402

from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from app.config import settings  # noqa: E402
from app.domain.mocks import controls  # noqa: E402
from app.domain.models import format_inr  # noqa: E402
from app.domain.store import booking_store, catalog, conversation_store  # noqa: E402
from app.session import SESSIONS, SessionContext  # noqa: E402
from app.voice import voice_config  # noqa: E402
from app.voice.orchestrator import run_turn  # noqa: E402

WEB_DIR = _ROOT / "web"
_PAID_STATES = {"DepositPaid", "BalanceScheduled", "BalancePaid", "FullySettled"}

app = FastAPI(title="Mehman Voice API", version="1.0.0")


# ---------------------------------------------------------------------------
# WebSocket event bus
# ---------------------------------------------------------------------------

class EventBus:
    """Fans out live events (transcript, tool calls, gate decisions, cards,
    phase changes) to every connected dashboard socket, and keeps a short replay
    buffer so a socket that connects mid-call still sees recent context."""

    REPLAY = 200

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._recent: deque[dict] = deque(maxlen=self.REPLAY)

    async def register(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def unregister(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def replay_to(self, ws: WebSocket) -> None:
        for msg in list(self._recent):
            try:
                await ws.send_json(msg)
            except Exception:
                return

    async def broadcast(self, message: dict) -> None:
        self._recent.append(message)
        dead: list[WebSocket] = []
        for ws in list(self._clients):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    @property
    def count(self) -> int:
        return len(self._clients)


bus = EventBus()


@app.websocket("/ws")
async def ws_events(ws: WebSocket) -> None:
    await bus.register(ws)
    try:
        await ws.send_json({"kind": "hello", "payload": {"voice_ready": settings.voice_ready,
                                                          "stack": voice_config.describe()}})
        await bus.replay_to(ws)  # recent context for a socket joining mid-call
        while True:
            await ws.receive_text()  # client keep-alive; we ignore contents
    except WebSocketDisconnect:
        pass
    finally:
        bus.unregister(ws)


class IngestIn(BaseModel):
    kind: str
    payload: dict = {}
    session_id: str | None = None
    ts: float | None = None
    channel: str = "voice"


@app.post("/ingest")
@app.post("/internal/events")
async def ingest(body: IngestIn) -> JSONResponse:
    """The voice worker posts each live event here; we fan it out to dashboards.
    Available as /voice/ingest and /voice/internal/events (mounted under /voice)."""
    await bus.broadcast(body.model_dump())
    return JSONResponse({"ok": True, "subscribers": bus.count})


# ---------------------------------------------------------------------------
# LiveKit token
# ---------------------------------------------------------------------------

@app.get("/token")
def token(identity: str = "guest", room: str = "mehman-voice", client_greeting: bool = False) -> JSONResponse:
    """Mint a LiveKit access token for the browser mic client."""
    if not settings.livekit_ready:
        return JSONResponse(
            {"ok": False, "error": "livekit_not_configured",
             "detail": "Set LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET to enable voice."},
            status_code=503,
        )
    from livekit import api  # lazy import

    grant = api.VideoGrants(room_join=True, room=room, can_publish=True, can_subscribe=True)
    tok = (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(identity)
        .with_metadata('{"client_greeting":true}' if client_greeting else '{}')
        .with_grants(grant)
        .to_jwt()
    )
    return JSONResponse({"ok": True, "token": tok, "url": settings.livekit_url, "room": room})


@app.get("/greeting.wav")
async def greeting_audio():
    from fastapi.responses import Response
    from app.voice.greeting import GREETING, SAMPLE_RATE, prepare_greeting

    audio = await asyncio.to_thread(prepare_greeting)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(audio)
    return Response(output.getvalue(), media_type="audio/wav", headers={"X-Greeting-Text": GREETING})


# ---------------------------------------------------------------------------
# Text-sim fallback — same orchestrator, no voice creds needed
# ---------------------------------------------------------------------------

class SimIn(BaseModel):
    message: str
    session_id: str = "sim"
    guest_id: str | None = None


def _persist_conversation(ctx: SessionContext) -> None:
    turns = [
        {"role": m["role"], "content": m["content"]}
        for m in ctx.messages
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    if not turns:
        return
    now = datetime.now().isoformat(timespec="seconds")
    last = turns[-1]
    existing = conversation_store.get(ctx.session_id)
    created = existing.get("started_at") if existing else now
    doc = {
        "session_id": ctx.session_id, "guest_id": ctx.guest_id, "guest": ctx.guest,
        "guest_name": (ctx.guest or {}).get("name"),
        "guest_phone": (ctx.guest or {}).get("phone"),
        "turns": turns, "message_count": len(turns), "last_role": last["role"],
        "last_message": last["content"][:280], "active_booking_id": ctx.active_booking_id,
        "money_seen": sorted(ctx.money_seen), "upgrade_nudge_used": ctx.upgrade_nudge_used,
        "started_at": created, "updated_at": now,
    }
    conversation_store.put(ctx.session_id, doc, created_at=created, updated_at=now)


@app.post("/sim/chat")
async def sim_chat(body: SimIn) -> JSONResponse:
    """Run one text turn through the hard gate, streaming every step to the bus."""
    ctx = SESSIONS.get_or_create(body.session_id)
    if body.guest_id:
        ctx.guest_id = body.guest_id

    loop = asyncio.get_running_loop()

    def sink(ev: dict) -> None:
        ev = {**ev, "session_id": body.session_id, "channel": "sim"}
        asyncio.run_coroutine_threadsafe(bus.broadcast(ev), loop)

    result = await run_in_threadpool(
        run_turn, body.session_id, body.message, voice=False, on_event=sink
    )
    await run_in_threadpool(_persist_conversation, ctx)
    return JSONResponse({
        "reply": result["reply"], "events": result.get("events", []),
        "tool_trace": result.get("tool_trace", []), "gate_log": result.get("gate_log", []),
        "phase": result.get("phase"), "openai_ready": settings.openai_ready,
    })


# ---------------------------------------------------------------------------
# Demo controls + reset
# ---------------------------------------------------------------------------

class ControlIn(BaseModel):
    payment_outcome: str | None = None
    pms_fail_next: bool | None = None
    concurrent_last_room: bool | None = None


@app.post("/demo/control")
async def demo_control(body: ControlIn) -> JSONResponse:
    if body.payment_outcome in ("success", "failure", "abandon"):
        controls.payment_outcome = body.payment_outcome  # type: ignore[assignment]
    if body.pms_fail_next is not None:
        controls.pms_fail_next = body.pms_fail_next
    if body.concurrent_last_room is not None:
        controls.concurrent_last_room = body.concurrent_last_room
    state = {"payment_outcome": controls.payment_outcome, "pms_fail_next": controls.pms_fail_next,
             "concurrent_last_room": controls.concurrent_last_room}
    await bus.broadcast({"kind": "controls", "payload": state})
    return JSONResponse(state)


class ResetIn(BaseModel):
    session_id: str = "sim"


@app.post("/reset")
def reset(body: ResetIn) -> JSONResponse:
    from app.voice.orchestrator import reset_state
    SESSIONS.reset(body.session_id)
    reset_state(body.session_id)  # clear stage + cart + grounded confirmations
    return JSONResponse({"ok": True, "session_id": body.session_id})


# ---------------------------------------------------------------------------
# Payment sim: a stand-in hosted-checkout page + webhook that drives the saga
# ---------------------------------------------------------------------------

_PAY_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Mehman — Secure Payment</title>
<style>body{{font-family:-apple-system,system-ui,sans-serif;background:#0e1116;color:#e6edf3;
display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center}}
.card{{background:#161b22;border:1px solid #2a323d;border-radius:14px;padding:28px;max-width:340px;width:100%;text-align:center}}
h1{{font-size:16px}}.amt{{font-size:28px;font-weight:700;color:#f0883e;margin:12px 0}}
button{{width:100%;padding:12px;border:0;border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;margin-top:8px}}
.pay{{background:#3fb950;color:#04260f}}.fail{{background:#21262d;color:#8b98a5}}
#msg{{margin-top:14px;font-size:13px;color:#8b98a5}}</style></head>
<body><div class=card><h1>Mehman · Secure Payment</h1>
<div class=amt>{amount}</div><div>Booking {booking_id}</div>
<button class=pay onclick="pay('success')">Pay now (simulate success)</button>
<button class=fail onclick="pay('failure')">Simulate failure</button>
<div id=msg></div></div>
<script>async function pay(outcome){{document.getElementById('msg').textContent='Processing…';
const r=await fetch(location.pathname+'/complete',{{method:'POST',headers:{{'Content-Type':'application/json'}},
body:JSON.stringify({{outcome}})}});const d=await r.json();
document.getElementById('msg').textContent=d.ok?('✅ '+(d.payment_status||'done')+' — you can return to your call.'):('⚠️ '+(d.detail||'error'));}}</script>
</body></html>"""


@app.get("/pay/{booking_id}")
def pay_page(booking_id: str):
    from fastapi.responses import HTMLResponse
    b = booking_store.get(booking_id)
    amount = _booking_row(b)["grand_total"] if b else "—"
    return HTMLResponse(_PAY_PAGE.format(booking_id=booking_id, amount=amount))


class PayCompleteIn(BaseModel):
    outcome: str = "success"  # success | failure


@app.post("/pay/{booking_id}/complete")
async def pay_complete(booking_id: str, body: PayCompleteIn) -> JSONResponse:
    """Simulated hosted-checkout callback. Drives the same money->PMS saga the
    voice/text agent uses, then broadcasts the outcome to the dashboard."""
    from app.domain.mocks import controls
    from app.tools.payment import reconcile_paid
    b = booking_store.get(booking_id)
    if b is None:
        return JSONResponse({"ok": False, "detail": "unknown booking"}, status_code=404)
    if body.outcome == "failure":
        await bus.broadcast({"kind": "card", "payload": {"kind": "payment_failed",
                            "payload": {"booking_id": booking_id}}, "session_id": booking_id})
        return JSONResponse({"ok": True, "payment_status": "failed"})
    controls.payment_outcome = "success"  # type: ignore[assignment]
    ok = reconcile_paid(booking_id)
    _invalidate_bookings_cache()  # reflect the confirmed booking immediately
    b2 = booking_store.get(booking_id)
    await bus.broadcast({"kind": "card", "payload": {"kind": "booking_confirmed",
                        "payload": {"booking_id": booking_id, "state": b2.state if b2 else None}},
                        "session_id": booking_id})
    return JSONResponse({"ok": True, "payment_status": "success", "reconciled": ok,
                         "state": b2.state if b2 else None})


# ---------------------------------------------------------------------------
# Ops feeds (bookings / revenue / conversations) + health
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({
        "status": "ok", "openai_ready": settings.openai_ready, "model": settings.openai_model,
        "voice_ready": settings.voice_ready, "livekit_ready": settings.livekit_ready,
        "persistence": settings.persistence, "stack": voice_config.describe(),
        "cities": list(dict.fromkeys(p.city for p in catalog.list_properties())),
    })


def _amount_paid_paise(b) -> int:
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
    return {
        "id": b.id, "guest_name": (b.guest or {}).get("name", "—"),
        "guest_phone": (b.guest or {}).get("phone", ""),
        "property_name": prop.name if prop else b.property_id,
        "room_name": room.name if room else b.room_id,
        "check_in": b.check_in, "check_out": b.check_out, "nights": q.get("nights"),
        "occupancy": b.occupancy, "state": b.state, "is_confirmed": b.state in _PAID_STATES,
        "payment_kind": sched.get("kind"), "grand_total": format_inr(grand),
        "grand_total_paise": grand, "collected": format_inr(paid), "collected_paise": paid,
        "outstanding": format_inr(max(0, grand - paid)),
        "upsell_total_paise": q.get("upsell_subtotal_paise", 0),
        "upsells": [{"name": u.get("name"), "amount_paise": u.get("total_paise", 0)}
                    for u in (b.upsells or [])],
        "pms_ref": b.pms_ref, "retry_queued": b.retry_queued, "created_at": b.created_at,
    }


# Short TTL cache: the dashboard polls /bookings every few seconds (and there may
# be several tabs). Coalesce bursts into one DB read so Neon isn't hammered / rate
# limited. 2s staleness is fine for an ops view; a payment webhook busts it.
_BOOKINGS_TTL = 2.0
_bookings_cache: dict = {"at": 0.0, "data": None}


def _invalidate_bookings_cache() -> None:
    _bookings_cache["data"] = None


@app.get("/bookings")
def bookings() -> JSONResponse:
    now = time.monotonic()
    if _bookings_cache["data"] is not None and now - _bookings_cache["at"] < _BOOKINGS_TTL:
        return JSONResponse(_bookings_cache["data"])
    rows = [_booking_row(b) for b in booking_store.list()]
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    confirmed = [r for r in rows if r["is_confirmed"]]
    collected = sum(r["collected_paise"] for r in rows)
    upsell_rev = sum(r["upsell_total_paise"] for r in confirmed)
    with_upsell = sum(1 for r in confirmed if r["upsells"])
    summary = {
        "total_bookings": len(rows), "confirmed": len(confirmed),
        "collected": format_inr(collected),
        "gross_booking_value": format_inr(sum(r["grand_total_paise"] for r in confirmed)),
        "upsell_revenue": format_inr(upsell_rev),
        "upsell_attach_rate_pct": round(with_upsell / len(confirmed) * 100) if confirmed else 0,
    }
    payload = {"summary": summary, "bookings": rows}
    _bookings_cache.update(at=now, data=payload)
    return JSONResponse(payload)


@app.get("/bookings/{booking_id}")
def booking_status(booking_id: str) -> JSONResponse:
    b = booking_store.get(booking_id)
    if b is None:
        return JSONResponse({"found": False})
    return JSONResponse({"found": True, **_booking_row(b)})


@app.get("/conversations")
def conversations() -> JSONResponse:
    convos = sorted(conversation_store.list(), key=lambda c: c.get("updated_at") or "", reverse=True)
    return JSONResponse({"conversations": convos, "count": len(convos)})


# ---------------------------------------------------------------------------
# Dashboard (served last so "/" stays custom)
# ---------------------------------------------------------------------------

@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "voice.html")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
