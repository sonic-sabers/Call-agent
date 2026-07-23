# Realtime Live Transcription

## Goal

Show the caller's interim speech transcript in Realtime mode as one updating
guest bubble, then finalize that bubble when the utterance ends.

## Design

- Emit Realtime `user_input_transcribed` events with `is_final`.
- Reuse the existing voice WebSocket event bus.
- Update one pending guest bubble for interim events.
- Convert it to a normal finalized bubble on the final event.
- Keep assistant transcript behavior unchanged.

No new endpoint, dependency, persistence, or cascade-mode behavior is needed.
