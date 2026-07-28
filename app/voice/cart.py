"""BookingCart — the conversation's working context, with per-field provenance.

As a call progresses the agent accumulates facts: which property, dates, the
selected room, the guest's name and phone, upsells, the hold, payment status.
The cart holds them in one place and, crucially, tags *where each came from*:

  * INFERRED  — pulled from what the guest said (an argument the LLM supplied).
  * CONFIRMED — the guest explicitly agreed to it on a read-back.
  * TOOL      — a tool returned it (all money is TOOL; confirmations are TOOL).

Provenance is what lets an operator (and the guardrails) trust the state: a
grand total tagged TOOL came from the pricing engine, never the model's mouth.
The cart does not *gate* anything — the hard money gate lives in
``conversation_fsm.money_veto`` — it is the shared, inspectable context that the
orchestrator harvests into and the dashboard renders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Provenance(StrEnum):
    INFERRED = "inferred"
    CONFIRMED = "confirmed"
    TOOL = "tool"


# Fields a booking needs before a hold is meaningful (for display, not gating).
_HOLD_REQUIRED = ["property_id", "selected_room_id", "check_in", "check_out",
                  "adults", "guest_name", "guest_phone"]


@dataclass
class BookingCart:
    session_id: str
    intent: str | None = None
    property_id: str | None = None
    property_name: str | None = None
    check_in: str | None = None
    check_out: str | None = None
    nights: int | None = None
    adults: int | None = None
    children: int | None = None
    rooms_count: int | None = None
    room_preference: str | None = None
    selected_room_id: str | None = None
    selected_room_name: str | None = None
    nightly_rate_paise: int | None = None
    taxes_paise: int | None = None
    total_paise: int | None = None
    currency: str = "INR"
    guest_name: str | None = None
    guest_phone: str | None = None
    guest_email: str | None = None
    special_requests: list[str] = field(default_factory=list)
    upsells: list[dict] = field(default_factory=list)
    booking_id: str | None = None
    payment_link: str | None = None
    payment_status: str | None = None
    confirmation_number: str | None = None
    booking_status: str | None = None
    provenance: dict[str, Provenance] = field(default_factory=dict)

    def set(self, name: str, value: Any, prov: Provenance) -> None:
        if not hasattr(self, name) or value in (None, ""):
            return
        changed = getattr(self, name) != value
        if changed and name in {"property_id", "property_name"}:
            self.selected_room_id = None
            self.selected_room_name = None
            self.provenance.pop("selected_room_id", None)
            self.provenance.pop("selected_room_name", None)
        if changed and name in {
            "property_id", "property_name", "check_in", "check_out", "adults",
            "children", "rooms_count", "selected_room_id",
        }:
            for field_name in (
                "nights", "nightly_rate_paise", "taxes_paise", "total_paise",
                "payment_link", "payment_status", "confirmation_number",
            ):
                setattr(self, field_name, None)
                self.provenance.pop(field_name, None)
            self.upsells = []
        setattr(self, name, value)
        # Never downgrade provenance (TOOL/CONFIRMED outrank INFERRED).
        cur = self.provenance.get(name)
        rank = {Provenance.INFERRED: 0, Provenance.CONFIRMED: 1, Provenance.TOOL: 2}
        if cur is None or rank[prov] >= rank[cur]:
            self.provenance[name] = prov

    def confirm(self, name: str) -> None:
        if name in self.provenance and self.provenance[name] == Provenance.INFERRED:
            self.provenance[name] = Provenance.CONFIRMED

    def missing_for_hold(self) -> list[str]:
        return [f for f in _HOLD_REQUIRED if getattr(self, f) in (None, "")]

    def snapshot(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "provenance"}
        d["provenance"] = {k: str(v) for k, v in self.provenance.items()}
        d["missing_for_hold"] = self.missing_for_hold()
        return d


# ---------------------------------------------------------------------------
# Harvest: fold tool arguments (INFERRED) and tool results (TOOL) into the cart.
# No deterministic slot extraction from raw speech — only structured tool I/O.
# ---------------------------------------------------------------------------

# tool-arg key -> cart field (what the LLM supplied = inferred until confirmed)
_ARG_TO_FIELD = {
    "property_id": "property_id", "room_id": "selected_room_id",
    "check_in": "check_in", "check_out": "check_out", "occupancy": "adults",
    "city": "room_preference", "adults": "adults", "children": "children",
    "rooms_count": "rooms_count",
}


def harvest_args(cart: BookingCart, tool_name: str, args: dict[str, Any]) -> None:
    for key, field_name in _ARG_TO_FIELD.items():
        if key in args:
            cart.set(field_name, args[key], Provenance.INFERRED)
    guest = args.get("guest") or {}
    if isinstance(guest, dict):
        cart.set("guest_name", guest.get("name"), Provenance.INFERRED)
        cart.set("guest_phone", guest.get("phone"), Provenance.INFERRED)
        cart.set("guest_email", guest.get("email"), Provenance.INFERRED)


def harvest_result(cart: BookingCart, tool_name: str, result: dict[str, Any]) -> None:
    """Pull tool-grounded facts (all TOOL provenance) out of a result dict."""
    if not isinstance(result, dict):
        return
    q = result.get("quote") if isinstance(result.get("quote"), dict) else None
    if q:
        cart.set("property_id", q.get("property_id"), Provenance.TOOL)
        cart.set("property_name", q.get("property_name"), Provenance.TOOL)
        cart.set("selected_room_id", q.get("room_id"), Provenance.TOOL)
        cart.set("selected_room_name", q.get("room_name"), Provenance.TOOL)
        cart.set("check_in", q.get("check_in"), Provenance.TOOL)
        cart.set("check_out", q.get("check_out"), Provenance.TOOL)
        cart.set("nights", q.get("nights"), Provenance.TOOL)
        cart.set("total_paise", q.get("grand_total_paise"), Provenance.TOOL)
        cart.set("taxes_paise", q.get("gst_paise"), Provenance.TOOL)
        if q.get("upsell_lines"):
            cart.upsells = [{"name": u.get("name"), "total_paise": u.get("total_paise")}
                            for u in q["upsell_lines"]]
    if result.get("booking_id"):
        cart.set("booking_id", result["booking_id"], Provenance.TOOL)
    if result.get("state"):
        cart.set("booking_status", result["state"], Provenance.TOOL)
    if result.get("payment_status"):
        cart.set("payment_status", result["payment_status"], Provenance.TOOL)
    if result.get("payment_url") or result.get("fresh_link"):
        cart.set("payment_link", result.get("payment_url") or result.get("fresh_link"),
                 Provenance.TOOL)
    conf = result.get("confirmation")
    if isinstance(conf, dict) and conf.get("pms_ref"):
        cart.set("confirmation_number", conf["pms_ref"], Provenance.TOOL)
