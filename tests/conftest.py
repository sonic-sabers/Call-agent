"""Shared test fixtures: a hermetic start for each test."""

import pytest

import app.tools  # noqa: F401  (registers all tools onto REGISTRY)
from app.domain.mocks import OPS_ALERTS, controls
from app.domain.store import booking_store


@pytest.fixture(autouse=True)
def clean_state():
    """Reset bookings, demo controls, and ops alerts before every test."""
    booking_store.clear()
    controls.payment_outcome = "success"
    controls.pms_fail_next = False
    controls.concurrent_last_room = False
    OPS_ALERTS.clear()
    yield
    booking_store.clear()
