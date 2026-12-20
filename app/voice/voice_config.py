"""Env-swappable speech-stack adapters for the LiveKit voice worker.

The whole point: STT, TTS, LLM and VAD are chosen from ``.env`` and constructed
here, so the entire voice stack can be swapped without touching the worker or
the orchestrator. Defaults follow the product spec:

    STT  : Deepgram   nova-3
    TTS  : ElevenLabs eleven_flash_v2_5   (lowest-latency model — first-byte wins)
    LLM  : Anthropic  claude-haiku-4-5    (fastest time-to-first-token)
    VAD  : Silero

These builders import the LiveKit plugins lazily, so the rest of the app (domain,
orchestrator, text-sim, tests) imports and runs with zero voice dependencies
installed. Only the worker process needs the plugins.
"""

from __future__ import annotations

from dataclasses import dataclass
import os

from app.config import settings
from app.voice import llm_claude


@dataclass(frozen=True)
class VoiceTuning:
    """Turn-taking / barge-in tuning. Edited here in code (not via env) — these
    are behavioural knobs, not secrets or deployment config.

    vad_min_silence   : silence (s) before end-of-turn. Lower = snappier reply,
                        higher risk of clipping a slow speaker (Silero default 0.55).
    allow_interruptions       : guest can cut in while the agent is speaking.
    min_interruption_duration : how long the guest must talk before it counts as
                        an interruption — a short 'mm-hm' won't cut the agent off.
    min/max_endpointing_delay : wait window after speech before the turn is final.
    """
    vad_min_silence: float = 0.45
    vad_min_speech: float = 0.05
    vad_activation_threshold: float = 0.35
    allow_interruptions: bool = True
    min_interruption_duration: float = 0.15
    # Keep local endpointing above Scribe's 400ms commit threshold; retain the
    # longer uncertain-turn ceiling for callers pausing mid-thought.
    min_endpointing_delay: float = 0.6
    # Do not shorten the uncertain-turn window alongside the normal threshold.
    max_endpointing_delay: float = 1.1
    # Recognition language only; the transcript is not corrected or rewritten.
    stt_language: str = os.getenv("STT_LANGUAGE", "en-US")
    stt_multilingual: bool = os.getenv("STT_MULTILINGUAL", "true").lower() in {"true", "1", "yes"}
    stt_secondary_languages: tuple[str, ...] = tuple(
        code.strip() for code in os.getenv("STT_SECONDARY_LANGUAGES", "hi").split(",") if code.strip()
    )


# The single place to tune turn-taking/barge-in behaviour.
TUNING = VoiceTuning()

# Friendly ElevenLabs voice names → their public voice IDs. The plugin needs an
# ID, not a name, so map the common ones and pass through anything that already
# looks like an ID (~20-char token).
_VOICE_IDS = {
    "rachel": "21m00Tcm4TlvDq8ikWAM", "adam": "pNInz6obpgDQGcFmaJgB",
    "bella": "EXAVITQu4vr4xnSDxMaL", "antoni": "ErXwobaYiN019PkySvjV",
    "domi": "AZnzlk1XvdvUeBnXmlld", "elli": "MF3mGyEYCl7XYWbV9V6O",
}


def _resolve_voice_id(value: str) -> str:
    v = (value or "").strip()
    if v.lower() in _VOICE_IDS:
        return _VOICE_IDS[v.lower()]
    return v  # assume it's already an ElevenLabs voice ID


def build_stt(*, session_id: str | None = None):
    """Preserve provider words, with no hints, replacements, or cleanup."""
    if settings.stt_provider == "elevenlabs":
        from app.voice.stt_elevenlabs import ScribeLiveSTT
        from app.voice.orchestrator import prefetch_voice_reply
        from app.voice.speculation import PREFETCH
        return ScribeLiveSTT(
            model=settings.stt_model,
            api_key=settings.elevenlabs_api_key,
            language_code=TUNING.stt_language.split("-")[0],
            no_verbatim=False,
            include_timestamps=True,
            semantic_turns=settings.stt_model == "scribe_v3_live",
            multilingual=TUNING.stt_multilingual and settings.stt_model == "scribe_v3_live",
            secondary_languages=TUNING.stt_secondary_languages,
            on_preflight=(lambda text: prefetch_voice_reply(session_id, text)) if session_id else None,
            on_resumed=(lambda: PREFETCH.cancel(session_id)) if session_id else None,
            # Semantic completion ends ordinary turns; silence is only a fallback
            # for unfinished thoughts/numbers, preserving pauses within a phrase.
            server_vad={"vad_silence_threshold_secs": 0.8,
                        "min_speech_duration_ms": 100,
                        "min_silence_duration_ms": 100},
        )
    if settings.stt_provider != "deepgram":
        raise ValueError(f"Unsupported STT provider: {settings.stt_provider}")
    from livekit.plugins import deepgram
    kw = {
        "model": settings.stt_model,
        "language": TUNING.stt_language,
        "detect_language": False,
        "interim_results": True,
        "smart_format": False,
        "numerals": False,
        "punctuate": False,
        "filler_words": True,
        "profanity_filter": False,
        "no_delay": True,
        # 25ms split normal micro-pauses into incomplete "final" turns.
        "endpointing_ms": 450,
    }
    if settings.deepgram_api_key:
        kw["api_key"] = settings.deepgram_api_key
    return deepgram.STT(**kw)


def housr_speech_profile():
    """Housr's Indian voice, independently configurable from Polo."""
    model = os.getenv("HOUSR_TTS_MODEL", "eleven_v4_turbo")
    voice_settings = {"stability": .5, "similarity_boost": .8}
    if not model.startswith("eleven_v4"):
        voice_settings.update(stability=.35, style=.25, use_speaker_boost=True,
                              speed=min(1.2, max(.8, float(os.getenv("HOUSR_TTS_SPEED", "1.0")))))
    return {"model": model,
            "voice_id": os.getenv("HOUSR_TTS_VOICE_ID", "2zRM7PkgwBPiau2jvVXc"),
            "voice_settings": voice_settings}


def build_tts(*, conversational: bool = False):
    """Text-to-speech. ElevenLabs, tuned for a natural conversational voice
    (default settings sound flat/robotic).

    voice_settings — stability ~0.45 keeps intonation lively without wobble;
    similarity_boost 0.8 stays true to the voice; a little style adds warmth;
    speaker_boost for clarity. speed drives delivery pace — ElevenLabs only
    honours [0.8, 1.2], so clamp before sending or the API rejects the request.
    Auto mode flushes each completed sentence immediately. This matters for short
    conversational acknowledgements, which otherwise sit below ElevenLabs'
    50-character chunk minimum until the full answer arrives."""
    from livekit.plugins import elevenlabs
    from app.voice.streaming_tts import EagerSentenceTokenizer, StreamingTTS
    kw = {
        "model": settings.tts_model,
        "voice_id": _resolve_voice_id(settings.tts_voice_id),
        # Housr auto-detects English/Hindi; retain Polo's configured accent.
        "language": "hi",
        # ElevenLabs rejects language-specific normalization for Hindi.
        "apply_language_text_normalization": False,
        "voice_settings": elevenlabs.VoiceSettings(
            stability=0.35 if conversational else 0.45, similarity_boost=0.8,
            style=0.25 if conversational else 0.15,
            speed=min(1.2, max(0.8, settings.tts_speed)), use_speaker_boost=True),
        "auto_mode": True,
        "word_tokenizer": EagerSentenceTokenizer(),
    }
    if settings.elevenlabs_api_key:
        kw["api_key"] = settings.elevenlabs_api_key
    if conversational:
        profile = housr_speech_profile()
        kw.update(model=profile["model"], voice_id=profile["voice_id"],
                  voice_settings=elevenlabs.VoiceSettings(**profile["voice_settings"]))
        kw.pop("language")  # Omit the language hint for automatic detection.
        kw["encoding"] = "pcm_24000"  # Match approved-reply cached playback.
    return elevenlabs.TTS(**kw) if conversational else StreamingTTS(**kw)


def build_llm():
    """LLM plugin for LiveKit's own plumbing. The REAL brain is the orchestrator,
    reached via the worker's custom llm_node — but AgentSession must be handed a
    non-None llm or it silently ignores all guest speech, so this stays wired.

    Claude Haiku here too, so the plumbing and the brain never disagree."""
    from livekit.plugins import anthropic
    from anthropic import AsyncAnthropic
    # Let the SDK choose its own compatible HTTP transport. The plugin's
    # explicit httpx client is incompatible with SDK versions using httpx2.
    kw = {"model": llm_claude.CLAUDE_MODEL,
          "client": AsyncAnthropic(api_key=settings.anthropic_api_key, max_retries=0)}
    if settings.anthropic_api_key:
        kw["api_key"] = settings.anthropic_api_key
    return anthropic.LLM(**kw)


def build_vad():
    """Voice-activity detection. Silero, tuned from env for snappy-but-safe
    turn-taking. Lower VAD_MIN_SILENCE = the agent responds sooner after you
    stop (default 0.45s vs Silero's 0.55) at the risk of clipping slow talkers."""
    if settings.vad_provider == "silero":
        from livekit.plugins import silero
        return silero.VAD.load(
            min_silence_duration=TUNING.vad_min_silence,
            min_speech_duration=TUNING.vad_min_speech,
            activation_threshold=TUNING.vad_activation_threshold,
        )
    raise ValueError(f"Unsupported VAD provider: {settings.vad_provider}")


def session_tuning() -> dict:
    """Barge-in + endpointing options for AgentSession."""
    return {
        "turn_handling": {
            "endpointing": {
                "min_delay": TUNING.min_endpointing_delay,
                "max_delay": TUNING.max_endpointing_delay,
            },
            "interruption": {
                "enabled": TUNING.allow_interruptions,
                "mode": "vad",
                "min_duration": TUNING.min_interruption_duration,
                "resume_false_interruption": True,
                "false_interruption_timeout": 0.8,
            },
        },
    }


def realtime_turn_detection():
    """Give callers a little room to finish a thought before replying."""
    from openai.types.beta.realtime.session import TurnDetection

    return TurnDetection(
        type="semantic_vad",
        eagerness="low",
        create_response=True,
        interrupt_response=True,
    )


def describe() -> dict[str, str]:
    """Human-readable summary of the active stack for logs / the dashboard."""
    return {
        "stt": f"{settings.stt_provider}/{settings.stt_model}",
        "tts": f"elevenlabs/{settings.tts_model}:{settings.tts_voice_id}",
        "llm": llm_claude.describe(),
        "vad": settings.vad_provider,
    }
