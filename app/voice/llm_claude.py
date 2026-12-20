"""Claude (Anthropic) brain for the cascade voice loop.

The orchestrator speaks one dialect internally — OpenAI-shaped message dicts and
`{"type": "function", "function": {...}}` tool schemas — because that is what the
tool REGISTRY emits and what `ctx.messages` has always stored. This module is the
only place that knows Anthropic's wire format: it translates in on the way to the
API and normalizes out on the way back, so `stream_turn` keeps its FSM veto and
pre-TTS guardrails untouched.

Latency notes (this is a phone call — every millisecond is audible):

  * `claude-haiku-4-5` is the fastest model in the family. Voice needs
    time-to-first-token far more than it needs depth; the FSM already constrains
    what the model is allowed to do.
  * Prompt caching is pinned on the LAST tool schema and on the system prompt, so
    the stable prefix (tools -> system) is reused on every turn of the call.
    Tools render before system, so one breakpoint at the end of `tools` plus one
    on `system` covers the whole prefix. The caller MUST pass a stable, sorted
    tool list — a reordered or growing tool array silently invalidates the cache
    and costs ~300-500ms of extra TTFT on every turn.
  * `thinking` is left off entirely. Adaptive thinking would add a reasoning pass
    before the first audible token, which is exactly the wrong trade on a call.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, AsyncIterator, Iterable

from app.config import settings

# Haiku 4.5 — the latency pick for voice. Overridable for A/B tests.
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-4-5")

# Voice replies are one or two sentences; a low ceiling also bounds worst-case
# generation time on a runaway turn.
MAX_TOKENS = int(os.getenv("CLAUDE_MAX_TOKENS", "256"))

# Haiku 4.5 will not cache a prefix below 4096 tokens — it silently no-ops, with
# no error and cache_read stuck at 0. Our tools+system prefix measures ~3.7K, just
# under the line, so caching is padded up to clear it. The pad is a constant
# string appended to the SYSTEM block (never the tool array, which must stay
# byte-identical), so it is part of the cached prefix rather than re-sent each
# turn. Measured: without the pad, cache_read=0 on every turn; with it, the whole
# prefix is served from cache from turn 2 onward.
#
# If the system prompt or tool set grows past 4096 on its own, this becomes dead
# weight — check `cache_read` in the turn log and drop CACHE_PAD if so.
# NOTE ON CACHING (measured, not assumed): Haiku 4.5 won't cache a prefix under
# 4096 tokens — it no-ops silently with cache_read stuck at 0. Padding the system
# prompt over that line DOES switch caching on (verified: 4,136 tokens read per
# warm turn), but it did not make calls faster: warm TTFT stayed ~1.8s, because
# the cost here is the size of the tool array the model must read, not a cache
# miss. Gating tools by FSM stage instead (see orchestrator._schema_grower) cut
# TTFT to ~1.4s while giving caching up entirely. Smaller prompt beat cached
# prompt. Don't re-add a cache pad without re-running that benchmark.
#
# cache_control markers below are kept: they cost nothing, and they start paying
# off the moment the stage-gated prefix crosses 4096 tokens on its own.

_aclient = None


def _get_aclient():
    """Lazily build the async Anthropic client.

    Lazy so the rest of the app (domain, tools, tests) imports without the
    anthropic package or a key present — same contract the OpenAI seam had.
    """
    global _aclient
    if _aclient is None:
        from anthropic import AsyncAnthropic
        _aclient = AsyncAnthropic(api_key=settings.anthropic_api_key)
    return _aclient


# ---------------------------------------------------------------------------
# Translation: orchestrator dialect -> Anthropic wire format
# ---------------------------------------------------------------------------

def to_anthropic_tools(schemas: list[dict]) -> list[dict]:
    """OpenAI function schemas -> Anthropic tool defs.

    Marks the LAST tool with cache_control so the whole tool array (which renders
    at position 0, before the system prompt) is cached as one stable prefix.
    """
    out: list[dict] = []
    for s in schemas:
        fn = s.get("function", s)
        out.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    if out:
        out[-1]["cache_control"] = {"type": "ephemeral"}
    return out


def split_messages(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split the orchestrator's flat history into (system_blocks, messages).

    Anthropic takes the system prompt as a top-level parameter rather than a
    message, and represents tool calls/results as content BLOCKS inside
    assistant/user turns rather than as separate `role: "tool"` entries. Three
    shape changes happen here:

      * role "system"    -> hoisted out into the system parameter
      * assistant + tool_calls -> assistant with tool_use content blocks
      * role "tool"      -> user with a tool_result content block

    Consecutive tool results are merged into a single user turn: the API requires
    every tool_use to be answered in the next turn, and splitting them across
    turns is rejected.
    """
    system_text: list[str] = []
    out: list[dict] = []

    for m in messages:
        role = m.get("role")

        if role == "system":
            if m.get("content"):
                system_text.append(m["content"])
            continue

        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id", ""),
                "content": m.get("content") or "",
            }
            # Merge into the previous user turn when that turn is itself a run of
            # tool results — parallel tool calls must come back in ONE turn.
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue

        if role == "assistant" and m.get("tool_calls"):
            blocks: list[dict] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "input": args,
                })
            out.append({"role": "assistant", "content": blocks})
            continue

        # Plain user / assistant text. Anthropic rejects empty content, and an
        # assistant turn with neither text nor tool_calls carries no meaning.
        if m.get("content"):
            out.append({"role": role, "content": m["content"]})

    system_blocks = [{
        "type": "text",
        "text": "\n\n".join(system_text),
        "cache_control": {"type": "ephemeral"},
    }] if system_text else []

    return system_blocks, out


# ---------------------------------------------------------------------------
# Streaming: Anthropic events -> normalized events the orchestrator consumes
# ---------------------------------------------------------------------------
# Normalized event shapes (provider-agnostic, so a future provider can slot in):
#   {"type": "text",  "text": str}
#   {"type": "tool",  "id": str, "name": str, "arguments": str}   (complete call)
#   {"type": "usage", "input_tokens": int, "output_tokens": int,
#    "cache_read": int, "cache_write": int}

_SPEECH_TOOL = "speak_to_guest"


def _partial_speech_text(arguments: str) -> str:
    """Decode only complete JSON string characters from a streaming tool input."""
    match = re.match(r'\s*\{\s*"text"\s*:\s*"', arguments)
    if not match:
        return ""
    start = cursor = match.end()
    while cursor < len(arguments):
        char = arguments[cursor]
        if char == '"':
            break
        if char == "\\":
            if cursor + 1 >= len(arguments):
                break
            width = 6 if arguments[cursor + 1] == "u" else 2
            if cursor + width > len(arguments):
                break
            if width == 6:
                try:
                    code = int(arguments[cursor + 2:cursor + 6], 16)
                except ValueError:
                    break
                if 0xD800 <= code <= 0xDBFF:
                    # A high surrogate is not a complete Unicode character.
                    if cursor + 12 > len(arguments) or arguments[cursor + 6:cursor + 8] != "\\u":
                        break
                    width = 12
            cursor += width
        else:
            cursor += 1
    try:
        return json.loads('"' + arguments[start:cursor] + '"')
    except (ValueError, UnicodeError):
        return ""


async def astream(
    messages: list[dict],
    schemas: list[dict],
    *,
    model: str | None = None,
    max_tokens: int | None = None,
    stream_speech: bool = False,
    required_tool: str | None = None,
) -> AsyncIterator[dict]:
    """Stream one Claude turn, yielding normalized events.

    Tool calls are yielded only once COMPLETE. Anthropic streams tool input as
    partial JSON fragments that are not parseable mid-flight, and the orchestrator
    dispatches on whole calls anyway — accumulating here keeps that logic out of
    the hot loop.
    """
    client = _get_aclient()
    system_blocks, msgs = split_messages(messages)
    tools = to_anthropic_tools(schemas)
    if stream_speech:
        system_blocks = [*system_blocks, {
            "type": "text",
            "text": (
                "Voice delivery: use speak_to_guest for the final spoken reply. "
                "Start with a useful complete sentence of at most 12 words. "
                "Use short sentences so speech can begin while you finish. "
                "Do not use filler acknowledgments or join the whole answer into one long sentence. "
                "Call domain tools first whenever facts or actions require them."
            ),
        }]
        tools.append({
            "name": _SPEECH_TOOL,
            "eager_input_streaming": True,
            "description": (
                "Speak your final answer to the guest. Use this only when ready to answer; "
                "otherwise call the appropriate domain tool first. Put only the exact spoken "
                "reply in text. Begin with a useful complete sentence of at most 12 words, "
                "never a long list of properties. Then use short complete sentences and at "
                "most one question. Do not repeat your introduction unless asked."
            ),
            "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                             "required": ["text"], "additionalProperties": False},
        })

    kwargs: dict[str, Any] = {
        "model": model or CLAUDE_MODEL,
        "max_tokens": max_tokens or MAX_TOKENS,
        "messages": msgs,
    }
    if system_blocks:
        kwargs["system"] = system_blocks
    if tools:
        kwargs["tools"] = tools
    if required_tool:
        kwargs["tool_choice"] = {"type": "tool", "name": required_tool, "disable_parallel_tool_use": True}
    if stream_speech:
        # Haiku's forced single-tool mode makes speech and domain actions
        # mutually exclusive for this response. A tool preamble cannot become
        # streamed speech before a later domain tool is discovered.
        kwargs["tool_choice"] = {"type": "any", "disable_parallel_tool_use": True}

    # Accumulates the in-flight tool_use block: Anthropic sends the name/id on
    # content_block_start and the input as partial_json deltas after it.
    cur: dict[str, Any] | None = None

    async with client.messages.stream(**kwargs) as stream:
        async for event in stream:
            etype = getattr(event, "type", None)

            if etype == "content_block_start":
                block = event.content_block
                if block.type == "tool_use":
                    cur = {"id": block.id, "name": block.name, "arguments": ""}
                    if stream_speech and block.name == _SPEECH_TOOL:
                        cur["emitted"] = ""
                        yield {"type": "speech_start"}

            elif etype == "content_block_delta":
                delta = event.delta
                dtype = getattr(delta, "type", None)
                if dtype == "text_delta":
                    yield {"type": "text", "text": delta.text}
                elif dtype == "input_json_delta" and cur is not None:
                    cur["arguments"] += delta.partial_json
                    if stream_speech and cur["name"] == _SPEECH_TOOL:
                        decoded = _partial_speech_text(cur["arguments"])
                        prior = cur["emitted"]
                        if not decoded.startswith(prior):
                            raise ValueError("Streaming speech JSON changed an emitted prefix")
                        if len(decoded) > len(prior):
                            yield {"type": "speech", "text": decoded[len(prior):]}
                            cur["emitted"] = decoded

            elif etype == "content_block_stop":
                if cur is not None:
                    # Empty-arg tools stream no deltas at all — normalize to "{}".
                    cur["arguments"] = cur["arguments"] or "{}"
                    if stream_speech and cur["name"] == _SPEECH_TOOL:
                        complete = json.loads(cur["arguments"])["text"]
                        if not isinstance(complete, str) or complete != cur["emitted"]:
                            raise ValueError("Incomplete streaming speech response")
                    else:
                        yield {"type": "tool", **cur}
                    cur = None

        final = await stream.get_final_message()
        u = final.usage
        yield {
            "type": "usage",
            "input_tokens": getattr(u, "input_tokens", 0) or 0,
            "output_tokens": getattr(u, "output_tokens", 0) or 0,
            "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
        }


async def acomplete(
    messages: list[dict],
    schemas: list[dict],
    *,
    model: str | None = None,
    max_tokens: int | None = None,
    web_search: bool = False,
    required_tool: str | None = None,
) -> dict[str, Any]:
    """Non-streaming turn, for the text path (`run_turn`) and tests.

    Returns {"text": str, "tool_calls": [{id, name, arguments}], "usage": {...}}.
    """
    if web_search:
        client = _get_aclient()
        system, msgs = split_messages(messages)
        tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}]
        kwargs: dict[str, Any] = {
            "model": model or CLAUDE_MODEL,
            "max_tokens": max_tokens or MAX_TOKENS,
            "messages": msgs,
            "tools": tools,
        }
        if system:
            kwargs["system"] = system
        response = await client.messages.create(**kwargs)
        if response.stop_reason == "pause_turn":
            kwargs["messages"] = msgs + [{"role": "assistant", "content": response.content}]
            response = await client.messages.create(**kwargs)
        return {
            "text": "".join(
                block.text for block in response.content
                if getattr(block, "type", None) == "text"
            ),
            "tool_calls": [],
            "usage": {},
        }

    text_parts: list[str] = []
    tool_calls: list[dict] = []
    usage: dict[str, int] = {}
    extra = {"required_tool": required_tool} if required_tool else {}
    async for ev in astream(messages, schemas, model=model, max_tokens=max_tokens, **extra):
        if ev["type"] == "text":
            text_parts.append(ev["text"])
        elif ev["type"] == "tool":
            tool_calls.append({"id": ev["id"], "name": ev["name"], "arguments": ev["arguments"]})
        elif ev["type"] == "usage":
            usage = {k: v for k, v in ev.items() if k != "type"}
    return {"text": "".join(text_parts), "tool_calls": tool_calls, "usage": usage}


def describe() -> str:
    return f"anthropic/{CLAUDE_MODEL}"
