# Housr voice agent: detailed implementation

## 1. Architecture (how a call works)

```
Browser (web/housr-live.js)  --WebRTC audio-->  OpenAI GPT-Live (gpt-live-1.2, voice "aabha")
        |                                            |  delegates reasoning/tools to
        | HTTP (SDP, events, tool results, debug)    v
        v                                      Backend model (gpt-6-luna, Responses API)
FastAPI (app/housr/api.py)                           |  tools: web_search, save_requirements,
   /realtime/{id}/connect  -> POST /v1/live/sessions |         record_opt_out, record_escalation
   /requirements /opt-out /escalation /events /debug |
   Doc store (SQLite, or Postgres via DATABASE_URL) <-- tool calls come back through the browser
```

- **No LiveKit** on this path. The browser creates a WebRTC offer; the server forwards it to OpenAI with the session config (key stays server-side) and returns the answer SDP.
- **Two models.** The voice model (GPT-Live) talks and handles turn-taking. Anything needing facts or tools is delegated to the backend model, which holds the approved knowledge base, the property directory and distances.
- **Tool round trip.** The backend emits a function call; the browser POSTs it to FastAPI (validated, saved), then returns `function_call_output` and `response.create` so the voice model speaks the result.

## 2. Where each behaviour lives

| Behaviour | File | Notes |
|---|---|---|
| Session config (model, voice, eagerness, idle timeout, tools) | `app/housr/live.py` `session_config()` | `idle_timeout_s` is 45 so silence follow-ups are not cut off by a pause |
| Voice persona, pace, tone, delegation rules | `app/housr/live.py` `VOICE_INSTRUCTIONS` | short on purpose (latency) |
| Backend prompt: KB, directory, distances, flows, sales style | `app/housr/realtime.py` `INSTRUCTIONS` | built from `data/` files |
| Greeting | `app/housr/realtime.py` `GREETING` | spoken exactly as written |
| Connect call (shared client, timeouts, one retry) | `app/housr/api.py` `_create_live_session` | |
| Silence follow-ups 10/20/30s, hang-up | `web/housr-live.js` `tickSilence()` | audio level of the remote stream + transcript events |
| Per-listing distances | `scripts/build_hubs.py` -> `data/hubs.json`; `data/nearby.json` | straight-line km, approximate |
| Escalation capture (name, email, issue) | `api.py` `/escalation`, tool `record_escalation` | saved on the call record |
| Debug trace | `api.py` `/debug` -> `live_event` log lines | for stuck-call diagnosis |

## 2b. Tools (real, server-executed)

| Tool | What it does | Where |
|---|---|---|
| `save_requirements` | validate and save city, area, room type, budget, move-in, preferences | `/requirements` |
| `record_opt_out` | no-further-contact | `/opt-out` |
| `record_escalation` | save name, email, issue for a human follow-up | `/escalation` |
| `search_listings` | listings by city/area/room type/product; if none, where that type IS offered | `app/housr/live_tools.py`, `/tools/search_listings` |
| `get_distances` | km from a listing or area to airport, main stations, metro, landmarks | `/tools/get_distances` |
| `record_short_stay` | save city, dates, guests; returns the 9711971157 / housrstays.com handoff | `/tools/record_short_stay` |
| `record_complaint` | log refund or maintenance issue; returns the approved next step | `/tools/record_complaint` |
| `web_search` | general info only (OpenAI-hosted) | built in |

The model calls a tool, the browser forwards it to `/housr/realtime/{id}/tools/{name}`, the server runs it and returns JSON, and the browser hands it back as `function_call_output`. Distances moved out of the prompt into `get_distances`, which cut the backend prompt by about 3,000 words.

## 3. The persuasion layer (this change)

Goal: sell like a confident, honest consultative closer without breaking the approved-knowledge rules.

Rules added to the backend prompt (`SALES STYLE` -> `PERSUASION`) and mirrored briefly in the voice prompt:

1. **Paint the picture.** One line about their day there, using approved facts and the distance data ("office से 15 मिनट, meals ready, laundry doorstep पर").
2. **Stack 2-3 benefits that match their stated need.** Budget-conscious: Wi-Fi, housekeeping, meals included. Couples or pets: Homes. Busy professionals: managed, hassle-free living.
3. **Reduce risk.** For hesitant callers, offer a trial stay (25% off, no long commitment) before a long-term decision.
4. **Handle objections: acknowledge, then reframe with an approved fact.** On price, the team shares exact pricing; highlight what is included. Never argue, and never hide the token, notice or lock-in rules when asked.
5. **Gentle momentum, never false scarcity.** "अगर आप चाहें तो team से tour और pricing confirm करवा देती हूँ, ताकि आपकी date पर plan सेट रहे." No "rooms are filling up", no fake deadlines, no promised price, slot or call-back time.
6. **End each turn on a small yes.** A choice question or the next step.

Hard limits (unchanged, they override persuasion): approved KB wins; never quote rent; never promise availability, bookings or times; do not volunteer opposite-gender overnight stays; honest identity answer if asked sincerely.

### Example turn
Caller: "बजट बीस हज़ार है, Hyderabad में sharing चाहिए"
Aabha: "बढ़िया, बीस हज़ार में sharing आराम से बन जाती है. Gachibowli या Kondapur में रहने से HITEC City करीब दस-बारह km के अंदर रहता है, और meals, Wi-Fi, housekeeping सब साथ आता है. आप office के पास चाहेंगे या metro के पास?"

## 4. How it was built, in order

1. Compared the pasted GPT-Live snippet with the repo (same core config).
2. Cut the voice prompt for speed; made backend reasoning effort configurable (`HOUSR_LIVE_BACKEND_EFFORT`, default `low`); shrank the directory by ~69% by grouping it.
3. Removed filler and per-turn readbacks; positive, professional, local-friend phrasing; faster pace (prompt-based).
4. Fixed reliability: weak-ref locks, shared HTTP client with short timeouts and one retry, env-driven text-brain model.
5. Added the browser silence follow-ups; the live trace showed the session was pausing after 5s idle, so `idle_timeout_s` went to 45.
6. Seeded hub distances for all 54 listings and put them in the backend prompt.
7. Added the spec flows (qualification order, short stay, trial stays, refund script, maintenance, out of scope) with the KB winning every conflict.
8. Added `record_escalation` so name, email and issue are actually saved.
9. Added this persuasion layer.

## 5. Testing

- 237+ Python tests (`.venv/bin/python -m pytest tests`) and the JS tests (`node --test tests/`) cover config, tool routing, the connect retry, escalation validation, hub coverage and the silence timer.
- Prompt wording cannot be unit-tested: judge pace, tone, persuasion and phrasing on real calls. `/tmp/housr-8001.log` has `live_event` and `silence_followup` lines when the server is run with its output saved.

## 6. Known limits and next steps

- Pace and tone are requests to the model, not exact settings.
- Distances are straight-line and approximate; hub coordinates were entered by hand: spot-check them.
- The backend prompt is large (~6,000 words), which can add latency; trimming landmarks is the first lever.
- Escalation records are saved but nothing alerts the team yet (email or Slack alert, leads-page column).
- Silence follow-ups exist only in the browser call, not the LiveKit worker.
- Persuasion quality needs review against real call recordings from the best salesperson.
