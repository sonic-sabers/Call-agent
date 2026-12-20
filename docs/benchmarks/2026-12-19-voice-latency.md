# Voice latency benchmark — 19 December 2026

Scribe v3 Live is active for STT; Zara remains the ElevenLabs TTS voice.
Transcription uses verbatim mode, with no keyterms, previous-text prompting,
word replacement, or application transcript correction. Browser echo cancellation
remains enabled; extra suppression, automatic gain, and Krisp BVC are disabled.

## Received audio results

| Request / response path | Trials | Median | Range |
| --- | ---: | ---: | ---: |
| “Who's this?” — Scribe v3 Live + Claude + Zara | 3 | 3.36 s | 3.34–4.54 s |
| Same question — Scribe v3 Live + fixed guarded identity answer + Zara | 3 | 1.98 s | 1.90–1.98 s |
| “I would like to book a stay in Agartala” — Scribe v3 Live + existing city-selection path + Zara | 1 | 2.95 s | Single observation |

All seven trials produced reply audio. The six identity transcripts were
“Who's this?” and the city transcript was “I would like to book a stay in Agartala.”
These are synthetic clips, not recordings of the user's microphone. They do not
establish accuracy for the user's accent, microphone, room, or background noise.

The identity optimization applies only to complete, standalone identity questions.
Combined requests continue through the existing booking/response logic. It does
not make all conversational or booking requests respond in two seconds.

## Timing components

Approximate component medians for the identity samples:

| Component | LLM response path | Fixed identity response path |
| --- | ---: | ---: |
| Last audible input sample → final transcript received | 1.18 s | 1.13 s |
| Final transcript receipt → guarded text ready | 1.30 s | Approximately zero |
| Text ready → first received audible reply frame | 0.89 s | 0.86 s |

Component medians need not sum exactly to the end-to-end median. Transcript
timing includes the local event bus; audio timing is measured at the RTC receiver.
ElevenLabs' provider TTFB excludes connection setup, buffering, and transport, so
it must not be substituted for the measured text-to-received-audio interval.

The user's earlier Deepgram call (“who's this”, room `cs-voice-2wdw92`) logged
1.724 s of STT delay, 3.535 s from brain entry to guarded reply text, and roughly
3.005 s from text-ready to the worker's first generated audio frame. This is a
historical diagnostic trace, not a controlled comparison using the same recording.

## Startup and display limitations

Warm greeting samples were about 1.4–2.0 s after room connection. The first
calls immediately following worker restarts took 4.96 s and 7.93 s. The one-second
greeting target is therefore not met consistently.

The UI previously paired events across rooms and labeled generated frames as
“spoken.” Voice events are now filtered by active room, pending timestamps are
cleared between calls, cached greetings are excluded from reply timestamp queues,
and frame timestamps are labeled “audio ready.” They are not device-speaker measurements.

## Method and reproduction

Sequential independent LiveKit rooms; mono signed 16-bit PCM at 48 kHz; 40 ms
input queue; wait until greeting completes before sending the request. The
measurement begins at the last input sample whose magnitude reaches 300/32768
and ends at the first received reply frame reaching that threshold. Trailing
silence in the input WAV is accounted for (208 ms for the identity clip, 269 ms
for the Agartala clip). This measures network and receive buffering, but excludes
the physical microphone and device speaker buffer. Small sample sizes are shown
explicitly; no percentile or population-accuracy claim is made.

```bash
PYTHONPATH=. .venv/bin/python scripts/benchmark_voice_latency.py \
  --wav /tmp/mehman-whos-this.wav --expected "who's this" --runs 3 \
  --output /tmp/voice-benchmark.json
```

Full measurements and provider metrics are in
[`2026-12-19-voice-latency.json`](2026-12-19-voice-latency.json).

The installed LiveKit 1.6 ElevenLabs transport recognizes only the older realtime
model name when deciding whether to stream. A small compatibility adapter retains
its streaming implementation and sends `scribe_v3_live` to the same WebSocket
endpoint. The account handshake and seven audio calls verified the adapter.

Sources: [ElevenLabs model guide](https://elevenlabs.io/docs/overview/models/),
[ElevenLabs latency methodology](https://elevenlabs.io/docs/eleven-api/concepts/latency-methodology).
