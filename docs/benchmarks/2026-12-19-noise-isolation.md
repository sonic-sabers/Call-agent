# Worker voice isolation — 19 December 2026

The browser already requests WebRTC echo cancellation, noise suppression and
automatic gain. The worker's stronger incoming-audio filter was still explicitly
None. _nc_start_kwargs now requires the installed LiveKit Krisp BVC processor
(version 0.3.3) and supplies it to RoomOptions.audio_input.noise_cancellation.
Both cascade and realtime modes use this shared start configuration. Missing
plugin support fails explicitly rather than silently accepting unfiltered audio.
Scribe raw transcript handling, verbatim mode and lack of hints remain unchanged.
Artificial frontend ambience remains removed.

89 Python tests pass. A real LiveKit call (cs-benchmark-bec62df9) reached STT and
reply audio with BVC configured, without a filter initialization error. Input was
a synthetic Zara “I would like to book a room in Coorg” clip mixed with seeded,
low-pass random fan-like noise at roughly 6 dB below clip RMS. Scribe finalized
“I would like to book a room in Kolk-”. The response asked for clarification.
Therefore this check verifies the incoming filter path and functioning session,
NOT successful Coorg recognition or improved accuracy in the user's room. No
matched before/after noise-quality or accuracy claim is made. The clip has noise
to EOF, so its speech-end timing is not comparable to clean speech-tail benchmarks.

[Measurements](2026-12-19-noise-isolation.json).
[LiveKit noise and echo cancellation guidance](https://docs.livekit.io/transport/media/noise-cancellation/).
