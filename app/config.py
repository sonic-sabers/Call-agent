"""Central configuration. All secrets and knobs read from env in one place."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    openai_api_key: str | None
    openai_model: str
    # Claude is the voice brain (cascade path). Haiku for time-to-first-token.
    anthropic_api_key: str | None
    # Demo control: force payment outcomes without a real gateway.
    # One of "success" | "failure" | "abandon". Overridable per-request.
    payment_outcome: str
    # Postgres/Supabase connection string. When set, bookings persist there;
    # otherwise the app falls back to a local SQLite file.
    database_url: str | None
    # Razorpay TEST credentials. When set, real test payment links are created;
    # otherwise a mock link is used.
    razorpay_key_id: str | None
    razorpay_key_secret: str | None
    razorpay_webhook_secret: str | None

    # --- Voice stack (all env-swappable adapters) --------------------------
    livekit_url: str | None
    livekit_api_key: str | None
    livekit_api_secret: str | None
    deepgram_api_key: str | None
    elevenlabs_api_key: str | None
    # Model / plugin knobs — swap the whole speech stack from .env.
    stt_provider: str
    stt_model: str
    tts_model: str
    tts_voice_id: str
    tts_speed: float
    vad_provider: str
    # URL the voice worker posts live events to (the API's ingest endpoint).
    api_ingest_url: str

    @property
    def openai_ready(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def brain_ready(self) -> bool:
        """The voice/text brain is Claude — this is the key that gates replies."""
        return bool(self.anthropic_api_key)

    @property
    def razorpay_ready(self) -> bool:
        return bool(self.razorpay_key_id and self.razorpay_key_secret)

    @property
    def livekit_ready(self) -> bool:
        return bool(self.livekit_url and self.livekit_api_key and self.livekit_api_secret)

    @property
    def voice_ready(self) -> bool:
        """Full speech-to-speech needs LiveKit + STT + TTS + an LLM key."""
        stt_ready = self.elevenlabs_api_key if self.stt_provider == "elevenlabs" else self.deepgram_api_key
        return bool(self.livekit_ready and stt_ready
                    and self.elevenlabs_api_key and self.brain_ready)

    @property
    def persistence(self) -> str:
        return "postgres" if self.database_url else "sqlite"


def load_settings() -> Settings:
    return Settings(
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        # gpt-5-mini (minimal reasoning) is the voice-latency default; swap freely.
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o"),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
        payment_outcome=os.getenv("PAYMENT_OUTCOME", "success"),
        database_url=os.getenv("DATABASE_URL") or None,
        razorpay_key_id=os.getenv("RAZORPAY_KEY_ID") or None,
        razorpay_key_secret=os.getenv("RAZORPAY_KEY_SECRET") or None,
        razorpay_webhook_secret=os.getenv("RAZORPAY_WEBHOOK_SECRET") or None,
        livekit_url=os.getenv("LIVEKIT_URL") or None,
        livekit_api_key=os.getenv("LIVEKIT_API_KEY") or None,
        livekit_api_secret=os.getenv("LIVEKIT_API_SECRET") or None,
        deepgram_api_key=os.getenv("DEEPGRAM_API_KEY") or None,
        elevenlabs_api_key=os.getenv("ELEVENLABS_API_KEY") or None,
        stt_provider=os.getenv("STT_PROVIDER", "elevenlabs").lower(),
        stt_model=os.getenv("STT_MODEL", "scribe_v3_live"),
        # flash_v2_5 is the lowest-latency ElevenLabs model — the right trade on a
        # live call, where first-byte beats prosody.
        tts_model=os.getenv("TTS_MODEL", "eleven_flash_v2_5"),
        tts_voice_id=os.getenv("TTS_VOICE_ID", "OtEfb2LVzIE45wdYe54M"),
        tts_speed=float(os.getenv("TTS_SPEED", "1.15")),
        vad_provider=os.getenv("VAD_PROVIDER", "silero"),
        api_ingest_url=os.getenv("API_INGEST_URL", "http://127.0.0.1:8000/voice/ingest"),
    )


settings = load_settings()

# Clear message the API layer can relay when the key is missing.
MISSING_KEY_MESSAGE = (
    "Add your Anthropic key to .env (ANTHROPIC_API_KEY=...) and restart the server "
    "to enable the reservation agent."
)
