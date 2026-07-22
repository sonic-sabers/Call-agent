"""Offline proof of the tool-calling loop, without a real OpenAI key.

Stubs the OpenAI client with a scripted sequence of tool calls, then a final
message. Verifies the loop dispatches each tool through the registry, feeds
results back, terminates, and surfaces the structured UI events.

    PYTHONPATH=. python scripts/agent_loop_check.py
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import app.agent as agent_mod


def _tool_call(cid, name, args):
    return SimpleNamespace(
        id=cid, type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


class FakeCompletions:
    """Returns a scripted assistant message per call."""

    def __init__(self, script):
        self._script = list(script)
        self.calls = 0

    def create(self, **kwargs):
        msg = self._script[self.calls]
        self.calls += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class FakeClient:
    def __init__(self, script):
        self.chat = SimpleNamespace(completions=FakeCompletions(script))


def main() -> None:
    # Scripted 3-round conversation: search -> quote -> final reply.
    script = [
        _msg(tool_calls=[_tool_call("c1", "discover_availability", {
            "city": "Cherrapunji", "check_in": "2026-07-27",
            "check_out": "2026-07-29", "occupancy": 2})]),
        _msg(tool_calls=[_tool_call("c2", "quote_price", {
            "room_id": "polo-orchid-deluxe"})]),
        _msg(content="Found you a Deluxe Room for Rs. 17,920 total. Shall I hold it? 🙂"),
    ]

    # Patch the client factory and force "key present".
    agent_mod._client = FakeClient(script)
    agent_mod._get_client = lambda: agent_mod._client
    agent_mod.settings = SimpleNamespace(
        openai_ready=True, openai_model="fake", openai_api_key="test")

    result = agent_mod.run_agent("loopcheck", "Any rooms in Cherrapunji this weekend for 2?")

    print("reply     :", result["reply"])
    print("tool_trace:", result["tool_trace"])
    print("events    :", [e["kind"] for e in result["events"]])

    assert result["tool_trace"] == ["discover_availability", "quote_price"], result["tool_trace"]
    assert "17,920" in result["reply"]
    assert [e["kind"] for e in result["events"]] == ["availability", "quote"]
    # Transcript should contain the two tool result messages.
    from app.session import SESSIONS
    ctx = SESSIONS.get_or_create("loopcheck")
    roles = [m["role"] for m in ctx.messages]
    assert roles.count("tool") == 2, roles
    print("\nLOOP OK — tools dispatched, results fed back, loop terminated, events surfaced.")


if __name__ == "__main__":
    main()
