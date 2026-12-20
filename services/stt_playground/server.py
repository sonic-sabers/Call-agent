"""Direct-provider STT bench. No LiveKit, LLM, TTS, prompts, or word replacements.

Standalone: .venv/bin/uvicorn services.stt_playground.server:app --port 8011
Also mounted at /stt in the main application. Audio is held in memory only.
"""
from __future__ import annotations

import asyncio
from array import array
import base64
import io
import json
import math
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings

WEB = Path(__file__).resolve().parents[2] / 'web'
app = FastAPI(title='Raw STT playground')
MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Model:
    id: str
    provider: str
    model: str
    transport: str
    legacy: bool = False


MODELS = [
    Model('eleven-v3-live', 'elevenlabs', 'scribe_v3_live', 'stream'),
    Model('eleven-v2-realtime', 'elevenlabs', 'scribe_v2_realtime', 'stream'),
    Model('deepgram-nova3', 'deepgram', 'nova-3', 'stream'),
    Model('deepgram-nova2', 'deepgram', 'nova-2', 'stream'),
    Model('deepgram-flux-en', 'deepgram', 'flux-general-en', 'flux'),
    Model('deepgram-flux-multi', 'deepgram', 'flux-general-multi', 'flux'),
    Model('openai-live', 'openai', 'gpt-live-transcribe', 'stream'),
    Model('eleven-v3', 'elevenlabs', 'scribe_v3', 'batch'),
    Model('eleven-v2', 'elevenlabs', 'scribe_v2', 'batch'),
    Model('openai-transcribe', 'openai', 'gpt-transcribe', 'batch'),
    Model('openai-4o', 'openai', 'gpt-4o-transcribe', 'batch', True),
    Model('openai-mini', 'openai', 'gpt-4o-mini-transcribe', 'batch', True),
    Model('openai-whisper', 'openai', 'whisper-1', 'batch', True),
]
BY_ID = {model.id: model for model in MODELS}


def api_key(provider: str) -> str | None:
    return {'elevenlabs': settings.elevenlabs_api_key,
            'deepgram': settings.deepgram_api_key, 'openai': settings.openai_api_key}[provider]


def read_wav(data: bytes) -> tuple[bytes, int, float]:
    try:
        with wave.open(io.BytesIO(data), 'rb') as wav:
            rate = wav.getframerate()
            if (wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (1, 2, 'NONE'):
                raise ValueError('Use uncompressed mono 16-bit PCM WAV.')
            if rate not in {8000, 16000, 24000, 48000}:
                raise ValueError('Use 8, 16, 24, or 48 kHz PCM. The recorder uses 24 kHz for all models.')
            frames = wav.getnframes()
            duration = frames / rate
            if duration <= 0 or duration > 60:
                raise ValueError('Record between 0 and 60 seconds of audio.')
            pcm = wav.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError('WAV data is truncated.')
            return pcm, rate, duration
    except (wave.Error, EOFError) as exc:
        raise ValueError('Upload a PCM WAV file, or use the microphone recorder.') from exc


@app.get('/')
async def index():
    return FileResponse(WEB / 'stt.html', headers={'Cache-Control': 'no-store'})


@app.get('/models')
async def models():
    return {'models': [{**model.__dict__, 'available': bool(api_key(model.provider))} for model in MODELS],
            'audio_limit_seconds': 60, 'default_rate': 24000}


@app.post('/inspect')
async def inspect_audio(request: Request):
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_BYTES: raise HTTPException(413, 'Recording exceeds 4 MB')
    try:
        pcm, rate, duration = read_wav(bytes(data))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    samples = array('h', pcm)
    peak = max(map(abs, samples), default=0) / 32768
    return {'sample_rate': rate, 'channels': 1, 'pcm_bytes': len(pcm),
            'duration_seconds': duration, 'peak_dbfs': round(20*math.log10(peak), 1) if peak else -100}


async def batch_transcribe(model: Model, wav: bytes, language: str) -> dict:
    key = api_key(model.provider)
    data = {'model': model.model} if model.provider == 'openai' else {
        'model_id': model.model, 'no_verbatim': 'false', 'tag_audio_events': 'false'}
    if language != 'auto':
        data['language' if model.provider == 'openai' else 'language_code'] = language.split('-')[0]
    url = 'https://api.openai.com/v1/audio/transcriptions' if model.provider == 'openai' else 'https://api.elevenlabs.io/v1/speech-to-text'
    headers = {'Authorization': 'Bearer ' + key} if model.provider == 'openai' else {'xi-api-key': key}
    started = time.perf_counter()
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(url, headers=headers, data=data, files={'file': ('recording.wav', wav, 'audio/wav')})
    elapsed = round((time.perf_counter()-started)*1000)
    try:
        raw = response.json()
    except ValueError:
        raw = {'body': response.text}
    return {'ok': response.is_success, 'transcript': raw.get('text', '') if response.is_success else '',
            'raw_response': raw, 'http_status': response.status_code,
            'request_ms': elapsed, 'mode': 'batch upload', 'request_config': data}


async def streaming_transcribe(model: Model, pcm: bytes, rate: int, duration: float,
                               language: str, commit: str) -> dict:
    key = api_key(model.provider)
    params: dict[str, Any] = {}
    configuration: dict[str, Any] = {}
    if model.provider == 'elevenlabs':
        url = 'wss://api.elevenlabs.io/v1/speech-to-text/realtime'
        headers = {'xi-api-key': key}
        params = {'model_id': model.model, 'audio_format': f'pcm_{rate}',
                  'commit_strategy': 'manual' if commit == 'manual' else 'vad',
                  'no_verbatim': 'false'}
        if commit != 'manual':
            params['vad_silence_threshold_secs'] = '0.4'
        if language != 'auto': params['language_code'] = language.split('-')[0]
    elif model.provider == 'deepgram':
        url = 'wss://api.deepgram.com/v2/listen' if model.transport == 'flux' else 'wss://api.deepgram.com/v1/listen'
        headers = {'Authorization': 'Token ' + key}
        params = {'model': model.model, 'encoding': 'linear16', 'sample_rate': str(rate)}
        if model.transport == 'flux':
            if model.model.endswith('multi') and language != 'auto': params['language_hint'] = language.split('-')[0]
        else:
            params.update({'language': 'multi' if language == 'auto' else language,
                           'interim_results': 'true', 'smart_format': 'false', 'numerals': 'false',
                           'punctuate': 'false', 'filler_words': 'true',
                           'endpointing': 'false' if commit == 'manual' else '300'})
    else:
        if rate != 24000:
            raise ValueError('OpenAI realtime requires 24 kHz. Record at 24 kHz to compare the same audio without server resampling.')
        url = 'wss://api.openai.com/v1/realtime'
        headers = {'Authorization': 'Bearer ' + key}
        params = {'intent': 'transcription'}
        transcription = {'model': model.model}
        if language != 'auto': transcription['language'] = language.split('-')[0]
        configuration = {'type': 'session.update', 'session': {'type': 'transcription', 'audio': {'input': {
            'format': {'type': 'audio/pcm', 'rate': 24000},
            'transcription': transcription, 'turn_detection': None, 'noise_reduction': None}}}}
    result: dict[str, Any] = {'ok': True, 'mode': 'streaming replay 1x', 'raw_events': [], 'segments': [],
                              'request_config': {'query': params, 'session': configuration or None},
                              'commit_mode': 'manual' if model.provider == 'openai' else commit}
    request_start = time.perf_counter()
    audio_end = None
    replay_start = None
    last_final_at = None
    first_partial = None
    done = asyncio.Event()
    task = None

    def collect(event: dict):
        nonlocal last_final_at, first_partial
        now = time.perf_counter()
        result['raw_events'].append({'at_ms': round((now-request_start)*1000), 'event': event})
        kind = event.get('message_type') or event.get('type')
        text, final = '', False
        if model.provider == 'elevenlabs':
            text = event.get('text', '')
            final = kind in {'committed_transcript', 'committed_transcript_with_timestamps'}
            if kind and ('error' in kind or kind in {'auth_error', 'quota_exceeded'}):
                raise RuntimeError(json.dumps(event))
        elif model.provider == 'deepgram':
            if kind == 'Results':
                alternatives = event.get('channel', {}).get('alternatives', [])
                text = alternatives[0].get('transcript', '') if alternatives else ''
                final = bool(event.get('is_final'))
            elif kind == 'TurnInfo':
                text = event.get('transcript', '')
                final = event.get('event') == 'EndOfTurn'
            elif kind in {'Error', 'FatalError'}:
                raise RuntimeError(json.dumps(event))
        else:
            if kind == 'conversation.item.input_audio_transcription.delta': text = event.get('delta', '')
            if kind == 'conversation.item.input_audio_transcription.completed':
                text, final = event.get('transcript', ''), True
            if kind in {'error', 'conversation.item.input_audio_transcription.failed'}:
                raise RuntimeError(json.dumps(event))
        if text and first_partial is None and replay_start is not None:
            first_partial = now
        if final and text:
            result['segments'].append(text)
            last_final_at = now
            if audio_end is not None and model.provider != 'deepgram': done.set()
            if audio_end is not None and model.transport == 'flux': done.set()
        if kind == 'Metadata' and audio_end is not None: done.set()

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=duration+40)) as client:
        async with client.ws_connect(url, params=params, headers=headers, max_msg_size=8*1024*1024) as ws:
            # Wait for explicit ready/configuration events where the API provides them.
            if model.provider in {'elevenlabs', 'openai'}:
                event = await asyncio.wait_for(ws.receive_json(), 12)
                collect(event)
                if model.provider == 'elevenlabs' and event.get('message_type') != 'session_started':
                    raise RuntimeError(json.dumps(event))
                if model.provider == 'openai':
                    await ws.send_json(configuration)
                    while True:
                        event = await asyncio.wait_for(ws.receive_json(), 12)
                        collect(event)
                        if event.get('type') == 'session.updated': break
            result['connection_ms'] = round((time.perf_counter()-request_start)*1000)
            replay_start = time.perf_counter()

            async def send_audio():
                nonlocal audio_end
                chunk_samples = int(rate * (0.08 if model.transport == 'flux' else 0.05))
                for offset in range(0, len(pcm), chunk_samples*2):
                    target = replay_start + offset/(rate*2)
                    await asyncio.sleep(max(0, target-time.perf_counter()))
                    chunk = pcm[offset:offset+chunk_samples*2]
                    if model.provider == 'elevenlabs':
                        await ws.send_json({'message_type': 'input_audio_chunk', 'audio_base_64': base64.b64encode(chunk).decode(), 'sample_rate': rate, 'commit': False})
                    elif model.provider == 'openai':
                        await ws.send_json({'type': 'input_audio_buffer.append', 'audio': base64.b64encode(chunk).decode()})
                    else: await ws.send_bytes(chunk)
                await asyncio.sleep(max(0, replay_start+duration-time.perf_counter()))
                audio_end = time.perf_counter()
                if model.provider == 'openai':
                    await ws.send_json({'type': 'input_audio_buffer.commit'})
                elif model.provider == 'elevenlabs' and commit == 'manual':
                    await ws.send_json({'message_type': 'input_audio_chunk', 'audio_base_64': '', 'sample_rate': rate, 'commit': True})
                elif model.provider == 'deepgram' and commit == 'manual':
                    await ws.send_json({'type': 'ForceEndTurn' if model.transport == 'flux' else 'CloseStream'})
                else:
                    # Explicit test padding allows provider VAD to decide turn end.
                    result['vad_silence_padding_ms'] = 2000
                    for _ in range(40):
                        if done.is_set(): return
                        silence = bytes(rate//20*2)
                        if model.provider == 'elevenlabs':
                            await ws.send_json({'message_type': 'input_audio_chunk', 'audio_base_64': base64.b64encode(silence).decode(), 'sample_rate': rate, 'commit': False})
                        else: await ws.send_bytes(silence)
                        await asyncio.sleep(0.05)
                    if model.provider == 'deepgram':
                        await ws.send_json({'type': 'ForceEndTurn' if model.transport == 'flux' else 'CloseStream'})

            task = asyncio.create_task(send_audio())
            try:
                async with asyncio.timeout(duration+20):
                    while not done.is_set():
                        message = await ws.receive(timeout=duration+15)
                        if message.type == aiohttp.WSMsgType.TEXT:
                            collect(json.loads(message.data))
                        elif message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}:
                            break
                        elif message.type == aiohttp.WSMsgType.ERROR:
                            raise RuntimeError('Provider WebSocket failed')
                    await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    result['transcript'] = ' '.join(result['segments'])
    result['request_ms'] = round((time.perf_counter()-request_start)*1000)
    result['first_text_from_replay_start_ms'] = round((first_partial-replay_start)*1000) if first_partial else None
    result['final_after_last_audio_ms'] = round((last_final_at-audio_end)*1000) if last_final_at and audio_end else None
    if not result['segments']:
        result.update(ok=False, error='Provider returned no final transcript. Inspect raw events.')
    return result


@app.post('/run/{model_id}')
async def run(model_id: str, request: Request, language: str = 'en', commit: str = 'manual'):
    model = BY_ID.get(model_id)
    if model is None: raise HTTPException(404, 'Unknown model')
    if not api_key(model.provider): raise HTTPException(503, f'{model.provider} API key is not configured')
    if commit not in {'manual', 'vad'}: raise HTTPException(422, 'commit must be manual or vad')
    if len(language) > 16 or not all(c.isalpha() or c == '-' for c in language):
        raise HTTPException(422, 'Use a language code or auto')
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > MAX_BYTES: raise HTTPException(413, 'Recording exceeds 4 MB')
    try:
        pcm, rate, duration = read_wav(bytes(data))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        if model.transport == 'batch':
            result = await batch_transcribe(model, bytes(data), language)
        else:
            result = await streaming_transcribe(model, pcm, rate, duration, language, commit)
    except (httpx.HTTPError, aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
        result = {'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'transcript': ''}
    result.update(model_id=model.id, provider=model.provider, model=model.model,
                  audio={'sample_rate': rate, 'channels': 1, 'pcm_bytes': len(pcm), 'duration_seconds': duration})
    # Never return request headers or credentials. Provider bodies remain otherwise untouched.
    serialized = json.dumps(result)
    for provider in {'elevenlabs', 'deepgram', 'openai'}:
        secret = api_key(provider)
        if secret: serialized = serialized.replace(secret, '[credential]')
    return JSONResponse(json.loads(serialized), headers={'Cache-Control': 'no-store'})


app.mount('/assets', StaticFiles(directory=WEB), name='assets')
