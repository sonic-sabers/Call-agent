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

The STT / TTS / VAD components are built by ``app.voice_config`` from .env, so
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
    WorkerOptions,
    cli,
)
try:  # optional: rich per-stage latency metrics (STT/LLM/TTS/EOU)
    from livekit.agents import metrics as lk_metrics  # noqa: E402
except Exception:  # pragma: no cover
    lk_metrics = None

from app import voice_config  # noqa: E402
from app.config import settings  # noqa: E402
from app.orchestrator import seed_greeting, stream_turn  # noqa: E402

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


def _post_event(event: dict) -> None:
    """Fire an event to the dashboard bus. Best-effort; never blocks the call."""
    try:
        httpx.post(settings.api_ingest_url, json=event, timeout=2.0)
    except Exception:
        pass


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
                log.info("llm_node: slow turn — filler %r", filler)
                _post_event({"kind": "assistant", "payload": {"text": filler, "voice": True, "filler": True},
                             "session_id": self._session_id, "channel": "voice"})
                yield filler
            first = await task
        except StopAsyncIteration:
            first = None
        except Exception:
            log.exception("llm_node: stream_turn crashed")
            yield "Sorry, I hit a problem on my side. Could you say that again?"
            return

        if first is not None:
            log.info("llm_node: first sentence %r", first[:80])
            try:
                yield first
                async for chunk in agen:
                    yield chunk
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


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    session_id = ctx.room.name or "voice"
    log.info("entrypoint: agent joining room %s | stack=%s", session_id, voice_config.describe())

    session = AgentSession(
        stt=voice_config.build_stt(),
        tts=voice_config.build_tts(),
        vad=voice_config.build_vad(),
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

    # Per-stage latency: LiveKit reports STT/LLM/TTS/end-of-utterance timings.
    @session.on("metrics_collected")
    def _on_metrics(ev) -> None:
        m = getattr(ev, "metrics", ev)
        if lk_metrics is not None:
            try:
                lk_metrics.log_metrics(m)
            except Exception:
                log.info("metrics: %s", m)
        else:
            log.info("metrics: %s", m)
        _post_event({"kind": "latency", "payload": {"source": "livekit",
                     "summary": str(m)[:400]}, "session_id": session_id, "channel": "voice"})

    _post_event({"kind": "call_started", "payload": {"room": session_id,
                                                      "stack": voice_config.describe()},
                 "session_id": session_id, "channel": "voice"})

    await session.start(agent=MehmanVoiceAgent(session_id), room=ctx.room)
    log.info("entrypoint: session started; greeting")
    # Greet immediately so the caller hears a warm human-style open, AND seed it
    # into the orchestrator history so Mira continues instead of re-introducing.
    seed_greeting(session_id, GREETING)
    await session.say(GREETING)
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True},
                 "session_id": session_id, "channel": "voice"})


if __name__ == "__main__":
    if not settings.voice_ready:
        print("[worker] WARNING: voice stack not fully configured. Need LIVEKIT_URL/KEY/SECRET, "
              "DEEPGRAM_API_KEY, ELEVENLABS_API_KEY, OPENAI_API_KEY. See .env.example.")
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
