"""Per-conversation state shared across tool calls.

Tools are thin; the conversation's memory (which guest, the last search, the
last quote, the active booking, whether the one upgrade nudge has been spent)
lives here so handlers stay stateless and the agent loop can pass one object in.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class SessionContext:
    session_id: str
    guest_id: Optional[str] = None                  # stable per-chat guest id (client)
    guest: Optional[dict[str, Any]] = None          # resolved guest snapshot
    search: dict[str, Any] = field(default_factory=dict)  # last availability search
    last_quote: Optional[dict[str, Any]] = None     # Quote.to_dict() of last quote
    active_booking_id: Optional[str] = None
    upgrade_nudge_used: bool = False                # Law 3: one nudge maximum
    negotiation_used: bool = False
    events: list[dict[str, Any]] = field(default_factory=list)  # UI cards to render
    messages: list[dict[str, Any]] = field(default_factory=list)  # OpenAI transcript
    money_seen: set[str] = field(default_factory=set)  # rupee figures tools have returned
    special_requests: list[str] = field(default_factory=list)
    payment_failures: int = 0

    def invalidate_booking_context(self, *, reset_search: bool) -> None:
        """Drop derived availability and pricing after booking inputs change."""
        self.last_quote = None
        if reset_search:
            self.search = {}

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Queue a structured event for the UI to render as an inline card."""
        self.events.append({"kind": kind, "payload": payload})

    def drain_events(self) -> list[dict[str, Any]]:
        events, self.events = self.events, []
        return events


class SessionStore:
    """In-memory session registry keyed by session id (fine for the demo)."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionContext] = {}

    def get_or_create(self, session_id: str) -> SessionContext:
        ctx = self._sessions.get(session_id)
        if ctx is None:
            ctx = SessionContext(session_id=session_id)
            self._sessions[session_id] = ctx
        return ctx

    def reset(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)


SESSIONS = SessionStore()
