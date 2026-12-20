import asyncio
from types import SimpleNamespace

from app.session import SESSIONS
from app.voice import llm_claude, orchestrator
from app.voice.streaming_tts import EagerSentenceTokenizer


def test_partial_json_preserves_escapes_and_waits_for_unicode_character():
    decode = llm_claude._partial_speech_text
    assert decode('{"text": "Hello') == 'Hello'
    assert decode('{"text": "Hello\\') == 'Hello'
    assert decode('{"text": "Hello\\nworld') == 'Hello\nworld'
    assert decode('{"text": "Hi \\ud83d') == 'Hi '
    assert decode('{"text": "Hi \\ud83d\\ude00') == 'Hi 😀'
    assert decode('{"text":"He said \\"hello\\"."}') == 'He said "hello".'


def test_first_approved_sentence_released_before_model_finishes(monkeypatch):
    session_id = 'true-sentence-stream-test'
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)

    async def run():
        release = asyncio.Event()

        async def model(*args):
            yield {'type': 'speech_start'}
            yield {'type': 'speech', 'text': 'I can help you plan your stay. '}
            await release.wait()  # A whole-response buffer would deadlock here.
            yield {'type': 'speech', 'text': 'Which city would you like?'}

        monkeypatch.setattr(orchestrator, '_astream', model)
        stream = orchestrator.stream_turn(session_id, 'Hello there', voice=True)
        first = await asyncio.wait_for(anext(stream), .2)
        assert first.strip() == 'I can help you plan your stay.'
        release.set()
        rest = [text async for text in stream]
        assert rest == ['Which city would you like?']

    asyncio.run(run())


def test_streamed_price_is_still_blocked_without_tool_evidence(monkeypatch):
    session_id = 'stream-price-guard-test'
    SESSIONS.reset(session_id)
    orchestrator.reset_state(session_id)

    async def model(*args):
        yield {'type': 'speech_start'}
        yield {'type': 'speech', 'text': 'I can help with your stay. '}
        yield {'type': 'speech', 'text': 'The room is Rs. 98765. '}

    monkeypatch.setattr(orchestrator, '_astream', model)

    async def run():
        return [text async for text in orchestrator.stream_turn(session_id, 'Hello there', voice=True)]

    output = asyncio.run(run())
    assert any('I can help' in text for text in output)
    assert all('98765' not in text for text in output)


def test_sentence_tokenizer_does_not_wait_for_the_next_sentence():
    async def run():
        stream = EagerSentenceTokenizer().stream()
        stream.push_text('A short first sentence. ')
        token = await asyncio.wait_for(anext(stream), .1)
        assert token.token == 'A short first sentence.'
        stream.end_input()
        await stream.aclose()

    asyncio.run(run())


def test_native_speech_channel_is_an_exclusive_single_tool(monkeypatch):
    calls = []
    events = [
        SimpleNamespace(type='content_block_start', content_block=SimpleNamespace(type='tool_use', id='speech-1', name='speak_to_guest')),
        SimpleNamespace(type='content_block_delta', delta=SimpleNamespace(type='input_json_delta', partial_json='{"text":"Hello. ')),
        SimpleNamespace(type='content_block_delta', delta=SimpleNamespace(type='input_json_delta', partial_json='Which city?"}')),
        SimpleNamespace(type='content_block_stop'),
    ]

    class Stream:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def __aiter__(self):
            async def generate():
                for event in events: yield event
            return generate()
        async def get_final_message(self): return SimpleNamespace(usage=SimpleNamespace())

    def create(**kwargs):
        calls.append(kwargs)
        return Stream()

    monkeypatch.setattr(llm_claude, '_get_aclient', lambda: SimpleNamespace(messages=SimpleNamespace(stream=create)))

    async def run():
        return [event async for event in llm_claude.astream([{'role':'user','content':'Hello'}], [], stream_speech=True)]

    result = asyncio.run(run())
    assert calls[0]['tool_choice'] == {'type':'any','disable_parallel_tool_use':True}
    assert calls[0]['tools'][-1]['eager_input_streaming'] is True
    assert result[0] == {'type':'speech_start'}
    assert ''.join(event['text'] for event in result if event['type']=='speech') == 'Hello. Which city?'
    assert not any(event['type']=='tool' for event in result)


def test_voice_static_info_is_cached_but_live_prices_are_not():
    from app.domain.store import catalog
    from app.voice.voice_prompt import _catalog_choices
    _catalog_choices.cache_clear()
    prompt = _catalog_choices()
    for prop in catalog.list_properties():
        assert prop.name in prompt
        assert prop.area_highlights[0] in prompt
        assert prop.check_in_time in prompt
    assert 'base_rate_paise' not in prompt
    assert 'rooms_left' not in prompt
    assert 'payment_status' not in prompt
    assert _catalog_choices() is prompt
    assert _catalog_choices.cache_info().hits >= 1


def test_voice_static_facts_need_no_get_info_round_but_maps_still_work(monkeypatch):
    import copy
    from app.registry import REGISTRY
    schemas = REGISTRY.tool_schemas()
    original = copy.deepcopy(schemas)
    calls = []
    monkeypatch.setattr(llm_claude, 'astream', lambda messages, tools, **kw: calls.append(tools))
    orchestrator._astream([], schemas)
    tools = {s['function']['name']: s['function'] for s in calls[0]}
    assert not {'greeting', 'smalltalk', 'confirm_close'} & tools.keys()
    assert {'complaint', 'escalate_human', 'special_request'} <= tools.keys()
    assert tools['get_info']['parameters']['properties']['topic']['enum'] == ['directions']
    assert tools['get_info']['parameters']['required'] == ['property_id', 'topic']
    assert tools['quote_price'] == next(s['function'] for s in schemas if s['function']['name']=='quote_price')
    assert schemas == original


def test_compact_voice_keeps_booking_and_escalation_rules():
    from app.voice.voice_prompt import voice_system_prompt
    prompt = voice_system_prompt(today='2026-12-19')
    assert 'TODAY is 2026-12-19' in prompt
    assert len(prompt) < 14000
    for rule in ['Money comes only from tools', 'A hold is not confirmed',
                 'deposit_pct=100', 'two payment failures', 'one room upgrade nudge',
                 'Never ask for card', 'special_request', 'Re-quote']:
        assert rule in prompt
    assert 'WhatsApp-native' not in prompt
