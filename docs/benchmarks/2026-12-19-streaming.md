# Sentence streaming check — 19 December 2026

Scribe v3 Live and Zara (Eleven Flash v2.5) remain active. Final speech uses
incremental tool input on an exclusive speech tool. Domain tools finish before
speech selection; sentence-level guardrails run before each release. The
ElevenLabs connection warms during the greeting and approved sentences flush
immediately through the tokenizer and pronunciation adapter. The console updates
one assistant bubble as text arrives.

| Synthetic request | Trials | Speech end → first received audio |
| --- | ---: | ---: |
| Who’s this? | 3 | Median 1.623 s, range 1.590–1.838 s |
| What can you help me with? — first check | 1 | 4.768 s |
| Same general question, with short-sentence instruction | 1 | 3.642 s |

The prior fixed identity response measured 1.98 s median over three trials.
These are small samples with provider/network variation; they do not establish
a general improvement percentage or microphone transcription accuracy.

The last general reply released its first validated sentence 161 ms before its
final text event. Audio reached the receiver 431 ms after first text release,
271 ms after final text receipt. Sentence streaming is working, but that short
reply finished generating before audio arrived. It does not prove overlapping
received audio and ongoing generation for every response. The general response
still took several seconds; model/tool rounds and endpointing remain substantial.
Greetings in these checks started 2.95–3.88 s after connection.

Measurements use the existing real-time PCM replay / LiveKit receiver method in
[the baseline report](2026-12-19-voice-latency.md), with unchanged synthetic clips.
Full event timings and provider metrics are in [the JSON](2026-12-19-streaming.json).
Validation: 61 Python tests, two recorder tests, browser assistant-bubble streaming
and interruption checks, and real received audio for all five calls.
