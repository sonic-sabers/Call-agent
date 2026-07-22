"""Mock external systems behind narrow interfaces.

Nothing here talks to a real gateway or PMS. Each class exposes the smallest
surface a real adapter would implement, so Razorpay/Mews/etc. can drop in later
without touching the agent or the tools.

  MockGateway  -> issues fake payment links, simulates success/failure/abandon.
  MockPMS      -> idempotent booking writes; can be forced to fail (saga test).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

PaymentOutcome = Literal["success", "failure", "abandon"]


class PMSWriteError(Exception):
    """Raised when the mock PMS write fails (used to exercise the saga)."""


class ConcurrentBookingError(Exception):
    """Raised when another guest took the last room before we could write."""


# --- Ops alerting -----------------------------------------------------------
# In production this would page an ops channel; here we just append so the demo
# (and tests) can assert an alert was raised on a partial failure.
OPS_ALERTS: list[dict[str, Any]] = []


def ops_alert(kind: str, detail: str) -> None:
    OPS_ALERTS.append({"kind": kind, "detail": detail})


@dataclass
class PaymentLink:
    ref: str
    url: str
    amount_paise: int
    purpose: str
    status: str = "pending"  # pending | paid | failed | abandoned


class MockGateway:
    """Issues fake payment links and simulates their outcome.

    The default outcome comes from the shared ``controls`` (demo panel / env);
    any call may override it so a single flow can force success or failure live.
    """

    def __init__(self) -> None:
        self._links: dict[str, PaymentLink] = {}

    def create_link(self, booking_id: str, amount_paise: int, purpose: str) -> PaymentLink:
        # Real Razorpay TEST link when keys are configured; else a mock link.
        rzp = self._razorpay_link(booking_id, amount_paise, purpose)
        if rzp is not None:
            self._links[rzp.ref] = rzp
            return rzp
        ref = f"pay_{uuid.uuid4().hex[:12]}"
        link = PaymentLink(
            ref=ref,
            url=f"https://pay.mehman.mock/{ref}",
            amount_paise=amount_paise,
            purpose=purpose,
        )
        self._links[ref] = link
        return link

    def _razorpay_link(self, booking_id: str, amount_paise: int, purpose: str):
        """Create a real Razorpay payment link in TEST mode; None if unconfigured
        or on any error (so payment never hard-fails during a demo)."""
        if not settings.razorpay_ready:
            return None
        try:
            import httpx

            reference = f"{booking_id}:{purpose}:{uuid.uuid4().hex[:6]}"
            resp = httpx.post(
                "https://api.razorpay.com/v1/payment_links",
                auth=(settings.razorpay_key_id, settings.razorpay_key_secret),
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "accept_partial": False,
                    "description": f"Mehman booking {booking_id} ({purpose})",
                    "reference_id": reference,
                    "reminder_enable": False,
                    "notes": {"booking_id": booking_id, "purpose": purpose},
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            return PaymentLink(
                ref=data["id"],
                url=data["short_url"],
                amount_paise=amount_paise,
                purpose=purpose,
            )
        except Exception as exc:  # noqa: BLE001 - demo resilience
            ops_alert("razorpay_link_failed", f"{booking_id}: {exc}")
            return None

    def charge(self, ref: str, outcome: PaymentOutcome | None = None) -> PaymentLink:
        link = self._links.get(ref)
        if link is None:
            raise ValueError(f"Unknown payment ref: {ref}")
        result = outcome or controls.payment_outcome
        link.status = {"success": "paid", "failure": "failed", "abandon": "abandoned"}[result]
        return link

    def get(self, ref: str) -> PaymentLink | None:
        return self._links.get(ref)


class MockPMS:
    """The property-management system of record for confirmed bookings.

    Writes are idempotent by ``booking_key`` (Law 2): the same key always maps
    to the same PMS reference, so a retry after a partial failure never creates
    a duplicate reservation.
    """

    def __init__(self) -> None:
        self._by_key: dict[str, str] = {}          # booking_key -> pms_ref
        self._records: dict[str, dict[str, Any]] = {}  # pms_ref -> payload

    def write_booking(self, booking_key: str, payload: dict[str, Any]) -> str:
        if booking_key in self._by_key:            # idempotent replay
            return self._by_key[booking_key]
        if controls.pms_fail_next:                 # demo/saga control: fail once
            controls.pms_fail_next = False
            raise PMSWriteError("PMS write failed (simulated)")
        pms_ref = f"PMS-{uuid.uuid4().hex[:8].upper()}"
        self._by_key[booking_key] = pms_ref
        self._records[pms_ref] = payload
        return pms_ref

    def get(self, pms_ref: str) -> dict[str, Any] | None:
        return self._records.get(pms_ref)


# --- Shared demo controls ---------------------------------------------------
from app.config import settings  # noqa: E402


@dataclass
class DemoControls:
    """Single source of demo levers, flipped by env or the Phase 7 panel.

    payment_outcome    : gateway result when a call doesn't override it.
    pms_fail_next      : force the next PMS write to fail once (saga retry test).
    concurrent_last_room: simulate another guest grabbing the last room.
    """

    payment_outcome: PaymentOutcome = "success"
    pms_fail_next: bool = False
    concurrent_last_room: bool = False


controls = DemoControls(payment_outcome=settings.payment_outcome)  # type: ignore[arg-type]

# Process-wide mock instances.
gateway = MockGateway()
pms = MockPMS()

