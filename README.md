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

## Housr voice and lead scoring

Housr runs alongside Polo, with separate knowledge, sessions and lead storage:

- `/housr`: browser call, live requirements and optional text test.
- `/housr?mode=realtime`: OpenAI realtime understanding with Indian speech and the same local leads.
- `/housr/leads`: saved call transcripts, summaries, city/source filters and scores.
- The existing voice worker routes `housr-` rooms to the Housr qualification flow.
  Polo rooms continue using the reservation flow.

Use the normal API and worker commands above. When running the API on a different
port, set `API_INGEST_URL` on the worker to that API's `/voice/ingest` endpoint.
The Housr worker derives its `/housr/turn` endpoint from the same origin.
Restart both processes after updating code. For example, with the API on 8001:

```bash
.venv/bin/python -m uvicorn app.main:app --port 8001
API_INGEST_URL=http://127.0.0.1:8001/voice/ingest .venv/bin/python services/voice_agent/worker.py dev
```

The browser realtime trial at `/housr?mode=realtime` uses direct WebRTC to
OpenAI GPT-Live: `HOUSR_LIVE_MODEL=gpt-live-1.2`, `HOUSR_LIVE_VOICE=aabha`,
and Responses delegation to `HOUSR_LIVE_BACKEND_MODEL=gpt-6-luna` with medium
reasoning and sequential tools. Speech eagerness is medium, wake VAD is 0.5,
and idle standby starts after five seconds. This mode needs only `OPENAI_API_KEY`
and API access to these models; it does not need the voice worker.

The browser posts its SDP offer to `/housr/realtime/{session_id}/connect`;
the server calls `/v1/live/sessions` and returns the answer without exposing the key.
The data channel saves actual spoken transcripts and executes delegated
`save_requirements` and `record_opt_out` calls through the existing validated APIs.
Web search is available for general questions; approved Housr facts remain authoritative.
End call sends `session.close` and drains events until `session.closed`, with a
15-second finalization timeout. Transcript timestamps indicate model speech,
not confirmation that every word was heard. There is no CRM integration.

The original cascade and legacy LiveKit realtime worker retain their existing
ElevenLabs settings. The following scripts exercise that legacy worker, rather
than the new browser WebRTC path.

Native audio checks with synthesized fictional callers:

```bash
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --realtime --native-qa
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --realtime --multilingual
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_interrupt.py --realtime
```

These measure received voice audio through LiveKit, separately from the ambient
track. `--max-latency-ms 1000` enforces a subsecond target rather than assuming it.

Housr collects city, locality, accommodation type, monthly budget, move-in timing
and optional preferences. It skips known answers, saves partial calls, answers
approved support questions and leaves prices, availability, tours and booking
confirmation to Housr. Refunds and short stays use their own support flow.
There is no LeadSquared integration, WhatsApp migration, outbound campaign or
live telephone-forwarding configuration in this implementation.

The score measures requirement completeness: 20 points each for a supported city,
locality, room type, budget and move-in timing. Preferences carry no points.
A complete housing requirement scores 100; support enquiries and opt-outs score
zero. This is not a conversion prediction or an accommodation eligibility score.
Calls persist in the separate `housr_calls` document table using the existing
SQLite/Postgres storage adapter. Browser callers are identified by call session;
no phone number or contact details are invented or requested after qualification.

The two provided virtual lines are retained as call context:
`011-411-33967` (9090908778) and `011-411-68582` (9090898975).
The website/Google Ads mapping has not been supplied, so it remains **Unknown**.
The browser test can explicitly label a source; it does not configure forwarding.
Real inbound telephony and caller-number delivery require a separate provider setup.

Approved knowledge, exact qualification wording and descriptive property data were
copied from Comp-mehman's Housr tenant into `app/housr/data/`. They work without
that checkout. Property rates and inventory are never used. The supplied Global
Knowledge Base v1 takes precedence over conflicting older support wording.

Validation: `python -m pytest tests/test_housr.py -q` covers partial and complete
qualification, support routing, opt-out, persistence, filters and session validation.

For speech, the approved English questions have concise spoken equivalents and
Hindi/Hinglish equivalents. Exact routine answers (for example `35k`, `This month`
and `No preference`) bypass the model when they answer the pending question.
Ambiguous amounts still require clarification. Hindi currency is rendered as
explicit words before TTS, while phone numbers are spoken digit by digit. Raw
transcripts and saved requirement values are retained separately from pronunciation.

The repeatable synthetic caller check exercises real LiveKit audio, STT, the
Housr API, TTS, number capture and durable qualification:

```bash
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_voice.py --language en
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_voice.py --language hi
```

It creates sample calls labelled `Browser test`. It uses the configured speech
providers and their normal API usage, without opening the system microphone.

Housr uses OpenAI `gpt-transcribe` over a realtime connection with Hindi/English
language hints and provider endpointing. One prewarmed local Silero detector in
AgentSession drives native interruption and false-alarm recovery; the STT plugin
does not run a second local detector. Caller speech interrupts playback
through LiveKit. It requires
`OPENAI_API_KEY` for transcription and Housr interpretation, plus LiveKit and
ElevenLabs credentials. Housr uses GPT-6 Luna for the bounded interpretation step;
Polo retains its existing Claude setup. It keeps one
active interpretation request per call, without Housr-specific STT filters
or a second answer-generation pass. Call setup warms only the shared static
prompt prefix in the background, at most once every four minutes, without
caller data. Empty optional model fields are omitted to shorten generation. Separate turn IDs keep
new caller captions from appending to the previous answer.

Basic safeguards prevent invented pricing, availability, bookings and transfers.
Unclear details are confirmed before saving; acknowledgements do not choose a
room type. Voice support answers are limited to three short sentences.
Complete guard-checked answer sentences start playing while the remaining model
output finishes; the final follow-up is appended without repeating spoken text.
Caption turns advance when a reply begins, while uncommitted requirements remain
buffered through interruptions. Audio-prefix validation still applies per sentence.
This removes an avoidable wait, but does not establish sub-second reply latency.
To enforce that target against received voice audio (excluding ambience), run:

```bash
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --playback --max-latency-ms 1000
```

Real audio checks (using the configured providers):

```bash
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --identity
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --multilingual
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_interrupt.py
node --test tests/housr_captions.test.cjs
```

Housr caches only exact approved replies in a bounded PCM cache shared across
worker processes (64 disk entries, 16 in memory, 24-hour expiry). Voice, model,
speed, language mode and delivery settings are part of the cache key. A cold
reply streams normally and fills the cache only after generation completes;
interruption, failure, private details and arbitrary model answers cannot fill it.
Cache failures fall back to normal TTS. Provider prompt-cache read token
counts and audio hit/miss/bypass are logged without caller text. Lead writes and
caller-specific reasoning always run against the current call state.

The cache also fingerprints the knowledge files and rendered pronunciation, uses
thread-safe memory access, and coordinates cold fills across worker processes.
Fill waits are bounded and cancellable; disconnects release the fill and partial
audio is never published. Before accepting calls, workers preload a small approved
English/Hindi hot set (up to 25 seconds on a cold boot). Existing disk hits avoid
provider generation. Per-worker logs report memory/disk hits, misses and fills.

Exact cooking/meals and pet-policy questions use approved FAQ answers without a
model request. Additional requirements or personal preferences use interpretation.
The compact static prompt retains the full approved global knowledge; city and
named-property directory facts are selected locally for each request. Standalone
Yes/No/Sure fillers are not emitted as early model sentences, and the strict audio
latency check rejects a pass that starts with a standalone filler.

Housr uses OpenAI Fast processing with the same GPT-6 Luna model. Fast processing
has premium provider pricing. Set `HOUSR_LLM_SERVICE_TIER=default` to use standard
processing. `/housr/health` reports the configured tier and provider-reported token,
prompt-cache and actual-tier request counters for the current API process. Prompt
warmup generates a small valid result without caller data; it does not block tokens
or room connection. Polo's model configuration is unchanged.

Housr voice support answers can include one brief, relevant follow-up, such as
asking about a preferred area after describing Bangalore locations. Housing
qualification keeps its existing single next question. Follow-ups are checked
before speech and do not create lead details. Introductions include a gentle
invitation once; repeated identity questions still get a direct answer.

A quiet office ambience plays on a separate LiveKit background track at 0.12 gain,
with a short fade-in. The track stops on session close and job shutdown; failure
falls back to the normal call. Browser interruption ducking affects the voice
track, and voice timing checks exclude the continuous ambience track.
`PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --locations` verifies
the Hindi identity/city/locality conversation and receipt of non-silent ambience.

Property Q&A uses the approved global policies plus descriptive directory facts:
names, cities, localities, listed room layouts, and matched public addresses.
Named listings mentioned in recent caller turns supply context for follow-ups
such as "where is it?". Rates and live inventory are excluded. Simple city/locality
queries use directory answers without a model call; compound needs and comparisons
use interpretation, retaining explicitly supplied requirements and answering the
question before qualification resumes. Gurgaon and BLR normalize to Gurugram and
Bangalore. Delhi remains distinct; the agent offers Gurugram as an NCR alternative
and waits for agreement. Light humour is contextual and excluded from complaints,
distress and budget discussions; callers inviting banter get one brief aside.

Lead qualification remains the main goal. Contextual Q&A follow-ups can briefly
resolve a suitability conflict before qualification continues; they clear the old
pending field so a reply is not mistaken for the previous question's answer.
Known requirements are not asked again. Yes/no confirmations use the final
question, and a yes to a city question cannot silently select a room layout.

Housr uses request-scoped HTTP audio streaming for live speech, avoiding shared
WebSocket-context flushing. A small credible audio prefix is buffered before
playback; an empty or clearly truncated prefix retries once, without playing or
caching the broken prefix. Truncated cached clips are ignored. Real interruptions
use LiveKit's native pause/resume and false-interruption recovery. Browser speaker
activity ducks volume only and cannot permanently cancel speech.
`PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py --playback` checks the
reported English greeting/identity/Bangalore sequence, injects a false browser
interruption hint, and waits for complete audible replies instead of only first audio.
