# Compact voice prompt and endpoint trial — 19 December 2026

Final running settings retain Scribe v3 Live and Zara. Voice instructions shrink
from 19,336 to 12,228 characters (37%); WhatsApp examples, repeated sales coaching
and conflicting channel delivery rules are replaced with compact domain rules.
Static catalog context, payment/confirmation rules, privacy rules, escalation,
pricing tools and dispatch/output gates remain. Greeting, smalltalk and
confirm_close tools only returned wording hints with no side effects; voice now
speaks directly instead of spending a separate model round on them. Stage-based
domain tool offering remains unchanged, including live prices and availability.

A proposed Scribe silence threshold of 300 ms and local endpoint minimum of
450 ms did not establish a latency improvement. An input containing a deliberate
400 ms pause finalized as “I would like to stay in...” and “Agartala.” separately,
with an unnecessary intermediate city-choice reply generated. Those endpoint
changes were rejected. Final values remain 400 ms Scribe, 600 ms local minimum,
and 1.1 s uncertain-turn ceiling. No claim that endpointing latency improved.

Final-settings checks replayed the same synthetic “What can you help me with?”
clip as previous checks. Each used one model call and zero domain tools. Actual
speech-end to first received audible frame: 3.008 s and 3.681 s (median 3.344 s).
Final transcript delays were 1.123 s and 1.528 s; first validated sentence to
received audio was 0.480 s and 0.787 s. The earlier short-sentence check used two
model calls and measured 3.642 s in one trial. Small, unmatched sample sets and
provider/network variation do not establish a reliable percentage gain. Sub-two-
second end-to-end latency is not demonstrated. Cold greeting still took 5.556 s;
second greeting 2.213 s. Startup latency remains unresolved.

64 Python tests pass; two recorder tests pass. Additional assertions verify the
compact prompt keeps booking/payment/escalation rules and that only the three
wording-only helpers disappear while complaint, special_request, escalation,
quote schemas and directions support remain intact.

[Full measurements](2026-12-19-compact-voice.json).
Endpoint guidance: [ElevenLabs commit strategies](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies)
and [LiveKit turn tuning](https://docs.livekit.io/agents/logic/turns/tuning/).
