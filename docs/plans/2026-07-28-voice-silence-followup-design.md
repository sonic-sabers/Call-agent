# Voice Silence Follow-up Design

## Behavior

- After the agent finishes speaking, wait seven seconds for caller activity.
- After seven silent seconds, ask: "Are you still there?"
- After another seven silent seconds, ask: "I haven't heard from you. Should I keep the call open?"
- After a final seven silent seconds, politely end and disconnect the call.
- Any caller speech resets the sequence.
- Do not count time while background research is active.
- Do not repeat beyond the two follow-up prompts.

## Scope

Implement this only in the voice worker. Keep WhatsApp and text conversations unchanged.
