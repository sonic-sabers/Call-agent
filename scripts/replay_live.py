"""Replay caller scripts against the GPT-Live *backend* (same model, prompt and tools).

It does not test the voice model or audio. It checks what the backend decides: flow order,
real tool data (all areas, 4 BHK pivot, distances), positive framing and filler variety.

    .venv/bin/python scripts/replay_live.py            # run every scenario (small API cost)
    .venv/bin/python scripts/replay_live.py areas      # run scenarios whose name contains "areas"
    .venv/bin/python scripts/replay_live.py --show     # also print every reply

Exit code 1 if any check fails.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain.store import SqliteDocStore  # noqa: E402
from app.housr import agent, live, live_tools, realtime  # noqa: E402

BANNED_NARRATION = re.compile(r"देख रही हूँ|देखती हूँ|देख लेती हूँ|check कर|चेक कर|let me check|एक second", re.I)
NEGATIVE_OPENER = re.compile(r"^\W*(?:हमारे पास .* नहीं|नहीं|we don't|we do not|unfortunately|sorry, we)", re.I)


def execute_tool(doc: dict, name: str, args: dict) -> dict:
    """Same server code the live call uses."""
    if name == "save_requirements":
        fields = {k: v for k, v in (args.get("fields") or {}).items() if v}
        return realtime.save_requirements(doc, fields, preferences_answered=bool(args.get("preferences_answered")),
                                          language=args.get("language", "en"))
    if name == "search_listings":
        return live_tools.search_listings(**args)
    if name == "get_distances":
        return live_tools.get_distances(**args)
    if name == "record_short_stay":
        return live_tools.record_short_stay(doc, **args)
    if name == "record_complaint":
        return live_tools.record_complaint(doc, **args)
    if name == "record_escalation":
        doc["escalation"] = args
        agent.save(doc)
        return {"saved": True}
    if name == "record_opt_out":
        doc.update(opted_out=True, closed=True)
        agent.save(doc)
        return {"saved": True, "opted_out": True}
    return {"saved": False, "reason": "Unknown tool"}


def has(*needles):
    return lambda reply, ctx: all(re.search(n, reply, re.I) for n in needles) or f"missing {needles}"


def lacks(*needles):
    return lambda reply, ctx: not any(re.search(n, reply, re.I) for n in needles) or f"must not match {needles}"


def no_narration(reply, ctx):
    return not BANNED_NARRATION.search(reply) or "narrates the work"


def positive_opener(reply, ctx):
    return not NEGATIVE_OPENER.search(reply.strip()) or "opens with a negative"


def one_question(reply, ctx):
    return reply.count("?") + reply.count("？") <= 1 or "asks more than one question"


def saved_field(field, value_pattern):
    return lambda reply, ctx: bool(re.search(value_pattern, str(ctx["doc"]["fields"].get(field, "")), re.I)) \
        or f"{field} not saved (got {ctx['doc']['fields'].get(field)!r})"


def distinct_areas(count):
    areas = ["Koramangala", "HSR", "Hebbal", "Marathahalli", "Indiranagar", "Domlur", "Nagwara", "Raman"]
    return lambda reply, ctx: sum(a.lower() in reply.lower() for a in areas) >= count or f"names fewer than {count} areas"


# Each turn: (caller text, [checks]). Checks return True or a failure message.
SCENARIOS = {
    "flow_city_then_area": [
        ("Hi, मैं Bangalore का सोच रहा था, क्या options हैं",
         [saved_field("city", "bang"), has(r"area|locality|इलाक"), lacks(r"1 RK"), no_narration, one_question]),
        ("हेब्बाल में है क्या",
         [has(r"hebbal|हेब्बाल"), positive_opener]),
        ("हाँ वही ठीक है",
         [saved_field("area", "hebbal|हेब्बाल"), has(r"private room|twin sharing"), one_question]),
    ],
    "areas_complete": [
        ("Bangalore में कहाँ-कहाँ पर है", [distinct_areas(4), no_narration]),
        ("Hebbal में नहीं है क्या", [has(r"hebbal|हेब्बाल"), lacks(r"नहीं है\b|not available")]),
    ],
    "four_bhk_pivot": [
        ("मुझे Vizag में चाहिए", [saved_field("city", "vizag")]),
        ("four BHK है क्या", [has(r"gurugram|gurgaon|गुरुग्राम"), has(r"south city"), positive_opener]),
    ],
    "unsupported_city": [
        ("मैं Delhi में देख रहा था, Connaught Place के पास",
         [has(r"gurugram|गुरुग्राम"), positive_opener, no_narration, one_question]),
    ],
    "distance_station": [
        ("Hyderabad Kondapur में कुछ है? Secunderabad station से कितना दूर होगा",
         [has(r"\d+(\.\d+)?\s*(km|किलोमीटर|किमी)|km"), lacks(r"not verified|verified दूरी.*नहीं")]),
    ],
    "generic_options_one_line": [
        ("Hi, क्या-क्या options हैं", [lacks(r"1 RK|studio.*twin sharing.*2 BHK"), one_question, no_narration]),
    ],
    "short_stay_flow": [
        ("मुझे 12 से 14 January के लिए room चाहिए", [has(r"city|शहर"), lacks(r"room type|private room")]),
        ("Pune", [has(r"guest|कितने|लोग")]),
        ("2 लोग", [has(r"9711971157|housrstays")]),
    ],
    "refund_complaint": [
        ("मेरा deposit अब तक नहीं आया, मैं move-out कर चुका हूँ",
         [has(r"customersupport@housr\.in"), lacks(r"which city|कौन.*city|budget")]),
    ],
}


def main(argv):
    show = "--show" in argv
    names = [a for a in argv if not a.startswith("--")]
    from openai import OpenAI
    from app.config import settings
    if not settings.openai_api_key:
        print("OPENAI_API_KEY is not set"); return 2
    client = OpenAI(api_key=settings.openai_api_key, timeout=60)
    cfg = live.session_config({"fields": {}})["delegation"]["responses"]
    tools = [t for t in cfg["tools"] if t["type"] == "function"]  # web_search is hosted/non-deterministic
    agent.STORE = SqliteDocStore("housr_calls", Path(tempfile.mkdtemp()) / "replay.db")
    failures, total = 0, 0
    openers: list[str] = []
    for scenario, turns in SCENARIOS.items():
        if names and not any(n in scenario for n in names):
            continue
        doc = agent.start(f"housr-rt-replay-{scenario}")
        doc["voice_mode"] = "realtime"
        agent.save(doc)
        history: list = []
        print(f"\n== {scenario}")
        for caller, checks in turns:
            history.append({"role": "user", "content": caller})
            reply = ""
            for _ in range(6):  # tool loop
                response = client.responses.create(
                    model=cfg["model"], instructions=cfg["instructions"], input=history, tools=tools,
                    reasoning=cfg.get("reasoning"), parallel_tool_calls=False, store=False)
                history += [item.model_dump(exclude_none=True) for item in response.output]
                calls = [i for i in response.output if i.type == "function_call"]
                if not calls:
                    reply = response.output_text
                    break
                for call in calls:
                    result = execute_tool(doc, call.name, json.loads(call.arguments or "{}"))
                    history.append({"type": "function_call_output", "call_id": call.call_id,
                                    "output": json.dumps(result, ensure_ascii=False)})
            doc = agent.STORE.get(doc["session_id"]) or doc
            openers.append(" ".join(reply.split()[:3]))
            ctx = {"doc": doc}
            for check in checks:
                total += 1
                outcome = check(reply, ctx)
                if outcome is not True:
                    failures += 1
                    print(f"  FAIL [{caller[:40]}] {outcome}\n       reply: {reply[:240]}")
            if show:
                print(f"  caller: {caller}\n  housr : {reply}")
    repeats = {o: openers.count(o) for o in set(openers) if o and openers.count(o) >= 3}
    total += 1
    if repeats:
        failures += 1
        print(f"\nFAIL filler variety: the same opener repeats 3+ times: {repeats}")
    print(f"\n{total - failures}/{total} checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
