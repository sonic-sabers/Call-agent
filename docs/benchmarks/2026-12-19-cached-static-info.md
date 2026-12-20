# Cached static property information — 19 December 2026

The voice prompt now includes immutable catalog facts for all three properties,
computed once per process. Basic area, amenity, timing and policy answers no
longer require separate get_info model rounds. The voice get_info schema is
limited to directions cards; its original registry schema remains intact.
Availability, prices, offers, holds, payment and booking state remain live.
Catalog changes require a worker restart, matching the catalog loading lifecycle.

Two independent LiveKit replay checks asked “What is around each of your hotels?”
using the same synthetic PCM clip. Both used one model call and zero domain tools.
First call: 4.619 s speech-end to received audio (new prompt cache creation).
Second call: 2.901 s (warm prefix). Audio preceded final text receipt by 166 ms
and 669 ms respectively. These are two observations, not latency guarantees or
a controlled comparison against the earlier ambiguous user utterance. The earlier
user trace used three serial get_info calls and a fourth model call for speech.

63 Python tests pass, including cache boundaries, preservation of live quote
schemas, and retaining directions support without mutating registry schemas.
Full receiver timing and provider events: [JSON](2026-12-19-cached-static-info.json).
