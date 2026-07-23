"""Mehman Voice — LiveKit agent worker. ONE worker, two modes (VOICE_MODE):

  cascade  (default) — Deepgram STT -> [hard-gate orchestrator] -> ElevenLabs TTS.
                       Our llm_node override drives every turn through the FSM
                       veto + pre-TTS guardrails: nothing is spoken until it
                       clears both gates. Fully text-gated; ~2-5s/turn.

  realtime           — OpenAI Realtime API (speech-to-speech, ~sub-second). The
                       model speaks directly (no pre-TTS text gate), but every
                       money/booking action still goes through the SAME
                       deterministic domain tools with conversation_fsm.money_veto
                       enforced at the tool boundary (no hold -> no charge, money
                       only from tools). Fast conversation, tool-gated money.

Select with the VOICE_MODE env var (cascade | realtime). Both share prewarm,
the non-blocking dashboard event dispatcher, noise cancellation, metrics logging,
and the seeded greeting.

Run (after the API is up), from the repo root:
    python services/voice_agent/worker.py start          # cascade (default)
    VOICE_MODE=realtime python services/voice_agent/worker.py start
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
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
try:  # optional: LiveKit Cloud noise cancellation (Krisp). Skipped if absent.
    from livekit.plugins import noise_cancellation  # noqa: E402
except Exception:  # pragma: no cover
    noise_cancellation = None

import app.tools  # noqa: F401,E402  (registers all tools onto REGISTRY)
from app.config import settings  # noqa: E402
from app.registry import REGISTRY  # noqa: E402
from app.session import SESSIONS  # noqa: E402
from app.voice import conversation_fsm as fsm  # noqa: E402
from app.voice import voice_config  # noqa: E402
from app.voice.orchestrator import reset_state, seed_greeting, stream_turn  # noqa: E402
from app.voice.voice_prompt import voice_system_prompt  # noqa: E402

log = logging.getLogger("mehman.voice")
log.setLevel(logging.INFO)

VOICE_MODE = os.getenv("VOICE_MODE", "cascade").strip().lower()
REALTIME_MODEL = os.getenv("REALTIME_MODEL", "gpt-realtime")
REALTIME_VOICE = os.getenv("REALTIME_VOICE", "sage")

# Discloses the AI in the opening line (satisfies the prompt's disclosure rule)
# and is seeded into orchestrator history so Mehman doesn't re-introduce itself.
GREETING = ("Thank you for calling Polo Villas, We look after several properties, like Agartala and Cherrapunji. Which one are you interested in?")

# Realtime speaks directly, so instruct it to lean on tools for anything factual.
# Realtime follows concrete spoken-delivery instructions more reliably than
# subjective personality labels.
REALTIME_SUFFIX = (
    "\n\n## Voice delivery (how you sound)\n"
    "Sound like an experienced hotel reservations professional: confident, clear, "
    "and efficient. Speak at a brisk, controlled pace with concise sentences and "
    "minimal pauses. Lead with the answer and articulate dates, room names, prices, "
    "and confirmations clearly. Be courteous without sounding intimate, breathy, "
    "playful, theatrical, sleepy, hesitant, aggressive, or salesy. Avoid filler "
    "words, repeated greetings, and unnecessary reassurance.\n\n"
    "## Voice (realtime) rules\n"
    "You are on a live phone call. Keep replies to one or two short sentences. "
    "NEVER state a price, total, availability, or confirmation from memory — "
    "ALWAYS call the matching tool first and say only what it returns. Place a "
    "hold with create_booking before any payment, and never say a booking is "
    "confirmed until take_payment returns success. If a tool refuses (vetoed), "
    "tell the guest the next step instead."
)

_SENT_RE = re.compile(r".+?(?:[.!?…](?=\s|$)|$)", re.S)


def _sentences(text: str):
    """Split a reply into speakable chunks so TTS can start on the first one."""
    for m in _SENT_RE.finditer((text or "").strip()):
        chunk = m.group(0).strip()
        if chunk:
            yield chunk


# High-frequency events where only the LATEST matters — the dispatcher collapses
# a burst of these into one POST so the dashboard bus (and DB behind /bookings)
# isn't hammered. Transcript/tool/gate events are always sent in order.
_COALESCE = {"cart", "phase", "latency"}


class _EventDispatcher:
    """Non-blocking, batched, throttled sink for dashboard events.

    CRITICAL: posting must NEVER block the audio event loop. Callers only
    enqueue (instant); a single background task drains the queue, coalesces the
    high-frequency kinds, and POSTs them over a shared AsyncClient with a small
    throttle. Under load, events are dropped rather than blocking the call.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task | None = None
        self._dropped = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._client = httpx.AsyncClient(timeout=3.0)
            self._task = asyncio.create_task(self._run())

    def post(self, event: dict) -> None:
        try:
            self._q.put_nowait(event)
        except asyncio.QueueFull:
            self._dropped += 1  # never block the call to talk to the dashboard

    async def _run(self) -> None:
        while True:
            first = await self._q.get()
            batch = [first]
            while not self._q.empty() and len(batch) < 100:
                batch.append(self._q.get_nowait())
            latest: dict[str, dict] = {}
            ordered: list[dict] = []
            for e in batch:
                if e.get("kind") in _COALESCE:
                    latest[e["kind"]] = e
                else:
                    ordered.append(e)
            ordered.extend(latest.values())
            for e in ordered:
                try:
                    await self._client.post(self.url, json=e)
                except Exception:
                    pass
            await asyncio.sleep(0.05)  # throttle: at most ~20 flushes/sec


_dispatcher = _EventDispatcher(settings.api_ingest_url)


def _post_event(event: dict) -> None:
    """Enqueue a dashboard event. Instant + non-blocking; the background
    dispatcher batches/throttles the actual HTTP POSTs off the audio path."""
    _dispatcher.post(event)


def _user_transcript_event(text: str, is_final: bool, session_id: str) -> dict:
    return {
        "kind": "user" if is_final else "user_interim",
        "payload": {"text": text, "voice": True, "is_final": is_final},
        "session_id": session_id,
        "channel": "voice",
    }


def _sink_for(session_id: str):
    def sink(ev: dict) -> None:
        _post_event({**ev, "session_id": session_id, "channel": "voice"})
    return sink


# ---------------------------------------------------------------------------
# Shared: metrics logging + noise-cancellation start kwargs
# ---------------------------------------------------------------------------

def _attach_metrics(session: AgentSession, session_id: str) -> None:
    @session.on("metrics_collected")
    def _on_metrics(ev) -> None:
        m = getattr(ev, "metrics", ev)
        mtype = getattr(m, "type", None)
        try:
            if mtype == "stt_metrics":
                log.info("STT[%s]: duration=%dms audio=%.2fs", session_id,
                          round(m.duration * 1000), m.audio_duration)
            elif mtype == "eou_metrics":
                log.info("EOU[%s]: end_of_utterance=%dms transcription=%dms", session_id,
                          round(m.end_of_utterance_delay * 1000), round(m.transcription_delay * 1000))
            elif mtype == "tts_metrics":
                log.info("TTS[%s]: ttfb=%dms audio=%.2fs chars=%d", session_id,
                          round(m.ttfb * 1000), m.audio_duration, m.characters_count)
            elif mtype == "vad_metrics":
                log.info("VAD[%s]: idle=%.2fs", session_id, m.idle_time)
        except Exception:
            pass
        payload = m.model_dump(exclude_defaults=True) if hasattr(m, "model_dump") else {"summary": str(m)[:400]}
        _post_event({"kind": "latency", "payload": {"source": "livekit", "type": mtype, **payload},
                     "session_id": session_id, "channel": "voice"})


def _attach_transcript(session: AgentSession, session_id: str, *, assistant: bool) -> None:
    user_final_at: float | None = None
    turn_index = 0

    @session.on("user_input_transcribed")
    def _on_stt(ev) -> None:
        nonlocal user_final_at, turn_index
        txt = getattr(ev, "transcript", "")
        final = getattr(ev, "is_final", True)
        log.info("STT[%s] transcript: %r (final=%s)", session_id, txt, final)
        if assistant and txt:  # realtime: surface interim and final guest text
            if final:
                user_final_at = time.perf_counter()
                turn_index += 1
            _post_event(_user_transcript_event(txt, final, session_id))

    if assistant:
        @session.on("conversation_item_added")
        def _on_item(ev) -> None:
            nonlocal user_final_at
            item = getattr(ev, "item", None)
            if item is not None and getattr(item, "role", None) == "assistant":
                text = getattr(item, "text_content", None) or ""
                if text:
                    if user_final_at is not None:
                        latency_ms = round((time.perf_counter() - user_final_at) * 1000)
                        log.info(
                            "realtime_turn_latency session=%s turn=%d "
                            "user_final_to_first_response_ms=%d",
                            session_id, turn_index, latency_ms,
                        )
                        _post_event({
                            "kind": "latency",
                            "payload": {
                                "source": "realtime_turn",
                                "turn": turn_index,
                                "user_final_to_first_response_ms": latency_ms,
                            },
                            "session_id": session_id,
                            "channel": "voice",
                        })
                        user_final_at = None
                    _post_event({"kind": "assistant", "payload": {"text": text, "voice": True},
                                 "session_id": session_id, "channel": "voice"})


def _nc_start_kwargs(agent: Agent, room) -> dict:
    if noise_cancellation is None:
        raise RuntimeError(
            "Noise cancellation is unavailable. Install "
            "livekit-plugins-noise-cancellation before starting the voice worker."
        )
    log.info("noise cancellation (Krisp BVC) enabled")
    return {
        "agent": agent,
        "room": room,
        "room_input_options": RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC()
        ),
    }


# ---------------------------------------------------------------------------
# CASCADE mode — hard-gate orchestrator as the LLM
# ---------------------------------------------------------------------------

class MehmanVoiceAgent(Agent):
    """A LiveKit Agent whose 'LLM' is our hard-gated orchestrator."""

    def __init__(self, session_id: str) -> None:
        super().__init__(instructions="Mehman reservation agent (orchestrator-driven).")
        self._session_id = session_id

    @staticmethod
    def _last_user_text(chat_ctx) -> str:
        try:
            items = list(getattr(chat_ctx, "items", []) or [])
        except Exception:
            items = []
        for item in reversed(items):
            if getattr(item, "role", None) != "user":
                continue
            text = getattr(item, "text_content", None) or getattr(item, "raw_text_content", None)
            if not text:
                content = getattr(item, "content", None)
                if isinstance(content, list):
                    text = " ".join(c for c in content if isinstance(c, str))
                elif isinstance(content, str):
                    text = content
            return (text or "").strip()
        return ""

    async def llm_node(self, chat_ctx, tools, model_settings):
        t0 = time.perf_counter()

        def dt() -> int:
            return round((time.perf_counter() - t0) * 1000)

        user_text = self._last_user_text(chat_ctx)
        if not user_text:
            log.warning("llm_node: no user text extracted")
            return
        log.info("llm_node: +0ms user said %r", user_text)

        agen = stream_turn(self._session_id, user_text, voice=True,
                           on_event=_sink_for(self._session_id)).__aiter__()
        first = None
        try:
            first = await agen.__anext__()
            log.info("llm_node: +%dms first sentence ready", dt())
        except StopAsyncIteration:
            first = None
        except Exception:
            log.exception("llm_node: +%dms stream_turn crashed", dt())
            yield "Sorry, I hit a problem on my side. Could you say that again?"
            return

        if first is not None:
            try:
                yield first
                n = 1
                async for chunk in agen:
                    n += 1
                    yield chunk
                log.info("llm_node: +%dms turn complete (%d sentence(s))", dt(), n)
            finally:
                try:
                    await agen.aclose()
                except RuntimeError:
                    pass


async def _run_cascade(ctx: JobContext, session_id: str) -> None:
    log.info("cascade[%s]: joining | stack=%s", session_id, voice_config.describe())
    vad = (ctx.proc.userdata.get("vad") if getattr(ctx, "proc", None) else None) \
        or voice_config.build_vad()
    session = AgentSession(
        stt=voice_config.build_stt(), tts=voice_config.build_tts(), vad=vad,
        llm=voice_config.build_llm(), **voice_config.session_tuning(),
    )
    _attach_transcript(session, session_id, assistant=False)
    _attach_metrics(session, session_id)
    _post_event({"kind": "call_started", "payload": {"room": session_id, "mode": "cascade",
                 "stack": voice_config.describe()}, "session_id": session_id, "channel": "voice"})
    await session.start(**_nc_start_kwargs(MehmanVoiceAgent(session_id), ctx.room))
    seed_greeting(session_id, GREETING)
    await session.say(GREETING)
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True},
                 "session_id": session_id, "channel": "voice"})


# ---------------------------------------------------------------------------
# REALTIME mode — OpenAI Realtime + deterministic, money-gated domain tools
# ---------------------------------------------------------------------------

def build_domain_tools(session_id: str) -> list:
    """Bridge every REGISTRY tool to a LiveKit raw function tool, sharing the
    session's context and enforcing the money gate before dispatch."""
    ctx = SESSIONS.get_or_create(session_id)
    sink = _sink_for(session_id)

    def make(name: str):
        tool = REGISTRY.get(name)
        schema = {"name": tool.name, "description": tool.description, "parameters": tool.parameters}

        async def handler(raw_arguments: dict) -> str:
            veto = fsm.money_veto(name, ctx)
            if veto:
                log.info("realtime[%s]: VETO %s — %s", session_id, name, veto)
                sink({"kind": "gate", "payload": {"gate": "veto", "tool": name, "reason": veto}})
                return json.dumps({"ok": False, "vetoed": True, "reason": veto})
            sink({"kind": "tool_call", "payload": {"name": name, "args": raw_arguments}})
            started = time.perf_counter()
            try:
                result = await asyncio.to_thread(REGISTRY.dispatch, name, raw_arguments, ctx)
            except Exception:
                latency_ms = round((time.perf_counter() - started) * 1000)
                log.exception(
                    "realtime_tool_latency session=%s tool=%s latency_ms=%d ok=false",
                    session_id, name, latency_ms,
                )
                sink({"kind": "latency", "payload": {
                    "source": "realtime_tool", "tool": name,
                    "latency_ms": latency_ms, "ok": False,
                }})
                raise
            latency_ms = round((time.perf_counter() - started) * 1000)
            log.info(
                "realtime_tool_latency session=%s tool=%s latency_ms=%d ok=%s",
                session_id, name, latency_ms, bool(result.get("ok")),
            )
            sink({"kind": "latency", "payload": {
                "source": "realtime_tool", "tool": name,
                "latency_ms": latency_ms, "ok": bool(result.get("ok")),
            }})
            sink({"kind": "tool_result", "payload": {"name": name, "ok": result.get("ok")}})
            for ev in ctx.drain_events():
                sink({"kind": "card", "payload": ev})
            return json.dumps(result, default=str)

        return function_tool(handler, raw_schema=schema)

    return [make(n) for n in REGISTRY.names()]


async def _run_realtime(ctx: JobContext, session_id: str) -> None:
    reset_state(session_id)
    log.info("realtime[%s]: joining (model=%s voice=%s)", session_id, REALTIME_MODEL, REALTIME_VOICE)
    agent = Agent(instructions=voice_system_prompt() + REALTIME_SUFFIX,
                  tools=build_domain_tools(session_id))
    rt_kwargs = {
        "model": REALTIME_MODEL,
        "voice": REALTIME_VOICE,
        "speed": 1.2,
        "input_audio_noise_reduction": "near_field",
        "turn_detection": voice_config.realtime_turn_detection(),
    }
    # Pin the input transcription to English, else the displayed transcript
    # mis-detects languages ("Bu kadar", "виртуально") even when the model
    # understands the audio fine.
    try:
        from openai.types.realtime import AudioTranscription, RealtimeReasoning
        rt_kwargs["input_audio_transcription"] = AudioTranscription(
            model="gpt-4o-mini-transcribe", language="en")
        if REALTIME_MODEL.startswith("gpt-realtime-2"):
            rt_kwargs["reasoning"] = RealtimeReasoning(effort="low")
    except Exception as exc:
        log.warning("realtime[%s]: could not configure realtime audio (%s)", session_id, exc)
    session = AgentSession(llm=lkopenai.realtime.RealtimeModel(**rt_kwargs))
    _attach_transcript(session, session_id, assistant=True)
    _attach_metrics(session, session_id)
    _post_event({"kind": "call_started", "payload": {"room": session_id, "mode": "realtime",
                 "model": REALTIME_MODEL}, "session_id": session_id, "channel": "voice"})
    await session.start(**_nc_start_kwargs(agent, ctx.room))
    seed_greeting(session_id, GREETING)
    await session.generate_reply(instructions=f"Greet the caller, exactly: {GREETING}")
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True},
                 "session_id": session_id, "channel": "voice"})


# ---------------------------------------------------------------------------
# Entrypoint + prewarm
# ---------------------------------------------------------------------------

def prewarm(proc) -> None:
    """Runs ONCE per worker process, before a call is routed to it, so VAD load,
    the DB connection, and the OpenAI client don't cold-start on connect."""
    import time as _t
    t0 = _t.perf_counter()
    try:
        proc.userdata["vad"] = voice_config.build_vad()
    except Exception as exc:
        log.warning("prewarm: VAD load skipped (%s)", exc)
    try:
        from app.domain.store import booking_store
        booking_store.list()
    except Exception as exc:
        log.warning("prewarm: store warmup skipped (%s)", exc)
    try:
        from app.voice.orchestrator import _get_aclient
        _get_aclient()
    except Exception:
        pass
    log.info("prewarm: warm in %dms (mode=%s)", round((_t.perf_counter() - t0) * 1000), VOICE_MODE)


def _mode_for(room_name: str | None) -> str:
    """Pick the mode PER CALL from the room name, so a single worker serves both
    at once: 'rt-'/'realtime' prefix -> realtime, 'cs-'/'cascade' -> cascade,
    anything else -> the VOICE_MODE env default."""
    n = (room_name or "").lower()
    if n.startswith(("rt-", "realtime")):
        return "realtime"
    if n.startswith(("cs-", "cascade")):
        return "cascade"
    return VOICE_MODE


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    _dispatcher.start()
    session_id = ctx.room.name or "voice"
    mode = _mode_for(ctx.room.name)
    log.info("entrypoint[%s]: mode=%s (room=%s)", session_id, mode, ctx.room.name)
    if mode == "realtime":
        await _run_realtime(ctx, session_id)
    else:
        await _run_cascade(ctx, session_id)


if __name__ == "__main__":
    if not settings.voice_ready:
        print("[worker] WARNING: voice stack not fully configured. Need LIVEKIT_URL/KEY/SECRET, "
              "DEEPGRAM_API_KEY, ELEVENLABS_API_KEY, OPENAI_API_KEY. See .env.example.")
    print(f"[worker] VOICE_MODE={VOICE_MODE}")
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=prewarm,
        # LiveKit defaults to zero idle processes in `dev`, which puts process
        # spawn plus prewarm on the caller's connection path.
        num_idle_processes=1,
    ))
