# Contextual Voice Updates Design

## Behavior

- If processing takes longer than two seconds, speak one short contextual update describing what is being checked.
- Every booking reply briefly acknowledges the caller's latest detail.
- Include one grounded useful detail when available, then ask exactly one next question.
- A city selection should name the mapped property before asking for dates.
- Remove ASCII, en, and em dash characters before transcript and speech output.
- Keep the existing seven second silence prompts and background delegation behavior.

## Scope

Apply this to cascade voice only. Keep WhatsApp and text behavior unchanged.
