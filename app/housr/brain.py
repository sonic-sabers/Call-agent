"""One bounded interpretation request; directory answers bypass this entirely."""
from openai import AsyncOpenAI
from collections import Counter
import os

from app.config import settings

MODEL = os.getenv("HOUSR_BRAIN_MODEL", "gpt-6-luna")
EFFORT = os.getenv("HOUSR_BRAIN_EFFORT", "none")
if EFFORT not in {"none", "minimal", "low", "medium", "high"}:
    raise ValueError("HOUSR_BRAIN_EFFORT must be none, minimal, low, medium or high")
SERVICE_TIER = os.getenv("HOUSR_LLM_SERVICE_TIER", "fast")
if SERVICE_TIER not in {"fast", "default", "auto", "priority"}:
    raise ValueError("HOUSR_LLM_SERVICE_TIER must be fast, default, auto or priority")
_client = None
_USAGE = Counter()


def _usage(usage, tier=None):
    if usage is None:
        return {}
    values = {"input_tokens": usage.prompt_tokens, "output_tokens": usage.completion_tokens,
              "cache_read": getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0}
    _USAGE.update({**values, "requests": 1, "cache_hit_requests": int(values["cache_read"] > 0)})
    if tier:
        _USAGE.update({f"tier_{tier}_requests": 1})
    return values


def cache_stats():
    """Provider-reported counters for this API process, including warmup calls."""
    return dict(_USAGE)


def _get_client():
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=7.5, max_retries=0)
    return _client


async def acomplete(messages, schemas, *, max_tokens=900, required_tool):
    result = await _get_client().chat.completions.create(
        model=MODEL, service_tier=SERVICE_TIER, reasoning_effort=EFFORT, messages=messages, tools=schemas,
        tool_choice={"type": "function", "function": {"name": required_tool}},
        parallel_tool_calls=False, max_completion_tokens=max_tokens, store=False,
    )
    message = result.choices[0].message
    usage = result.usage
    return {
        "text": message.content or "",
        "tool_calls": [{"id": call.id, "name": call.function.name, "arguments": call.function.arguments}
                       for call in message.tool_calls or []],
        "usage": _usage(usage, result.service_tier),
    }


async def astream_tool(messages, schemas, *, max_tokens=900, required_tool, on_arguments=None):
    """Same result shape as acomplete, but the tool-call JSON streams in.

    on_arguments receives the accumulated (possibly partial) argument string after
    every delta, so a caller can act on early fields before the model finishes.
    """
    stream = await _get_client().chat.completions.create(
        model=MODEL, service_tier=SERVICE_TIER, reasoning_effort=EFFORT, messages=messages, tools=schemas,
        tool_choice={"type": "function", "function": {"name": required_tool}},
        parallel_tool_calls=False, max_completion_tokens=max_tokens, store=False,
        stream=True, stream_options={"include_usage": True},
    )
    calls: dict[int, dict] = {}
    text = ""
    usage = None
    tier = None
    async for chunk in stream:
        tier = getattr(chunk, "service_tier", None) or tier
        if getattr(chunk, "usage", None):
            usage = chunk.usage
        for choice in chunk.choices:
            delta = choice.delta
            if delta.content:
                text += delta.content
            for call in delta.tool_calls or []:
                slot = calls.setdefault(call.index, {"id": "", "name": "", "arguments": ""})
                slot["id"] = call.id or slot["id"]
                if call.function:
                    slot["name"] = call.function.name or slot["name"]
                    if call.function.arguments:
                        slot["arguments"] += call.function.arguments
                        if on_arguments is not None and call.index == 0:
                            on_arguments(slot["arguments"])
    return {
        "text": text,
        "tool_calls": [calls[index] for index in sorted(calls)],
        "usage": _usage(usage, tier),
    }


async def aclose():
    global _client
    if _client is not None:
        await _client.close()
        _client = None
