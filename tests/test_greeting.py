import asyncio
from dataclasses import replace
from types import SimpleNamespace

from app.voice import greeting, voice_config


def test_greeting_cache_reuses_audio_and_refreshes_on_voice_change(tmp_path, monkeypatch):
    monkeypatch.setattr(greeting.tempfile, "gettempdir", lambda: str(tmp_path))
    calls = []
    pcm = b"\x01\x00" * 1000

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(content=pcm, raise_for_status=lambda: None)

    monkeypatch.setattr(greeting.httpx, "post", post)
    assert greeting.prepare_greeting() == pcm
    assert greeting.prepare_greeting() == pcm
    assert len(calls) == 1
    assert calls[0][1]["json"]["apply_language_text_normalization"] is False
    monkeypatch.setattr(greeting, "settings", replace(greeting.settings, tts_voice_id="other-voice"))
    assert greeting.prepare_greeting() == pcm
    assert len(calls) == 2


def test_cached_greeting_frames_preserve_audio_including_last_short_frame():
    pcm = b"\x01\x00" * 1001

    async def collect():
        return [frame async for frame in greeting.greeting_frames(pcm)]

    frames = asyncio.run(collect())
    assert b"".join(bytes(frame.data) for frame in frames) == pcm
    assert [frame.samples_per_channel for frame in frames] == [480, 480, 41]
    assert all(frame.sample_rate == 24000 and frame.num_channels == 1 for frame in frames)


def test_cascade_llm_transport_initializes(monkeypatch):
    monkeypatch.setattr(voice_config, "settings", replace(voice_config.settings, anthropic_api_key="test-key"))
    async def check():
        llm = voice_config.build_llm()
        await llm.aclose()

    asyncio.run(check())


def test_greeting_endpoint_serves_decodable_wav(monkeypatch):
    import io
    import wave
    from fastapi.testclient import TestClient
    from services.api.server import app

    pcm = b"\x01\x00" * 1000
    monkeypatch.setattr(greeting, "prepare_greeting", lambda: pcm)
    response = TestClient(app).get("/greeting.wav")
    assert response.status_code == 200
    assert response.headers["X-Greeting-Text"] == greeting.GREETING
    with wave.open(io.BytesIO(response.content), "rb") as wav:
        assert wav.getframerate() == 24000
        assert wav.getnchannels() == 1
        assert wav.readframes(wav.getnframes()) == pcm


def test_fast_replies_only_match_complete_standalone_questions():
    from app.voice.fast_replies import fast_reply, HELP_REPLY, IDENTITY_REPLY
    assert fast_reply('What can you help me with?') == HELP_REPLY
    assert fast_reply("Who's this?") == IDENTITY_REPLY
    assert fast_reply("Who's this and can I book Agartala?") is None
    assert fast_reply('What can you help me with tomorrow in Agartala?') is None
    assert fast_reply('Who is who?') is None


def test_cached_reply_bypasses_remote_tts_but_extra_text_is_preserved(monkeypatch):
    from services.voice_agent import worker
    from app.voice.fast_replies import IDENTITY_REPLY
    pcm=b'\x01\x00'*1001
    monkeypatch.setitem(greeting.PREPARED_REPLIES,IDENTITY_REPLY,pcm)
    calls=[]
    async def remote(self,text,model_settings):
        calls.extend([chunk async for chunk in text])
        yield 'remote-frame'
    monkeypatch.setattr(worker.Agent.default,'tts_node',remote)
    monkeypatch.setattr(worker,'_post_event',lambda event:None)
    async def run(extra=False):
        async def text():
            yield IDENTITY_REPLY
            if extra: yield ' Here is more information.'
        agent=worker.MehmanVoiceAgent('cached-reply-test')
        return [frame async for frame in agent.tts_node(text(),None)]
    frames=asyncio.run(run())
    assert not calls
    assert b''.join(bytes(frame.data) for frame in frames)==pcm
    assert asyncio.run(run(extra=True))==['remote-frame']
    assert 'Here is more information.' in ''.join(calls)
