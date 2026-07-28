"""Domain models for the reservation agent.

Money rule (Law 1 support): every monetary field is an integer count of
**paise**. Rupee amounts from the JSON catalog are converted on load
(``rupees_to_paise``). Never store money as a float.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Money helpers
# ---------------------------------------------------------------------------

def rupees_to_paise(rupees: float | int) -> int:
    """Convert a rupee amount to integer paise (round to nearest paisa)."""
    return int(round(rupees * 100))


def paise_to_rupees(paise: int) -> float:
    return paise / 100


def _indian_grouping(n: int) -> str:
    """Group an integer with Indian thousands/lakh separators."""
    neg = n < 0
    s = str(abs(n))
    if len(s) <= 3:
        out = s
    else:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        out = ",".join(parts) + "," + tail
    return ("-" if neg else "") + out


def format_inr(paise: int) -> str:
    """Human string like 'Rs. 18,240' for agent-facing text (whole rupees)."""
    rupees = paise / 100
    if float(rupees).is_integer():
        return f"Rs. {_indian_grouping(int(rupees))}"
    return f"Rs. {rupees:,.2f}"


# ---------------------------------------------------------------------------
# Catalog models (read-only, loaded from JSON)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Property:
    id: str
    name: str
    city: str
    state: str
    type: str
    check_in_time: str
    check_out_time: str
    gst_rate_pct: int
    currency: str
    cancellation_policy: str
    amenities: tuple[str, ...]
    area_highlights: tuple[str, ...]
    policies: dict[str, Any]
    address: str = ""
    maps_url: str = ""


@dataclass(frozen=True)
class Room:
    id: str
    property_id: str
    name: str
    description: str
    max_occupancy: int
    feature: str
    display_order: int
    base_rate_paise: int
    floor_rate_paise: int
    agent_discount_ceiling_pct: int


@dataclass(frozen=True)
class RatePlan:
    """Fare basis for a room. The catalog uses one default plan per room; the
    field exists so real refundable/non-refundable/breakfast plans can slot in
    later without touching pricing."""

    id: str
    name: str
    includes_breakfast: bool = False
    refundable: bool = True
    rate_modifier_pct: int = 0  # +/- adjustment on the nightly rate


@dataclass(frozen=True)
class DayRate:
    date: str  # ISO YYYY-MM-DD
    available: bool
    rooms_left: int
    rate_paise: int


@dataclass(frozen=True)
class Offer:
    code: str
    name: str
    description: str
    discount_type: str  # "percent" | "flat"
    value: int          # percent points, or flat paise (flat converted on load)
    min_nights: int
    valid_from: str
    valid_to: str
    applies_to: str     # "all" | property_id
    max_discount_paise: int


@dataclass(frozen=True)
class UpsellItem:
    id: str
    property_id: str
    name: str
    description: str
    price_paise: int
    unit: str     # "per_night" | "per_stay"
    timing: str   # "at_quote" | "post_book" | "pre_arrival"
    tags: tuple[str, ...]
    conversion: float = 0.5  # likelihood of selling (0-1); higher sells first


@dataclass
class Guest:
    id: str
    name: str
    phone: str
    email: str
    loyalty_tier: Optional[str]
    loyalty_points: int
    trip_type: Optional[str]
    notes: str = ""
    past_stays: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Quote (produced by the deterministic pricing engine — Phase 3)
# ---------------------------------------------------------------------------

@dataclass
class NightLine:
    date: str
    rate_paise: int


@dataclass
class UpsellLine:
    id: str
    name: str
    unit: str
    quantity: int
    unit_price_paise: int
    total_paise: int


@dataclass
class Quote:
    property_id: str
    room_id: str
    check_in: str
    check_out: str
    nights: int
    occupancy: int
    currency: str
    night_lines: list[NightLine]
    room_subtotal_paise: int
    offer_code: Optional[str]
    offer_discount_paise: int
    upsell_lines: list[UpsellLine]
    upsell_subtotal_paise: int
    taxable_paise: int          # room_subtotal - offer_discount + upsells
    gst_rate_pct: int
    gst_paise: int
    grand_total_paise: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Payment + Booking (mutable, persisted in SQLite — Phases 2/5)
# ---------------------------------------------------------------------------

@dataclass
class PaymentSchedule:
    """Full payment, or split (deposit now + balance scheduled)."""

    kind: str                       # "full" | "split"
    total_paise: int
    deposit_paise: int
    balance_paise: int
    deposit_pct: int = 100
    reminders: list[str] = field(default_factory=list)  # e.g. ["T-3","T-1","arrival"]
    balance_due_date: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StatusEvent:
    state: str
    at: str        # ISO timestamp
    reason: str = ""


@dataclass
class Booking:
    id: str
    booking_key: str          # idempotency key: never double-writes
    property_id: str
    room_id: str
    guest: dict[str, Any]     # snapshot of guest details captured at booking
    check_in: str
    check_out: str
    occupancy: int
    quote: dict[str, Any]     # Quote.to_dict() snapshot
    state: str
    status_history: list[StatusEvent] = field(default_factory=list)
    payment_schedule: Optional[dict[str, Any]] = None
    hold_expires_at: Optional[str] = None
    upsells: list[dict[str, Any]] = field(default_factory=list)
    pms_ref: Optional[str] = None
    retry_queued: bool = False
    pending_payment_ref: Optional[str] = None
    pending_payment_url: Optional[str] = None
    pending_payment_amount_paise: Optional[int] = None
    pending_payment_purpose: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    adults: Optional[int] = None
    children: Optional[int] = None
    rooms_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Booking":
        history = [StatusEvent(**e) for e in data.get("status_history", [])]
        payload = {**data, "status_history": history}
        return cls(**payload)
