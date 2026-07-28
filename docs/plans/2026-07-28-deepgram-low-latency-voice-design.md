# Deepgram Low-Latency Voice Design

Use Deepgram Nova-3 streaming STT without keyterms, keep Claude Haiku streaming
with Anthropic prompt caching, and keep ElevenLabs Flash streaming TTS.

Reduce end-of-turn waiting for faster replies. Preserve Silero VAD and existing
sentence flushing. Validate with provider tests, then benchmark a real voice call
from speech end through transcript, Claude first token, and ElevenLabs first audio.
