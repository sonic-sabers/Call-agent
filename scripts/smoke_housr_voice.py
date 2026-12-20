"""Real synthetic caller -> LiveKit/STT -> Housr -> TTS -> saved lead smoke test.

Runs only against an already-running local API and voice worker. Uses fixed
fictional requirements, not the system microphone. Requires voice credentials.
PYTHONPATH=. .venv/bin/python scripts/smoke_housr_voice.py --language hi
"""
from __future__ import annotations

import argparse
from array import array
import asyncio
import json
import re
import time

import httpx
from livekit import rtc

from app.voice.greeting import prepare_spoken_text


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default="http://127.0.0.1:8001")
    parser.add_argument("--language", choices=["en", "hi"], default="en")
    args = parser.parse_args()
    caller = (
        "मुझे गुरुग्राम में Cyber City के पास private room चाहिए। मेरा budget पैंतीस हज़ार रुपये है। इसी महीने move in करना है। कोई और preference नहीं है।"
        if args.language == "hi" else
        "I need a private room in Bangalore, near HSR Layout. My budget is thirty five thousand rupees. I want to move in this month. No other preferences."
    )
    pcm24 = await asyncio.to_thread(prepare_spoken_text, caller)
    pcm = array("h", [sample for sample in array("h", pcm24) for _ in range(2)]).tobytes()
    room = rtc.Room()
    source = rtc.AudioSource(48000, 1, queue_size_ms=40)
    tasks = []
    greeting = asyncio.Event()
    reply_audio = asyncio.Event()
    play = asyncio.Event()
    sent = False
    last_sound = 0.0
    speech_end = 0.0
    reply_at = 0.0

    async def listen(track):
        nonlocal last_sound, reply_at
        async for event in rtc.AudioStream(track):
            if max(map(abs, event.frame.data), default=0) <= 300:
                continue
            last_sound = time.monotonic()
            if sent:
                if not reply_audio.is_set():
                    reply_at = last_sound
                reply_audio.set()
            else:
                greeting.set()

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_AUDIO and publication.name != "background_audio":
            tasks.append(asyncio.create_task(listen(track)))

    async def microphone():
        nonlocal sent, speech_end
        played = False
        while True:
            if play.is_set() and not played:
                for offset in range(0, len(pcm), 1920):
                    chunk = pcm[offset:offset + 1920].ljust(1920, b"\0")
                    await source.capture_frame(rtc.AudioFrame(data=chunk, sample_rate=48000,
                                                              num_channels=1, samples_per_channel=960))
                await source.wait_for_playout()
                sent = True
                speech_end = time.monotonic()
                played = True
            else:
                await source.capture_frame(rtc.AudioFrame(data=bytes(1920), sample_rate=48000,
                                                          num_channels=1, samples_per_channel=960))

    try:
        async with httpx.AsyncClient(base_url=args.api_url, timeout=30) as http:
            response = await http.post("/housr/sessions", json={"source": "Browser test"})
            response.raise_for_status()
            sid = response.json()["session_id"]
            response = await http.get("/housr/token", params={"session_id": sid})
            response.raise_for_status()
            data = response.json()
            await room.connect(data["url"], data["token"])
            track = rtc.LocalAudioTrack.create_audio_track("synthetic-caller", source)
            await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
            tasks.append(asyncio.create_task(microphone()))
            await asyncio.wait_for(greeting.wait(), 30)
            while time.monotonic() - last_sound < 1:
                await asyncio.sleep(.1)
            play.set()
            await asyncio.wait_for(reply_audio.wait(), 60)
            response = await http.get("/housr/sessions/" + sid)
            response.raise_for_status()
            saved = response.json()
            # Recognition may commit a multi-sentence caller turn in segments. Wait
            # for the final segment's durable result, not an earlier reply.
            deadline = time.monotonic() + 15
            while not saved["closed"] and time.monotonic() < deadline:
                await asyncio.sleep(.25)
                saved = (await http.get("/housr/sessions/" + sid)).json()
            evidence = {"session_id": sid, "language": args.language,
                        "greeting_audio_received": greeting.is_set(),
                        "reply_audio_received": reply_audio.is_set(),
                        "speech_end_to_reply_audio_ms": round((reply_at - speech_end) * 1000),
                        "score": saved["score"], "fields": saved["fields"], "turns": saved["turns"]}
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
            expected_city = "Gurugram" if args.language == "hi" else "Bangalore"
            assert saved["fields"].get("city") == expected_city, "City was not captured correctly"
            assert saved["qualified"] and saved["closed"], "The full spoken requirement did not complete"
            assert saved["score"] == 100
            assert re.sub(r"\D", "", saved["fields"]["budget"]) == "35000", "Budget was misheard or misinterpreted"
            assert all(turn["content"].count("?") <= 1 for turn in saved["turns"] if turn["role"] == "assistant")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await room.disconnect()
        await source.aclose()


if __name__ == "__main__":
    asyncio.run(main())
