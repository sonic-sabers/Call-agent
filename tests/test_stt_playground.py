import asyncio
import base64
import io
import json
from types import SimpleNamespace
import wave

from fastapi.testclient import TestClient
import pytest

from services.stt_playground import server


def audio(rate=24000, channels=1, seconds=0.02):
    target = io.BytesIO()
    with wave.open(target, 'wb') as wav:
        wav.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(b'\x01\x00' * int(rate * seconds) * channels)
    return target.getvalue()


def test_model_catalog_never_returns_credentials(monkeypatch):
    monkeypatch.setattr(server, 'api_key', lambda provider: 'test-secret')
    response = TestClient(server.app).get('/models')
    assert response.status_code == 200
    assert len(response.json()['models']) == 13
    assert 'test-secret' not in response.text
    assert all(model['available'] for model in response.json()['models'])


def test_wav_inspection_and_rejection():
    client = TestClient(server.app)
    info = client.post('/inspect', content=audio()).json()
    assert info['sample_rate'] == 24000
    assert info['pcm_bytes'] == 960
    assert client.post('/inspect', content=b'invalid').status_code == 422
    assert client.post('/inspect', content=audio(channels=2)).status_code == 422
    assert client.post('/inspect', content=audio(seconds=61)).status_code == 422


def test_one_recording_reaches_batch_provider_unchanged(monkeypatch):
    original = audio()
    monkeypatch.setattr(server, 'api_key', lambda provider: 'test-key')
    calls = []

    async def batch(model, wav, language):
        calls.append((wav, language))
        return {'ok': True, 'transcript': 'aguerta', 'raw_response': {'text': 'aguerta'}}

    monkeypatch.setattr(server, 'batch_transcribe', batch)
    response = TestClient(server.app).post('/run/openai-transcribe?language=en', content=original)
    assert response.json()['transcript'] == 'aguerta'
    assert calls == [(original, 'en')]
    assert response.json()['raw_response'] == {'text': 'aguerta'}


def test_unknown_model_and_missing_key_never_call_provider(monkeypatch):
    client = TestClient(server.app)
    monkeypatch.setattr(server, 'api_key', lambda provider: None)
    assert client.post('/run/unknown', content=audio()).status_code == 404
    assert client.post('/run/eleven-v3-live', content=audio()).status_code == 503


def test_stream_sends_exact_pcm_without_prompt_and_keeps_misrecognition(monkeypatch):
    sent = []
    queries = []
    pcm = b'\x01\x00' * 480

    class Socket:
        def __init__(self):
            self.events = asyncio.Queue()

        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def receive_json(self): return {'message_type': 'session_started'}

        async def send_json(self, event):
            sent.append(event)
            if event.get('commit'):
                await self.events.put(SimpleNamespace(type=server.aiohttp.WSMsgType.TEXT,
                    data=json.dumps({'message_type': 'committed_transcript', 'text': 'aguerta'})))

        async def receive(self, **kwargs): return await self.events.get()

    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def ws_connect(self, url, **kwargs):
            queries.append(kwargs['params'])
            return Socket()

    monkeypatch.setattr(server.aiohttp, 'ClientSession', Session)
    monkeypatch.setattr(server, 'api_key', lambda provider: 'test-key')
    result = asyncio.run(server.streaming_transcribe(server.BY_ID['eleven-v3-live'], pcm, 24000, .02, 'en', 'manual'))
    reconstructed = b''.join(base64.b64decode(event['audio_base_64']) for event in sent)
    assert reconstructed == pcm
    assert queries[0]['no_verbatim'] == 'false'
    assert 'keyterms' not in queries[0] and 'previous_text' not in queries[0]
    assert result['transcript'] == 'aguerta'
    assert result['raw_events'][-1]['event']['text'] == 'aguerta'
