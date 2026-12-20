# Fast voice checks — 19 December 2026

Final worker keeps Scribe v3 Live, Zara and the existing Claude brain. Raw committed
transcripts remain authoritative. The pinned LiveKit 1.6 adapter now enables
Scribe turn_prediction with end_of_turn_threshold=0.75, eager threshold=0.5 and
an 800 ms silence fallback. Local endpoint settings remain 600 ms minimum and
1.1 s uncertain-turn ceiling. No keyterms, transcript hints or rewrites added.

Early provider end-of-turn signals start a bounded model-only draft. Resumed speech
cancels it. Only an exact match of final user input, entire message history and tool
schemas can claim it, within five seconds. Drafting does not change conversation
history, dispatch tools or publish speech. Existing final-input domain gates and
sentence output guards still run. Drafts time out and cancel on session cleanup.

Standalone identity and capability questions have fixed truthful answers and Zara
PCM prepared before calls. Combined booking requests do not match these routes.
Only an exact complete reply uses cached audio; additional text preserves normal
streaming. Normal LiveKit audio output retains interruption handling. LiveKit's
duplicate markdown/emoji filters re-chunked text before tts_node and initially
prevented cache matching; they are disabled because the orchestrator already
sanitizes speech before yielding it. Final cache checks show no remote TTS metrics.

| Final-settings synthetic input | Trials | Speech end → first received audio |
| --- | ---: | ---: |
| What can you help me with? | 2 | 1.032 s and 1.118 s; median 1.075 s |
| I would like to stay in [400 ms pause] Agartala | 1 | 1.866 s |
| What is around each of your hotels? (dynamic model answer) | 1 | 2.401 s |

The paused input finalized as ONE raw transcript including Agartala. The dynamic
area answer arrived 1.538 s before the final text event. The one-second target is
measured for the cached capability answer only, not demonstrated for arbitrary
booking or factual requests. Final capability transcription delay was 668/882 ms,
followed by 370/238 ms from text release to received audible audio. These small
synthetic samples exclude physical microphone and device speaker buffering and do
not establish population latency or microphone accuracy. Cold startup is still
slow: one final-settings greeting took 9.514 s; subsequent greetings 2.531/4.554/
2.127 s. Cached reply latency does not solve call startup.

Validation: 70 Python tests, two recorder tests, real LiveKit audio receiver checks.
Tests cover exact-only matching, context changes, resumed-turn cancellation,
unchanged final transcripts, cached audio integrity and preserving extra text.
Three exploratory alternate-model requests did not justify replacing Claude; no
alternate model is enabled. [Full measurements](2026-12-19-fast-voice.json).

Reference: [ElevenLabs semantic and early turn events](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies).
