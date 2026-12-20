# Housr voice improvements — research and cache audit, 21 December 2026

Recommendation: keep the current guarded Housr conversation and lead flow, compare turn-aware multilingual transcription, and shorten the model's work before speech. Strengthen the existing approved-audio cache. Evaluate a native-audio alternative separately. No provider guarantees sub-second caller-heard replies for this application, and the measurements so far do not establish that result.

This is a research recommendation, not an implementation or deployment record. The runtime files were inspected; this review changes no voice providers or call settings. Previous synthetic-call measurements are in `2026-12-21-housr-latency.json`. Provider documentation describes capabilities, not performance measured on Housr callers.

**What is already present**

- ElevenLabs `eleven_flash_v2_5`, streamed PCM output, automatic English/Hindi voice language selection.
- Model reasoning effort set to `none`; sentence events pass through the existing guardrails before synthesis.
- Directory and common qualification fast paths that bypass model generation.
- Approved-audio memory/disk caching, and static model-prompt warmup during connection.
- Native interruption handling, buffered caller requirements and separate caption turns.
- Local property JSON loaded into memory. There are 54 directory listings; an external vector database is unnecessary for simple city/property filtering at this size.

The previously measured received-audio delay was 1.35–1.59 seconds for two identity turns, and up to 2.98 seconds in a five-turn playback scenario. These are small samples, not population percentiles. A streamed Q&A generated its first speech frame 194ms after the guarded sentence arrived, while transcription and model generation still dominated the overall wait. Direct native-audio WebSocket probes ranged from 984 to 1436ms across the tested samples, before LiveKit transport. They do not validate a production architecture or a particular model winner.

**1. Test multilingual, turn-aware STT first**

Deepgram Flux Multilingual supports Hindi and English, language hints and built-in turn detection. Its optional eager-end event lets an application draft a response early; a resumed-turn event cancels that draft if the caller continues. This is a better experiment than simply shortening every silence timeout, which risks cutting off hesitant callers. [LiveKit Deepgram integration](https://docs.livekit.io/agents/models/stt/deepgram/), [Deepgram eager end-of-turn](https://developers.deepgram.com/docs/flux/voice-agent-eager-eot).

Test confirmed-end mode first, then eager mode on the same recordings. Retain the existing local interruption detector while checking the interaction with provider turn detection. The worker's current STT node explicitly reorders OpenAI events; it cannot be assumed correct for Flux events. The LLM node currently reads committed caller text, rather than the preflight transcript, so changing the STT constructor alone will not deliver speculative-response savings.

Version and region matter. Flux v1.5 adds cross-turn context and stronger multilingual/keyterm handling. Its current migration documentation says versioned v1.5 models are available on the global endpoint, with regional rollout following. Compare a supported India endpoint/model combination against global v1.5. The installed LiveKit plugin also restricts language hints to the unversioned multilingual model name, so inspect compatibility before pinning a version. [Flux v1.5 migration](https://developers.deepgram.com/docs/flux/migrate-to-v1-5), [Deepgram regional endpoints](https://developers.deepgram.com/trust-security/your-data).

Sarvam Saaras v4 Realtime is a second candidate if Indian-language entity accuracy remains weak. It offers partial transcripts and code-mixed final output. Its current Realtime endpoint supersedes the legacy streaming endpoint for new integrations. Hindi support alone does not prove accuracy on this user's accent or budget/property names. [Sarvam Realtime reference](https://docs.sarvam.ai/api-reference/speech-to-text/transcribe/realtime/ws?explorer=true).

**2. Overlap preparation, while keeping confirmed state authoritative**

LiveKit already enables preemptive LLM generation by default; speculative TTS is a separate option. A genuine benefit requires suitable early transcripts. Context changes in `on_user_turn_completed` can discard a speculative result and start generation again. [LiveKit preemptive generation](https://docs.livekit.io/agents/multimodality/audio/).

For Housr, drafts should be read-only and cancellable. The current `/turn` flow persists caller text and updates lead state, so it should not be invoked blindly for every unstable partial. Prepare from a snapshot, then commit confirmed requirements once the turn is accepted. Preserve the latest correction and cancel stale speech. Field validation must still precede any spoken claim about what was saved; summary formatting and dashboard refresh can follow speech readiness. This does not require another conversational agent.

**3. Reduce prompt and structured-output work**

The inspected static prompt contains about 26,740 characters: instructions, approximately 9,111 knowledge-base characters, and the directory. It carries all cities on model requests, even when only one city or property is relevant.

Use a compact, stable rule/policy prefix and attach locally selected city/property facts. Preserve fallback retrieval for cross-city comparisons and references to previously mentioned properties. Keep the six lead fields and uncertainty handling, but avoid requiring irrelevant empty fields or repetitive metadata before a useful spoken answer. Benchmark the actual first substantive sentence, not only full JSON completion. OpenAI's guidance prioritizes measurement, shorter generation, fewer requests and suitable model selection; savings from prompt shortening must be measured rather than assumed. [OpenAI latency optimization](https://developers.openai.com/api/docs/guides/latency-optimization).

Keep the existing factual reasoning tests, especially pets versus meals, Homes versus Coliving, unsupported Delhi, unknown rent and ambiguous money. A model that answers faster but corrupts those cases is unsuitable. Fast service-tier processing is an optional paid experiment where the model/account supports it; verify the returned tier and compare matched prompts before drawing conclusions. [OpenAI Fast mode](https://developers.openai.com/api/docs/guides/fast-mode).

**4. Make caching deliberate**

| Layer | Inspected status | Recommended next step |
| --- | --- | --- |
| Approved speech audio | 16 memory entries, 64 disk entries, 24-hour TTL, bounded clip size | Prebuild a small approved English/Hindi hot set before calls |
| Audio identity | Exact approved text plus voice, model, speed and delivery settings | Include rendered pronunciation or a pronunciation-version fingerprint |
| Writes and failure handling | Atomic file replacement; incomplete or interrupted generation does not populate the cache | Test concurrent access and prevent duplicate generation on simultaneous misses |
| Model prompt | Stable prefix; one warmup at most every four minutes per API process | Measure cached tokens and cold/warm latency; warming is not proof of a hit |
| Property data | JSON is already loaded in memory | Build direct city/property indexes; invalidate derived answers on knowledge changes |
| Conversation and lead state | Current state is consulted for each turn | Keep caller-specific details and corrections authoritative on every request |

For reusable FAQ answers, use an approved intent plus confirmed city, stay type and language, with a knowledge version. Audio additionally depends on voice/model/settings and pronunciation. For example, pets in Homes and pets in Coliving require different answers even if the questions sound similar. An unrestricted semantic answer cache is a poor fit for that distinction. Current prices, availability, guessed requirements and personalized recommendations should not enter a shared answer cache.

Prompt caching reuses processing of matching prefixes; it does not store a correct ready-made reply. Keep static instructions and schemas stable, put changing caller context afterward, and observe cache usage. The reviewed OpenAI guide also notes that a cache key alone does not guarantee a hit. Do not add a routing key or retention setting without checking model/endpoint support. [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching).

At the stated 70–80 daily calls, the existing memory-plus-disk approach is a reasonable starting point. Add shared infrastructure only if multiple deployed machines need it. Never let cache warmup block call acceptance. Single-flight generation must release waiters on timeout/cancellation and cannot make other callers depend indefinitely on the first caller's connection. Cache failures should continue to fall back to live speech.

**5. Preserve voice reliability while reducing transport overhead**

Keep Flash as the baseline: it is already active. Inspect the TTS response's serving-region header and compare a stable warm worker deployment against laptop development. Model-generated clip speed, HTTP connection reuse, render settings and first-frame buffering need separate timings. The current truncation safeguard buffers a minimum amount of generated PCM before playback; measure its delay before changing it. Removing it would reopen the reported one-word cutoff risk.

ElevenLabs recommends streaming, suitable voices and geographic proximity. Its published rendering figures exclude application/network delay; available serving regions can be inspected through `x-region`. The documented India environment requires separate onboarding. Do not assume a nearby LiveKit media edge also means nearby worker or TTS compute. [ElevenLabs latency optimization](https://elevenlabs.io/docs/eleven-api/guides/how-to/best-practices/latency-optimization), [LiveKit agent deployment regions](https://docs.livekit.io/deploy/admin/regions/agent-deployment/).

**6. Evaluate natural conversation and actual useful latency together**

The existing playback test starts timing at the first sufficiently non-silent received frame. An isolated “Yes.” can satisfy that measurement before the actual answer begins. Report first audible response and first substantive answer separately; keep greeting timing separate as well. Measure p50/p95, cold and warm calls, cache hits/misses and overlapping calls. WebRTC and phone/SIP tests need separate results. [LiveKit audio simulations](https://docs.livekit.io/testing/simulations/).

Use a test set containing English, Hindi, mid-sentence Hinglish, hesitation, low-confidence audio, interruptions and corrections. Include fifteen/fifty, पंद्रह/पचास, budgets without units, spoken phone digits, HSR/CV Raman Nagar/Baner, “not Bangalore, Pune,” and pets plus included-meals conflicts. Grade exact fields and wrong confirmations, not just overall transcript word error rate. Include short acknowledgments during speech and genuine “stop” interruptions. Assess adaptive interruption handling against the current native VAD baseline, with special attention to short real answers at speech boundaries. [LiveKit adaptive interruptions](https://docs.livekit.io/agents/logic/turns/adaptive-interruption-handling/).

Native audio remains a separate comparison, especially for prosody and conversation flow. Current realtime model guidance differentiates faster non-reasoning speech models from models intended for more involved reasoning and tools; none should be selected solely from a headline latency claim. Property grounding, exact requirements, transparent AI identity and persistent lead saving remain acceptance criteria. [OpenAI realtime model guidance](https://developers.openai.com/api/docs/guides/voice-prompting).

Recommended order: verify and warm the existing cache, establish meaningful-answer metrics, compare multilingual turn-aware STT, shorten the grounded prompt, then add cancellable preparation if the measurements justify it. Assess native audio after that baseline. Keep one coherent call flow and one authoritative lead record throughout.

Implementation followed this review. See [cache and latency rollout results](2026-12-21-housr-cache-rollout.json) for the applied changes, premium Fast-tier configuration, live synthetic-call checks and the still-unmet one-second target. [STT comparison results](2026-12-21-housr-stt-comparison.json) record why faster transcribers were not made the default. Read-only speculative preparation was not activated because the tested replacement transcribers failed recognition checks; the confirmed-turn flow remains authoritative.
