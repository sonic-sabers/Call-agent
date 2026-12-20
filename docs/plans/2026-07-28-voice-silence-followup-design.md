# Voice Silence Follow-up Design

## Behavior

- Time silence from when the agent finishes speaking (or the caller last spoke).
- At 10 seconds of caller silence, check the caller is still there and gently repeat the pending question.
- At 20 seconds, say the agent is still here and the caller can answer when ready, in different words.
- At 30 seconds, say one short goodbye and disconnect.
- Any caller speech resets the sequence.
- Do not count time while the agent is speaking or a backend tool call (save/opt-out) is running.
- Follow-ups are generated in the caller's language and must not invent facts.

## Scope

Implemented in the browser GPT-Live client (`web/housr-live.js`). The LiveKit voice worker
does not yet implement follow-ups. WhatsApp and text conversations are unchanged.
