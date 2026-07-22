"""Importing this package registers every tool onto the shared REGISTRY.

Order doesn't matter for registration, but keep booking before payment since
payment imports helpers from booking.
"""

from app.tools import (  # noqa: F401
    availability,
    booking,
    escalation,
    info,
    loyalty,
    misc,
    negotiate,
    offers,
    payment,
    pricing_tools,
    rooms,
    upsell,
)

from app.registry import REGISTRY

__all__ = ["REGISTRY"]
