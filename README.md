# Mehman Reservation Agent (prototype)

A WhatsApp-style chatbot that **books, not chats** — it completes reservations
and upsells end to end. Runs on the OpenAI API with function calling, uses dummy
data (no real PMS, channel manager, or payment gateway), and demonstrates the
full booking lifecycle.

This is a **demo, not production**. Every external system (PMS, channel manager,
payment gateway) is mocked behind a clean interface so real adapters can drop in
later without touching the agent.

## Six laws (non-negotiable)

1. **Deterministic pricing.** The LLM never invents a price; all money comes from
   the pure-Python pricing engine (`app/domain/pricing.py`).
2. **Money and inventory never silently out of sync.** The hold → charge →
   booking-write path is idempotent; on partial failure it queues a retry and
   tells the guest the truth.
3. **One upgrade nudge maximum** per booking; after a decline, affirm and move on.
4. **Value-first negotiation.** Prefer perks over discounts; any discount respects
   a floor price and a ceiling.
5. **Never confirm a booking without a successful payment / authorised deposit.**
6. **Reuse the existing `Tool` + `ToolRegistry` convention** (see `app/registry.py`).

## Run it

```bash
cd mehman-agent
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# Add your key:  OPENAI_API_KEY=sk-...   (model defaults to gpt-4o)

uvicorn app.main:app --reload
```

Then open <http://localhost:8000>.

The app boots and the UI loads **even without an OpenAI key**. Until you add one,
any chat attempt returns a clear "add your OpenAI key to .env" message rather than
a stack trace. Health check: <http://localhost:8000/health>.

- **Guest chat:** <http://localhost:8000> — open ⚙ for the demo control panel
  (force payment success/failure/abandon, force a PMS-write failure, simulate the
  last room being taken) and the list of seeded demo guests.
- **Duty-manager console:** <http://localhost:8000/manager> — live queue of
  escalations with full context (open it in a second tab).

## Demo scripts (no key needed)

The voice worker supports mixed English/Hindi recognition with Scribe v3 Live
(`STT_MULTILINGUAL=true`, `STT_LANGUAGE=en`, `STT_SECONDARY_LANGUAGES=hi`).
Replies follow the caller's English, Hindi or Hinglish. Raw STT remains unchanged;
number words and digits are interpreted into booking fields, with ambiguous
values confirmed. Phones are spoken digit by digit, while currency is spoken
as rupees and paise. Realtime STT does not support the batch-only
`numbers_format` option. Krisp voice isolation remains enabled before STT.

Demo nightly availability and rates cover all 10 room types through **28 February
2027** (including that night, for checkout on 1 March). New dates follow the
existing weekday/weekend rate and inventory patterns; existing records are
preserved. To extend the horizon again, run:

```bash
PYTHONPATH=. python scripts/extend_demo_availability.py --through 2027-02-28
```

Restart the API and voice worker afterward: the catalog loads into memory at
startup. These are synthetic demo prices and inventory.

```bash
PYTHONPATH=. python scripts/smoke_tools.py    # list registry, invoke every tool
PYTHONPATH=. python scripts/saga_demo.py      # hold/pay/write saga + failure paths
PYTHONPATH=. python scripts/agent_loop_check.py  # tool-calling loop (stubbed LLM)
PYTHONPATH=. python scripts/handoff_check.py  # escalation -> manager queue
```

## Layout

```
app/
  main.py          FastAPI app: /health, static serving, (later) /chat
  config.py        env config (OPENAI_API_KEY, OPENAI_MODEL, PAYMENT_OUTCOME)
  registry.py      Tool dataclass + ToolRegistry (reuses the Mehman convention)
  agent.py         OpenAI tool-calling loop            (Phase 6)
  system_prompt.py Mehman persona + the six laws        (Phase 6)
  tools/           one module per intent group          (Phase 4)
  domain/          models, state machine, pricing, store (Phases 1–3)
  data/            dummy JSON catalog                    (Phase 1)
web/               WhatsApp-style chat UI                (Phase 7)
tests/             pricing, state, and scenario tests
```

## Persistence (Supabase)

Bookings are stored in **Postgres/Supabase** when `DATABASE_URL` is set, so they
survive restarts and redeploys; otherwise the app uses a local SQLite file
(fine for dev/tests). The active backend shows at `/health` (`"persistence"`).

Set it up:

1. Create a project at <https://supabase.com>.
2. **Project Settings → Database → Connection string → URI**, copy it and add
   your DB password. It looks like:
   `postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require`
3. Put it in `.env` locally as `DATABASE_URL=...`, and in Render as an
   environment variable. The `bookings` table is created automatically on boot.

Conversation state and the duty-manager queue remain in memory (transient by
design); only bookings — with their upsells and payment state — are persisted.

## Tests

```bash
python -m pytest        # 33 tests: pricing, state machine, negotiation, scenarios
```

- `test_pricing.py` — deterministic pricing to the rupee (Law 1)
- `test_state.py` — legal/illegal booking transitions + payment shapes
- `test_negotiate.py` — value-first, floor/ceiling, one-upgrade-nudge (Laws 3, 4)
- `test_scenarios.py` — golden paths: honeymoon booking (A), AC-complaint
  handoff (B), payment-ok/PMS-fail consistency (C)
