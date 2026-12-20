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
from contextlib import aclosing
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Literal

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
    function_tool,
)
from livekit.agents.voice.room_io import AudioInputOptions, RoomOptions  # noqa: E402
from livekit.plugins import openai as lkopenai  # noqa: E402
try:  # optional: LiveKit Cloud noise cancellation (Krisp). Skipped if absent.
    from livekit.plugins import noise_cancellation  # noqa: E402
except Exception:  # pragma: no cover
    noise_cancellation = None

import app.tools  # noqa: F401,E402  (registers all tools onto REGISTRY)
from app.config import settings  # noqa: E402
from app.domain.store import catalog  # noqa: E402
from app.registry import REGISTRY  # noqa: E402
from app.session import SESSIONS  # noqa: E402
from app.voice import conversation_fsm as fsm  # noqa: E402
from app.voice import guardrails  # noqa: E402
from app.voice import llm_claude  # noqa: E402
from app.voice.delegation import DELEGATOR  # noqa: E402
from app.voice import voice_config  # noqa: E402
from app.voice.greeting import GREETING, greeting_frames, prepare_greeting  # noqa: E402
from app.voice.orchestrator import (
    TOOL_DISPATCH_TIMEOUT_SECONDS,
    attach_background_result,
    record_voice_turn,
    reset_state,
    seed_greeting,
    stream_turn,
)  # noqa: E402
from app.voice.voice_prompt import voice_system_prompt  # noqa: E402

log = logging.getLogger("mehman.voice")
log.setLevel(logging.INFO)

VOICE_MODE = os.getenv("VOICE_MODE", "cascade").strip().lower()
REALTIME_MODEL = os.getenv("REALTIME_MODEL", "gpt-realtime")
REALTIME_VOICE = os.getenv("REALTIME_VOICE", "sage")
# Silence timeline, measured from when the agent stops speaking:
# 10s -> first follow-up, 20s -> second follow-up, 30s -> farewell and hang up.
SILENCE_FOLLOWUP_SECONDS = 10.0
PROCESSING_UPDATE_SECONDS = 4.0
AEC_WARMUP_SECONDS = 0.0
SILENCE_FOLLOWUPS = (
    "Are you still there?",
    "I haven't heard from you. Should I keep the call open?",
)
SILENCE_FAREWELL = (
    "I haven't heard from you, so I'll end the call now. "
    "Please call us again whenever you're ready."
)

# Discloses the AI in the opening line (satisfies the prompt's disclosure rule)
# and is seeded into orchestrator history so Mehman doesn't re-introduce itself.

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
    "tell the guest the next step instead. Match the caller's English, Hindi or Hinglish and ask exactly "
    "one question per turn. Never combine two missing details in one question. "
    "If a word or detail is unclear, ask the guest to repeat it instead of "
    "guessing. Keep catalog names pronounced naturally and spelled normally in "
    "the transcript and speak the reply exactly as written. "
    "For a city, property, room, or add-on choice, name the currently valid "
    "options in that same reply using the catalog or latest tool result, with "
    "one short grounded differentiator after each option; never give a bare "
    "list or ask a bare 'which one?' question. After the guest chooses, "
    "acknowledge that choice with one useful grounded detail before moving to "
    "the next missing detail. For the stay-date question, say exactly "
    "'What dates would you like for your stay?' Never say 'check-in and "
    "check-out dates' or repeat 'check-in' in that question."
)

_SENT_RE = re.compile(r".+?(?:[.!?…](?=\s|$)|$)", re.S)
_DELEGATION_INTERNAL_RE = re.compile(
    r"\b(?:i need to )?(?:re)?write this|single, clear question|"
    r"one missing detail|caller asked:|\bdraft:|at most \d+ words\b",
    re.I,
)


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
    event.setdefault("ts", time.time())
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


def _user_selected_location(ctx) -> bool:
    user_text = " ".join(
        str(message.get("content") or "")
        for message in getattr(ctx, "messages", [])
        if message.get("role") == "user"
    ).casefold()
    return any(
        choice.casefold() in user_text
        for prop in catalog.list_properties()
        for choice in (prop.city, prop.name)
    )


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
                log.info("TTS[%s]: ttfb=%dms audio=%.2fs chars=%d cancelled=%s", session_id,
                          round(m.ttfb * 1000), m.audio_duration, m.characters_count, getattr(m, "cancelled", False))
            elif mtype == "vad_metrics":
                log.info("VAD[%s]: idle=%.2fs", session_id, m.idle_time)
        except Exception:
            pass
        payload = m.model_dump(exclude_defaults=True) if hasattr(m, "model_dump") else {"summary": str(m)[:400]}
        _post_event({"kind": "latency", "payload": {"source": "livekit", "type": mtype, **payload},
                     "session_id": session_id, "channel": "voice"})


def _attach_transcript(session: AgentSession, session_id: str, *, assistant: bool, caller_turn=None) -> None:
    user_final_at: float | None = None
    turn_index = 0
    last_final_text = ""
    last_final_at = 0.0
    last_interim_text = ""

    @session.on("user_input_transcribed")
    def _on_stt(ev) -> None:
        nonlocal user_final_at, turn_index, last_final_text, last_final_at, last_interim_text
        txt = getattr(ev, "transcript", "")
        final = getattr(ev, "is_final", True)
        log.info("STT[%s] transcript: %r (final=%s)", session_id, txt, final)
        # Partial hypotheses replace one live bubble; only provider commits
        # finalize it. No partial is treated as a completed agent input here.
        if txt and not final:
            if txt != last_interim_text:
                last_interim_text = txt
                event = _user_transcript_event(txt, False, session_id)
                if caller_turn is not None:
                    caller_turn.add(txt, False)
                    event["payload"]["turn_id"] = caller_turn.turn_id
                _post_event(event)
            return
        if txt and final:
            last_interim_text = ""
            now = time.perf_counter()
            normalized = " ".join(txt.casefold().split())
            if normalized == last_final_text and now - last_final_at < 1.5:
                log.info("STT[%s]: suppressed duplicate final transcript", session_id)
                return
            last_final_text = normalized
            last_final_at = now
            user_final_at = now
            turn_index += 1
            event = _user_transcript_event(txt, True, session_id)
            if caller_turn is not None:
                caller_turn.add(txt, True)
                event["payload"]["turn_id"] = caller_turn.turn_id
            _post_event(event)

    @session.on("user_state_changed")
    def _on_caller_state(ev) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            _post_event({"kind": "caller_speaking", "payload": {},
                         "session_id": session_id, "channel": "voice"})

    @session.on("agent_state_changed")
    def _on_agent_speech(ev) -> None:
        nonlocal last_final_text, last_final_at, last_interim_text
        if (caller_turn is not None and getattr(ev, "old_state", None) == "speaking"
                and getattr(ev, "new_state", None) != "speaking"):
            _post_event({"kind": "assistant_finished", "payload": {
                "turn_id": caller_turn.turn_id, "new_state": getattr(ev, "new_state", None),
            }, "session_id": session_id, "channel": "voice"})
        if getattr(ev, "new_state", None) == "speaking" and getattr(ev, "old_state", None) != "speaking":
            payload = {}
            if caller_turn is not None:
                last_final_text = last_interim_text = ""
                last_final_at = 0.0
                payload["turn_id"] = caller_turn.turn_id
            _post_event({"kind": "assistant_speaking", "payload": payload,
                         "session_id": session_id, "channel": "voice"})

    if assistant:
        @session.on("conversation_item_added")
        def _on_item(ev) -> None:
            nonlocal user_final_at
            item = getattr(ev, "item", None)
            if item is not None and getattr(item, "role", None) == "assistant":
                text = getattr(item, "text_content", None) or ""
                if text:
                    if user_final_at is not None and caller_turn is None:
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


def _attach_silence_followup(
    session: AgentSession,
    session_id: str,
    room,
    *,
    delay: float = SILENCE_FOLLOWUP_SECONDS,
) -> None:
    timer: asyncio.Task | None = None
    generation = 0
    prompting = False

    def cancel() -> None:
        nonlocal timer, generation
        generation += 1
        if timer and timer is not asyncio.current_task() and not timer.done():
            timer.cancel()
        timer = None

    async def wait_until(seq: int, deadline: float) -> bool:
        # Absolute deadline so time spent speaking a follow-up doesn't push
        # the 10/20/30s marks later. Background work defers the mark.
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(max(0.0, deadline - loop.time()))
            if seq != generation:
                return False
            if not DELEGATOR.has_active(session_id):
                return True
            deadline = loop.time() + delay

    async def speak(text: str) -> None:
        nonlocal prompting
        prompting = True
        try:
            ctx = SESSIONS.get_or_create(session_id)
            ctx.messages.append({"role": "assistant", "content": text})
            _post_event({
                "kind": "assistant",
                "payload": {"text": text, "voice": True, "gen_ms": time.time() * 1000},
                "session_id": session_id,
                "channel": "voice",
            })
            await session.say(text, add_to_chat_ctx=False)
        finally:
            prompting = False

    async def follow_up(seq: int) -> None:
        try:
            start = asyncio.get_running_loop().time()
            for n, prompt in enumerate(SILENCE_FOLLOWUPS, start=1):
                if not await wait_until(seq, start + delay * n):
                    return
                await speak(prompt)
            if not await wait_until(seq, start + delay * (len(SILENCE_FOLLOWUPS) + 1)):
                return
            await speak(SILENCE_FAREWELL)
            await session.aclose()
            await room.disconnect()
        except asyncio.CancelledError:
            return

    @session.on("agent_state_changed")
    def _on_agent_state(ev) -> None:
        nonlocal timer
        if getattr(ev, "new_state", None) == "speaking":
            if not prompting:
                cancel()
            return
        if prompting:
            return
        if getattr(ev, "old_state", None) == "speaking" \
                and getattr(ev, "new_state", None) in ("listening", "idle"):
            cancel()
            seq = generation
            timer = asyncio.create_task(follow_up(seq))

    @session.on("user_state_changed")
    def _on_user_state(ev) -> None:
        if getattr(ev, "new_state", None) == "speaking":
            cancel()

    @session.on("user_input_transcribed")
    def _on_user_transcript(ev) -> None:
        if getattr(ev, "transcript", ""):
            cancel()

    @session.on("close")
    def _on_close(_ev) -> None:
        cancel()


def _nc_start_kwargs(agent: Agent, room) -> dict:
    if noise_cancellation is None:
        raise RuntimeError("Voice isolation is required: install livekit-plugins-noise-cancellation.")
    processor = noise_cancellation.BVC()
    log.info("STT audio: Krisp background voice cancellation enabled before STT/VAD")
    return {
        "agent": agent,
        "room": room,
        "room_options": RoomOptions(
            audio_input=AudioInputOptions(
                noise_cancellation=processor,
            )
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
        self._turn_lock = asyncio.Lock()
        self._delegation_delivery: asyncio.Task | None = None
        self._last_turn_text = ""
        self._last_turn_at = 0.0

    def cancel_background_delivery(self) -> None:
        task = self._delegation_delivery
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def wait_for_background_delivery(self) -> None:
        task = self._delegation_delivery
        if not task or task is asyncio.current_task():
            return
        self.cancel_background_delivery()
        try:
            await task
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _integer_words(value: int) -> str:
        ones = (
            "zero", "one", "two", "three", "four", "five", "six", "seven",
            "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
            "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
        )
        tens = ("", "", "twenty", "thirty", "forty", "fifty",
                "sixty", "seventy", "eighty", "ninety")
        if value < 20:
            return ones[value]
        if value < 100:
            return tens[value // 10] + (f" {ones[value % 10]}" if value % 10 else "")
        if value < 1000:
            remainder = value % 100
            return (
                f"{ones[value // 100]} hundred"
                + (f" and {MehmanVoiceAgent._integer_words(remainder)}" if remainder else "")
            )
        for size, name in (
            (10_000_000, "crore"),
            (100_000, "lakh"),
            (1_000, "thousand"),
        ):
            if value >= size:
                remainder = value % size
                return (
                    f"{MehmanVoiceAgent._integer_words(value // size)} {name}"
                    + (f" {MehmanVoiceAgent._integer_words(remainder)}" if remainder else "")
                )
        return str(value)

    @staticmethod
    def _tts_pronunciation(text: str) -> str:
        if re.search(r"[\u0900-\u097f]", text):
            # Keep Hindi dates/counts as numerals for Zara's native Hindi
            # rendering. Phone numbers are identifiers: say each digit.
            digits = ("शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ", "नौ")
            import unicodedata
            def phone(match):
                if re.search(r"(?:INR|Rs\.?|₹)\s*$", match.string[:match.start()], re.I) or re.match(r"\s*(?:रुपये|रुपए|रुपया)", match.string[match.end():]):
                    return match.group()
                return " ".join(digits[unicodedata.decimal(c)] for c in match.group() if c.isdecimal())
            out = re.sub(r"(?<!\d)(?:\+?[9९][1१][ .-]?)?(?:\d{3}[ .-]?\d{3}[ .-]?\d{4})(?!\d)", phone, text)
            from app.voice.pronunciation import hindi_currency
            out = hindi_currency(out)
            from app.voice.pronunciation import respell_places
            return respell_places(re.sub(r"\s*[—–]\s*", ", ", out), hindi=True)
        ordinals = {
            1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth",
            6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth", 10: "tenth",
            11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth",
            15: "fifteenth", 16: "sixteenth", 17: "seventeenth",
            18: "eighteenth", 19: "nineteenth", 20: "twentieth",
            21: "twenty first", 22: "twenty second", 23: "twenty third",
            24: "twenty fourth", 25: "twenty fifth", 26: "twenty sixth",
            27: "twenty seventh", 28: "twenty eighth", 29: "twenty ninth",
            30: "thirtieth", 31: "thirty first",
        }
        counts = {
            "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
            "5": "five", "6": "six", "7": "seven", "8": "eight",
            "9": "nine", "10": "ten",
        }
        digit_names = {
            "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
            "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
        }
        month = (
            r"January|February|March|April|May|June|July|August|September|"
            r"October|November|December"
        )
        out = re.sub(
            rf"\b({month})\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:-|–|—|to)\s*"
            rf"(?:(?:{month})\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\b",
            lambda m: (
                f"{m.group(1)} {ordinals.get(int(m.group(2)), m.group(2))} to "
                f"{m.group(1)} {ordinals.get(int(m.group(3)), m.group(3))}"
            ),
            text,
            flags=re.I,
        )
        out = re.sub(r"\s*[—–]\s*", ", ", out).replace("-", " ")
        out = re.sub(r"\bMehman\b", "Mehmaan", out, flags=re.I)
        from app.voice.pronunciation import respell_places
        out = respell_places(out)
        def english_phone(match):
            if re.search(r"(?:INR|Rs\.?|₹)\s*$", match.string[:match.start()], re.I) or re.match(r"\s*rupees\b", match.string[match.end():], re.I):
                return match.group()
            return " ".join(digit_names[d] for d in re.sub(r"\D", "", match.group()))
        out = re.sub(
            r"(?<!\d)(?:\+?91[ .-]?)?(?:\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}|\d{10})(?!\d)",
            english_phone,
            out,
        )
        out = re.sub(
            r"\b(?:Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)\s*/\s*(night|day|person)\b",
            r"\1 rupees per \2",
            out,
            flags=re.I,
        )
        out = re.sub(
            r"\b(?:Rs\.?|INR)\s*([\d,]+(?:\.\d{1,2})?)\b",
            r"\1 rupees",
            out,
            flags=re.I,
        )
        def english_money(match):
            whole = MehmanVoiceAgent._integer_words(int(match.group(1).replace(',', '')))
            paise = int(match.group(2).ljust(2, "0")) if match.group(2) else 0
            return f"{whole} rupees" + (f" and {MehmanVoiceAgent._integer_words(paise)} paise" if paise else "")
        out = re.sub(
            r"\b([\d,]+)(?:\.(\d{1,2}))?\s+rupees\b",
            english_money,
            out,
            flags=re.I,
        )
        out = re.sub(
            r"\b(\d[\d,]*,\d{3})\b",
            lambda m: MehmanVoiceAgent._integer_words(int(m.group(1).replace(",", ""))),
            out,
        )
        out = re.sub(
            r"\b(January|February|March|April|May|June|July|August|September|"
            r"October|November|December)\s+(\d{1,2})(?:st|nd|rd|th)?\b",
            lambda m: f"{m.group(1)} {ordinals.get(int(m.group(2)), m.group(2))}",
            out,
            flags=re.I,
        )
        out = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b",
                     lambda m: ordinals.get(int(m.group(1)), m.group(0)), out, flags=re.I)
        out = re.sub(r"\b(\d+(?:\.\d+)?)\s*%", r"\1 percent", out)
        out = re.sub(
            r"\b(10|[0-9])\s+(guests?|nights?|days?|rooms?|adults?|children)\b",
            lambda m: f"{counts[m.group(1)]} {m.group(2)}",
            out,
            flags=re.I,
        )
        return out

    async def tts_node(self, text, model_settings):
        from app.voice.greeting import PREPARED_REPLIES
        source = text.__aiter__()
        first_text = await anext(source, None)
        if first_text is None:
            return
        extra = None
        cached = PREPARED_REPLIES.get(first_text)
        log.info("TTS cache[%s]: entries=%d first_chunk_chars=%d match=%s",
                 self._session_id, len(PREPARED_REPLIES), len(first_text), bool(cached))
        if cached:
            # Only a complete exact reply can use cached audio. If the model
            # continues past it, preserve every chunk through normal streaming.
            extra = await anext(source, None)

        async def chunks():
            yield first_text
            if extra is not None:
                yield extra
            async for chunk in source:
                yield chunk

        async def pronounced():
            buffer = ""
            async for chunk in chunks():
                # An approved complete sentence can reach ElevenLabs now. Do
                # not hold its last two words while the model writes the rest.
                if not buffer and re.search(r"[.!?।]\s*$", chunk) and not re.search(r"\bRs\.$", chunk.strip(), re.I):
                    yield self._tts_pronunciation(chunk)
                    continue
                buffer += chunk
                spaces = list(re.finditer(r"\s+", buffer))
                if len(spaces) < 2:
                    continue
                # Keep two words buffered so split pairs such as "Rs. 24,000"
                # and "2 nights" can be normalized together.
                cut = spaces[-2].end()
                ready, buffer = buffer[:cut], buffer[cut:]
                # Keep a currency prefix with the amount that follows it.
                pending = re.search(r"\b(?:Rs\.?|INR)\s*$", ready, flags=re.I)
                if pending:
                    buffer = ready[pending.start():] + buffer
                    ready = ready[:pending.start()]
                if ready:
                    yield self._tts_pronunciation(ready)
            if buffer:
                yield self._tts_pronunciation(buffer)

        first = True
        audio = greeting_frames(cached) if cached and extra is None else Agent.default.tts_node(self, pronounced(), model_settings)
        async for frame in audio:
            if first:
                first = False
                _post_event({
                    "kind": "speech_started",
                    "payload": {"started_ms": round(time.time() * 1000)},
                    "session_id": self._session_id,
                    "channel": "voice",
                })
            yield frame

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

    @staticmethod
    def _processing_update(user_text: str) -> str | None:
        words = re.findall(r"[a-z0-9]+", user_text.casefold())
        digit_words = {
            "zero", "one", "two", "three", "four", "five",
            "six", "seven", "eight", "nine",
        }
        if len([word for word in words if word.isdigit() or word in digit_words]) >= 6:
            return None
        if re.fullmatch(
            r"\s*(?:yes|yeah|yep|no|nope|okay|ok|correct|right|"
            r"that works|it works|okay i did|i did)[.!,' ]*",
            user_text,
            re.I,
        ):
            return None
        for city in ("Agartala", "Cherrapunji", "Coorg"):
            if city.casefold() in user_text.casefold():
                return f"{city} is the direction you’re considering; let’s shape the stay around it."
        if re.search(r"\b(area|nearby|location|place|direction|attraction)\w*\b",
                     user_text, re.I):
            return "You’re thinking beyond the room itself, which will help us choose the right stay."
        if re.search(r"\b(date|day|night|weekend|check in|check out)\w*\b",
                     user_text, re.I):
            return "Those dates will help us narrow down the most suitable stay."
        if re.search(r"\b(room|book|stay|guest)\w*\b", user_text, re.I):
            return "The room choice will shape the rest of your booking, so we’ll keep it practical."
        if len(words) <= 3:
            return None
        return "I’m following the bigger picture of what you want from this stay."

    async def llm_node(self, chat_ctx, tools, model_settings):
        t0 = time.perf_counter()

        def dt() -> int:
            return round((time.perf_counter() - t0) * 1000)

        user_text = self._last_user_text(chat_ctx)
        if not user_text:
            log.warning("llm_node: no user text extracted")
            return
        log.info("llm_node: +0ms user said %r", user_text)
        now = time.perf_counter()
        normalized_user_text = " ".join(user_text.casefold().split())
        if (
            normalized_user_text == self._last_turn_text
            and now - self._last_turn_at < 1.5
        ):
            log.info("llm_node: suppressed duplicate user turn")
            return
        self._last_turn_text = normalized_user_text
        self._last_turn_at = now

        async with self._turn_lock:
            sink = _sink_for(self._session_id)
            ctx = SESSIONS.get_or_create(self._session_id)
            if DELEGATOR.has_active(self._session_id) and DELEGATOR.should_cancel(user_text):
                if DELEGATOR.cancel(self._session_id):
                    ack = "Okay, I’ve stopped that background check. What would you like to do next?"
                    record_voice_turn(
                        self._session_id,
                        user_text,
                        ack,
                        on_event=sink,
                    )
                    yield ack
                    return
            if DELEGATOR.has_active(self._session_id) and DELEGATOR.should_check_progress(user_text):
                ack = "I’m still checking that. I’ll use the result as soon as it’s ready. What would you like to do next?"
                record_voice_turn(
                    self._session_id,
                    user_text,
                    ack,
                    on_event=sink,
                )
                yield ack
                return
            failed = DELEGATOR.take_failure(self._session_id)
            if failed:
                ack = "I couldn’t finish that background check. Would you like me to try again?"
                record_voice_turn(
                    self._session_id,
                    user_text,
                    ack,
                    on_event=sink,
                )
                yield ack
                return
            delegated = DELEGATOR.take_result(self._session_id)
            if delegated:
                attach_background_result(
                    self._session_id,
                    delegated.answer,
                    on_event=sink,
                )
            if (
                settings.brain_ready
                and _user_selected_location(ctx)
                and DELEGATOR.should_delegate(user_text)
            ):
                recent = "\n".join(
                    f"{message.get('role')}: {message.get('content')}"
                    for message in ctx.messages[-6:]
                    if message.get("role") in ("user", "assistant")
                    and message.get("content")
                )
                started = DELEGATOR.start(
                    self._session_id,
                    user_text,
                    context=recent,
                    on_event=sink,
                )
                if started:
                    record_voice_turn(
                        self._session_id,
                        user_text,
                        None,
                        on_event=sink,
                    )
                    self._delegation_delivery = asyncio.create_task(
                        self._deliver_delegation(started.task_id, sink)
                    )
                    return
            n = 0
            processing_update: str | None = None
            processing_gen_ms: float | None = None
            assistant_emitted = False

            def turn_sink(event: dict) -> None:
                nonlocal assistant_emitted
                if event.get("kind") in {"assistant", "assistant_interim"}:
                    assistant_emitted = True
                    if processing_update:
                        payload = dict(event.get("payload") or {})
                        payload["text"] = (
                            f"{processing_update} {payload.get('text', '')}".strip()
                        )
                        payload["gen_ms"] = processing_gen_ms
                        sink({**event, "payload": payload})
                        return
                sink(event)

            response = stream_turn(
                self._session_id,
                user_text,
                voice=True,
                on_event=turn_sink,
            ).__aiter__()
            first_task = asyncio.create_task(response.__anext__())
            try:
                done, _ = await asyncio.wait(
                    {first_task},
                    timeout=PROCESSING_UPDATE_SECONDS,
                )
                if not done and not DELEGATOR.has_active(self._session_id):
                    update = self._processing_update(user_text)
                    if update:
                        processing_update = update
                        processing_gen_ms = time.time() * 1000
                        yield processing_update + " "
                try:
                    first = await first_task
                except StopAsyncIteration:
                    first = None
                if first is not None:
                    n += 1
                    log.info("llm_node: +%dms first LLM chunk ready", dt())
                    yield first
                async for chunk in response:
                    n += 1
                    yield chunk
            except Exception:
                log.exception("llm_node: +%dms stream_turn crashed", dt())
                fallback = "Sorry, I hit a problem on my side. Could you say that again?"
                if not assistant_emitted:
                    turn_sink({
                        "kind": "assistant",
                        "payload": {"text": fallback, "voice": True,
                                    "gen_ms": time.time() * 1000},
                    })
                yield fallback
            else:
                log.info("llm_node: +%dms turn complete (%d chunk(s))", dt(), n)
            finally:
                if not first_task.done():
                    first_task.cancel()
                try:
                    await response.aclose()
                except RuntimeError:
                    pass

    async def _deliver_delegation(self, task_id: str, sink) -> None:
        try:
            task = await DELEGATOR.wait(task_id)
            if not task or task.status.value != "completed":
                return
            async with self._turn_lock:
                result = DELEGATOR.take_result(self._session_id)
                if not result:
                    return
                ctx = SESSIONS.get_or_create(self._session_id)
                if _DELEGATION_INTERNAL_RE.search(result.answer):
                    answer = "I didn’t quite catch that. Could you repeat your question?"
                    log.warning("delegation[%s]: suppressed internal-looking answer", task_id)
                    checked = guardrails.check(answer, ctx, voice=True)
                else:
                    answer = None
                    checked = guardrails.check(result.answer, ctx, voice=True)
                if answer is None and not checked.ok:
                    log.warning(
                        "delegation[%s]: blocked by %s guard", task_id, checked.guard
                    )
                    sink({
                        "kind": "gate",
                        "payload": {
                            "gate": "guard",
                            "guard": checked.guard,
                            "reason": checked.correction,
                        },
                    })
                    try:
                        repaired = await asyncio.wait_for(
                            llm_claude.acomplete(
                                [
                                    {
                                        "role": "system",
                                        "content": (
                                            "Rewrite the draft for a hotel voice call "
                                            "in at most 45 words. Preserve only its "
                                            "facts. Apply this correction: "
                                            f"{checked.correction}"
                                        ),
                                    },
                                    {
                                        "role": "user",
                                        "content": (
                                            f"Caller asked: {result.question}\n"
                                            f"Draft: {result.answer}"
                                        ),
                                    },
                                ],
                                [],
                                max_tokens=128,
                            ),
                            timeout=5,
                        )
                    except Exception:
                        log.exception("delegation[%s]: guarded rewrite failed", task_id)
                        repaired = {"text": ""}
                    checked = guardrails.check(
                        repaired.get("text") or "", ctx, voice=True
                    )
                    if not checked.ok:
                        log.warning(
                            "delegation[%s]: guarded rewrite blocked by %s",
                            task_id,
                            checked.guard,
                        )
                    answer = checked.text if checked.ok else (
                        "I couldn’t verify that safely. Would you like me to check "
                        "another option?"
                    )
                if answer is None:
                    answer = checked.text
                ctx.messages.append({"role": "assistant", "content": answer})
                sink({
                    "kind": "assistant",
                    "payload": {"text": answer, "voice": True, "gen_ms": time.time() * 1000},
                })
                try:
                    await self.session.say(answer, add_to_chat_ctx=False)
                except RuntimeError:
                    log.info("delegation[%s]: session closed before delivery", task_id)
        except asyncio.CancelledError:
            raise


def _register_session_cleanup(
    ctx: JobContext,
    session_id: str,
    agent: MehmanVoiceAgent | None = None,
) -> None:
    async def cleanup() -> None:
        if agent:
            await agent.wait_for_background_delivery()
        DELEGATOR.reset(session_id)
        reset_state(session_id)

    ctx.add_shutdown_callback(cleanup)


async def _wait_for_participant_or_exit(ctx: JobContext, session_id: str, *, timeout=None):
    try:
        return await asyncio.wait_for(ctx.wait_for_participant(), timeout=timeout)
    except asyncio.TimeoutError:
        ctx.shutdown(reason="Caller did not join")
        return None
    except RuntimeError as exc:
        if "room disconnected" in str(exc).casefold():
            log.info("%s[%s]: room disconnected before participant joined", VOICE_MODE, session_id)
            return None
        raise


def _attach_city_choices(session, room, participant, session_id):
    """Explicit console selection is user input, separate from raw STT."""
    @room.on("data_received")
    def on_choice(packet):
        if packet.topic != "mehman.city_choice" or not packet.participant or packet.participant.identity != participant.identity:
            return
        try:
            choice = json.loads(packet.data.decode("utf-8")).get("city")
        except (ValueError, AttributeError, UnicodeDecodeError):
            return
        if not isinstance(choice, str) or choice not in {p.city for p in catalog.list_properties()}:
            return

        async def apply():
            try:
                await session.interrupt()
                event = _user_transcript_event(choice, True, session_id)
                event["payload"]["source"] = "city_choice"
                _post_event(event)
                session.generate_reply(user_input=choice)
            except Exception:
                log.exception("city choice[%s]: could not apply selection", session_id)
        asyncio.create_task(apply())


async def _run_cascade(ctx: JobContext, session_id: str) -> None:
    reset_state(session_id)
    DELEGATOR.reset(session_id)
    log.info("cascade[%s]: joining | stack=%s", session_id, voice_config.describe())
    # Block until the caller is actually in the room. ctx.connect() only puts US
    # in; the guest's mic track lands a moment later. Starting the session before
    # that races: STT opens its stream against a track that doesn't exist yet, so
    # Deepgram gets a live connection and ZERO frames — the guest talks and
    # nothing is ever transcribed (stt_metrics shows audio=0.00s, no error).
    participant = await _wait_for_participant_or_exit(ctx, session_id)
    if participant is None:
        return
    log.info("cascade[%s]: participant %s joined", session_id, participant.identity)
    vad = (ctx.proc.userdata.get("vad") if getattr(ctx, "proc", None) else None) \
        or voice_config.build_vad()
    session = AgentSession(
        stt=voice_config.build_stt(session_id=session_id), tts=voice_config.build_tts(), vad=vad,
        # The orchestrator already strips markdown/emoji. LiveKit's duplicate
        # filters re-chunk approved sentences and defeat eager flush/audio cache.
        tts_text_transforms=None,
        llm=(ctx.proc.userdata.get("llm") if ctx.proc else None)
            or voice_config.build_llm(), **voice_config.session_tuning(),
        aec_warmup_duration=AEC_WARMUP_SECONDS,
    )
    _attach_transcript(session, session_id, assistant=False)
    _attach_metrics(session, session_id)
    _attach_silence_followup(session, session_id, ctx.room)
    _post_event({"kind": "call_started", "payload": {"room": session_id, "mode": "cascade",
                 "stack": voice_config.describe()}, "session_id": session_id, "channel": "voice"})
    agent = MehmanVoiceAgent(session_id)
    _register_session_cleanup(ctx, session_id, agent)
    @session.on("close")
    def _cancel_delegation_delivery(_event) -> None:
        agent.cancel_background_delivery()

    await session.start(**_nc_start_kwargs(agent, ctx.room))
    _attach_city_choices(session, ctx.room, participant, session_id)
    seed_greeting(session_id, GREETING)
    _post_event({"kind": "assistant", "payload": {"text": GREETING, "voice": True, "greeting": True},
                 "session_id": session_id, "channel": "voice"})
    greeting_audio = ctx.proc.userdata.get("greeting_audio") if ctx.proc else None
    if greeting_audio:
        await session.say(GREETING, audio=greeting_frames(greeting_audio))
    else:
        await session.say(GREETING)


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
                result = await asyncio.wait_for(
                    asyncio.to_thread(REGISTRY.dispatch, name, raw_arguments, ctx),
                    timeout=TOOL_DISPATCH_TIMEOUT_SECONDS,
                )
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
    DELEGATOR.reset(session_id)
    _register_session_cleanup(ctx, session_id)
    log.info("realtime[%s]: joining (model=%s voice=%s)", session_id, REALTIME_MODEL, REALTIME_VOICE)
    # Same track race as cascade — masked here only because generate_reply()
    # round-trips to OpenAI, which happens to give the track time to arrive.
    participant = await _wait_for_participant_or_exit(ctx, session_id)
    if participant is None:
        return
    log.info("realtime[%s]: participant %s joined", session_id, participant.identity)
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
            model="gpt-4o-mini-transcribe",
            **({} if voice_config.TUNING.stt_multilingual else {"language": voice_config.TUNING.stt_language.split("-")[0]}),
            prompt=voice_config.TRANSCRIPTION_PROMPT)
        if REALTIME_MODEL.startswith("gpt-realtime-2"):
            rt_kwargs["reasoning"] = RealtimeReasoning(effort="low")
    except Exception as exc:
        log.warning("realtime[%s]: could not configure realtime audio (%s)", session_id, exc)
    session = AgentSession(
        llm=lkopenai.realtime.RealtimeModel(**rt_kwargs),
        aec_warmup_duration=AEC_WARMUP_SECONDS,
    )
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
        proc.userdata["greeting_audio"] = prepare_greeting()
    except Exception as exc:
        log.warning("prewarm: greeting cache unavailable; using live TTS (%s)", type(exc).__name__)
    try:
        from app.voice.fast_replies import FAST_REPLIES
        from app.voice.greeting import PREPARED_REPLIES, prepare_spoken_text
        for text in FAST_REPLIES:
            PREPARED_REPLIES[text] = prepare_spoken_text(text)
    except Exception as exc:
        log.warning("prewarm: fixed reply audio unavailable (%s)", type(exc).__name__)
    try:
        # SDK imports/client creation previously ran after the caller connected.
        proc.userdata["llm"] = voice_config.build_llm()
    except Exception as exc:
        log.warning("prewarm: LLM initialization deferred (%s)", type(exc).__name__)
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
    if settings.elevenlabs_api_key:
        try:
            from livekit.plugins import elevenlabs  # noqa: F401 -- Register on the main thread.
            from concurrent.futures import ThreadPoolExecutor
            # Prewarm is synchronous inside an existing event loop. Use a short-
            # lived thread so provider clients have their own clean async lifetime.
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: asyncio.run(_warm_housr_audio())).result()
        except Exception as exc:
            log.warning("Housr audio prewarm incomplete; live TTS remains available (%s)", type(exc).__name__, exc_info=True)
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



async def _housr_live_audio(tts, text):
    """Use a request-scoped audio stream; reject a clearly truncated prefix."""
    from livekit.agents import APIConnectOptions
    minimum = min(3.0, max(len(text.split()) / 8, len(text) / 65))
    for attempt in range(2):
        prefix, seconds, released = [], 0.0, False
        try:
            async with tts.synthesize(text, conn_options=APIConnectOptions(max_retry=0, timeout=5)) as stream:
                iterator = stream.__aiter__()
                while True:
                    try:
                        event = await asyncio.wait_for(anext(iterator), timeout=5)
                    except StopAsyncIteration:
                        break
                    frame = event.frame
                    seconds += frame.samples_per_channel / frame.sample_rate
                    if not released:
                        prefix.append(frame)
                        if seconds < minimum:
                            continue
                        released = True
                        for buffered in prefix:
                            yield buffered
                        prefix.clear()
                    else:
                        yield frame
            if not released:
                raise RuntimeError("TTS returned an incomplete audio prefix")
            log.info("Housr synthesis complete: audio_seconds=%.2f attempts=%d", seconds, attempt + 1)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            if released or attempt:
                raise
            log.warning("Housr speech incomplete before playback; retrying once", exc_info=True)

def _housr_approved_replies():
    from app.housr.agent import FLOW, CITIES, voice_reply, quick_understanding, location_reply, FAQ_ANSWERS, FAQ_FOLLOWUPS
    fixed = [FLOW["greeting"], FLOW["lead_complete"], *FLOW["questions"].values()]
    for language, question in (("en", "Who is this?"), ("hi", "तुम कौन हो?")):
        identity = quick_understanding({"language": language}, question)
        fixed.extend((identity.answer, identity.answer + " " + identity.follow_up))
    fixed.extend(" ".join(location_reply(city, language))
                 for city in (None, "Delhi", *CITIES) for language in ("en", "hi"))
    approved = {voice_reply(reply, language).strip()
                for reply in fixed for language in ("en", "hi")}
    questions = [voice_reply(question, language).strip()
                 for question in FLOW["questions"].values() for language in ("en", "hi")]
    approved.update(ack + question for ack in (
        "Of course. ", "ज़रूर। ", "Thanks, I'll keep that budget in mind. ",
        "ठीक है, आपका budget ध्यान में रखूँगी। ", "Thanks, I've noted your timing. ",
        "ठीक है, आपकी timing नोट कर ली है। ") for question in questions)
    for answers in FAQ_ANSWERS.values():
        for language, answer in answers.items():
            approved.add(answer)
            approved.update(answer + " " + question for question in FAQ_FOLLOWUPS[language])
    return approved


async def _housr_cached_audio(tts, raw):
    from app.housr import audio_cache
    rendered = HousrVoiceAgent._speakable(raw)
    key = audio_cache.key_for(raw, _housr_approved_replies(), rendered=rendered)

    async def cached_audio():
        audio = await asyncio.to_thread(audio_cache.read, key)
        minimum = min(3.0, max(len(rendered.split()) / 8, len(rendered) / 65))
        return audio if audio and len(audio) / 48000 >= minimum else None

    cached = await cached_audio() if key else None
    if not cached:
        async with audio_cache.generation(key):
            cached = await cached_audio() if key else None  # Another worker may have filled it.
            if not cached:
                log.info("Housr audio cache: %s counters=%s", "miss" if key else "bypass", audio_cache.stats())
                collected = bytearray()
                cacheable = bool(key)
                async with aclosing(_housr_live_audio(tts, rendered)) as stream:
                    async for frame in stream:
                        data = bytes(frame.data)
                        if cacheable:
                            if frame.sample_rate != 24000 or frame.num_channels != 1 or len(collected) + len(data) > audio_cache.MAX_BYTES:
                                cacheable = False
                                collected.clear()
                            else:
                                collected.extend(data)
                        yield frame
                # Cancellation and errors cannot publish partial clips.
                if cacheable:
                    await asyncio.to_thread(audio_cache.write, key, bytes(collected))
                return
    log.info("Housr audio cache: hit counters=%s", audio_cache.stats())
    async for frame in greeting_frames(cached):
        yield frame


async def _warm_housr_audio():
    """A small approved hot set, before a worker accepts calls; no caller data."""
    from livekit.agents.utils import http_context
    from app.housr.agent import FLOW, quick_understanding, location_reply, voice_reply, FAQ_ANSWERS, FAQ_FOLLOWUPS
    hot = [FLOW["greeting"]]
    for language, question in (("en", "Who is this?"), ("hi", "तुम कौन हो?")):
        identity = quick_understanding({"language": language}, question)
        hot.extend((identity.answer, identity.answer + " " + identity.follow_up))
        hot.append(" ".join(location_reply("Bangalore", language)))
        budget_ack, timing_ack = (("Thanks, I'll keep that budget in mind. ", "Thanks, I've noted your timing. ")
                                  if language == "en" else ("ठीक है, आपका budget ध्यान में रखूँगी। ", "ठीक है, आपकी timing नोट कर ली है। "))
        hot.extend((budget_ack + voice_reply(FLOW["questions"]["q5"], language),
                    timing_ack + voice_reply(FLOW["questions"]["q6"], language)))
        hot.extend(answers[language] + " " + follow_up
                   for answers in FAQ_ANSWERS.values() for follow_up in FAQ_FOLLOWUPS[language])
    async with http_context.open():
        tts = voice_config.build_tts(conversational=True)
        semaphore = asyncio.Semaphore(2)
        async def warm(text):
            async with semaphore:
                async for _frame in _housr_cached_audio(tts, text):
                    pass
        try:
            async with asyncio.timeout(25):
                results = await asyncio.gather(*(warm(text) for text in dict.fromkeys(hot)), return_exceptions=True)
            log.info("Housr audio prewarm: complete=%d total=%d", sum(not isinstance(r, BaseException) for r in results), len(results))
        finally:
            await tts.aclose()


class HousrVoiceAgent(Agent):
    """Use the central Housr API so voice and the leads page share durable state."""

    def __init__(self, session_id: str) -> None:
        super().__init__(instructions="You are the Housr support concierge.")
        from app.voice.caller_turn import CallerTurn
        self.caller_turn = CallerTurn()
        self.session_id = session_id
        self.turn_lock = asyncio.Lock()
        self.client = httpx.AsyncClient(timeout=10)
        self.base = settings.api_ingest_url.split("/voice/", 1)[0]
        self.reply_ready_at = None
        self.api_ms = 0
        self._streamed_reply = False

    async def aclose(self):
        await self.client.aclose()

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if self.caller_turn.text:
            new_message.content = [self.caller_turn.text]

    async def stt_node(self, audio, model_settings):
        from livekit.agents import stt
        pending = 0
        stopped_at = None
        async for event in Agent.default.stt_node(self, audio, model_settings):
            if event.type == stt.SpeechEventType.START_OF_SPEECH:
                pending += 1
            if event.type == stt.SpeechEventType.END_OF_SPEECH:
                stopped_at = time.perf_counter()
                continue  # OpenAI sends this before its transcript is complete.
            if event.type == stt.SpeechEventType.FINAL_TRANSCRIPT and stopped_at is not None:
                log.info("Housr STT finalization[%s]: after_vad_ms=%d", self.session_id,
                         round((time.perf_counter() - stopped_at) * 1000))
            yield event
            if event.type == stt.SpeechEventType.RECOGNITION_USAGE:
                pending = max(0, pending - 1)
                if not pending:
                    yield stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH)

    async def llm_node(self, chat_ctx, tools, model_settings):
        # LiveKit may merge adjacent user items around an interruption. The raw
        # finals since the latest ready reply define this caller turn instead.
        text = self.caller_turn.text
        if not text:
            return
        self._streamed_reply = False
        async with self.turn_lock:
            started = time.perf_counter()
            try:
                spoken = ""
                final = None
                # Each event is a complete, guard-checked sentence. Its audio
                # still passes the truncation check before reaching the caller.
                async with self.client.stream("POST", self.base + "/housr/turn/stream", json={
                    "session_id": self.session_id, "message": text, "voice": True,
                }) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        event = json.loads(line)
                        if event["type"] == "sentence":
                            if not self._streamed_reply:
                                self._streamed_reply = True
                                self.reply_ready_at = time.perf_counter()
                                self.api_ms = round((self.reply_ready_at - started) * 1000)
                                self.caller_turn.begin_reply(text)
                                log.info("Housr first sentence[%s]: api_ms=%d", self.session_id, self.api_ms)
                            spoken += event["text"] + " "
                            yield event["text"] + " "
                        else:
                            final = event
                            break
                if final is None or final["type"] == "error":
                    raise RuntimeError("Housr turn stream failed")
                data = final
                if data.get("superseded"):
                    return
                self.caller_turn.consume(text)
                if not self._streamed_reply:
                    self.api_ms = round((time.perf_counter() - started) * 1000)
                    self.reply_ready_at = time.perf_counter()
                log.info("Housr response[%s]: api_ms=%d streamed=%s total_ms=%d", self.session_id, self.api_ms,
                         self._streamed_reply, round((time.perf_counter() - started) * 1000))
                reply = data["reply"]
                if spoken:
                    if not reply.startswith(spoken.strip()):
                        raise RuntimeError("Housr final reply changed a spoken sentence")
                    reply = reply[len(spoken.strip()):].lstrip()
                for sentence in _sentences(reply):
                    yield sentence + " "
            except asyncio.CancelledError:
                log.info("Housr response[%s]: cancelled_after_ms=%d", self.session_id,
                         round((time.perf_counter() - started) * 1000))
                raise
            except Exception:
                log.exception("Housr turn failed for %s", self.session_id)
                self.caller_turn.consume(text)
                yield ("कनेक्शन में परेशानी हो रही है। कृपया एक बार फिर कहेंगे?" if re.search(r"[\u0900-\u097f]", text)
                       else "I'm having trouble connecting. Please try again in a moment.")

    @staticmethod
    def _speakable(text: str) -> str:
        rendered = MehmanVoiceAgent._tts_pronunciation(text)
        rendered = rendered.replace("housr.in", "हाउसर डॉट इन")
        rendered = rendered.replace("housrstays.com", "हाउसर स्टेज़ डॉट कॉम")
        rendered = rendered.replace("customersupport@हाउसर डॉट इन", "customer support at हाउसर डॉट इन")
        rendered = re.sub(r"\bHousr\b", "हाउसर", rendered, flags=re.I)
        return re.sub(r"\bBHK\b", "B H K", rendered, flags=re.I)

    async def _speak_streamed(self, first_chunk, chunks):
        """Speak model sentences as they arrive. Each sentence is its own guarded
        synthesis request; later sentences render while earlier ones play."""
        tts = self.session.tts
        jobs: asyncio.Queue = asyncio.Queue()
        tasks: list[asyncio.Task] = []

        async def synthesize(sentence, out):
            try:
                async for frame in _housr_live_audio(tts, self._speakable(sentence)):
                    out.put_nowait(frame)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                out.put_nowait(exc)
            finally:
                out.put_nowait(None)

        def submit(chunk):
            sentence = chunk.strip()
            if sentence:
                out: asyncio.Queue = asyncio.Queue()
                tasks.append(asyncio.create_task(synthesize(sentence, out)))
                jobs.put_nowait(out)

        async def feed():
            try:
                submit(first_chunk)
                async for chunk in chunks:
                    submit(chunk)
            finally:
                jobs.put_nowait(None)

        feeder = asyncio.create_task(feed())
        first = True
        try:
            while (out := await jobs.get()) is not None:
                while (item := await out.get()) is not None:
                    if isinstance(item, Exception):
                        raise item
                    if first and self.reply_ready_at is not None:
                        first = False
                        log.info("Housr first audio[%s]: api_ms=%d first_sentence_to_audio_ms=%d", self.session_id,
                                 self.api_ms, round((time.perf_counter() - self.reply_ready_at) * 1000))
                    yield item
        finally:
            for task in (feeder, *tasks):
                task.cancel()
            await asyncio.gather(feeder, *tasks, return_exceptions=True)

    async def tts_node(self, text, model_settings):
        chunks = text.__aiter__()
        first_chunk = await anext(chunks, None)
        if first_chunk is None:
            return
        if self._streamed_reply:
            # The answer is being written live; fixed approved replies never stream,
            # so there is nothing to look up in the audio cache for this turn.
            async for frame in self._speak_streamed(first_chunk, chunks):
                yield frame
            return

        async def rejoined():
            yield first_chunk
            async for chunk in chunks:
                yield chunk

        text = rejoined()
        raw = "".join([chunk async for chunk in text]).strip()
        if not raw:
            return
        first = True
        async with aclosing(_housr_cached_audio(self.session.tts, raw)) as stream:
            async for frame in stream:
                if first and self.reply_ready_at is not None:
                    first = False
                    audio_ms = round((time.perf_counter() - self.reply_ready_at) * 1000)
                    log.info("Housr first audio[%s]: api_ms=%d reply_to_audio_ms=%d",
                             self.session_id, self.api_ms, audio_ms)
                yield frame



class HousrRealtimeAgent(Agent):
    """Audio-native conversation; durable transcript delivery never gates speech."""

    def __init__(self, session_id):
        from app.housr.realtime import INSTRUCTIONS
        super().__init__(instructions=INSTRUCTIONS)
        self.session_id = session_id
        self.base = settings.api_ingest_url.split("/voice/", 1)[0] + "/housr/realtime/" + session_id
        self.client = httpx.AsyncClient(timeout=3)
        self.events = asyncio.Queue()
        self.delivery = asyncio.create_task(self._deliver())

    async def _deliver(self):
        while True:
            event = await self.events.get()
            try:
                for attempt in range(2):
                    try:
                        response = await self.client.post(self.base + "/events", json=event, timeout=2)
                        response.raise_for_status()
                        break
                    except Exception:
                        if attempt:
                            log.exception("Housr realtime transcript delivery failed[%s]", self.session_id)
                        else:
                            await asyncio.sleep(.1)
            finally:
                self.events.task_done()

    async def aclose(self):
        try:
            await asyncio.wait_for(self.events.join(), timeout=6)
        except TimeoutError:
            log.warning("Housr realtime transcript drain timed out[%s]", self.session_id)
        self.delivery.cancel()
        await asyncio.gather(self.delivery, return_exceptions=True)
        await self.client.aclose()

    @function_tool
    async def save_requirements(self, language: Literal["en", "hi"], city: str = "", area: str = "", room_type: str = "",
                                budget: str = "", move_in_date: str = "", preferences: str = "",
                                preferences_answered: bool = False) -> dict:
        """Save ONLY explicitly supplied/corrected housing requirements. No guesses.
        Budget must include unambiguous digits/units. Empty fields don't erase prior answers.
        Call when requirements change and use returned fields to choose the next question.
        """
        fields = {"city": city, "area": area, "room_type": room_type, "budget": budget,
                  "move_in_date": move_in_date, "preferences": preferences}
        try:
            response = await self.client.post(self.base + "/requirements", json={
                "fields": fields, "preferences_answered": preferences_answered, "language": language})
            response.raise_for_status()
            return response.json()
        except Exception:
            log.exception("Housr realtime lead save failed[%s]", self.session_id)
            return {"saved": False, "reason": "Connection error. Do not claim the requirements are saved."}

    @function_tool
    async def record_opt_out(self) -> dict:
        """Record an explicit STOP/no further contact request and stop qualification."""
        try:
            response = await self.client.post(self.base + "/opt-out")
            response.raise_for_status()
            return response.json()
        except Exception:
            return {"saved": False, "reason": "Connection error. Do not claim this was recorded."}


async def _housr_background(ctx, session):
    from livekit.agents import BackgroundAudioPlayer, AudioConfig, BuiltinAudioClip
    background = BackgroundAudioPlayer(
        ambient_sound=AudioConfig(BuiltinAudioClip.OFFICE_AMBIENCE, volume=0.12, fade_in=0.6),
        stream_timeout_ms=1500)
    ctx.add_shutdown_callback(background.aclose)
    session.on("close", lambda _event: asyncio.create_task(background.aclose()))
    try:
        await background.start(room=ctx.room, agent_session=session)
    except Exception:
        log.warning("Housr ambience unavailable; continuing call", exc_info=True)


def _housr_realtime_model():
    from app.housr import realtime
    from openai.types.realtime import AudioTranscription, RealtimeReasoning
    from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad
    model_options = dict(model=realtime.MODEL, modalities=["text"],
        api_key=settings.openai_api_key,
        input_audio_transcription=AudioTranscription(model="gpt-transcribe", languages=["hi", "en"],
            keywords=["Housr", "Gurugram", "Bangalore", "HSR Layout", "Baner"]),
        input_audio_noise_reduction="near_field",
        turn_detection=ServerVad(type="server_vad", silence_duration_ms=250,
                        prefix_padding_ms=300, interrupt_response=True, create_response=True))
    if realtime.MODEL.startswith("gpt-realtime-2"):
        model_options["reasoning"] = RealtimeReasoning(effort="minimal")
    return lkopenai.realtime.RealtimeModel(**model_options)


async def _run_housr_realtime(ctx, session_id):
    from app.housr import realtime
    if await _wait_for_participant_or_exit(ctx, session_id, timeout=10) is None:
        return
    agent = HousrRealtimeAgent(session_id)
    ctx.add_shutdown_callback(agent.aclose)
    from livekit.agents import tts as lktts
    from app.voice.streaming_tts import EagerSentenceTokenizer
    indian_tts = voice_config.build_tts(conversational=True)
    ctx.add_shutdown_callback(indian_tts.aclose)
    # v4 uses HTTP synthesis here; the plugin's legacy TTS websocket does not
    # support v4. StreamAdapter speaks complete sentences as text arrives.
    session = AgentSession(llm=_housr_realtime_model(),
                           tts=lktts.StreamAdapter(tts=indian_tts, sentence_tokenizer=EagerSentenceTokenizer()),
                           aec_warmup_duration=0)
    @session.on("error")
    def error(event):
        if not getattr(event.error, "recoverable", False):
            _post_event({"kind": "voice_error", "payload": {"text": "Realtime voice couldn't connect. End the call and retry, or compare the original voice."},
                         "session_id": session_id, "channel": "voice"})
    turn_id = 0
    @session.on("user_input_transcribed")
    def caption(event):
        nonlocal turn_id
        if event.transcript and event.is_final:
            payload = _user_transcript_event(event.transcript, True, session_id)
            payload["payload"]["turn_id"] = turn_id
            turn_id += 1
            _post_event(payload)

    @session.on("conversation_item_added")
    def record(event):
        item = event.item
        if getattr(item, "role", None) not in ("user", "assistant") or not item.text_content:
            return
        agent.events.put_nowait({"role": item.role, "text": item.text_content,
            "item_id": item.id, "created_at": item.created_at, "interrupted": item.interrupted})
        if item.role == "assistant":
            _post_event({"kind": "assistant", "payload": {"text": item.text_content, "voice": True},
                         "session_id": session_id, "channel": "voice"})

    @session.on("agent_state_changed")
    def state(event):
        if event.new_state == "speaking":
            kind = "assistant_speaking"
        elif event.old_state == "speaking":
            kind = "assistant_finished"
        else:
            return
        # Native speech can precede its caption. Only caption events advance
        # caption turn IDs; speech-state events must not discard late ASR.
        _post_event({"kind": kind, "payload": {"new_state": event.new_state},
                     "session_id": session_id, "channel": "voice"})

    @session.on("user_state_changed")
    def caller(event):
        if event.new_state == "speaking":
            _post_event({"kind": "caller_speaking", "payload": {}, "session_id": session_id, "channel": "voice"})

    _attach_metrics(session, session_id)
    await session.start(**_nc_start_kwargs(agent, ctx.room))
    await _housr_background(ctx, session)
    await session.generate_reply(instructions="Greet the caller exactly: " + realtime.GREETING)


async def _run_housr(ctx: JobContext, session_id: str) -> None:
    from app.housr.agent import FLOW

    participant = await _wait_for_participant_or_exit(ctx, session_id, timeout=10)
    if participant is None:
        return
    agent = HousrVoiceAgent(session_id)
    ctx.add_shutdown_callback(agent.aclose)
    tuning = voice_config.session_tuning()
    tuning["turn_handling"].update(turn_detection="stt", endpointing={"min_delay": 0.0, "max_delay": 0.0})
    vad = ctx.proc.userdata["vad"]
    vad.update_options(min_silence_duration=0.3)
    tuning["turn_handling"]["interruption"]["false_interruption_timeout"] = 1.2
    session = AgentSession(
        # One local VAD belongs to the session: native interruption can pause
        # immediately and resume false alarms. STT uses provider endpointing.
        stt=lkopenai.STT(model="gpt-transcribe", language=["hi", "en"], use_realtime=True,
                         api_key=settings.openai_api_key, vad=None,
                         turn_detection={"type": "server_vad", "silence_duration_ms": 300, "prefix_padding_ms": 300}),
        tts=voice_config.build_tts(conversational=True), vad=vad,
        llm=lkopenai.LLM(model="gpt-6-luna", reasoning_effort="none", api_key=settings.openai_api_key),
        tts_text_transforms=None, **tuning,
    )
    _attach_transcript(session, session_id, assistant=True, caller_turn=agent.caller_turn)
    _attach_metrics(session, session_id)
    await session.start(**_nc_start_kwargs(agent, ctx.room))
    await _housr_background(ctx, session)
    await session.say(FLOW["greeting"])


async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    _dispatcher.start()
    session_id = ctx.room.name or "voice"
    if session_id.startswith("housr-rt-"):
        try:
            await _run_housr_realtime(ctx, session_id)
        except Exception:
            _post_event({"kind": "voice_error", "payload": {"text": "Realtime voice couldn't connect. End the call and retry, or compare the original voice."},
                         "session_id": session_id, "channel": "voice"})
            raise
        return
    if session_id.startswith("housr-"):
        await _run_housr(ctx, session_id)
        return
    mode = _mode_for(ctx.room.name)
    log.info("entrypoint[%s]: mode=%s (room=%s)", session_id, mode, ctx.room.name)
    if mode == "realtime":
        await _run_realtime(ctx, session_id)
    else:
        await _run_cascade(ctx, session_id)


if __name__ == "__main__":
    if not settings.voice_ready:
        print("[worker] WARNING: voice stack not fully configured. Need LIVEKIT_URL/KEY/SECRET, "
              "DEEPGRAM_API_KEY, ANTHROPIC_API_KEY, ELEVENLABS_API_KEY. See .env.example.")
    print(f"[worker] VOICE_MODE={VOICE_MODE}")
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=prewarm,
        initialize_process_timeout=60,
        port=int(os.getenv("VOICE_WORKER_PORT", "8081")),
        # LiveKit defaults to zero idle processes in `dev`, which puts process
        # spawn plus prewarm on the caller's connection path.
        num_idle_processes=2,
    ))
