import asyncio
from app.voice.speculation import Speculation
from app.voice.stt_elevenlabs import _TurnSession, _SemanticStream, SpeechStream


def test_draft_cannot_publish_or_execute_tools_and_only_exact_final_claims_it():
    async def run():
        cache = Speculation()
        generated = asyncio.Event()
        async def model():
            yield {'type':'tool','name':'take_payment','arguments':'{}'}
            generated.set()
            yield {'type':'speech','text':'Draft text.'}
        messages=[{'role':'user','content':'What is nearby?'}]
        cache.start('call',messages,[],model)
        await generated.wait()
        # No consumer runs until authoritative input and history match exactly.
        assert cache.take('call',[{'role':'user','content':'What is nearby tomorrow?'}],[]) is None
        cache.start('call',messages,[],model)
        stream=cache.take('call',messages,[])
        assert [ev async for ev in stream] == [
            {'type':'tool','name':'take_payment','arguments':'{}'},
            {'type':'speech','text':'Draft text.'},
        ]
        assert cache.take('call',messages,[]) is None
    asyncio.run(run())


def test_context_change_and_resumed_speech_discard_the_draft():
    async def run():
        cache=Speculation()
        cancelled=asyncio.Event()
        started=asyncio.Event()
        async def model():
            started.set()
            try: await asyncio.Event().wait()
            finally: cancelled.set()
            yield {}
        messages=[{'role':'user','content':'Agartala'}]
        cache.start('call',messages,[],model)
        await started.wait()
        assert cache.take('call',messages,[{'new':'schema'}]) is None
        await asyncio.wait_for(cancelled.wait(),.2)
        cache.start('call',messages,[],model)
        cache.cancel('call')
        assert cache.take('call',messages,[]) is None
    asyncio.run(run())


def test_semantic_url_preserves_raw_transcription_options():
    calls=[]
    class Session:
        def ws_connect(self,url,**kwargs):calls.append((url,kwargs))
    _TurnSession(Session()).ws_connect('wss://example.test/stt?model_id=scribe_v3_live&no_verbatim=false&commit_strategy=vad&language_code=en',headers={'auth':'test'})
    url,kw=calls[0]
    assert 'commit_strategy=turn_prediction' in url
    assert 'eager_end_of_turn_threshold=0.5' in url
    assert 'no_verbatim=false' in url
    assert 'language_code=en' in url
    assert kw=={'headers':{'auth':'test'}}


def test_semantic_events_only_start_drafts_and_commits_remain_unchanged(monkeypatch):
    drafts=[];resumed=[];raw=[]
    stream=object.__new__(_SemanticStream)
    stream._on_preflight=drafts.append
    stream._on_resumed=lambda:resumed.append(True)
    monkeypatch.setattr(SpeechStream,'_process_stream_event',lambda self,data:raw.append(data))
    stream._process_stream_event({'message_type':'eager_end_of_turn','text':'Agartala?'})
    stream._process_stream_event({'message_type':'turn_resumed'})
    final={'message_type':'committed_transcript_with_timestamps','text':'Agartala, please.'}
    stream._process_stream_event(final)
    assert drafts==['Agartala?'] and resumed==[True]
    assert raw==[final]
