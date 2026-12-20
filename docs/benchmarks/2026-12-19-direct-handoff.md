# Direct human handoff — 19 December 2026

The user trace at 18:02:44 used two Claude calls totaling 3.498 s, while the
escalate_human tool took 6 ms. First validated speech was released 3.362 s after
brain entry; first generated audio appeared another 298 ms later.

Explicit whole-utterance human requests now take a direct path after the final
raw transcript. The normal FSM/money gate and registry dispatch still run. The
acknowledgement is emitted only after a successful result, using cached Zara audio:
“I’ve sent your request and conversation details to our duty manager.” Failures
get a conservative unconfirmed message; no claim of immediate connection, human
availability or response time. Negated, third-party and combined requests keep
the normal model path. Cancellation backfills the tool-result history.

A clean synthetic “Can you connect me with someone?” check measured 1.183 s from
last audible input sample to first received audio: final transcript in 995 ms,
then 185 ms from guarded text to received audio. Zero model calls. This is one
observation, not a guarantee for all intents or all networks/microphones.

Two filler-heavy replays received audio at 1.482 and 1.157 s. Scribe split off
“Okay.” into its own earlier segment and the older benchmark retained the text
of that cancelled model draft. Those text-to-audio metrics do not describe the
handoff; logs confirm the later cached handoff path. The benchmark now records
all assistant final events and keeps the latest response instead of a stale draft.

All three rooms produced exactly one queued handoff. Only the three synthetic
records created by these checks were deleted afterward; all pre-existing manager
queue records were preserved. 83 Python tests pass, including direct success/
failure ordering, no model calls, and negative/combined intent routing.
[Measurements](2026-12-19-direct-handoff.json).
