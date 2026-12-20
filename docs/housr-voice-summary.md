# Housr voice agent: what we built, what it supports, how it works

## What it supports
- **Live phone-style calls in the browser** over GPT-Live (WebRTC), voice "Aabha". No LiveKit needed for this path.
- **Greeting:** "Hi, Housr को call करने के लिए thank you! आप कौन सी city देख रहे हैं?" (fixed line; `GREETING` in `app/housr/realtime.py`).
- **Languages:** English, Hindi and Hinglish; follows the caller's language and does not flip on a short English "ok".
- **Lead qualification:** city, locality, room type, monthly budget, move-in timing, optional preferences. Saved silently through `save_requirements`; opt-out through `record_opt_out`.
- **Cities:** Bangalore, Gurugram, Hyderabad, Pune, Vizag (54 listings). Other cities (Delhi, Goa, Agartala...) get a positive pivot to the nearest covered city (Gurugram for Delhi/Noida).
- **Approved knowledge only:** Housr knowledge base v1 (pricing rules, meals, pets, deposit, lock-in, short stay). Never quotes rent; routes pricing to the team.
- **Distances:** every listing has straight-line km to its city's airport, major railway stations, metro and key landmarks (see below).
- **Silence follow-ups:** 10s check-in, 20s second nudge, 30s goodbye and hang-up; resets when the caller speaks.
- **Sales style:** consultative, positive, no hedges, choice questions, steers to team-confirmed pricing, availability and tour.

## What we changed (in order)
1. Compared the pasted GPT-Live session snippet with the repo; same core config.
2. Trimmed the voice prompt (~650 -> ~280 words) for speed; made backend reasoning effort configurable (`HOUSR_LIVE_BACKEND_EFFORT`, default `low`).
3. Shrank the property directory in the backend prompt by ~69% (grouped by city/product/area).
4. Removed spoken filler ("let me check...") and repeated readbacks ("नोट कर लिया"); answer first, save silently.
5. Faster speaking pace; positive/professional tone; local-friend phrasing (no "listed", "options हैं").
6. Greeting rewritten (no "AI assistant"); the AI-identity answer is kept if a caller sincerely asks.
7. Browser silence follow-ups (`web/housr-live.js`) at 10/20/30s.
8. Reliability: lock leak fixed (weak refs), shared HTTP client with short timeouts and one retry, env-driven text-brain model/effort, debug trace endpoint (`/housr/realtime/{id}/debug`).
9. Distance data seeded for all listings (this change).

## How the distance data is built
- `app/housr/data/properties.json`: listing coordinates (from housr.in public listings).
- `app/housr/data/nearby.json`: nearest airport, metro, railway and landmarks per listing (OpenStreetMap, straight-line; built by `scripts/build_housr_nearby.py`).
- `app/housr/data/hubs.json`: **new**. `scripts/build_hubs.py` computes great-circle km from each listing to each city's major hubs (airport, main stations, key places). Edit `HUBS` in the script and re-run to add stations or attractions.
- `realtime.nearby_block()` writes one compact line per listing into the backend prompt; rules tell the model to quote "करीब X km", say road distance is a bit more, compare nearest-first (max four), and never say a distance is unavailable.

## Known limits
- Distances are straight-line, not road or travel time. Road is typically 20-40% longer.
- Hub coordinates are approximate public landmark locations, entered by hand; please spot-check them.
- The backend prompt is now ~6,000 words (distances add ~18k characters), which may add some latency. If calls feel slower, drop landmarks from `nearby_block()`.
- Silence follow-ups exist only in the browser call, not the LiveKit worker.
- Everything was tested with unit tests only; no recorded live-call verification yet.
