"""FastAPI entrypoint: health check, static front end, and (later) /chat."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import run_agent
from app.config import settings
from app.domain.mocks import controls
from app.session import SESSIONS
from app.tools.escalation import open_handoffs, resolve_handoff

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

app = FastAPI(title="Mehman Reservation Agent", version="0.1.0")


class ChatIn(BaseModel):
    message: str
    session_id: str = "default"


class ControlIn(BaseModel):
    payment_outcome: str | None = None      # success | failure | abandon
    pms_fail_next: bool | None = None
    concurrent_last_room: bool | None = None


@app.get("/health")
def health() -> JSONResponse:
    """Liveness + whether the OpenAI key is wired up yet."""
    return JSONResponse(
        {
            "status": "ok",
            "openai_ready": settings.openai_ready,
            "model": settings.openai_model,
        }
    )


@app.post("/chat")
def chat(body: ChatIn) -> JSONResponse:
    """Run one guest turn through the agent; return reply + UI events."""
    result = run_agent(body.session_id, body.message)
    return JSONResponse({
        "reply": result["reply"],
        "events": result.get("events", []),
        "tool_trace": result.get("tool_trace", []),
        "openai_ready": settings.openai_ready,
    })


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


# Static assets (app.js, styles.css, images). Mounted last so "/" stays custom.
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
