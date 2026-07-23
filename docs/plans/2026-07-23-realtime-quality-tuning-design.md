# Realtime Quality Tuning

## Approved scope

- Set Realtime temperature to 0.7 for more consistent booking behavior.
- Keep `marin`, speed 1.08, Krisp BVC, and semantic VAD.
- Pin the currently tested LiveKit 1.6 dependency family and noise-cancellation
  0.3 family.
- Keep `REALTIME_MODEL` configurable and retain its current default because the
  current-model resolver was unavailable.
- Reuse existing latency and tool-event observability.

## Deferred

- Server VAD: use only if measured false triggers remain after BVC; it can cut
  off quiet speakers.
- Realtime reasoning: enable only after selecting and testing a reasoning model.
- Separate TTS and video: Cascade already covers controlled TTS; video does not
  help the current reservation-call flow.
