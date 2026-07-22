"""Tool dataclass + ToolRegistry.

Reuses the Mehman convention from
``mehman-io/server/app/services/channel_tools/core.py`` (frozen ``Tool``
dataclass, ``Stage`` enum, ``writes`` flag, alias resolution) and
``voice_tools.py`` (each tool carries an OpenAI function schema + an executor).
The two are fused here into one registry so the agent has, per tool: a name, a
model-facing description, a JSON schema for args, and a Python handler.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# A handler takes the validated tool args and the live session context,
# and returns a JSON-serialisable dict the agent appends to the transcript.
ToolHandler = Callable[[dict[str, Any], "Any"], dict[str, Any]]


class Stage(StrEnum):
    """Guest lifecycle stage a tool belongs to (mirrors channel_tools.Stage)."""

    INFO = "info"
    DISCOVERY = "discovery"
    BOOKING = "booking"
    UPSELL = "upsell"
    NEGOTIATION = "negotiation"
    PAYMENT = "payment"
    LOYALTY = "loyalty"
    HANDOFF = "handoff"
    SMALLTALK = "smalltalk"


@dataclass(frozen=True, slots=True)
class Tool:
    """One agent capability: metadata + OpenAI schema + Python handler."""

    name: str
    stage: Stage
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    writes: bool = False
    aliases: tuple[str, ...] = ()

    def openai_spec(self) -> dict[str, Any]:
        """Render the OpenAI Chat Completions function-tool spec."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Registers tools, resolves aliases, dispatches by name, emits specs."""

    def __init__(self) -> None:
        self._by_name: dict[str, Tool] = {}
        self._alias_map: dict[str, str] = {}

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._by_name:
            raise ValueError(f"Duplicate tool name: {tool.name}")
        if tool.name in self._alias_map:
            raise ValueError(f"Tool name conflicts with alias: {tool.name}")
        self._by_name[tool.name] = tool
        for alias in tool.aliases:
            if alias in self._alias_map or alias in self._by_name:
                raise ValueError(f"Duplicate tool alias: {alias}")
            self._alias_map[alias] = tool.name
        return tool

    def canonical_name(self, name: str) -> str:
        clean = name.strip()
        return self._alias_map.get(clean, clean)

    def get(self, name: str) -> Tool | None:
        return self._by_name.get(self.canonical_name(name))

    def is_write_tool(self, name: str) -> bool:
        tool = self.get(name)
        return bool(tool and tool.writes)

    def names(self) -> list[str]:
        return list(self._by_name)

    def tool_schemas(self) -> list[dict[str, Any]]:
        """The full OpenAI tool spec list handed to the model each turn."""
        return [tool.openai_spec() for tool in self._by_name.values()]

    def dispatch(self, name: str, args: dict[str, Any], context: Any) -> dict[str, Any]:
        """Look a tool up by name/alias and run its handler. Fails closed."""
        tool = self.get(name)
        if tool is None:
            return {"ok": False, "error": "unknown_tool", "tool": name}
        try:
            result = tool.handler(args or {}, context)
        except Exception as exc:  # surface as a clean tool error, never a 500
            return {"ok": False, "error": "tool_failed", "detail": str(exc)}
        return result


# The single process-wide registry. Tool modules import this and register onto
# it (populated in Phase 4).
REGISTRY = ToolRegistry()


def tool(
    name: str,
    stage: Stage,
    description: str,
    parameters: dict[str, Any],
    *,
    writes: bool = False,
    aliases: tuple[str, ...] = (),
) -> Callable[[ToolHandler], ToolHandler]:
    """Decorator: register the wrapped function as a tool on ``REGISTRY``."""

    def decorator(handler: ToolHandler) -> ToolHandler:
        REGISTRY.register(
            Tool(
                name=name,
                stage=stage,
                description=description,
                parameters=parameters,
                handler=handler,
                writes=writes,
                aliases=aliases,
            )
        )
        return handler

    return decorator
