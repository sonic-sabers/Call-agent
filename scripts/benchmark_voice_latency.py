"""Measure received reply audio, not transcript/UI render timing.

PYTHONPATH=. .venv/bin/python scripts/benchmark_voice_latency.py --wav /tmp/input.wav \
  --expected "Who's this?" --runs 3 --output /tmp/voice-benchmark.json

Input: mono, signed 16-bit PCM WAV at 48 kHz. Tests use independent rooms and
no booking/payment actions. Audio is streamed in real time with a 40ms queue.
"""
from __future__ import annotations
import argparse
from array import array
import asyncio
import json
import statistics
import time
import uuid
import wave
from pathlib import Path

import aiohttp
from livekit import api, rtc
from app.config import settings


async def trial(pcm: bytes, expected: str, api_url: str, trailing_silence: float) -> dict:
    name = 'cs-benchmark-' + uuid.uuid4().hex[:8]
    result = {'room': name, 'expected': expected, 'stack': settings.stt_provider + '/' + settings.stt_model}
    result['input_trailing_silence_ms'] = round(trailing_silence * 1000)
    room = rtc.Room()
    source = rtc.AudioSource(48000, 1, queue_size_ms=40)
    tasks = []
    connected_at = None
    last_sound = 0.0
    first_sound = asyncio.Event()
    first_reply = asyncio.Event()
    final_reply_text = asyncio.Event()
    request_speech = asyncio.Event()
    speech_end = None
    speech_start = None

    async def listen_audio(track):
        nonlocal last_sound
        async for event in rtc.AudioStream(track):
            if max(map(abs, event.frame.data), default=0) < 300:
                continue
            now = time.time()
            last_sound = now
            if speech_start is not None and speech_end is None:
                result.setdefault('reply_audio_during_input', True)
            if not first_sound.is_set():
                result['greeting_after_connect_ms'] = round((now - connected_at) * 1000)
                first_sound.set()
            if speech_end is not None and not first_reply.is_set():
                result['speech_end_to_received_audio_ms'] = round((now - speech_end) * 1000)
                result['first_reply_audio_at'] = now
                first_reply.set()

    @room.on('track_subscribed')
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            tasks.append(asyncio.create_task(listen_audio(track)))

    async def microphone():
        nonlocal speech_end, speech_start
        sent = False
        while True:
            if request_speech.is_set() and not sent:
                speech_start = time.time()
                for offset in range(0, len(pcm), 1920):
                    chunk = pcm[offset:offset + 1920]
                    await source.capture_frame(rtc.AudioFrame(data=chunk, sample_rate=48000,
                                                              num_channels=1, samples_per_channel=len(chunk)//2))
                await source.wait_for_playout()
                # Measure from the last audible input sample, not WAV EOF.
                speech_end = time.time() - trailing_silence
                result['speech_end_at'] = speech_end
                sent = True
            else:
                await source.capture_frame(rtc.AudioFrame(data=bytes(1920), sample_rate=48000,
                                                          num_channels=1, samples_per_channel=960))

    async def events(ws):
        async for message in ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            event = json.loads(message.data)
            if event.get('session_id') != name:
                continue
            kind, payload = event.get('kind'), event.get('payload', {})
            now = time.time()
            if kind == 'user' and speech_start is not None and payload.get('is_final') is True:
                result.setdefault('final_transcript_segments', []).append(payload.get('text'))
            if kind == 'user' and speech_start is not None and 'transcript' not in result:
                result['transcript'] = payload.get('text')
                if speech_end is not None:
                    result['speech_end_to_final_transcript_ms'] = round((now - speech_end) * 1000)
            if kind == 'assistant' and speech_start is not None and not payload.get('greeting'):
                result.setdefault('assistant_text_events', []).append({'text': payload.get('text'), 'at': now})
                # A response drafted for an earlier STT segment may be cancelled
                # before playback; do not keep its text over the later final turn.
                result['reply'] = payload.get('text')
                result['text_ready_at'] = payload.get('gen_ms', now*1000)/1000
                result['reply_text_complete_at'] = now
                final_reply_text.set()
            if kind == 'latency':
                result.setdefault('provider_metrics', []).append(payload)

    token = api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret).with_identity('benchmark').with_grants(
        api.VideoGrants(room_join=True, room=name)).to_jwt()
    try:
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(api_url.replace('http', 'ws', 1).rstrip('/') + '/ws') as ws:
                tasks.append(asyncio.create_task(events(ws)))
                await room.connect(settings.livekit_url, token)
                connected_at = time.time()
                track = rtc.LocalAudioTrack.create_audio_track('benchmark-mic', source)
                await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
                tasks.append(asyncio.create_task(microphone()))
                await asyncio.wait_for(first_sound.wait(), 20)
                # Let greeting finish; no overlap with the measured request.
                while time.time() - last_sound < 0.8:
                    await asyncio.sleep(0.05)
                request_speech.set()
                await asyncio.wait_for(first_reply.wait(), 30)
                try:
                    await asyncio.wait_for(final_reply_text.wait(), 5)
                except TimeoutError:
                    result['text_event_warning'] = 'No final reply text event within five seconds of first audio'
                await asyncio.sleep(0.5)
                if 'text_ready_at' in result:
                    result['text_ready_to_received_audio_ms'] = round((result['first_reply_audio_at'] - result['text_ready_at']) * 1000)
                if 'reply_text_complete_at' in result:
                    result['audio_before_final_text_event_ms'] = round((result['reply_text_complete_at'] - result['first_reply_audio_at']) * 1000)
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await room.disconnect()
        await source.aclose()
    return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wav', type=Path, required=True)
    parser.add_argument('--expected', required=True)
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--api-url', default='http://127.0.0.1:8010/voice')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with wave.open(str(args.wav), 'rb') as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (48000, 1, 2):
            raise ValueError('Expected mono 48kHz 16-bit PCM WAV')
        pcm = wav.readframes(wav.getnframes())
    samples = array('h', pcm)
    if not any(abs(sample) >= 300 for sample in samples):
        raise ValueError('Input WAV has no audible speech above the measurement threshold')
    last_audible = next(index for index in range(len(samples)-1, -1, -1) if abs(samples[index]) >= 300)
    trailing_silence = (len(samples)-1-last_audible)/48000
    results = []
    for _ in range(args.runs):
        item = await trial(pcm, args.expected, args.api_url, trailing_silence)
        results.append(item)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({'trials': results}, indent=2))
        print(json.dumps({key: value for key, value in item.items() if key != 'provider_metrics'}), flush=True)
    values = [item['speech_end_to_received_audio_ms'] for item in results if 'speech_end_to_received_audio_ms' in item]
    summary = {'runs': len(results), 'successful_audio_runs': len(values),
               'median_speech_end_to_audio_ms': round(statistics.median(values)) if values else None,
               'min_ms': min(values) if values else None, 'max_ms': max(values) if values else None}
    args.output.write_text(json.dumps({'summary': summary, 'trials': results}, indent=2))
    print(json.dumps(summary), flush=True)

if __name__ == '__main__':
    asyncio.run(main())
