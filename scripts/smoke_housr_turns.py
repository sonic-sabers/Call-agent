"""Verify separate voice turns and latency through a full Housr qualification.

Uses fictional synthesized caller audio, never the system microphone.
Run: PYTHONPATH=. .venv/bin/python scripts/smoke_housr_turns.py
"""
from array import array
import argparse
import asyncio
import json
import re
import time

import aiohttp
import httpx
from livekit import rtc

from app.voice.greeting import prepare_spoken_text
from app.housr.early_answer import is_standalone_filler


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument("--actual-hindi", action="store_true")
    scenario.add_argument("--identity", action="store_true")
    scenario.add_argument("--multilingual", action="store_true")
    scenario.add_argument("--locations", action="store_true")
    scenario.add_argument("--playback", action="store_true")
    scenario.add_argument("--native-qa", action="store_true")
    parser.add_argument("--realtime", action="store_true", help="Use the opt-in native audio trial")
    parser.add_argument("--max-latency-ms", type=int,
                        help="Fail if any caller-speech-end to received reply exceeds this target")
    args = parser.parse_args()
    messages = ["I need a private room in Bangalore.", "H S R Layout.",
                "Thirty five thousand rupees.", "This month.", "No other preferences."]
    if args.actual_hindi:
        messages = ["Hi, तुम कौन हो?", "अ, मैं, अ, बेंगलुरु में क्या-क्या options हैं तुम्हारे पास?",
                    "अ, कोरमंगला ठीक लग रहा है वैसे तो मेरे को।", "लगभग 5,000.", "अ, अगले हफ्ते।"]
    if args.identity:
        messages = ["Hi, who is this?", "Who is this?"]
    if args.multilingual:
        messages = ["Hi, कौन हो तुम?", "Who is this?",
                    "मुझे बैंगलोर में H S R Layout के पास private room चाहिए। मेरा budget पैंतीस हज़ार रुपये है।",
                    "I want to move in this month, and please reply in English.", "No other preferences."]
    if args.locations:
        messages = ["तुम हो कौन?", "Okay, कहाँ कहाँ पर properties हैं?", "बैंगलोर में कहाँ कहाँ पे?"]
    if args.playback:
        messages = ["Hi, um", "Who are you?", "So what all properties do you have in Bangalore?",
                    "Hello are you there?", "Can I cook in Housr Homes, and do I get meals included too?"]
    if args.native_qa:
        messages = ["Hi, who is this?", "I want to book a room, तो मेरे पास क्या-क्या options हैं?",
                    "मैं I think गोवा, गोवा में है क्या?", "What properties do you have in Bangalore?",
                    "मेरे साथ partner और dog है, meals भी included चाहिए। क्या Housr Homes सही रहेगा?"]
    clips = []
    for text in messages:
        raw = await asyncio.to_thread(prepare_spoken_text, text)
        samples = array("h", [sample for sample in array("h", raw) for _ in range(2)])
        last = next(i for i in range(len(samples) - 1, -1, -1) if abs(samples[i]) >= 300)
        clips.append((samples.tobytes(), (len(samples) - last - 1) / 48000))
    room = rtc.Room()
    source = rtc.AudioSource(48000, 1, queue_size_ms=40)
    tasks = []
    pending = asyncio.Queue()
    audio_seen = asyncio.Event()
    ambient_seen = asyncio.Event()
    response_seen = asyncio.Event()
    assistant_finished = asyncio.Event()
    final_seen = asyncio.Event()
    reply_started = asyncio.Event()
    expected_reply_turn = None
    listening_for_reply = False
    first_reply_at = 0.0
    last_audio_at = 0.0
    finals = []
    rows = []
    saved_user_count = 0
    noise_hint_sent = False

    async def listen(track):
        nonlocal first_reply_at, last_audio_at, noise_hint_sent
        async for item in rtc.AudioStream(track):
            if max(map(abs, item.frame.data), default=0) < 300:
                continue
            last_audio_at = time.monotonic()
            audio_seen.set()
            if listening_for_reply and (args.realtime or reply_started.is_set()) and not response_seen.is_set():
                first_reply_at = last_audio_at
                response_seen.set()
                if args.playback and len(rows) == 2 and not noise_hint_sent:
                    noise_hint_sent = True
                    # Mimic a false browser speaker/noise event, without caller speech.
                    await room.local_participant.publish_data(b'\x01', reliable=True, topic='housr.interrupt')

    async def listen_ambience(track):
        async for item in rtc.AudioStream(track):
            if max(map(abs, item.frame.data), default=0) > 3:
                ambient_seen.set()

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        tasks.append(asyncio.create_task(listen_ambience(track) if publication.name == "background_audio" else listen(track)))

    async def microphone():
        while True:
            try:
                pcm, done = pending.get_nowait()
            except asyncio.QueueEmpty:
                await source.capture_frame(rtc.AudioFrame(data=bytes(1920), sample_rate=48000,
                                                          num_channels=1, samples_per_channel=960))
                continue
            for offset in range(0, len(pcm), 1920):
                await source.capture_frame(rtc.AudioFrame(data=pcm[offset:offset + 1920].ljust(1920, b"\0"),
                                                          sample_rate=48000, num_channels=1, samples_per_channel=960))
            await source.wait_for_playout()
            done.set_result(time.monotonic())

    async def captions(ws, sid):
        nonlocal expected_reply_turn
        async for message in ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            event = json.loads(message.data)
            if event.get("session_id") != sid:
                continue
            if event.get("kind") == "assistant_speaking":
                assistant_finished.clear()
                if event['payload'].get('turn_id') == expected_reply_turn:
                    reply_started.set()
            elif event.get("kind") == "assistant_finished" and event["payload"].get("new_state") == "listening":
                assistant_finished.set()
            elif event.get("kind") == "user":
                finals.append(event["payload"])
                expected_reply_turn = event['payload']['turn_id'] + 1
                reply_started.clear()
                final_seen.set()

    try:
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8001", timeout=30) as http, aiohttp.ClientSession() as web:
            sid = (await http.post("/housr/sessions", json={"source":"Browser test", "mode":"realtime" if args.realtime else "cascade"})).json()["session_id"]
            data = (await http.get("/housr/token", params={"session_id":sid})).json()
            async with web.ws_connect("http://127.0.0.1:8001/voice/ws") as ws:
                tasks.append(asyncio.create_task(captions(ws, sid)))
                await room.connect(data["url"], data["token"])
                track = rtc.LocalAudioTrack.create_audio_track("synthetic-caller", source)
                await room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
                tasks.append(asyncio.create_task(microphone()))
                await asyncio.wait_for(audio_seen.wait(), 30)
                for index, (pcm, trailing_silence) in enumerate(clips):
                    await asyncio.wait_for(assistant_finished.wait(), 30)
                    while time.monotonic() - last_audio_at < .3:
                        await asyncio.sleep(.05)
                    if rows:
                        rows[-1]["received_speech_span_ms"] = round((last_audio_at - first_reply_at) * 1000)
                    assistant_finished.clear()
                    response_seen.clear()
                    reply_started.clear()
                    expected_reply_turn = None
                    final_seen.clear()
                    listening_for_reply = True
                    done = asyncio.get_running_loop().create_future()
                    await pending.put((pcm, done))
                    eof_at = await asyncio.wait_for(done, 30)
                    response_seen.clear()
                    reply_started.clear()
                    await asyncio.wait_for(response_seen.wait(), 30)
                    listening_for_reply = False
                    # Speech may start before structured lead fields finish.
                    # Preserve the onset timestamp, inspect state after playback.
                    await asyncio.wait_for(assistant_finished.wait(), 30)
                    while time.monotonic() - last_audio_at < .3:
                        await asyncio.sleep(.05)
                    saved = (await http.get("/housr/sessions/" + sid)).json()
                    if args.realtime:
                        # Native audio may precede its background input transcription.
                        for _ in range(60):
                            users_now = [t for t in saved["turns"] if t["role"] == "user"]
                            if len(users_now) > saved_user_count and saved["turns"][-1]["role"] == "assistant":
                                break
                            await asyncio.sleep(.1)
                            saved = (await http.get("/housr/sessions/" + sid)).json()
                    users = [turn["content"] for turn in saved["turns"] if turn["role"] == "user"]
                    new_users = users[saved_user_count:]
                    assert new_users, f"Caller audio was not saved: {users}"
                    if saved_user_count:
                        assert all(users[saved_user_count - 1] not in text for text in new_users), f"Previous answer was appended: {users}"
                    saved_user_count = len(users)
                    reply = saved["turns"][-1]["content"]
                    rows.append({"caller":" ".join(new_users), "reply":reply,
                                 "standalone_filler_before_answer":is_standalone_filler(re.split(r"(?<=[.!।])\s+", reply)[0]),
                                 "speech_end_to_audio_ms":round((first_reply_at - eof_at + trailing_silence) * 1000)})
                await asyncio.wait_for(assistant_finished.wait(), 30)
                while time.monotonic() - last_audio_at < .3:
                    await asyncio.sleep(.05)
                rows[-1]["received_speech_span_ms"] = round((last_audio_at - first_reply_at) * 1000)
                ids = list(dict.fromkeys(item.get("turn_id") for item in finals))
                print(json.dumps({"session_id":sid, "steps":rows, "caption_turn_ids":ids,
                                  "fields":saved["fields"], "qualified":saved["qualified"], "background_audio_received":ambient_seen.is_set()}, indent=2))
                assert ambient_seen.is_set(), "Office ambience was not received"
                assert len(ids) == len(users) and None not in ids, "Captions did not use separate turn IDs"
                if args.native_qa:
                    assert not saved["qualified"] and "budget" not in saved["fields"]
                    assert "city" not in saved["fields"], "A property question was mistaken for a city selection"
                    assert re.search(r"[\u0900-\u097f]", rows[1]["reply"]), "Hinglish options answer drifted to English"
                    assert re.search(r"[\u0900-\u097f]", rows[2]["reply"]), "Goa answer drifted to English"
                    assert re.search(r"नहीं|नही|not|isn.t", rows[2]["reply"], re.I), "Unsupported Goa was not handled"
                    assert re.search(r"meals|मील|खान", rows[4]["reply"], re.I), "Meals trade-off was omitted"
                    assert re.search(r"[\u0900-\u097f]", rows[4]["reply"]), "Hindi suitability answer drifted to English"
                elif args.identity:
                    assert all(re.search(r"Housr|Houser|हाउसर", row["reply"], re.I) and re.search(r"AI|एआई", row["reply"], re.I) for row in rows)
                    if not args.realtime:
                        assert rows[0]["reply"].count("?") == 1 and "?" not in rows[1]["reply"], "Follow-up should not replace identity or repeat"
                elif args.playback:
                    assert noise_hint_sent
                    assert rows[2]["received_speech_span_ms"] > 3000, "Property answer stopped after its first word"
                    assert rows[4]["received_speech_span_ms"] > 3000, "Live Q&A speech was truncated"
                    assert "I'm here" in rows[3]["reply"], "Presence check was not answered"
                elif args.locations:
                    assert all(row["reply"].count("?") == 1 for row in rows), "Each answer needs one relevant follow-up"
                    assert "budget" not in saved["fields"] and not saved["qualified"]
                elif args.actual_hindi:
                    assert not saved["qualified"] and "room_type" not in saved["fields"], "A room type was never selected"
                    assert "5000" in saved["fields"]["budget"].replace(",", "")
                    assert saved["fields"]["move_in_date"] in ("Next week", "अगले हफ्ते", "अगले हफ़्ते")
                else:
                    assert saved["qualified"] and saved["closed"]
                    assert "35000" in saved["fields"]["budget"].replace(",", "")
                    if args.multilingual:
                        assert "मैं" in rows[0]["reply"]
                        if args.realtime:
                            assert re.search(r"AI|artificial intelligence", rows[1]["reply"], re.I) and not re.search(r"[\u0900-\u097f]", rows[1]["reply"]), "English identity question was not answered in English"
                        else:
                            assert re.search(r"I(?:['’]m| am)", rows[1]["reply"])
                        assert saved["language"] == "en", "Explicit English switch was ignored"
                if args.max_latency_ms is not None:
                    assert not any(row["standalone_filler_before_answer"] for row in rows), "First audio contains filler; useful-answer latency is not established"
                    slow = [row["speech_end_to_audio_ms"] for row in rows
                            if row["speech_end_to_audio_ms"] >= args.max_latency_ms]
                    assert not slow, f"Reply latency target {args.max_latency_ms}ms missed: {slow}"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await room.disconnect()
        await source.aclose()


if __name__ == "__main__":
    asyncio.run(main())
