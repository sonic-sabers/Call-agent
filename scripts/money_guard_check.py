"""Law 1 guard check: the loop rejects a rupee figure no tool produced, and
lets tool-derived figures through. Stubs the OpenAI client (no key needed).

    PYTHONPATH=. python scripts/money_guard_check.py
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import app.agent as agent_mod
from app.session import SESSIONS


def _tc(cid, name, args):
    return SimpleNamespace(id=cid, type="function",
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


class FakeCompletions:
    def __init__(self, script): self._s = list(script); self.i = 0
    def create(self, **kw):
        m = self._s[self.i]; self.i += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=m)])


class FakeClient:
    def __init__(self, script): self.chat = SimpleNamespace(completions=FakeCompletions(script))


def _run(session, script):
    SESSIONS.reset(session)
    agent_mod._client = FakeClient(script)
    agent_mod._get_client = lambda: agent_mod._client
    agent_mod.settings = SimpleNamespace(openai_ready=True, openai_model="fake", openai_api_key="t")
    return agent_mod.run_agent(session, "hi")


def main() -> None:
    # A) Model fabricates a total with no tool call -> guard forces a correction.
    resA = _run("g-bad", [
        _msg(content="Your total comes to ₹99,999 all in!"),   # invented
        _msg(content="Let me pull the exact price for you."),   # corrected, no figure
    ])
    msgs = SESSIONS.get_or_create("g-bad").messages
    corrected = any(m["role"] == "system" and "STOP" in m["content"] for m in msgs)
    print("A) fabricated figure -> correction injected:", corrected)
    print("   final reply:", resA["reply"])
    print("   unverified_amounts in final:", resA["unverified_amounts"])
    assert corrected
    assert resA["unverified_amounts"] == []

    # B) Model prices via quote_price, then states that exact figure -> allowed.
    resB = _run("g-good", [
        _msg(tool_calls=[_tc("c1", "quote_price", {
            "property_id": "polo-orchid", "room_id": "polo-orchid-deluxe",
            "check_in": "2026-07-27", "check_out": "2026-07-29", "occupancy": 2})]),
        _msg(content="That's ₹17,920 total for the two nights 🙂"),
    ])
    print("\nB) tool-derived figure passes; tools used:", resB["tool_trace"])
    print("   final reply:", resB["reply"])
    print("   unverified_amounts:", resB["unverified_amounts"])
    assert "quote_price" in resB["tool_trace"]
    assert resB["unverified_amounts"] == []
    assert "17,920" in resB["reply"]

    print("\nMONEY GUARD OK — invented figures are caught and re-derived; "
          "tool figures pass untouched.")


if __name__ == "__main__":
    main()
