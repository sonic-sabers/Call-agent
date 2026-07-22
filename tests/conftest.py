"""Shared test fixtures: a hermetic start for each test.

SAFETY: force SQLite for the whole test run BEFORE any app import, so tests
(which wipe the booking store between cases) can NEVER touch a real Neon/Supabase
database configured via DATABASE_URL in .env.
"""

import os

os.environ["DATABASE_URL"] = ""  # must run before app.config loads settings

import pytest

import app.tools  # noqa: F401,E402  (registers all tools onto REGISTRY)
from app.domain.mocks import OPS_ALERTS, controls  # noqa: E402
from app.domain.store import booking_store, conversation_store, handoff_store  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state():
    """Reset bookings, conversations, handoffs, controls, and ops alerts."""
    booking_store.clear()
    conversation_store.clear()
    handoff_store.clear()
    controls.payment_outcome = "success"
    controls.pms_fail_next = False
    controls.concurrent_last_room = False
    OPS_ALERTS.clear()
    yield
    booking_store.clear()
    conversation_store.clear()
    handoff_store.clear()
