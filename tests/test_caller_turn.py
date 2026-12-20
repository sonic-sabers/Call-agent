from types import SimpleNamespace
import asyncio

from app.voice.caller_turn import CallerTurn
from services.voice_agent import worker


def test_abandoned_housr_room_stops_waiting_for_a_caller():
    stopped = []
    async def wait():
        await asyncio.Event().wait()
    ctx = SimpleNamespace(wait_for_participant=wait, shutdown=lambda **kwargs: stopped.append(kwargs))
    assert asyncio.run(worker._wait_for_participant_or_exit(ctx, 'housr-empty', timeout=.01)) is None
    assert stopped == [{'reason':'Caller did not join'}]


def test_end_of_turn_follows_all_pending_transcripts(monkeypatch):
    from livekit.agents import stt
    kind = stt.SpeechEventType
    async def source(*args):
        for event in [kind.START_OF_SPEECH,kind.END_OF_SPEECH,kind.START_OF_SPEECH,
                      kind.FINAL_TRANSCRIPT,kind.RECOGNITION_USAGE,kind.END_OF_SPEECH,
                      kind.FINAL_TRANSCRIPT,kind.RECOGNITION_USAGE]:
            yield stt.SpeechEvent(type=event)
    monkeypatch.setattr(worker.Agent.default, 'stt_node', source)
    async def check():
        agent = worker.HousrVoiceAgent('housr-order')
        try:
            return [event.type async for event in agent.stt_node(None,None)]
        finally:
            await agent.aclose()
    events = asyncio.run(check())
    assert events.count(kind.FINAL_TRANSCRIPT)==2
    assert events.count(kind.END_OF_SPEECH)==1 and events[-1]==kind.END_OF_SPEECH


def test_new_caller_turn_does_not_reuse_the_previous_answer():
    turn = CallerTurn()
    turn.add("123", True)
    assert turn.text == "123"
    assert turn.consume() == "123"
    turn.add("456", False)
    turn.add("456", True)
    assert turn.text == "456"
    assert "123" not in turn.text


def test_fragments_before_a_reply_remain_one_caller_turn():
    turn = CallerTurn()
    turn.add("My...", True)
    turn.add("budget is 35000", True)
    assert turn.text == "My... budget is 35000"


def test_ready_reply_consumes_only_the_text_it_answered():
    turn = CallerTurn()
    turn.add('123', True)
    answered = turn.text
    turn.add('456', True)
    assert turn.consume(answered) == '123'
    assert turn.text == '456'


def test_same_answer_after_a_reply_is_a_new_turn_not_a_duplicate(monkeypatch):
    handlers = {}
    events = []
    class Session:
        def on(self, name):
            def register(handler):
                handlers[name] = handler
                return handler
            return register
    turn = CallerTurn()
    monkeypatch.setattr(worker, "_post_event", events.append)
    worker._attach_transcript(Session(), "housr-boundary", assistant=False, caller_turn=turn)
    speaking = SimpleNamespace(old_state="thinking", new_state="speaking")
    handlers["agent_state_changed"](speaking)
    handlers["user_input_transcribed"](SimpleNamespace(transcript="123", is_final=True))
    assert turn.consume() == "123"
    handlers["agent_state_changed"](speaking)
    handlers["user_input_transcribed"](SimpleNamespace(transcript="123", is_final=True))
    finals = [event for event in events if event["kind"] == "user"]
    assert len(finals) == 2
    assert [event["payload"]["turn_id"] for event in finals] == [0, 1]
    assert turn.text == "123"



def test_confirmation_uses_the_final_question_without_selecting_multiple_options():
    from app.voice.caller_turn import is_single_confirmation
    assert is_single_confirmation('The listing has a kitchen or kitchenette. Would Bangalore work for you?')
    assert is_single_confirmation('NCR options are in Gurugram. क्या Gurugram आपके लिए ठीक रहेगा?')
    assert is_single_confirmation('Did you mean Rs. 35,000?')
    assert not is_single_confirmation('Would you prefer a private room or twin sharing?')


def test_streaming_reply_separates_captions_before_fields_commit():
    turn = CallerTurn()
    turn.add('Private room in Bangalore', True)
    turn.begin_reply(turn.text)
    assert turn.turn_id == 1
    turn.add('My budget is 35000', True)
    # An interrupted request retains uncommitted requirements for interpretation.
    assert turn.text == 'Private room in Bangalore My budget is 35000'
    turn.consume('Private room in Bangalore')
    assert turn.turn_id == 1
    assert turn.text == 'My budget is 35000'
    turn.consume()
    assert turn.turn_id == 2
    assert turn.text == ''
