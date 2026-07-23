# Mehman Voice — speech-to-speech reservation agent

A browser **voice product** built on the same Mehman reservation brain. A guest
speaks; the agent takes them from enquiry to a (simulated) confirmed booking —
with a **hard-gated control loop**, output guardrails, and a live 4-panel
operator console.

It reuses the existing domain unchanged (`app/domain`, `app/tools`, pricing,
lifecycle FSM, payment saga). Voice is a new front-end and a new safety layer
around the same tools — money still comes only from the deterministic engine.

## The hard gate

Every guest turn flows through three gates before anything is spoken:

```
 mic ─► Deepgram STT ─► ┌─────────────────────────────────────────┐ ─► ElevenLabs TTS ─► speaker
                        │  1. LLM proposes reply + tool calls       │
                        │  2. conversation FSM VETOES illegal calls │  (app/conversation_fsm.py)
                        │  3. guardrails VALIDATE the final text     │  (app/guardrails.py)
                        └─────────────────────────────────────────┘
                          Silero VAD decides turn boundaries
```

- **FSM veto** (`conversation_fsm.veto`) runs *before* dispatch. The money-critical
  rule lives here: you can never `take_payment` before a hold exists (Law 2/5).
  A vetoed call is never executed — the reason is fed back and the model re-plans.
- **Guardrails** (`guardrails.check`) run *before* TTS: the money guard (Law 1 —
  every rupee spoken must have come from a tool), the confirmation guard (Law 5 —
  never say "booked/confirmed" unless a payment actually succeeded, checked against
  live booking state), and a voice-length guard (spoken replies stay short).

The exact same brain (`app/orchestrator.py → run_turn`) drives both voice and the
text-sim, so the fallback demonstrates identical behaviour with no voice creds.

## Architecture

| Piece | Path | Role |
|-------|------|------|
| Hard-gate orchestrator | `app/orchestrator.py` | LLM ↔ FSM ↔ guardrails loop; mode-agnostic |
| Conversation FSM | `app/conversation_fsm.py` | phase + veto of illegal tool calls |
| Guardrails | `app/guardrails.py` | money / confirmation / voice-length gates |
| Voice adapters | `app/voice_config.py` | env-swappable STT/TTS/LLM/VAD builders |
| API service | `services/api/server.py` | LiveKit tokens, WS event bus, text-sim, controls, dashboard |
| Voice worker | `services/voice_agent/worker.py` | LiveKit agent; `llm_node` → orchestrator |
| Operator console | `web/voice.html` `/voice.css` `/voice.js` | 4 panels, mic client, text-sim |

Two processes + static web. The worker streams every step (transcript, tool call,
veto, guard, card, phase) to the API's `/ingest`, which fans out over `/ws` to the
console. Both channels share the booking store, so all panels stay consistent.

## Run it

**1. Install** (text-sim needs only the core; voice needs the plugins too):

```bash
cd ~/mehman-agent && uv venv && source .venv/bin/activate
uv pip install -r requirements.txt      # includes livekit-agents + plugins
cp .env.example .env                     # add OPENAI_API_KEY (+ voice keys for a real call)
```

**2. Start the API + console:**

```bash
uvicorn app.main:app --reload --port 8000
# open http://127.0.0.1:8000        → the WhatsApp-style text chat
# open http://127.0.0.1:8000/voice  → the voice operator console
```

(`services.api.server:app` is mounted at `/voice` inside `app.main`; you can
still run it standalone on its own port if you only want the voice product.)

**3. Text-sim (no voice creds needed):** type in the console's sim box. You'll see
the transcript, tool calls, FSM vetoes, guardrail hits, the booking lifecycle rail,
and revenue update live.

**4. Real voice call (needs the voice stack in `.env`):**

```bash
python services/voice_agent/worker.py dev     # in a second terminal
```

Click **Start voice call** in the console and speak. The worker auto-joins the
browser's room, runs the hard-gated brain, and speaks the vetted reply.

## Env-swappable stack

Defaults (from `.env.example`): Deepgram `nova-3`, ElevenLabs `eleven_turbo_v2_5`,
OpenAI (`OPENAI_MODEL`; use `gpt-5-mini` for voice latency), Silero VAD. Change any
of `STT_MODEL` / `TTS_MODEL` / `TTS_VOICE_ID` / `VAD_PROVIDER` / `OPENAI_MODEL` in
`.env` — no code change.

## Operator console panels

1. **Live Conversation** — streamed transcript (🔊 marks spoken turns) + phase badge.
2. **Hard Gate & Events** — tool calls, FSM vetoes, guardrail rejections, UI cards.
3. **Booking Lifecycle** — the state rail (greeting → … → confirmed) + active booking.
4. **Operator Controls & Revenue** — force payment success/failure/abandon, PMS-write
   failure, concurrent last-room; live confirmed count, collected, upsell revenue, attach rate.
