"""Mehman Voice — LiveKit agent worker (speech-to-speech).

This is the voice front-end. The pipeline is:

    mic  ->  Deepgram STT  ->  [HARD-GATE ORCHESTRATOR]  ->  ElevenLabs TTS  ->  speaker
                                       ^
                              Silero VAD decides turns

The crucial design choice: we do NOT let LiveKit run its own LLM + tool loop.
We override ``Agent.llm_node`` so that every user turn is handled by our
``orchestrator.run_turn`` — the same hard-gated brain the text-sim uses. That
means the conversation FSM veto and the output guardrails sit *between* STT and
TTS: nothing is ever spoken until it clears both gates.

The STT / TTS / VAD components are built by ``app.voice.voice_config`` from .env, so
the entire speech stack is swappable without touching this file.

Every step (user transcript, tool call, veto, guard, UI card, agent reply) is
POSTed to the API's /ingest endpoint so the operator dashboard shows the call
live.

Run (after the API is up), from the repo root:
    python services/voice_agent/worker.py dev
"""

from __future__ import annotations

import asyncio
import logging
import random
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
)
try:  # optional: LiveKit Cloud noise cancellation (Krisp). Skipped if absent.
    from livekit.plugins import noise_cancellation  # noqa: E402
except Exception:  # pragma: no cover
    noise_cancellation = None
from app.config import settings  # noqa: E402
from app.voice import voice_config  # noqa: E402
from app.voice.orchestrator import seed_greeting, stream_turn  # noqa: E402

log = logging.getLogger("mehman.voice")
log.setLevel(logging.INFO)

# Discloses the AI in the opening line (satisfies the prompt's disclosure rule)
# and is seeded into orchestrator history so Mira doesn't re-introduce herself.
GREETING = ("Hi, thanks for calling Mehman — I'm Mira, your virtual booking "
            "assistant. Where are you thinking of staying?")

# Spoken to mask "dead air" while the brain runs a tool round — but ONLY if the
# turn is actually slow (see FILLER_AFTER). Safe, fixed phrases (no money), so
# they bypass the guardrails without risk.
FILLERS = ["Let me check that for you.", "One moment.", "Sure, let me look.",
           "Give me a second.", "Let me pull that up."]
FILLER_AFTER = 0.6  # seconds; only fill if the reply isn't ready by now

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
            # Coalesce: keep only the last of each high-frequency kind; preserve
            # order of the rest.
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


class MehmanVoiceAgent(Agent):
    """A LiveKit Agent whose 'LLM' is our hard-gated orchestrator."""

    def __init__(self, session_id: str) -> None:
        super().__init__(instructions="Mehman reservation agent (orchestrator-driven).")
        self._session_id = session_id

    @staticmethod
    def _last_user_text(chat_ctx) -> str:
        """Pull the most recent user utterance out of the LiveKit chat context
        (livekit-agents 1.6: ChatMessage.role / .text_content / .content list)."""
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
        """Handle one turn: run the orchestrator, then yield its vetted reply.

        The orchestrator is synchronous (blocking OpenAI + tool calls), so we
        run it off the event loop. Its per-step events are streamed to the
        dashboard via the sink. Only the final gate-cleared text is yielded to
        TTS."""
        t0 = time.perf_counter()

        def dt() -> int:
            return round((time.perf_counter() - t0) * 1000)

        user_text = self._last_user_text(chat_ctx)
        if not user_text:
            roles = [getattr(i, "role", "?") for i in getattr(chat_ctx, "items", []) or []]
            log.warning("llm_node: no user text extracted; chat_ctx roles=%s", roles)
            return
        log.info("llm_node: +0ms user said %r", user_text)

        def sink(ev: dict) -> None:
            _post_event({**ev, "session_id": self._session_id, "channel": "voice"})

        # Stream the gate-cleared reply sentence-by-sentence (tool rounds first,
        # then each validated sentence). Race the FIRST sentence against a short
        # timer: if the brain is still in a tool round, speak a filler so there's
        # no dead air, then continue streaming the real reply.
        #
        # IMPORTANT: use asyncio.wait (not wait_for) to do this race. wait_for
        # CANCELS the awaitable it's timing out on — since a real LLM call
        # almost always takes longer than FILLER_AFTER, that would cancel the
        # in-flight stream_turn generator every time, and the next __anext__()
        # call would just raise StopAsyncIteration on the now-dead generator —
        # filler spoken, then silence, with no error logged. asyncio.wait
        # leaves a still-pending task running so we can keep awaiting the SAME
        # task after the filler instead of restarting/cancelling it.
        agen = stream_turn(self._session_id, user_text, voice=True, on_event=sink).__aiter__()
        task = asyncio.ensure_future(agen.__anext__())
        first = None
        try:
            done, pending = await asyncio.wait({task}, timeout=FILLER_AFTER)
            if task in pending:
                filler = random.choice(FILLERS)
                log.info("llm_node: +%dms slow turn (>%.1fs) — filler %r", dt(), FILLER_AFTER, filler)
                _post_event({"kind": "assistant", "payload": {"text": filler, "voice": True, "filler": True},
                             "session_id": self._session_id, "channel": "voice"})
                yield filler
                log.info("llm_node: +%dms filler yielded to TTS, now awaiting real reply", dt())
            first = await task
            log.info("llm_node: +%dms first sentence ready from stream_turn", dt())
        except StopAsyncIteration:
            first = None
            log.info("llm_node: +%dms stream_turn produced nothing (StopAsyncIteration)", dt())
        except Exception:
            log.exception("llm_node: +%dms stream_turn crashed", dt())
            yield "Sorry, I hit a problem on my side. Could you say that again?"
            return

        if first is not None:
            log.info("llm_node: +%dms yielding first sentence to TTS %r", dt(), first[:80])
            try:
                yield first
                n = 1
                async for chunk in agen:
                    n += 1
                    log.info("llm_node: +%dms yielding sentence #%d to TTS %r", dt(), n, chunk[:80])
                    yield chunk
                log.info("llm_node: +%dms turn complete (%d sentence(s) spoken)", dt(), n)
            finally:
                # On barge-in the consumer closes us here; close the inner
                # generator too so stream_turn's cleanup (tool-call backfill +
                # spoken-only history) runs now, keeping the next turn valid.
                # If the interruption landed while we were awaiting the next
                # sentence, agen is mid-__anext__ and aclose() would raise
                # "already running" — swallow it; GC will finalize it and the
                # cleanup still runs.
                try:
                    await agen.aclose()
                except RuntimeError:
                    pass


def prewarm(proc) -> None:
    """Runs ONCE when the worker process starts, BEFORE a call is routed to it.
    Setting prewarm_fnc makes livekit keep a warm idle process ready, so the
    expensive one-time costs — Silero VAD load, the Neon/Postgres connection
    (imported via the orchestrator), the OpenAI client — happen ahead of time
    instead of on the connect path. That per-call cold start was the ~10s to
    connect."""
    import time as _t
    t0 = _t.perf_counter()
    proc.userdata["vad"] = voice_config.build_vad()          # ~1s ONNX init
    try:
        from app.domain.store import booking_store           # warms the DB conn
        booking_store.list()
    except Exception as exc:
        log.warning("prewarm: store warmup skipped (%s)", exc)
    try:
        from app.voice.orchestrator import _get_aclient
        _get_aclient()                                        # warm OpenAI client
    except Exception:
        pass
    log.info("prewarm: warm in %dms (VAD + DB + LLM client cached)",
             round((_t.perf_counter() - t0) * 1000))


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    _dispatcher.start()  # background, non-blocking dashboard event posting
    session_id = ctx.room.name or "voice"
    log.info("entrypoint: agent joining room %s | stack=%s", session_id, voice_config.describe())

    # Reuse the prewarmed VAD (loaded once at worker start); fall back to building
    # it if prewarm didn't run (e.g. some test paths).
    vad = (ctx.proc.userdata.get("vad") if getattr(ctx, "proc", None) else None) \
        or voice_config.build_vad()

    session = AgentSession(
        stt=voice_config.build_stt(),
        tts=voice_config.build_tts(),
        vad=vad,
        # llm is required by some pipelines; our llm_node override is the brain.
        llm=voice_config.build_llm(),
        # Barge-in + endpointing (env-swappable): the guest can interrupt the
        # agent mid-sentence, and a short backchannel won't cut it off.
        **voice_config.session_tuning(),
    )
    log.info("entrypoint: barge-in/endpointing tuning=%s", voice_config.session_tuning())

    # STT visibility: log every transcript so we can see if the mic is heard.
    @session.on("user_input_transcribed")
    def _on_stt(ev) -> None:
        log.info("STT transcript: %r (final=%s)", getattr(ev, "transcript", ev),
                 getattr(ev, "is_final", "?"))

    # Per-stage latency: LiveKit reports STT/TTS/end-of-utterance timings natively
    # (our LLM is overridden via llm_node, so llm_metrics here isn't the brain's
    # cost — see stream_turn's own llm_ms/tool_ms/reasoning_tokens logging for
    # that). Log each stage type as its own clear line instead of an opaque repr,
    # so STT/TTS cost is visible directly in the worker log, not just the
    # dashboard — same session_id used by stream_turn's "stream_turn[%s]" lines.
    @session.on("metrics_collected")
    def _on_metrics(ev) -> None:
        m = getattr(ev, "metrics", ev)
        mtype = getattr(m, "type", None)
        if mtype == "stt_metrics":
            log.info("STT[%s]: duration=%dms audio=%.2fs streamed=%s",
                      session_id, round(m.duration * 1000), m.audio_duration, m.streamed)
        elif mtype == "eou_metrics":
            log.info("EOU[%s]: end_of_utterance=%dms transcription=%dms turn_completed_cb=%dms",
                      session_id, round(m.end_of_utterance_delay * 1000),
                      round(m.transcription_delay * 1000), round(m.on_user_turn_completed_delay * 1000))
        elif mtype == "tts_metrics":
            log.info("TTS[%s]: ttfb=%dms duration=%dms audio=%.2fs chars=%d streamed=%s",
                      session_id, round(m.ttfb * 1000), round(m.duration * 1000),
                      m.audio_duration, m.characters_count, m.streamed)
        elif mtype == "vad_metrics":
            log.info("VAD[%s]: idle=%.2fs inferences=%d total=%.2fs",
                      session_id, m.idle_time, m.inference_count, m.inference_duration_total)
        else:
            # llm_metrics (unused — bypassed by llm_node) and any future types.
            log.info("metrics[%s]: %s", session_id, m)
        payload = m.model_dump(exclude_defaults=True) if hasattr(m, "model_dump") else {"summary": str(m)[:400]}
        _post_event({"kind": "latency", "payload": {"source": "livekit", "type": mtype, **payload},
                     "session_id": session_id, "channel": "voice"})

    _post_event({"kind": "call_started", "payload": {"room": session_id,
                                                      "stack": voice_config.describe()},
                 "session_id": session_id, "channel": "voice"})

    # Filter background noise/other voices from the guest's mic before STT
    # (Krisp, runs on LiveKit Cloud) — cleaner transcripts + fewer false barge-ins.
    start_kwargs = {"agent": MehmanVoiceAgent(session_id), "room": ctx.room}
    if noise_cancellation is not None:
        start_kwargs["room_input_options"] = RoomInputOptions(
            noise_cancellation=noise_cancellation.BVC())
        log.info("entrypoint: noise cancellation (Krisp BVC) enabled")

    _t0 = time.perf_counter()
    await session.start(**start_kwargs)
    log.info("entrypoint: session.start took %dms", round((time.perf_counter() - _t0) * 1000))
    # Greet immediately so the caller hears a warm human-style open, AND seed it
    # into the orchestrator history so Mira continues instead of re-introducing.
    seed_greeting(session_id, GREETING)
    _t1 = time.perf_counter()
    await session.say(GREETING)
    log.info("entrypoint: first say() (TTS cold start) took %dms", round((time.perf_counter() - _t1) * 1000))
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True},
                 "session_id": session_id, "channel": "voice"})


if __name__ == "__main__":
    if not settings.voice_ready:
        print("[worker] WARNING: voice stack not fully configured. Need LIVEKIT_URL/KEY/SECRET, "
              "DEEPGRAM_API_KEY, ELEVENLABS_API_KEY, OPENAI_API_KEY. See .env.example.")
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint, prewarm_fnc=prewarm))
