# Voice Language Policy

## Contract

- Start and remain in English by default.
- Change response language only when the guest explicitly asks to use another
  language.
- Do not switch because of an accent, location name, greeting, or isolated
  non-English words.
- Continue in the requested language until the guest explicitly asks to switch
  again.
- Keep input transcription pinned to English to prevent noisy audio from causing
  accidental language detection; the Realtime model still receives the audio.

This voice-only policy overrides the shared WhatsApp prompt's automatic language
mirroring behavior.
