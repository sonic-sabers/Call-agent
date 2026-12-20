"""Synthetic caller interruption check against the local Housr voice worker.

Starts a support question, interrupts spoken audio with a Pune housing enquiry,
and verifies audio cancellation, live captions and retained city/budget details.
Requires the API on port 8001 and the existing voice-provider credentials.
Run: PYTHONPATH=. .venv/bin/python scripts/smoke_housr_interrupt.py
"""
import argparse, asyncio, json, time
from array import array
import httpx, aiohttp
from livekit import rtc
from app.voice.greeting import prepare_spoken_text

async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--realtime', action='store_true')
    args = parser.parse_args()
    texts = ['What is the difference between coliving and Housr Homes?', 'Actually, I need a private room in Pune near Baner. My monthly budget is thirty five thousand rupees.']
    clips = []
    for text in texts:
        raw = await asyncio.to_thread(prepare_spoken_text, text)
        clips.append(array('h', [n for n in array('h', raw) for _ in range(2)]).tobytes())
    room = rtc.Room()
    source = rtc.AudioSource(48000, 1, queue_size_ms=40)
    tasks = []
    phase = 0
    last_sound = 0
    greeting = asyncio.Event()
    first_reply = asyncio.Event()
    pending = asyncio.Queue()
    audible = []
    interrupted_at = 0
    second_end = 0
    events = []
    caller_speaking = False

    @room.on('active_speakers_changed')
    def speakers_changed(speakers):
        nonlocal caller_speaking
        speaking = any(p.identity == room.local_participant.identity for p in speakers)
        if speaking and not caller_speaking:
            tasks.append(asyncio.create_task(room.local_participant.publish_data(
                b'\x01', reliable=True, topic='housr.interrupt')))
        caller_speaking = speaking

    async def listen(track):
        nonlocal last_sound
        async for ev in rtc.AudioStream(track):
            if max(map(abs, ev.frame.data), default=0) < 300:
                continue
            last_sound = time.monotonic()
            if phase == 0:
                greeting.set()
            elif phase == 1:
                first_reply.set()
            elif phase == 2:
                audible.append(last_sound)

    @room.on('track_subscribed')
    def sub(track, pub, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and pub.name != "background_audio":
            tasks.append(asyncio.create_task(listen(track)))

    async def mic():
        while True:
            try:
                pcm, done = pending.get_nowait()
            except asyncio.QueueEmpty:
                await source.capture_frame(rtc.AudioFrame(data=bytes(1920), sample_rate=48000, num_channels=1, samples_per_channel=960))
                continue
            for pos in range(0, len(pcm), 1920):
                await source.capture_frame(rtc.AudioFrame(data=pcm[pos:pos + 1920].ljust(1920, b'\x00'), sample_rate=48000, num_channels=1, samples_per_channel=960))
            await source.wait_for_playout()
            done.set()

    async def watch(ws, sid):
        async for message in ws:
            if message.type == aiohttp.WSMsgType.TEXT:
                ev = json.loads(message.data)
                if ev.get('session_id') == sid and ev['kind'] in ['user_interim', 'user', 'assistant', 'caller_speaking']:
                    events.append({'kind': ev['kind'], 'text': ev.get('payload', {}).get('text'), 'turn_id': ev.get('payload', {}).get('turn_id'), 'at': time.monotonic()})
    try:
        async with httpx.AsyncClient(base_url='http://127.0.0.1:8001', timeout=30) as http, aiohttp.ClientSession() as web:
            sid = (await http.post('/housr/sessions', json={'source': 'Browser test', 'mode': 'realtime' if args.realtime else 'cascade'})).json()['session_id']
            data = (await http.get('/housr/token', params={'session_id': sid})).json()
            async with web.ws_connect('http://127.0.0.1:8001/voice/ws') as ws:
                tasks.append(asyncio.create_task(watch(ws, sid)))
                await room.connect(data['url'], data['token'])
                await room.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track('synthetic-caller', source), rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
                tasks.append(asyncio.create_task(mic()))
                await asyncio.wait_for(greeting.wait(), 30)
                while time.monotonic() - last_sound < 0.8:
                    await asyncio.sleep(0.05)
                phase = 1
                done = asyncio.Event()
                await pending.put((clips[0], done))
                await asyncio.wait_for(done.wait(), 25)
                await asyncio.wait_for(first_reply.wait(), 30)
                await asyncio.sleep(0.4)
                phase = 2
                interrupted_at = time.monotonic()
                done = asyncio.Event()
                await pending.put((clips[1], done))
                await asyncio.wait_for(done.wait(), 25)
                second_end = time.monotonic()
                deadline = time.monotonic() + 15
                while True:
                    saved = (await http.get('/housr/sessions/' + sid)).json()
                    if saved['fields'].get('city') == 'Pune' and saved['fields'].get('budget'):
                        break
                    if time.monotonic() > deadline:
                        raise AssertionError('Interrupted requirements were lost')
                    await asyncio.sleep(0.25)
                heard = [t for t in audible if t <= second_end]
                previous = interrupted_at
                stop = None
                for timestamp in heard + [second_end]:
                    if timestamp - previous > 0.35:
                        stop = max(0, previous - interrupted_at)
                        break
                    previous = timestamp
                result = {'session_id': sid, 'old_reply_stopped_ms': round(stop * 1000) if stop is not None else None, 'fields': saved['fields'], 'score': saved['score'], 'caption_interim_events': sum((e['kind'] == 'user_interim' for e in events)), 'final_transcripts': [e['text'] for e in events if e['kind'] == 'user'], 'turns': saved['turns']}
                print(json.dumps(result, ensure_ascii=False, indent=2))
                assert stop is not None and stop < 1.2, 'Assistant did not stop promptly for the interruption'
                assert saved['fields']['city'] == 'Pune'
                assert any((any((area in (e['text'] or '').lower() for area in ('banar', 'baner', 'banner'))) for e in events if e['kind'] == 'user')), 'The locality was dropped from the committed transcript'
                if not args.realtime:
                    assert any((e['kind'] == 'user_interim' for e in events)), 'No live caller captions'
                caller_turn_ids = list(dict.fromkeys(e['turn_id'] for e in events if e['kind'] == 'user'))
                assert len(caller_turn_ids) >= 2 and None not in caller_turn_ids, 'Interruption reused the old caption turn'
                users = [turn['content'] for turn in saved['turns'] if turn['role'] == 'user']
                assert users[0] not in users[-1], 'The old utterance was appended to the interruption'
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await room.disconnect()
        await source.aclose()
if __name__ == '__main__':
    asyncio.run(main())
