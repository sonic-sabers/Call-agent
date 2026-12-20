import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from livekit import rtc

from app.housr import audio_cache as cache
from services.voice_agent import worker


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'DIRECTORY', tmp_path)
    cache._MEMORY.clear()
    yield
    cache._MEMORY.clear()


def test_cache_is_bounded_persistent_and_expires(monkeypatch):
    for index in range(cache.MAX_ENTRIES + 2):
        cache.write(str(index), b'\0\0')
    assert len(cache._MEMORY) == 16
    assert len(list(cache.DIRECTORY.glob('*.pcm'))) == cache.MAX_ENTRIES
    cache._MEMORY.clear()
    assert cache.read('65') == b'\0\0'
    monkeypatch.setattr(cache.time, 'time', lambda: 10**12)
    assert cache.read('65') is None


def test_profile_changes_and_private_answers_cannot_hit(monkeypatch):
    approved = {'Who is this?'}
    key = cache.key_for('Who is this?', approved)
    assert cache.key_for('My budget is 35000', approved) is None
    for field, value in [('HOUSR_TTS_VOICE_ID', 'different-voice'), ('HOUSR_TTS_MODEL', 'different-model')]:
        with monkeypatch.context() as context:
            context.setenv(field, value)
            assert cache.key_for('Who is this?', approved) != key
    (cache.DIRECTORY / f'{key}.pcm').write_bytes(b'x')
    assert cache.read(key) is None


def test_tts_streams_once_then_reuses_complete_audio_and_never_caches_interruption(monkeypatch):
    from app.housr.agent import FLOW
    requests = []
    @asynccontextmanager
    async def synthesize(text, **kwargs):
        requests.append(text)
        async def events():
            for _ in range(4):
                frame=rtc.AudioFrame(data=b'\0\0' * 24000, sample_rate=24000, num_channels=1, samples_per_channel=24000)
                yield SimpleNamespace(frame=frame)
        yield events()
    monkeypatch.setattr(worker.HousrVoiceAgent, 'session', property(lambda _: SimpleNamespace(tts=SimpleNamespace(synthesize=synthesize))))
    async def text():
        yield FLOW['greeting']
    async def check():
        agent = worker.HousrVoiceAgent('housr-cache-test')
        try:
            interrupted = agent.tts_node(text(), None)
            await anext(interrupted)
            await interrupted.aclose()
            assert not list(cache.DIRECTORY.glob('*.pcm'))
            first = [bytes(frame.data) async for frame in agent.tts_node(text(), None)]
            second = [bytes(frame.data) async for frame in agent.tts_node(text(), None)]
            assert b''.join(first) == b''.join(second)
            assert len(requests) == 2  # interrupted + complete; warm playback has no TTS call
        finally:
            await agent.aclose()
    asyncio.run(check())


def test_live_housr_audio_format_matches_cached_playback():
    from app.voice.voice_config import build_tts
    tts = build_tts(conversational=True)
    assert tts.sample_rate == 24000
    assert tts.num_channels == 1


def test_cache_storage_failure_falls_back_to_live(tmp_path, monkeypatch):
    blocked = tmp_path / 'file'
    blocked.write_text('no directory')
    monkeypatch.setattr(cache, 'DIRECTORY', blocked)
    cache.write('test', b'\0\0')
    assert cache.read('test') is None


def test_one_word_audio_is_discarded_before_retry_and_full_reply_is_played():
    attempts=[]
    @asynccontextmanager
    async def synthesize(text,**kwargs):
        attempts.append(text)
        short=len(attempts)==1
        async def events():
            count=24000 if short else 96000
            frame=rtc.AudioFrame(data=(b'\x01\0' if short else b'\x02\0')*count,
                                 sample_rate=24000,num_channels=1,samples_per_channel=count)
            yield SimpleNamespace(frame=frame)
        yield events()
    async def check():
        return b''.join([bytes(frame.data) async for frame in worker._housr_live_audio(
            SimpleNamespace(synthesize=synthesize), 'Housr has properties in Bangalore, including HSR Layout, Marathahalli and other areas. Which area would you like to be near?')])
    audio=asyncio.run(check())
    assert len(attempts)==2
    assert audio==b'\x02\0'*96000  # Never play or cache the broken one-word prefix.


def test_repeated_empty_speech_fails_after_two_attempts_instead_of_hanging():
    attempts=[]
    @asynccontextmanager
    async def synthesize(text,**kwargs):
        attempts.append(text)
        async def events():
            if False: yield
        yield events()
    async def check():
        return [frame async for frame in worker._housr_live_audio(SimpleNamespace(synthesize=synthesize),'The Bangalore property options are ready.')]
    with pytest.raises(RuntimeError,match='incomplete audio'):
        asyncio.run(check())
    assert len(attempts)==2


def test_knowledge_and_pronunciation_changes_invalidate_audio(monkeypatch):
    approved = {'Housr is here.'}
    key = cache.key_for('Housr is here.', approved, rendered='हाउसर is here.')
    assert cache.key_for('Housr is here.', approved, rendered='हाउज़र is here.') != key
    monkeypatch.setattr(cache, 'KNOWLEDGE_VERSION', 'updated-policy')
    assert cache.key_for('Housr is here.', approved, rendered='हाउसर is here.') != key


def test_simultaneous_cold_requests_share_one_complete_generation(monkeypatch):
    requests = []
    async def synth(tts, text):
        requests.append(text)
        await asyncio.sleep(.05)
        for _ in range(4):
            yield rtc.AudioFrame(data=b'\x01\0' * 24000, sample_rate=24000,
                                 num_channels=1, samples_per_channel=24000)
    monkeypatch.setattr(worker, '_housr_live_audio', synth)
    async def check():
        from app.housr.agent import FLOW
        async def consume():
            return b''.join([bytes(frame.data) async for frame in worker._housr_cached_audio(object(), FLOW['greeting'])])
        results = await asyncio.gather(consume(), consume(), consume())
        assert results[0] == results[1] == results[2]
        assert len(requests) == 1
    asyncio.run(check())


def test_cancelled_producer_releases_fill_for_the_next_caller(monkeypatch):
    requests = []
    closed = []
    async def synth(tts, text):
        requests.append(text)
        try:
            yield rtc.AudioFrame(data=b'\x01\0' * 96000, sample_rate=24000,
                                 num_channels=1, samples_per_channel=96000)
            if len(requests) == 1:
                await asyncio.Event().wait()
        finally:
            closed.append(text)
    monkeypatch.setattr(worker, '_housr_live_audio', synth)
    async def check():
        from app.housr.agent import FLOW
        producer = worker._housr_cached_audio(object(), FLOW['greeting'])
        await anext(producer)
        await producer.aclose()
        assert closed and not list(cache.DIRECTORY.glob('*.pcm'))
        async def next_caller():
            return [f async for f in worker._housr_cached_audio(object(), FLOW['greeting'])]
        assert await asyncio.wait_for(next_caller(), .4)
        assert len(requests) == 2
    asyncio.run(check())


def test_memory_cache_is_safe_under_threaded_reads_and_writes():
    from concurrent.futures import ThreadPoolExecutor
    def access(i):
        key = str(i % 20)
        cache.write(key, b'\x01\0')
        value = cache.read(key)
        assert value in (None, b'\x01\0')
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(access, range(200)))
    assert len(cache._MEMORY) <= 16


def test_prewarm_uses_only_approved_public_replies(monkeypatch):
    seen = []
    async def stream(tts, text):
        seen.append(text)
        if False: yield
    async def close(): pass
    monkeypatch.setattr(worker, '_housr_cached_audio', stream)
    monkeypatch.setattr(worker.voice_config, 'build_tts', lambda **kwargs: SimpleNamespace(aclose=close))
    asyncio.run(worker._warm_housr_audio())
    assert 5 <= len(seen) <= cache.MAX_ENTRIES
    assert set(seen) <= worker._housr_approved_replies()
