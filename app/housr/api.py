"""Local Housr trial API. No CRM or WhatsApp integrations."""
from __future__ import annotations

import asyncio
import json
import uuid
import logging

import httpx
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.housr import agent

@asynccontextmanager
async def lifespan(_app):
    yield
    await agent.brain.aclose()


router = APIRouter(prefix="/housr", lifespan=lifespan)
WEB = Path(__file__).resolve().parents[2] / "web"
SESSION_PATTERN = r"^housr-[a-zA-Z0-9-]{1,80}$"


def voice_ready(mode="cascade") -> bool:
    if mode == "realtime":
        return settings.openai_ready
    return bool(settings.livekit_ready and settings.openai_ready and settings.elevenlabs_api_key)


class TurnIn(BaseModel):
    session_id: str = Field(pattern=SESSION_PATTERN)
    message: str = Field(min_length=1, max_length=4000)
    voice: bool = False


class StartIn(BaseModel):
    line: Literal["browser", "01141133967", "01141168582"] = "browser"
    source: Literal["Unknown", "Website", "Google Ads", "Browser test"] = "Unknown"
    mode: Literal["cascade", "realtime"] = "cascade"


class RealtimeFieldsIn(BaseModel):
    fields: dict[Literal["city", "area", "room_type", "budget", "move_in_date", "preferences"], str] = Field(default_factory=dict, max_length=6)
    preferences_answered: bool = False
    language: Literal["en", "hi"] = "en"


class EscalationIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    issue: str = Field(min_length=1, max_length=500)


class RealtimeEventIn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=8000)
    item_id: str = Field(min_length=1, max_length=200)
    created_at: float = Field(ge=0)
    interrupted: bool = False


class LiveOfferIn(BaseModel):
    sdp: str = Field(min_length=1, max_length=65536)


_LIVE_CLIENT: httpx.AsyncClient | None = None


async def _create_live_session(payload):
    """Shared pooled client, short timeouts, one fast retry on connect errors and 5xx."""
    global _LIVE_CLIENT
    if _LIVE_CLIENT is None:
        _LIVE_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(8, connect=3))
    for attempt in (1, 2):
        try:
            response = await _LIVE_CLIENT.post("https://api.openai.com/v1/live/sessions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"}, json=payload)
            if response.status_code >= 500 and attempt == 1:
                continue
            response.raise_for_status()
            return response
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if attempt == 2:
                raise
    raise httpx.HTTPError("unreachable")


@router.post("/realtime/{session_id}/connect")
async def live_connect(session_id: str, body: LiveOfferIn):
    from app.housr import live
    async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
        doc = realtime_doc(session_id)
        if not voice_ready("realtime"):
            raise HTTPException(503, "Set OPENAI_API_KEY on the server to enable GPT-Live.")
        if not body.sdp.startswith("v=0"):
            raise HTTPException(400, "Invalid WebRTC SDP offer")
        if doc.get("opted_out"):
            raise HTTPException(409, "This caller has opted out. Start a new enquiry.")
        try:
            response = await _create_live_session({"session": live.session_config(doc),
                                                   "transport": {"type": "webrtc", "sdp": body.sdp}})
            result = response.json()
            answer = result["transport"]["sdp"]
            live_id = result["session"]["id"]
            if not isinstance(answer, str) or not answer or not isinstance(live_id, str):
                raise ValueError("Invalid Live response")
        except httpx.TimeoutException as exc:
            raise HTTPException(504, "GPT-Live connection timed out. Please retry.") from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(502, "GPT-Live could not start. Check API access and server configuration.") from exc
        doc["live_session_id"] = live_id
        agent.save(doc)
        return {"session": {"id": live_id}, "transport": {"type": "webrtc", "sdp": answer}}


def realtime_doc(session_id):
    doc = agent.STORE.get(session_id)
    if not doc or doc.get("voice_mode") != "realtime":
        raise HTTPException(404, "Realtime trial session not found")
    return doc


class LiveDebugIn(BaseModel):
    type: str = Field(max_length=80)
    detail: str = Field(default="", max_length=300)


@router.post("/realtime/{session_id}/debug")
async def realtime_debug(session_id: str, body: LiveDebugIn):
    logging.getLogger("uvicorn.error").info("live_event session=%s type=%s detail=%s", session_id, body.type, body.detail)
    return {"ok": True}


@router.post("/realtime/{session_id}/requirements")
async def realtime_fields(session_id: str, body: RealtimeFieldsIn):
    from app.housr import realtime
    async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
        return realtime.save_requirements(realtime_doc(session_id), body.fields,
            preferences_answered=body.preferences_answered, language=body.language)


@router.post("/realtime/{session_id}/escalation")
async def realtime_escalation(session_id: str, body: EscalationIn):
    """Save the details a human needs to follow up (name, email, issue) on this call."""
    from datetime import datetime, timezone
    async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
        doc = realtime_doc(session_id)
        doc["escalation"] = {**body.model_dump(), "at": datetime.now(timezone.utc).isoformat()}
        doc["intent"] = "human"
        agent.save(doc)
    return {"saved": True}


class ToolIn(BaseModel):
    arguments: dict[str, str] = Field(default_factory=dict, max_length=8)


@router.post("/realtime/{session_id}/tools/{name}")
async def realtime_tool(session_id: str, name: str, body: ToolIn):
    """Run one of the GPT-Live backend tools and return its result for the model."""
    from app.housr import live_tools
    args = {k: v[:300] for k, v in body.arguments.items()}
    lookups = {"search_listings": live_tools.search_listings, "get_distances": live_tools.get_distances}
    saves = {"record_short_stay": live_tools.record_short_stay, "record_complaint": live_tools.record_complaint}
    try:
        if name in lookups:
            realtime_doc(session_id)
            return lookups[name](**args)
        if name in saves:
            async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
                return saves[name](realtime_doc(session_id), **args)
    except TypeError as exc:
        raise HTTPException(422, "Invalid tool arguments") from exc
    raise HTTPException(404, "Unknown tool")


@router.post("/realtime/{session_id}/events")
async def realtime_event(session_id: str, body: RealtimeEventIn):
    from app.housr import realtime
    async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
        try:
            realtime.record_event(realtime_doc(session_id), **body.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"saved": True}


@router.post("/realtime/{session_id}/opt-out")
async def realtime_opt_out(session_id: str):
    async with agent._LOCKS.setdefault(session_id, asyncio.Lock()):
        doc = realtime_doc(session_id)
        doc.update(opted_out=True, intent="opt_out", closed=True)
        agent.save(doc)
    return {"saved": True, "opted_out": True}


@router.get("")
@router.get("/")
def call_page():
    return FileResponse(WEB / "housr.html")


@router.get("/leads")
def leads_page():
    return FileResponse(WEB / "housr-leads.html")


@router.get("/health")
def health():
    from app.housr import live
    from app.voice.voice_config import housr_speech_profile
    speech = housr_speech_profile()
    return {"voice_ready": voice_ready(), "brain_ready": settings.openai_ready, "brain_model": agent.brain.MODEL,
            "realtime_ready": voice_ready("realtime"), "realtime_model": live.MODEL,
            "realtime_voice": live.VOICE, "realtime_backend_model": live.BACKEND_MODEL,
            "realtime_transport": "webrtc",
            "speech_model": speech["model"], "speech_voice_id": speech["voice_id"],
            "prompt_cache": agent.brain.cache_stats(),
            "brain_service_tier": agent.brain.SERVICE_TIER,
            "cities": agent.CITIES, "lines": agent.LINES,
            "source_mapping": "Unconfirmed", "crm_enabled": False}


@router.post("/sessions")
def create_session(body: StartIn):
    doc = agent.start(("housr-rt-" if body.mode == "realtime" else "housr-") + uuid.uuid4().hex, body.line, body.source)
    doc["voice_mode"] = body.mode
    return agent.save(doc)


@router.get("/sessions/{session_id}")
def session(session_id: str):
    doc = agent.STORE.get(session_id)
    if not doc:
        raise HTTPException(404, "Call not found")
    return doc


@router.get("/api/leads")
def leads(city: str | None = None, source: str | None = None):
    docs = [doc for doc in agent.STORE.list() if doc.get("tenant") == "housr" and doc.get("turns")]
    if city:
        docs = [doc for doc in docs if doc.get("city") == city]
    if source:
        docs = [doc for doc in docs if doc.get("source") == source]
    docs.sort(key=lambda doc: doc["updated_at"], reverse=True)
    return {"leads": docs, "count": len(docs)}


@router.post("/turn")
async def turn(body: TurnIn):
    if not agent.STORE.get(body.session_id):
        raise HTTPException(404, "Start a Housr session first")
    return await agent.turn(body.session_id, body.message, voice=body.voice)


@router.post("/turn/stream")
async def turn_stream(body: TurnIn):
    """NDJSON: speakable `sentence` events as the model writes them, then one `final`."""
    if not agent.STORE.get(body.session_id):
        raise HTTPException(404, "Start a Housr session first")
    queue: asyncio.Queue = asyncio.Queue()

    async def run():
        try:
            result = await agent.turn(body.session_id, body.message, voice=body.voice,
                                      on_sentence=lambda text: queue.put_nowait({"type": "sentence", "text": text}))
            queue.put_nowait({"type": "final", **result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            queue.put_nowait({"type": "error", "detail": type(exc).__name__})

    async def events():
        task = asyncio.create_task(run())
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
                if event["type"] != "sentence":
                    return
        finally:
            if not task.done():
                task.cancel()  # caller hung up or was interrupted
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(events(), media_type="application/x-ndjson")


@router.get("/token")
def token(background_tasks: BackgroundTasks, session_id: str = Query(pattern=SESSION_PATTERN)):
    doc = agent.STORE.get(session_id)
    if not doc:
        raise HTTPException(404, "Start a Housr session first")
    if not voice_ready(doc.get("voice_mode", "cascade")):
        return JSONResponse({"ok": False, "detail": "The voice stack is not configured. Check the server's voice settings."}, status_code=503)
    from livekit import api
    token = (api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
             .with_identity("housr-guest-" + uuid.uuid4().hex)
             .with_grants(api.VideoGrants(room_join=True, room=session_id, can_publish=True, can_subscribe=True))
             .to_jwt())
    if doc.get("voice_mode") != "realtime":
        background_tasks.add_task(agent.warm_prompt)
    return {"ok": True, "token": token, "url": settings.livekit_url, "room": session_id}
