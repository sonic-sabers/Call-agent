"""The model's answer is spoken sentence by sentence while its JSON still streams."""
import json

import pytest
from fastapi.testclient import TestClient

from app.domain.store import SqliteDocStore
from app.housr import agent
from app.housr.early_answer import EarlyAnswer
from app.main import app


def run(payload: dict, *, step=7, needs_question=True, fields=None, enabled=True):
    spoken = []
    early = EarlyAnswer(spoken.append, fields=fields or {}, language="en", enabled=enabled,
                        needs_question=needs_question)
    raw = json.dumps(payload, ensure_ascii=False)
    for end in range(step, len(raw) + step, step):
        early.feed(raw[:end])
    return spoken


def test_sentences_are_emitted_as_soon_as_each_one_completes():
    spoken = []
    early = EarlyAnswer(spoken.append, fields={}, language="en")
    prefix = '{"intent":"support","answer":"Yes. Pets are allowed in Homes, with no limits.'
    early.feed(prefix)
    assert spoken == []  # A standalone filler is not a useful early answer.
    early.feed(prefix + ' Coliving does not allow them.","fields":{}}')
    assert spoken == ["Pets are allowed in Homes, with no limits.", "Coliving does not allow them."]


def test_streamed_text_is_identical_however_the_json_is_chunked():
    payload = {"intent": "support", "language": "hi", "answer": "हाँ, Homes में pets allowed हैं। Coliving में नहीं।",
               "fields": {"city": ""}}
    assert run(payload, step=1) == run(payload, step=5) == run(payload, step=500) == [
        "हाँ, Homes में pets allowed हैं।", "Coliving में नहीं।"]


def test_questions_are_left_for_the_server_and_three_sentences_is_the_cap():
    spoken = run({"intent": "support", "answer": "One. Is that ok? Two. Three. Four. Five."})
    assert spoken == ["One.", "Two.", "Three."]


@pytest.mark.parametrize("payload, kwargs", [
    ({"intent": "greeting", "answer": "Hello there."}, {}),
    ({"intent": "refund", "answer": "Email support."}, {}),
    ({"intent": "housing", "answer": "Sure thing."}, {"needs_question": False}),
    ({"intent": "support", "clarification": "Did you mean Baner?", "answer": "Maybe."}, {}),
    ({"answer": "Written before the intent.", "intent": "support"}, {}),
    ({"intent": "support", "answer": "Never."}, {"enabled": False}),
])
def test_cases_that_need_the_whole_reply_are_not_streamed(payload, kwargs):
    assert run(payload, **kwargs) == []


def test_guardrail_runs_on_every_sentence_before_it_is_spoken():
    assert run({"intent": "support", "answer": "Your room is booked and confirmed."}) == []
    spoken = run({"intent": "support", "answer": "Homes allow pets. Rent is INR 25000 a month."})
    assert spoken == ["Homes allow pets.", agent.safe_answer("Rent is INR 25000 a month.", {}, "en")]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STORE", SqliteDocStore("housr_calls", tmp_path / "calls.db"))
    agent._LOCKS.clear()
    return TestClient(app)


def fake_model(payload):
    async def stream(messages, schemas, *, on_arguments=None, **kwargs):
        raw = json.dumps(payload, ensure_ascii=False)
        for end in range(11, len(raw) + 11, 11):
            if on_arguments:
                on_arguments(raw[:end])
        return {"text": "", "tool_calls": [{"name": "record_housr_understanding", "arguments": raw}], "usage": {}}
    return stream


def start(client):
    return client.post("/housr/sessions", json={}).json()["session_id"]


def events(response):
    return [json.loads(line) for line in response.text.splitlines() if line]


def test_endpoint_streams_the_answer_then_a_final_reply_that_starts_with_it(client, monkeypatch):
    monkeypatch.setattr(agent.brain, "astream_tool", fake_model({
        "intent": "support", "answer": "Pets are allowed in Homes. Coliving does not allow them.",
        "fields": {"city": "", "area": ""}, "follow_up": "Which city are you looking in?"}))
    sid = start(client)
    r = client.post("/housr/turn/stream", json={"session_id": sid, "message": "Do you allow pets?", "voice": True})
    got = events(r)
    sentences = [e["text"] for e in got if e["type"] == "sentence"]
    final = got[-1]
    assert sentences == ["Pets are allowed in Homes.", "Coliving does not allow them."]
    assert final["type"] == "final" and final["reply"].startswith(" ".join(sentences))
    assert final["reply"].endswith("Which city are you looking in?")
    saved = client.get(f"/housr/sessions/{sid}").json()["turns"][-1]
    assert saved == {"role": "assistant", "content": final["reply"]}


def test_a_late_clarification_cannot_replace_an_answer_already_spoken(client, monkeypatch):
    monkeypatch.setattr(agent.brain, "astream_tool", fake_model({
        "intent": "support", "answer": "Pets are allowed in Homes.", "clarification": "Which Homes?"}))
    sid = start(client)
    got = events(client.post("/housr/turn/stream", json={"session_id": sid, "message": "Pets allowed?", "voice": True}))
    assert [e["text"] for e in got if e["type"] == "sentence"] == ["Pets are allowed in Homes."]
    assert got[-1]["reply"].startswith("Pets are allowed in Homes.")
    assert "Which Homes" not in got[-1]["reply"]


def test_requirement_only_turns_stay_server_composed_and_unstreamed(client, monkeypatch):
    monkeypatch.setattr(agent.brain, "astream_tool", fake_model({
        "intent": "housing", "answer": "Great, noted.", "fields": {"city": "Pune"}}))
    sid = start(client)
    got = events(client.post("/housr/turn/stream", json={"session_id": sid, "message": "I need a place in Pune", "voice": True}))
    assert [e for e in got if e["type"] == "sentence"] == []
    assert got[-1]["type"] == "final" and "Great, noted" not in got[-1]["reply"]


def test_model_failure_still_ends_with_a_final_event(client, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("provider down")
    monkeypatch.setattr(agent.brain, "astream_tool", broken)
    sid = start(client)
    got = events(client.post("/housr/turn/stream", json={"session_id": sid, "message": "Pets allowed?", "voice": True}))
    assert got[-1]["type"] == "final" and got[-1]["ok"] is False


def _worker():
    import importlib
    return importlib.import_module("services.voice_agent.worker")


def _agent(worker, monkeypatch, synth):
    from types import SimpleNamespace
    monkeypatch.setattr(worker, "_housr_live_audio", synth)
    monkeypatch.setattr(worker.MehmanVoiceAgent, "_tts_pronunciation", staticmethod(lambda text: text))
    return SimpleNamespace(session=SimpleNamespace(tts=object()), session_id="s", reply_ready_at=None, api_ms=0,
                           _speakable=worker.HousrVoiceAgent._speakable)


def test_worker_plays_sentences_in_order_and_renders_later_ones_while_earlier_play(monkeypatch):
    import asyncio
    worker = _worker()
    started = []

    async def synth(tts, text):
        started.append(text)
        await asyncio.sleep(0.2 if "first" in text else 0.01)  # the long sentence finishes last
        yield f"{text}#1"
        yield f"{text}#2"

    async def sentences():
        for chunk in ("second sentence. ", "third one. "):
            yield chunk
            await asyncio.sleep(0.01)

    async def play():
        me = _agent(worker, monkeypatch, synth)
        return [f async for f in worker.HousrVoiceAgent._speak_streamed(me, "first sentence. ", sentences())]

    frames = asyncio.run(play())
    assert frames == ["first sentence.#1", "first sentence.#2", "second sentence.#1", "second sentence.#2",
                      "third one.#1", "third one.#2"]
    assert len(started) == 3


def test_worker_cancels_pending_synthesis_when_the_caller_interrupts(monkeypatch):
    import asyncio
    worker = _worker()
    cancelled = []

    async def synth(tts, text):
        try:
            yield text
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(text)
            raise

    async def sentences():
        yield "two. "
        await asyncio.sleep(30)

    async def play():
        me = _agent(worker, monkeypatch, synth)
        stream = worker.HousrVoiceAgent._speak_streamed(me, "one. ", sentences())
        assert await anext(stream) == "one."
        await stream.aclose()  # barge-in

    asyncio.run(asyncio.wait_for(play(), 5))
    assert "one." in cancelled


def test_worker_yields_before_final_and_does_not_repeat_spoken_prefix():
    import asyncio
    from app.voice.caller_turn import CallerTurn
    worker = _worker()

    async def check():
        final_allowed = asyncio.Event()
        class Response:
            def raise_for_status(self):
                pass
            async def aiter_lines(self):
                yield json.dumps({'type': 'sentence', 'text': 'Homes allow pets.'})
                await final_allowed.wait()
                yield json.dumps({'type': 'final', 'reply': 'Homes allow pets. Which city suits you?'})
        class Stream:
            async def __aenter__(self):
                return Response()
            async def __aexit__(self, *args):
                pass
        class Client:
            def stream(self, *args, **kwargs):
                return Stream()
        me = worker.HousrVoiceAgent('housr-stream-test')
        await me.client.aclose()
        me.client = Client()
        me.caller_turn.add('Do you allow pets?', True)
        stream = me.llm_node(None, None, None)
        assert await asyncio.wait_for(anext(stream), .5) == 'Homes allow pets. '
        assert not final_allowed.is_set()
        assert me.caller_turn.turn_id == 1
        me.caller_turn.add('In Bangalore', True)
        final_allowed.set()
        assert [chunk async for chunk in stream] == ['Which city suits you? ']
        assert me.caller_turn.text == 'In Bangalore'
        assert me.caller_turn.turn_id == 1
    asyncio.run(check())
