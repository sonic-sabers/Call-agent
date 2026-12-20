"""Server-side Housr latency, in-process (no LiveKit/STT): LLM turn -> TTS first audio.

PYTHONPATH=. .venv/bin/python scripts/benchmark_housr_latency.py --runs 3

Per caller line it reports:
  turn_ms       agent.turn() wall time (understanding LLM + guardrails)
  first_text_ms time until the first speakable text exists (first sentence when streaming)
  tts_ttfa_ms   time from that text being handed to ElevenLabs to first audio frame
  total_ms      first_text_ms + tts_ttfa_ms: what the caller waits for, minus STT/VAD
--mode batch  speaks only after the whole reply is ready (old behaviour)
--mode stream speaks the first sentence as soon as the model has written it
It uses fictional sessions only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
import uuid

from app.housr import agent

LINES = [
    "Who are you?",
    "What properties do you have in Bangalore?",
    "I need a private room in Bangalore near HSR Layout",
    "Do you allow pets in Homes?",
    "My budget is thirty five thousand rupees",
    "Compare coliving and homes for a couple",
]


async def first_audio_ms(tts, text: str) -> int:
    t0 = time.perf_counter()
    stream = tts.stream()
    stream.push_text(text)
    stream.end_input()
    try:
        async for _ in stream:
            return round((time.perf_counter() - t0) * 1000)
    finally:
        await stream.aclose()
    return -1


async def main() -> None:
    from livekit.agents.utils import http_context
    async with http_context.open():
        await run()


async def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--output")
    parser.add_argument("--mode", choices=["batch", "stream"], default="stream")
    args = parser.parse_args()
    from app.voice import voice_config
    tts = voice_config.build_tts(conversational=True)
    tts.prewarm()
    await asyncio.sleep(1.5)
    await agent.warm_prompt()
    rows = []
    for run in range(args.runs):
        sid = "housr-bench-" + uuid.uuid4().hex[:10]
        agent.start(sid)
        for line in LINES:
            t0 = time.perf_counter()
            sentences: list[tuple[float, str]] = []
            sink = (lambda text: sentences.append((time.perf_counter() - t0, text))) if args.mode == "stream" else None
            data = await agent.turn(sid, line, voice=True, on_sentence=sink)
            turn_ms = round((time.perf_counter() - t0) * 1000)
            reply = data["reply"]
            if sentences:
                first_text_ms, first_text = round(sentences[0][0] * 1000), sentences[0][1]
            else:
                first_text_ms, first_text = turn_ms, reply
            ttfa = await first_audio_ms(tts, first_text)
            rows.append({"run": run, "caller": line, "turn_ms": turn_ms, "first_text_ms": first_text_ms,
                         "tts_ttfa_ms": ttfa, "total_ms": first_text_ms + ttfa, "streamed": bool(sentences),
                         "words": len(reply.split()), "reply": reply})
            print(f"{first_text_ms:5d}ms text + {ttfa:4d}ms tts = {first_text_ms + ttfa:5d}ms (turn {turn_ms:5d}ms){'*' if sentences else ' '}"
                  f"| {line[:36]:36s} -> {reply[:60]}")
    for key in ("first_text_ms", "tts_ttfa_ms", "total_ms", "turn_ms"):
        vals = sorted(r[key] for r in rows)
        print(f"{key:12s} p50={statistics.median(vals):.0f} p90={vals[int(len(vals) * .9) - 1]} max={vals[-1]}")
    if args.output:
        with open(args.output, "w") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=1)
    # Leave no benchmark calls behind on the leads page.
    agent.STORE._conn.execute("DELETE FROM housr_calls WHERE id LIKE 'housr-bench-%'")
    agent.STORE._conn.commit()
    await agent.brain.aclose()
    await tts.aclose()


asyncio.run(main())
