"""Mehman Voice — LiveKit worker, OpenAI Realtime HYBRID (low-latency).

Speech-to-speech via the OpenAI Realtime API (`gpt-realtime`): audio in, audio
out, ~sub-second — no STT→LLM→TTS cascade, no 2-3 sequential text round-trips.
That removes the ~3-5s floor of the cascade worker (services/voice_agent/worker.py).

The safety trade, made explicit: the Realtime model SPEAKS directly, so there is
no pre-TTS text gate (money/confirmation guardrails can't inspect words before
they're heard). Money safety is preserved where it actually matters — at the
TOOL boundary:

  * money still comes ONLY from tools — the deterministic pricing/booking engine.
    The model cannot invent a price; it must call quote_price / create_booking /
    take_payment, which return exact figures.
  * ``conversation_fsm.money_veto`` is enforced INSIDE the tool wrappers: no hold
    without a quote, no charge without a live hold, no balance without a schedule.
    An out-of-order write is refused before it runs, exactly as in the cascade.

So: fast conversation everywhere, deterministic + precondition-gated money.

Run (after the API is up), from the repo root:
    python services/voice_agent/worker_realtime.py start
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import httpx  # noqa: E402

from livekit.agents import (  # noqa: E402
    Agent,
    AgentSession,
    JobContext,
    RoomInputOptions,
    WorkerOptions,
    cli,
    function_tool,
)
from livekit.plugins import openai as lkopenai  # noqa: E402
try:
    from livekit.plugins import noise_cancellation  # noqa: E402
except Exception:  # pragma: no cover
    noise_cancellation = None

import app.tools  # noqa: F401,E402  (registers all tools onto REGISTRY)
from app.config import settings  # noqa: E402
from app.registry import REGISTRY  # noqa: E402
from app.session import SESSIONS  # noqa: E402
from app.voice import conversation_fsm as fsm  # noqa: E402
from app.voice.orchestrator import reset_state, seed_greeting  # noqa: E402
from app.voice.system_prompt import voice_system_prompt  # noqa: E402

log = logging.getLogger("mehman.voice.realtime")
log.setLevel(logging.INFO)

REALTIME_MODEL = "gpt-realtime"
REALTIME_VOICE = "marin"
GREETING = ("Namaste, thanks for calling Mehman. I'm Mira, your virtual booking "
            "assistant. Which city — Agartala, Cherrapunji, or Coorg — and your "
            "dates and number of guests?")

# Realtime speaks directly, so tell it to lean on tools for anything factual.
REALTIME_SUFFIX = (
    "\n\n## Voice (realtime) rules\n"
    "You are on a live phone call. Keep replies to one or two short sentences. "
    "NEVER state a price, total, availability, or confirmation from memory — "
    "ALWAYS call the matching tool first and say only what it returns. Place a "
    "hold with create_booking before any payment, and never say a booking is "
    "confirmed until take_payment has returned success. If a tool refuses "
    "(vetoed), tell the guest the next step instead."
)

_http = httpx.AsyncClient(timeout=3.0)


def _post_event(event: dict) -> None:
    """Fire-and-forget event to the dashboard bus; never blocks the call."""
    async def _go():
        try:
            await _http.post(settings.api_ingest_url, json=event)
        except Exception:
            pass
    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:
        pass


def build_domain_tools(session_id: str) -> list:
    """Bridge every REGISTRY tool to a LiveKit raw function tool, sharing the
    session's context and enforcing the money gate before dispatch."""
    ctx = SESSIONS.get_or_create(session_id)

    def make(name: str):
        tool = REGISTRY.get(name)
        schema = {"name": tool.name, "description": tool.description,
                  "parameters": tool.parameters}

        async def handler(raw_arguments: dict) -> str:
            # Money gate at the tool boundary (no hold->no charge, etc.).
            veto = fsm.money_veto(name, ctx)
            if veto:
                log.info("realtime[%s]: VETO %s — %s", session_id, name, veto)
                _post_event({"kind": "gate", "payload": {"gate": "veto", "tool": name, "reason": veto},
                             "session_id": session_id, "channel": "voice"})
                return json.dumps({"ok": False, "vetoed": True, "reason": veto})
            _post_event({"kind": "tool_call", "payload": {"name": name, "args": raw_arguments},
                         "session_id": session_id, "channel": "voice"})
            result = await asyncio.to_thread(REGISTRY.dispatch, name, raw_arguments, ctx)
            _post_event({"kind": "tool_result", "payload": {"name": name, "ok": result.get("ok")},
                         "session_id": session_id, "channel": "voice"})
            for ev in ctx.drain_events():
                _post_event({"kind": "card", "payload": ev, "session_id": session_id, "channel": "voice"})
            return json.dumps(result, default=str)

        return function_tool(handler, raw_schema=schema)

    return [make(n) for n in REGISTRY.names()]


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    session_id = ctx.room.name or "voice"
    reset_state(session_id)
    log.info("realtime[%s]: agent joining (model=%s voice=%s)", session_id, REALTIME_MODEL, REALTIME_VOICE)

    agent = Agent(
        instructions=voice_system_prompt() + REALTIME_SUFFIX,
        tools=build_domain_tools(session_id),
    )
    session = AgentSession(
        llm=lkopenai.realtime.RealtimeModel(model=REALTIME_MODEL, voice=REALTIME_VOICE),
    )

    # STT/agent transcripts -> dashboard bus.
    @session.on("user_input_transcribed")
    def _on_stt(ev) -> None:
        txt = getattr(ev, "transcript", "")
        if getattr(ev, "is_final", True) and txt:
            _post_event({"kind": "user", "payload": {"text": txt, "voice": True},
                         "session_id": session_id, "channel": "voice"})

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:
        item = getattr(ev, "item", None)
        if item is not None and getattr(item, "role", None) == "assistant":
            text = getattr(item, "text_content", None) or ""
            if text:
                _post_event({"kind": "assistant", "payload": {"text": text, "voice": True},
                             "session_id": session_id, "channel": "voice"})

    start_kwargs = {"agent": agent, "room": ctx.room}
    if noise_cancellation is not None:
        start_kwargs["room_input_options"] = RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC())

    _post_event({"kind": "call_started", "payload": {"room": session_id, "mode": "realtime",
                 "model": REALTIME_MODEL}, "session_id": session_id, "channel": "voice"})
    await session.start(**start_kwargs)

    seed_greeting(session_id, GREETING)
    await session.generate_reply(instructions=f"Greet the caller exactly: {GREETING}")
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True},
                 "session_id": session_id, "channel": "voice"})


if __name__ == "__main__":
    if not settings.voice_ready:
        print("[worker_realtime] WARNING: voice stack not fully configured "
              "(need LIVEKIT + OPENAI keys). See .env.example.")
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
