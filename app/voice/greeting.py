"""Prepare the fixed opening before a caller arrives; never cache guest speech."""

import hashlib
import json
import os
from pathlib import Path
import tempfile

import httpx
from livekit import rtc

from app.config import settings
from app.voice.voice_config import _resolve_voice_id

GREETING = (
    "Thanks for calling Polo Villas. I am Mehman, your virtual assistant. "
    "Which city would you like: Agartala, Cherrapunji, or Coorg?"
)
SAMPLE_RATE = 24000
PREPARED_REPLIES: dict[str, bytes] = {}


def prepare_greeting() -> bytes:
    return prepare_spoken_text(GREETING)


def prepare_spoken_text(text: str) -> bytes:
    """Cache PCM by text, voice, model, and delivery settings across workers."""
    voice = _resolve_voice_id(settings.tts_voice_id)
    payload = {
        "text": text,
        "model_id": settings.tts_model,
        "language_code": "hi",
        "apply_language_text_normalization": False,
        "voice_settings": {
            "stability": 0.45, "similarity_boost": 0.8, "style": 0.15,
            "speed": min(1.2, max(0.8, settings.tts_speed)),
            "use_speaker_boost": True,
        },
    }
    key = hashlib.sha256(json.dumps([voice, payload], sort_keys=True).encode()).hexdigest()
    directory = Path(tempfile.gettempdir()) / "mehman-greeting"
    directory.mkdir(mode=0o700, exist_ok=True)
    cached = directory / f"{key}.pcm"
    if cached.exists():
        audio = cached.read_bytes()
        if audio and len(audio) % 2 == 0:
            return audio
    response = httpx.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}",
        params={"output_format": f"pcm_{SAMPLE_RATE}"},
        headers={"xi-api-key": settings.elevenlabs_api_key},
        json=payload, timeout=30,
    )
    response.raise_for_status()
    audio = response.content
    if not audio or len(audio) % 2:
        raise ValueError("Greeting response must contain 16-bit PCM audio")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
        temp.write(audio)
        pending = temp.name
    os.replace(pending, cached)
    return audio


async def greeting_frames(audio: bytes):
    """Let LiveKit pace cached audio and retain normal interruption handling."""
    frame_bytes = SAMPLE_RATE // 50 * 2  # 20ms, mono, signed 16-bit PCM
    for offset in range(0, len(audio), frame_bytes):
        data = audio[offset:offset + frame_bytes]
        yield rtc.AudioFrame(
            data=data, sample_rate=SAMPLE_RATE, num_channels=1,
            samples_per_channel=len(data) // 2,
        )
