import asyncio
import json
from types import SimpleNamespace

from app.session import SESSIONS, SessionContext
from app.voice import (
    conversation_fsm, delegation, guardrails, llm_claude, orchestrator, voice_config,
)
from app.voice.cart import BookingCart, Provenance
from app.voice.conversation_fsm import ConvStage
from app.tools._common import resolve_stay_party
from app.tools.availability import discover_availability
from app.tools.misc import special_request
from services.voice_agent import worker


def test_cascade_uses_streaming_deepgram_transcription(monkeypatch) -> None:
    from dataclasses import replace
    monkeypatch.setattr(voice_config, "settings", replace(
        voice_config.settings, stt_provider="deepgram", stt_model="nova-3"))
    stt = voice_config.build_stt()

    assert stt.__class__.__module__.startswith("livekit.plugins.deepgram")
    assert stt.capabilities.streaming
    assert stt._opts.model == "nova-3"
    assert stt._opts.no_delay
    assert not stt._opts.numerals
    assert not stt._opts.smart_format
    assert not stt._opts.punctuate
    assert stt._opts.filler_words
    assert stt._opts.endpointing_ms == 450
    assert not stt._opts.keyterm
    assert stt._opts.replace is None


def test_scribe_live_uses_streaming_and_verbatim_output(monkeypatch) -> None:
    from dataclasses import replace
    monkeypatch.setattr(voice_config, "settings", replace(
        voice_config.settings, stt_provider="elevenlabs", stt_model="scribe_v3_live"))
    stt = voice_config.build_stt()
    assert stt.capabilities.streaming
    assert stt.model == "scribe_v3_live"
    assert not stt._opts.no_verbatim
    assert not stt._opts.previous_text
    assert not stt._opts.keyterms
    assert stt._opts.server_vad["vad_silence_threshold_secs"] == 0.8


def test_turn_detection_leaves_room_for_thinking_pauses() -> None:
    handling = voice_config.session_tuning()["turn_handling"]
    endpointing = handling["endpointing"]
    interruption = handling["interruption"]

    assert voice_config.TUNING.vad_min_silence == 0.45
    assert voice_config.TUNING.vad_activation_threshold == 0.35
    assert endpointing == {"min_delay": 0.6, "max_delay": 1.1}
    assert interruption["mode"] == "vad"
    assert interruption["min_duration"] == 0.15
    assert interruption["false_interruption_timeout"] == 0.8
    assert voice_config.realtime_turn_detection().eagerness == "low"


def test_room_recommendation_is_available_before_dates() -> None:
    assert "recommend_room" in conversation_fsm.legal_tools(
        ConvStage.COLLECTING_STAY_DETAILS
    )


def test_changed_dates_clear_search_and_quote() -> None:
    ctx = SessionContext("change-date-test")
    ctx.search = {
        "property_id": "polo-towers",
        "check_in": "2026-08-01",
        "check_out": "2026-08-03",
        "occupancy": 2,
    }
    ctx.last_quote = {**ctx.search, "room_id": "room-1"}

    orchestrator._invalidate_for_tool_args(ctx, {"check_in": "2026-08-05"})

    assert ctx.search == {}
    assert ctx.last_quote is None


def test_changed_room_clears_quote_but_keeps_search() -> None:
    ctx = SessionContext("change-room-test")
    ctx.search = {"property_id": "polo-towers", "check_in": "2026-08-01"}
    ctx.last_quote = {**ctx.search, "room_id": "room-1"}

    orchestrator._invalidate_for_tool_args(ctx, {"room_id": "room-2"})

    assert ctx.search == {"property_id": "polo-towers", "check_in": "2026-08-01"}
    assert ctx.last_quote is None


def test_changed_cart_inputs_clear_derived_pricing() -> None:
    cart = BookingCart("cart-change-test")
    cart.set("check_in", "2026-08-01", Provenance.INFERRED)
    cart.set("total_paise", 10000, Provenance.TOOL)
    cart.set("payment_link", "https://pay.test", Provenance.TOOL)

    cart.set("check_in", "2026-08-05", Provenance.INFERRED)

    assert cart.total_paise is None
    assert cart.payment_link is None


def test_adult_child_party_is_priced_as_total_occupancy() -> None:
    ctx = SessionContext("party-test")

    assert resolve_stay_party({"adults": 2, "children": 1}, ctx) == (3, 2, 1, 1)


def test_special_request_is_kept_before_a_booking_exists() -> None:
    ctx = SessionContext("request-test")

    result = special_request({"request": "Wheelchair accessible room"}, ctx)

    assert result["attached_to_booking"] is False
    assert ctx.special_requests == ["Wheelchair accessible room"]


def test_multiple_rooms_fail_closed_with_handoff_signal() -> None:
    result = discover_availability({
        "city": "Agartala",
        "check_in": "2026-08-10",
        "check_out": "2026-08-12",
        "adults": 2,
        "rooms_count": 2,
    }, SessionContext("rooms-test"))

    assert result["error"] == "multiple_rooms_unsupported"
    assert result["needs_human"] is True


def test_browser_calls_enable_server_voice_cancellation(monkeypatch) -> None:
    processor = object()
    monkeypatch.setattr(worker, "noise_cancellation", SimpleNamespace(BVC=lambda: processor))
    options = worker._nc_start_kwargs(object(), object())["room_options"]
    assert options.audio_input.noise_cancellation is processor


def test_missing_voice_cancellation_cannot_silently_use_raw_audio(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "noise_cancellation",
        None,
    )

    import pytest
    with pytest.raises(RuntimeError, match="Voice isolation is required"):
        worker._nc_start_kwargs(object(), object())


def test_voice_agent_serializes_overlapping_turns(monkeypatch) -> None:
    active = 0
    max_active = 0

    async def fake_stream_turn(_session_id, text, **_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        yield text
        active -= 1

    monkeypatch.setattr(worker, "stream_turn", fake_stream_turn)

    def chat(text):
        return SimpleNamespace(items=[SimpleNamespace(role="user", text_content=text)])

    async def collect():
        agent = worker.MehmanVoiceAgent("overlap-test")
        return await asyncio.gather(
            _collect_agent_turn(agent, chat("first")),
            _collect_agent_turn(agent, chat("second")),
        )

    async def _run():
        return await collect()

    results = asyncio.run(_run())

    assert max_active == 1
    assert results == [["first"], ["second"]]


def test_voice_agent_cancels_background_delivery_on_shutdown() -> None:
    async def run() -> None:
        agent = worker.MehmanVoiceAgent("shutdown-test")
        pending = asyncio.create_task(asyncio.Event().wait())
        agent._delegation_delivery = pending
        await agent.wait_for_background_delivery()
        assert pending.cancelled()

    asyncio.run(run())


def test_disconnected_room_before_participant_is_normal_exit() -> None:
    class DisconnectedContext:
        async def wait_for_participant(self):
            raise RuntimeError("room disconnected while waiting for participant")

    async def run():
        return await worker._wait_for_participant_or_exit(
            DisconnectedContext(), "disconnected-test"
        )

    assert asyncio.run(run()) is None


async def _collect_agent_turn(agent, chat_ctx):
    return [chunk async for chunk in agent.llm_node(chat_ctx, [], None)]


def test_identity_question_is_guarded_without_model_roundtrip(monkeypatch):
    session_id = "identity-latency-test"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    monkeypatch.setattr(orchestrator, "_astream", lambda *args: (_ for _ in ()).throw(
        AssertionError("Standalone identity question must not call the model")))
    events = []

    async def run():
        return [part async for part in orchestrator.stream_turn(
            session_id, "Who's this?", voice=True, on_event=events.append)]

    parts = asyncio.run(run())
    assert len(parts) == 1
    assert "virtual assistant" in parts[0]
    assert any(event["kind"] == "user" and event["payload"]["text"] == "Who's this?" for event in events)
    assert SESSIONS.get_or_create(session_id).messages[-1]["content"] == parts[0]


def test_identity_with_booking_request_preserves_booking_request(monkeypatch):
    session_id = "identity-plus-booking-test"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    model_calls = []

    def model_path(*args):
        model_calls.append(True)
        raise RuntimeError("test model boundary")

    monkeypatch.setattr(orchestrator, "_astream", model_path)

    async def run():
        return [part async for part in orchestrator.stream_turn(
            session_id, "Who's this? Please book a room in Agartala.", voice=True)]

    parts = asyncio.run(run())
    assert parts
    assert any("Agartala" in part for part in parts)
    assert parts != ["I'm Mehman, Polo Villas' virtual assistant. How can I help you?"]


def test_claude_prompt_cache_markers() -> None:
    tools = llm_claude.to_anthropic_tools([{
        "function": {"name": "lookup", "parameters": {"type": "object"}},
    }])
    system, _ = llm_claude.split_messages([
        {"role": "system", "content": "Stable system prompt"},
        {"role": "user", "content": "Hello"},
    ])

    assert tools[-1]["cache_control"] == {"type": "ephemeral"}
    assert system[-1]["cache_control"] == {"type": "ephemeral"}


def test_tts_honors_configured_speed() -> None:
    tts = voice_config.build_tts()
    actual = tts._opts.voice_settings.speed
    configured_speed = voice_config.settings.tts_speed

    assert actual == min(1.2, max(0.8, configured_speed))
    assert tts._opts.language.language == "hi"
    assert tts._opts.apply_language_text_normalization is False
    assert tts._opts.auto_mode is True
    assert tts._opts.word_tokenizer.__class__.__name__ == "EagerSentenceTokenizer"


def test_cascade_streams_llm_chunks_directly_to_tts(monkeypatch) -> None:
    async def fake_stream_turn(*args, **kwargs):
        yield "First sentence."
        yield "Second sentence."
        yield "Third sentence."

    monkeypatch.setattr(worker, "stream_turn", fake_stream_turn)
    chat_ctx = SimpleNamespace(
        items=[SimpleNamespace(role="user", text_content="Hello")]
    )

    async def collect():
        agent = worker.MehmanVoiceAgent("test-session")
        return [item async for item in agent.llm_node(chat_ctx, [], None)]

    chunks = asyncio.run(collect())

    assert chunks == ["First sentence.", "Second sentence.", "Third sentence."]


def test_orchestrator_yields_before_sentence_completion(monkeypatch) -> None:
    session_id = "test-token-stream"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)

    async def fake_astream(*args, **kwargs):
        yield {"type": "text", "text": "A long"}
        yield {"type": "text", "text": " sentence?"}
        yield {
            "type": "usage",
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_read": 0,
            "cache_write": 0,
        }

    monkeypatch.setattr(orchestrator, "_astream", fake_astream)

    async def collect():
        return [
            text async for text in orchestrator.stream_turn(
                session_id,
                "Hello",
                voice=True,
            )
        ]

    assert asyncio.run(collect()) == ["A long sentence?"]


def test_orchestrator_discards_pre_tool_prose(monkeypatch) -> None:
    session_id = "test-tool-preamble"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    rounds = 0

    async def fake_astream(*args, **kwargs):
        nonlocal rounds
        if rounds == 0:
            yield {"type": "text", "text": "I can check that for you. "}
            yield {
                "type": "tool",
                "id": "info-1",
                "name": "get_info",
                "arguments": '{"property_id":"polo-towers","topic":"area"}',
            }
        else:
            yield {"type": "text", "text": "Here are the verified area details."}
        rounds += 1
        yield {
            "type": "usage",
            "input_tokens": 1,
            "output_tokens": 2,
            "cache_read": 0,
            "cache_write": 0,
        }

    monkeypatch.setattr(orchestrator, "_astream", fake_astream)

    async def collect():
        return [text async for text in orchestrator.stream_turn(
            session_id, "Tell me more about the area", voice=True
        )]

    assert asyncio.run(collect()) == ["Here are the verified area details."]


def test_llm_stream_is_bounded() -> None:
    async def slow_stream():
        await asyncio.sleep(0.02)
        yield {"type": "text", "text": "late"}

    async def collect():
        return [event async for event in orchestrator._bounded_stream(slow_stream(), 0.001)]

    try:
        asyncio.run(collect())
    except TimeoutError:
        return
    raise AssertionError("slow LLM streams must time out")


def test_background_delegation_runs_once_and_returns_result(monkeypatch) -> None:
    events = []

    async def fake_acomplete(*args, **kwargs):
        assert kwargs["model"] == delegation.DELEGATE_MODEL
        assert kwargs["web_search"] is True
        payload = json.loads(args[0][1]["content"])
        assert payload["current_date"] == delegation.dt.date.today().isoformat()
        return {"text": "Cherrapunji has useful area highlights and resort amenities."}

    monkeypatch.setattr(delegation.llm_claude, "acomplete", fake_acomplete)

    async def run():
        manager = delegation.BackgroundDelegator()
        assert manager.should_delegate("Tell me more about the area")
        assert manager.should_delegate("Share some locations around it")
        assert manager.should_delegate(
            "What days would you recommend? Any festival nearby?"
        )
        assert manager.should_delegate("What are the best places to visit?")
        assert manager.should_delegate("Suggest things to do in Coorg")
        assert manager.should_delegate("Any local food or day trips?")
        assert manager.should_delegate("What would you recommend?")
        assert not manager.should_delegate("Which room would you recommend?")
        assert not manager.should_delegate(
            "Just tell me more about the properties and amenities."
        )
        assert not manager.should_delegate(
            "Which gate would you recommend in the 2 step?"
        )
        assert manager.should_delegate("What attractions are near the hotel?")
        task = manager.start("delegation-test", "Tell me more about the area", on_event=events.append)
        assert task
        assert not manager.start("delegation-test", "Compare the properties", on_event=events.append)
        completed = await manager.wait(task.task_id)
        assert completed and completed.status == delegation.DelegationStatus.COMPLETED
        result = None
        for _ in range(20):
            result = manager.take_result("delegation-test")
            if result:
                break
            await asyncio.sleep(0.01)
        assert result is not None
        assert "area highlights" in result.answer
        assert manager.take_result("delegation-test") is None

    asyncio.run(run())
    kinds = [event["kind"] for event in events]
    assert kinds[0] == "delegation_started"
    assert "delegation_progress" in kinds
    assert "delegation_completed" in kinds
    assert kinds[-1] == "delegation_consumed"


def test_background_delegation_retries_and_keeps_terminal_status(monkeypatch) -> None:
    attempts = 0

    async def flaky_acomplete(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary provider failure")
        return {"text": "The background answer is ready."}

    monkeypatch.setattr(delegation.llm_claude, "acomplete", flaky_acomplete)

    async def run():
        manager = delegation.BackgroundDelegator()
        assert manager.start("retry-test", "Research the area")
        for _ in range(100):
            result = manager.take_result("retry-test")
            if result:
                return manager.status("retry-test")
            await asyncio.sleep(0.01)
        raise AssertionError("delegation did not complete after retry")

    task = asyncio.run(run())

    assert attempts == 2
    assert task is not None
    assert task.status == delegation.DelegationStatus.COMPLETED
    assert task.attempt == 2


def test_background_delegation_can_be_cancelled() -> None:
    async def never_finishes(*args, **kwargs):
        await asyncio.Event().wait()

    original = delegation.llm_claude.acomplete
    delegation.llm_claude.acomplete = never_finishes

    async def run():
        manager = delegation.BackgroundDelegator()
        assert manager.start("cancel-test", "Research the area")
        await asyncio.sleep(0)
        assert manager.cancel("cancel-test")
        await asyncio.sleep(0)
        assert manager.status("cancel-test").status == delegation.DelegationStatus.CANCELLED
        assert manager.take_result("cancel-test") is None

    try:
        asyncio.run(run())
    finally:
        delegation.llm_claude.acomplete = original


def test_voice_delegates_without_waiting_for_background_model(monkeypatch) -> None:
    manager = delegation.BackgroundDelegator()
    session_id = "delegation-voice-test"
    spoken = []
    guarded = []
    calls = 0
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    SESSIONS.get_or_create(session_id).messages.append({
        "role": "user",
        "content": "Agartala",
    })
    SESSIONS.get_or_create(session_id).messages.append({
        "role": "assistant",
        "content": "Agartala selected",
    })
    monkeypatch.setattr(worker, "DELEGATOR", manager)
    monkeypatch.setattr(worker, "settings", SimpleNamespace(brain_ready=True))

    async def fake_acomplete(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            return {
                "text": (
                    "Agartala suits palace and city culture. "
                    "Which experience would you prefer?"
                )
            }
        payload = json.loads(args[0][1]["content"])
        assert payload["recent_conversation"] == (
            "user: Agartala\nassistant: Agartala selected"
        )
        return {"text": "Which state? When? What interests you?"}

    class FakeSession:
        async def say(self, text, **kwargs):
            spoken.append(text)

    monkeypatch.setattr(delegation.llm_claude, "acomplete", fake_acomplete)
    real_check = guardrails.check

    def checked(*args, **kwargs):
        guarded.append(args[0])
        return real_check(*args, **kwargs)

    monkeypatch.setattr(worker.guardrails, "check", checked)
    monkeypatch.setattr(
        worker.MehmanVoiceAgent,
        "session",
        property(lambda self: FakeSession()),
    )

    async def unexpected_stream(*args, **kwargs):
        raise AssertionError("the live turn should return the delegation acknowledgement")
        yield "unreachable"

    monkeypatch.setattr(worker, "stream_turn", unexpected_stream)

    def chat(text):
        return SimpleNamespace(items=[SimpleNamespace(role="user", text_content=text)])

    async def collect():
        agent = worker.MehmanVoiceAgent(session_id)
        chunks = [chunk async for chunk in agent.llm_node(
            chat("I want to explore Northeast"), [], None
        )]
        for _ in range(20):
            if spoken:
                break
            await asyncio.sleep(0.01)
        return chunks

    assert asyncio.run(collect()) == []
    assert spoken == [
        "Agartala suits palace and city culture. Which experience would you prefer?"
    ]
    assert guarded == [
        "Which state? When? What interests you?",
        "Agartala suits palace and city culture. Which experience would you prefer?",
    ]
    manager.reset(session_id)


def test_processing_bridge_is_dynamic_not_status_text() -> None:
    bridge = worker.MehmanVoiceAgent._processing_update(
        "I want to book a room in Agartala."
    )

    assert bridge is not None
    assert "Agartala" in bridge
    assert "checking" not in bridge.casefold()
    assert "one moment" not in bridge.casefold()


def test_voice_guard_allows_only_one_question_mark() -> None:
    ctx = SimpleNamespace(money_seen=set(), active_booking_id=None)

    result = guardrails.check(
        "When would you like to visit? How many nights?",
        ctx,
        voice=True,
    )

    assert not result.ok
    assert result.guard == "question"


def test_spoken_date_range_keeps_its_separator() -> None:
    assert guardrails.speakify("Events on August 2-3.") == "Events on August 2 to 3."


def test_voice_guard_collects_one_contact_detail_at_a_time() -> None:
    ctx = SimpleNamespace(money_seen=set(), active_booking_id=None)

    result = guardrails.check(
        "I need your name and phone number to hold the room.",
        ctx,
        voice=True,
    )

    assert not result.ok
    assert result.guard == "question"


def test_voice_chat_streams_partial_then_committed_transcripts(monkeypatch) -> None:
    handlers = {}
    events = []

    class FakeSession:
        def on(self, name):
            def register(handler):
                handlers[name] = handler
                return handler

            return register

    monkeypatch.setattr(worker, "_post_event", events.append)
    worker._attach_transcript(FakeSession(), "test-session", assistant=False)

    handlers["user_input_transcribed"](
        SimpleNamespace(transcript="Hey, guys", is_final=False)
    )
    handlers["user_input_transcribed"](
        SimpleNamespace(transcript="Hey, guys", is_final=False)
    )
    handlers["user_input_transcribed"](
        SimpleNamespace(transcript="Three guests.", is_final=True)
    )

    assert events == [
        worker._user_transcript_event("Hey, guys", False, "test-session"),
        worker._user_transcript_event("Three guests.", True, "test-session"),
    ]


def test_voice_chat_suppresses_duplicate_final_transcripts(monkeypatch) -> None:
    handlers = {}
    events = []

    class FakeSession:
        def on(self, name):
            def register(handler):
                handlers[name] = handler
                return handler
            return register

    monkeypatch.setattr(worker, "_post_event", events.append)
    worker._attach_transcript(FakeSession(), "duplicate-test", assistant=False)

    event = SimpleNamespace(transcript="Agartala", is_final=True)
    handlers["user_input_transcribed"](event)
    handlers["user_input_transcribed"](event)

    assert events == [worker._user_transcript_event(
        "Agartala", True, "duplicate-test"
    )]


def test_voice_ingest_preserves_channel_and_partial_status(monkeypatch):
    from fastapi.testclient import TestClient
    from services.api import server
    messages = []

    async def broadcast(event):
        messages.append(event)

    monkeypatch.setattr(server.bus, "broadcast", broadcast)
    response = TestClient(server.app).post("/ingest", json={
        "kind": "user_interim", "payload": {"text": "Agartala", "is_final": False},
        "session_id": "stream-room", "channel": "voice", "ts": 123.0,
    })
    assert response.status_code == 200
    assert messages[0]["channel"] == "voice"
    assert messages[0]["payload"]["is_final"] is False


def test_silence_followups_repeat_then_disconnect_and_cancel_on_speech(monkeypatch) -> None:
    assert worker.SILENCE_FOLLOWUP_SECONDS == 10.0
    handlers = {}
    spoken = []
    finished = asyncio.Event()

    class FakeSession:
        closed = False

        def on(self, name):
            def register(handler):
                handlers[name] = handler
                return handler
            return register

        async def say(self, text, **kwargs):
            spoken.append(text)

        async def aclose(self):
            self.closed = True

    class FakeRoom:
        disconnected = False

        async def disconnect(self):
            self.disconnected = True
            finished.set()

    session = FakeSession()
    room = FakeRoom()
    monkeypatch.setattr(worker, "_post_event", lambda event: None)
    worker._attach_silence_followup(session, "silence-test", room, delay=0.01)

    async def run():
        handlers["agent_state_changed"](
            SimpleNamespace(old_state="speaking", new_state="listening")
        )
        handlers["agent_state_changed"](
            SimpleNamespace(old_state="listening", new_state="speaking")
        )
        await asyncio.sleep(0.015)
        assert spoken == []

        handlers["agent_state_changed"](
            SimpleNamespace(old_state="speaking", new_state="listening")
        )
        await asyncio.sleep(0.005)
        handlers["user_state_changed"](
            SimpleNamespace(old_state="listening", new_state="speaking")
        )
        await asyncio.sleep(0.015)
        assert spoken == []

        handlers["agent_state_changed"](
            SimpleNamespace(old_state="speaking", new_state="listening")
        )
        await asyncio.wait_for(finished.wait(), timeout=1)

    asyncio.run(run())

    assert spoken == [
        "Are you still there?",
        "I haven't heard from you. Should I keep the call open?",
        worker.SILENCE_FAREWELL,
    ]
    assert session.closed
    assert room.disconnected


def test_speech_start_is_emitted_on_first_tts_audio_frame(monkeypatch) -> None:
    events = []
    spoken = []

    async def fake_tts_node(agent, text, model_settings):
        async for chunk in text:
            spoken.append(chunk)
        yield "first-frame"
        yield "second-frame"

    monkeypatch.setattr(worker.Agent.default, "tts_node", fake_tts_node)
    monkeypatch.setattr(worker, "_post_event", events.append)
    monkeypatch.setattr(worker.time, "time", lambda: 123.456)

    async def text():
        yield "August 2nd is Rs. "
        yield "24,000 for 2 nights."

    async def collect():
        agent = worker.MehmanVoiceAgent("test-session")
        return [frame async for frame in agent.tts_node(text(), None)]

    assert asyncio.run(collect()) == ["first-frame", "second-frame"]
    assert "".join(spoken) == (
        "August second is twenty four thousand rupees for two nights."
    )
    assert events == [{
        "kind": "speech_started",
        "payload": {"started_ms": 123456},
        "session_id": "test-session",
        "channel": "voice",
    }]


def test_booking_collects_city_before_dates(monkeypatch) -> None:
    session_id = "test-location-first"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)

    def unexpected_llm(*args, **kwargs):
        raise AssertionError("LLM must not choose a later booking slot first")

    monkeypatch.setattr(orchestrator, "_astream", unexpected_llm)

    async def collect():
        return [text async for text in orchestrator.stream_turn(
            session_id, "Want to book a room.", voice=True
        )]

    chunks = asyncio.run(collect())

    assert chunks == [
        "Which city would you like: Cherrapunji, Agartala, or Coorg?"
    ]


def test_city_choice_acknowledges_property_before_dates(monkeypatch) -> None:
    session_id = "test-city-choice"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    orchestrator.seed_greeting(session_id, worker.GREETING)
    ctx = SESSIONS.get_or_create(session_id)
    ctx.messages.extend([
        {"role": "user", "content": "I want to book a room."},
        {"role": "assistant", "content": "Which city would you like?"},
    ])

    def unexpected_llm(*args, **kwargs):
        raise AssertionError("A clear catalog city must not need an LLM round")

    monkeypatch.setattr(orchestrator, "_astream", unexpected_llm)

    async def collect():
        return [text async for text in orchestrator.stream_turn(
            session_id, "Cherrapunji.", voice=True
        )]

    assert asyncio.run(collect()) == [
        "Perfect, Cherrapunji it is, at Polo Orchid Resort. "
        "What dates would you like for your stay?"
    ]


def test_city_choice_does_not_reask_dates_already_given() -> None:
    session_id = "test-city-after-dates"
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)
    ctx = SESSIONS.get_or_create(session_id)
    ctx.messages.extend([
        {"role": "user", "content": "I want to book from August 23 to August 24."},
        {"role": "assistant", "content": "Which city would you like?"},
        {"role": "user", "content": "Cherrapunji."},
    ])

    reply = orchestrator._selected_location_reply(
        ctx, orchestrator._vstate(session_id)["cart"], "Cherrapunji."
    )

    assert reply is None


def test_slow_processing_gets_contextual_update(monkeypatch) -> None:
    events = []

    async def slow_stream(*args, **kwargs):
        await asyncio.sleep(0.02)
        kwargs["on_event"]({
            "kind": "assistant",
            "payload": {"text": "Final answer.", "voice": True, "gen_ms": 2000},
        })
        yield "Final answer."

    monkeypatch.setattr(worker, "stream_turn", slow_stream)
    monkeypatch.setattr(worker, "PROCESSING_UPDATE_SECONDS", 0.001)
    monkeypatch.setattr(worker, "_sink_for", lambda _session_id: events.append)
    chat = SimpleNamespace(items=[
        SimpleNamespace(role="user", text_content="Please check area information")
    ])

    async def collect():
        agent = worker.MehmanVoiceAgent("slow-processing")
        return [chunk async for chunk in agent.llm_node(chat, [], None)]

    assert asyncio.run(collect()) == [
        "You’re thinking beyond the room itself, which will help us choose the right stay. ",
        "Final answer.",
    ]
    assistant_events = [event for event in events if event["kind"] == "assistant"]
    assert len(assistant_events) == 1
    assert assistant_events[0]["payload"]["text"] == (
        "You’re thinking beyond the room itself, which will help us choose the right stay. "
        "Final answer."
    )


def test_direct_property_location_does_not_start_background_research() -> None:
    assert not delegation.DELEGATOR.should_delegate("What is the location?")
    assert delegation.DELEGATOR.should_delegate("What attractions are nearby?")


def test_phone_number_does_not_get_a_processing_filler(monkeypatch) -> None:
    async def slow_stream(*args, **kwargs):
        await asyncio.sleep(0.02)
        yield "Thank you. I have your number."

    monkeypatch.setattr(worker, "stream_turn", slow_stream)
    monkeypatch.setattr(worker, "PROCESSING_UPDATE_SECONDS", 0.001)
    chat = SimpleNamespace(items=[SimpleNamespace(
        role="user",
        text_content="eight nine two nine four nine five nine zero six",
    )])

    async def collect():
        agent = worker.MehmanVoiceAgent("phone-no-filler")
        return [chunk async for chunk in agent.llm_node(chat, [], None)]

    assert asyncio.run(collect()) == ["Thank you. I have your number."]


def test_processing_filler_waits_four_seconds() -> None:
    assert worker.PROCESSING_UPDATE_SECONDS == 4.0


def test_greeting_can_be_interrupted_immediately() -> None:
    assert worker.AEC_WARMUP_SECONDS == 0.0


def test_voice_prompt_requires_options_for_every_booking_question() -> None:
    prompt = orchestrator.voice_system_prompt()

    assert "Every booking-detail question must" in prompt
    assert "up to three relevant valid choices or examples" in prompt
    assert "Never give a bare list of choices" in prompt
    assert 'Never say "check-in and check-out dates"' in prompt


def test_mehman_pronunciation_changes_tts_only() -> None:
    spoken = worker.MehmanVoiceAgent._tts_pronunciation(
        "I am Mehman in Coorg. Check-in August 2nd to August 4th — Rs. 24,000 for 2 nights."
    )

    assert spoken == (
        "I am Mehmaan in Coorg. Check in August second to August fourth, "
        "twenty four thousand rupees for two nights."
    )


def test_indian_price_is_spoken_in_words() -> None:
    assert worker.MehmanVoiceAgent._tts_pronunciation(
        "The total is 14,880 rupees."
    ) == "The total is fourteen thousand eight hundred and eighty rupees."


def test_dates_rates_and_phone_are_spoken_naturally() -> None:
    assert worker.MehmanVoiceAgent._tts_pronunciation(
        "August 23 to August 24, with 3,840 in GST. Phone 9518144825."
    ) == (
        "August twenty third to August twenty fourth, with three thousand "
        "eight hundred and forty in GST. Phone nine five one eight one four "
        "four eight two five."
    )
    assert worker.MehmanVoiceAgent._tts_pronunciation(
        "Events on August 2-3."
    ) == "Events on August second to August third."


def test_misrecognized_city_does_not_force_menu_or_rewrite_transcript(monkeypatch):
    session_id='city-recognition-no-loop'
    SESSIONS.reset(session_id);orchestrator.reset_state(session_id)
    ctx=SESSIONS.get_or_create(session_id)
    orchestrator.seed_greeting(session_id,worker.GREETING)
    ctx.messages.extend([
        {'role':'user','content':'I want to book a room.'},
        {'role':'assistant','content':'Which city would you like: Cherrapunji, Agartala, or Coorg?'},
    ])
    seen=[]
    async def model(messages,schemas):
        seen.append(messages[-1]['content'])
        yield {'type':'speech_start'}
        yield {'type':'speech','text':"I couldn't make out the city name. Could you spell it?"}
    monkeypatch.setattr(orchestrator,'_astream',model)
    async def collect():
        return [text async for text in orchestrator.stream_turn(session_id,'Good girl.',voice=True)]
    answer=''.join(asyncio.run(collect()))
    assert seen==['Good girl.']
    assert 'Which city would you like:' not in answer
    assert orchestrator._vstate(session_id)['cart'].property_id is None
    assert any(m.get('role')=='user' and m.get('content')=='Good girl.' for m in ctx.messages)


def test_missing_city_does_not_swallow_later_property_question():
    ctx=SessionContext(session_id='city-question-topic-change')
    ctx.messages=[
        {'role':'user','content':'I want to book a room.'},
        {'role':'assistant','content':'Which city would you like: Cherrapunji, Agartala, or Coorg?'},
        {'role':'user','content':'What are your best properties?'},
    ]
    assert orchestrator._required_location_question(ctx,BookingCart(ctx.session_id)) is None


def test_model_city_menu_is_replaced_with_bounded_recognition_help():
    ctx=SessionContext(session_id='model-city-menu-repeat')
    ctx.messages=[{'role':'assistant','content':'Which city would you like: Cherrapunji, Agartala, or Coorg?'}]
    text,replaced=orchestrator._avoid_city_menu_loop('Which city interests you: Agartala or Coorg?',ctx)
    assert replaced and text==orchestrator.CITY_CLARIFICATION
    ctx.messages.append({'role':'assistant','content':text})
    text,replaced=orchestrator._avoid_city_menu_loop('Which city would you like?',ctx)
    assert replaced and text==orchestrator.CITY_RECOGNITION_HELP
    assert orchestrator._avoid_city_menu_loop('Coorg has coffee estates nearby.',ctx)==('Coorg has coffee estates nearby.',False)


def test_coorg_choice_after_greeting_is_retained_without_guessing():
    sid='coorg-after-greeting'
    SESSIONS.reset(sid);orchestrator.reset_state(sid)
    orchestrator.seed_greeting(sid,worker.GREETING)
    ctx=SESSIONS.get_or_create(sid)
    cart=orchestrator._vstate(sid)['cart']
    reply=orchestrator._selected_location_reply(ctx,cart,'Coorg')
    assert 'Coorg' in reply and cart.property_id=='saffron-villa'


def test_city_selection_validates_caller_and_catalog(monkeypatch):
    handlers={};inputs=[];events=[]
    class Room:
        def on(self,name):
            def register(fn):handlers[name]=fn;return fn
            return register
    class Session:
        async def interrupt(self):pass
        def generate_reply(self,*,user_input):inputs.append(user_input)
    monkeypatch.setattr(worker,'_post_event',events.append)
    worker._attach_city_choices(Session(),Room(),SimpleNamespace(identity='guest'),'city-data-test')
    async def run():
        for identity,city in [('other','Coorg'),('guest','Good'),('guest',[]),('guest','Coorg')]:
            handlers['data_received'](SimpleNamespace(topic='mehman.city_choice',participant=SimpleNamespace(identity=identity),data=json.dumps({'city':city}).encode()))
        await asyncio.sleep(0)
    asyncio.run(run())
    assert inputs==['Coorg']
    assert events[0]['payload']=={'text':'Coorg','voice':True,'is_final':True,'source':'city_choice'}


def test_lexicon_respells_places_for_tts_only():
    from app.voice.pronunciation import LEXICON, respell_places
    assert respell_places("Coliving in Indiranagar, HSR Layout") == "Co living in Indira Nagar, H S R Layout"
    assert respell_places("Coliving Koramangala में", hindi=True) == "कोलिविंग कोरमंगला में"
    assert respell_places("Housrs and Sunhsrt") == "Housrs and Sunhsrt"  # no partial-word hits
    assert all(len(v) == 2 and all(v) for v in LEXICON.values())
