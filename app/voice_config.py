"""Env-swappable speech-stack adapters for the LiveKit voice worker.

The whole point: STT, TTS, LLM and VAD are chosen from ``.env`` and constructed
here, so the entire voice stack can be swapped without touching the worker or
the orchestrator. Defaults follow the product spec:

    STT  : Deepgram   nova-3
    TTS  : ElevenLabs eleven_turbo_v2_5
    LLM  : OpenAI     (OPENAI_MODEL — gpt-5-mini minimal reasoning for latency)
    VAD  : Silero

These builders import the LiveKit plugins lazily, so the rest of the app (domain,
orchestrator, text-sim, tests) imports and runs with zero voice dependencies
installed. Only the worker process needs the plugins.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import settings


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
    vad_activation_threshold: float = 0.5
    allow_interruptions: bool = True
    min_interruption_duration: float = 0.5
    min_endpointing_delay: float = 0.4
    max_endpointing_delay: float = 6.0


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


def build_stt():
    """Speech-to-text. Deepgram nova-3 by default. api_key omitted when unset so
    the plugin can read DEEPGRAM_API_KEY from the environment itself."""
    from livekit.plugins import deepgram
    kw = {"model": settings.stt_model}
    if settings.deepgram_api_key:
        kw["api_key"] = settings.deepgram_api_key
    return deepgram.STT(**kw)


def build_tts():
    """Text-to-speech. ElevenLabs eleven_turbo_v2_5 by default."""
    from livekit.plugins import elevenlabs
    kw = {"model": settings.tts_model, "voice_id": _resolve_voice_id(settings.tts_voice_id)}
    if settings.elevenlabs_api_key:
        kw["api_key"] = settings.elevenlabs_api_key
    return elevenlabs.TTS(**kw)


def build_llm():
    """LLM plugin — only used for LiveKit's own plumbing; our orchestrator is
    the real brain via the custom llm_node in the worker. Kept swappable so a
    fallback pipeline could use it directly."""
    from livekit.plugins import openai
    kw = {"model": settings.openai_model}
    if settings.openai_api_key:
        kw["api_key"] = settings.openai_api_key
    return openai.LLM(**kw)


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
    """Barge-in + endpointing kwargs for AgentSession, from the TUNING config."""
    return {
        "allow_interruptions": TUNING.allow_interruptions,
        "min_interruption_duration": TUNING.min_interruption_duration,
        "min_endpointing_delay": TUNING.min_endpointing_delay,
        "max_endpointing_delay": TUNING.max_endpointing_delay,
    }


def describe() -> dict[str, str]:
    """Human-readable summary of the active stack for logs / the dashboard."""
    return {
        "stt": f"deepgram/{settings.stt_model}",
        "tts": f"elevenlabs/{settings.tts_model}:{settings.tts_voice_id}",
        "llm": f"openai/{settings.openai_model}",
        "vad": settings.vad_provider,
    }
