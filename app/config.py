"""Central configuration. All secrets and knobs read from env in one place."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    openai_api_key: str | None
    openai_model: str
    # Demo control: force payment outcomes without a real gateway.
    # One of "success" | "failure" | "abandon". Overridable per-request.
    payment_outcome: str
    # Postgres/Supabase connection string. When set, bookings persist there;
    # otherwise the app falls back to a local SQLite file.
    database_url: str | None
    # Razorpay TEST credentials. When set, real test payment links are created;
    # otherwise a mock link is used.
    razorpay_key_id: str | None
    razorpay_key_secret: str | None
    razorpay_webhook_secret: str | None

    @property
    def openai_ready(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def razorpay_ready(self) -> bool:
        return bool(self.razorpay_key_id and self.razorpay_key_secret)

    @property
    def persistence(self) -> str:
        return "postgres" if self.database_url else "sqlite"


def load_settings() -> Settings:
    return Settings(
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o"),
        payment_outcome=os.getenv("PAYMENT_OUTCOME", "success"),
        database_url=os.getenv("DATABASE_URL") or None,
        razorpay_key_id=os.getenv("RAZORPAY_KEY_ID") or None,
        razorpay_key_secret=os.getenv("RAZORPAY_KEY_SECRET") or None,
        razorpay_webhook_secret=os.getenv("RAZORPAY_WEBHOOK_SECRET") or None,
    )


settings = load_settings()

# Clear message the API layer can relay when the key is missing.
MISSING_KEY_MESSAGE = (
    "Add your OpenAI key to .env (OPENAI_API_KEY=...) and restart the server "
    "to enable the reservation agent."
)
