"""Catalog (read-only, in-memory) + BookingStore (SQLite, mutable).

Catalog data (properties, rooms, availability, offers, upsells, guests) is
immutable reference data loaded from JSON on startup. Bookings and payment
schedules mutate over a conversation, so they live in SQLite and survive
across turns.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

from app.domain.models import (
    Booking,
    DayRate,
    Guest,
    Offer,
    Property,
    RatePlan,
    Room,
    UpsellItem,
    rupees_to_paise,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent.parent / "mehman.db"


def _load_json(name: str) -> Any:
    return json.loads((DATA_DIR / name).read_text())


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

class Catalog:
    """In-memory, read-only view of the dummy hotel data."""

    def __init__(self) -> None:
        self.properties: dict[str, Property] = {}
        self.rooms: dict[str, Room] = {}
        self.availability: dict[str, dict[str, DayRate]] = {}
        self.offers: dict[str, Offer] = {}
        self.upsells: dict[str, UpsellItem] = {}
        self.guests: dict[str, Guest] = {}
        # One implicit default rate plan per room (see RatePlan docstring).
        self.default_rate_plan = RatePlan(id="standard", name="Standard Rate")
        self._load()

    def _load(self) -> None:
        for p in _load_json("properties.json"):
            self.properties[p["id"]] = Property(
                id=p["id"],
                name=p["name"],
                city=p["city"],
                state=p["state"],
                type=p["type"],
                check_in_time=p["check_in_time"],
                check_out_time=p["check_out_time"],
                gst_rate_pct=p["gst_rate_pct"],
                currency=p["currency"],
                cancellation_policy=p["cancellation_policy"],
                amenities=tuple(p["amenities"]),
                area_highlights=tuple(p["area_highlights"]),
                policies=p["policies"],
                address=p.get("address", ""),
                maps_url=p.get("maps_url", ""),
            )

        for r in _load_json("rooms.json"):
            self.rooms[r["id"]] = Room(
                id=r["id"],
                property_id=r["property_id"],
                name=r["name"],
                description=r["description"],
                max_occupancy=r["max_occupancy"],
                feature=r["feature"],
                display_order=r["display_order"],
                base_rate_paise=rupees_to_paise(r["base_rate"]),
                floor_rate_paise=rupees_to_paise(r["floor_rate"]),
                agent_discount_ceiling_pct=r["agent_discount_ceiling_pct"],
            )

        raw_avail = _load_json("availability.json")
        for room_id, days in raw_avail.items():
            self.availability[room_id] = {
                d: DayRate(
                    date=d,
                    available=info["available"],
                    rooms_left=info["rooms_left"],
                    rate_paise=rupees_to_paise(info["rate"]),
                )
                for d, info in days.items()
            }

        for o in _load_json("offers.json"):
            flat = o["discount_type"] == "flat"
            self.offers[o["code"]] = Offer(
                code=o["code"],
                name=o["name"],
                description=o["description"],
                discount_type=o["discount_type"],
                value=rupees_to_paise(o["value"]) if flat else o["value"],
                min_nights=o["min_nights"],
                valid_from=o["valid_from"],
                valid_to=o["valid_to"],
                applies_to=o["applies_to"],
                max_discount_paise=rupees_to_paise(o["max_discount"]),
            )

        for u in _load_json("upsells.json"):
            self.upsells[u["id"]] = UpsellItem(
                id=u["id"],
                property_id=u["property_id"],
                name=u["name"],
                description=u["description"],
                price_paise=rupees_to_paise(u["price"]),
                unit=u["unit"],
                timing=u["timing"],
                tags=tuple(u["tags"]),
                conversion=u.get("conversion", 0.5),
            )

        for g in _load_json("guests.json"):
            self.guests[g["id"]] = Guest(
                id=g["id"],
                name=g["name"],
                phone=g["phone"],
                email=g["email"],
                loyalty_tier=g["loyalty_tier"],
                loyalty_points=g["loyalty_points"],
                trip_type=g.get("trip_type"),
                notes=g.get("notes", ""),
                past_stays=g.get("past_stays", []),
            )

    # -- property / room lookups ------------------------------------------

    def get_property(self, property_id: str) -> Optional[Property]:
        return self.properties.get(property_id)

    def list_properties(self) -> list[Property]:
        return list(self.properties.values())

    def find_properties(self, *, city: str | None = None) -> list[Property]:
        props = self.list_properties()
        if city:
            needle = city.strip().lower()
            props = [p for p in props if needle in p.city.lower() or needle in p.name.lower()]
        return props

    def get_room(self, room_id: str) -> Optional[Room]:
        return self.rooms.get(room_id)

    def rooms_for_property(self, property_id: str) -> list[Room]:
        rooms = [r for r in self.rooms.values() if r.property_id == property_id]
        return sorted(rooms, key=lambda r: r.display_order)

    # -- availability ------------------------------------------------------

    def day_rate(self, room_id: str, iso_date: str) -> Optional[DayRate]:
        return self.availability.get(room_id, {}).get(iso_date)

    def stay_dates(self, check_in: str, check_out: str) -> list[str]:
        """The nights (dates) covered by a stay: [check_in .. check_out-1]."""
        ci = date.fromisoformat(check_in)
        co = date.fromisoformat(check_out)
        return [(ci + timedelta(days=i)).isoformat() for i in range((co - ci).days)]

    def is_room_available(self, room_id: str, check_in: str, check_out: str) -> bool:
        for d in self.stay_dates(check_in, check_out):
            dr = self.day_rate(room_id, d)
            if dr is None or not dr.available or dr.rooms_left <= 0:
                return False
        return True

    def min_rooms_left(self, room_id: str, check_in: str, check_out: str) -> int:
        counts = [
            (self.day_rate(room_id, d).rooms_left if self.day_rate(room_id, d) else 0)
            for d in self.stay_dates(check_in, check_out)
        ]
        return min(counts) if counts else 0

    def available_rooms(
        self,
        *,
        check_in: str,
        check_out: str,
        occupancy: int,
        property_id: str | None = None,
        city: str | None = None,
    ) -> list[dict[str, Any]]:
        """Rooms bookable for the whole stay, with the summed room rate."""
        if property_id:
            props = [self.get_property(property_id)] if self.get_property(property_id) else []
        elif city:
            props = self.find_properties(city=city)
        else:
            props = self.list_properties()

        results: list[dict[str, Any]] = []
        for prop in props:
            for room in self.rooms_for_property(prop.id):
                if room.max_occupancy < occupancy:
                    continue
                if not self.is_room_available(room.id, check_in, check_out):
                    continue
                nights = self.stay_dates(check_in, check_out)
                total = sum(self.day_rate(room.id, d).rate_paise for d in nights)
                results.append(
                    {
                        "property_id": prop.id,
                        "property_name": prop.name,
                        "room_id": room.id,
                        "room_name": room.name,
                        "feature": room.feature,
                        "max_occupancy": room.max_occupancy,
                        "nights": len(nights),
                        "room_subtotal_paise": total,
                        "rooms_left": self.min_rooms_left(room.id, check_in, check_out),
                        "display_order": room.display_order,
                    }
                )
        return results

    # -- offers / upsells / guests ----------------------------------------

    def get_offer(self, code: str) -> Optional[Offer]:
        return self.offers.get(code.strip().upper()) if code else None

    def upsells_for_property(self, property_id: str) -> list[UpsellItem]:
        return [u for u in self.upsells.values() if u.property_id == property_id]

    def get_upsell(self, upsell_id: str) -> Optional[UpsellItem]:
        return self.upsells.get(upsell_id)

    def get_guest(self, guest_id: str) -> Optional[Guest]:
        return self.guests.get(guest_id)

    def find_guest_by_phone(self, phone: str) -> Optional[Guest]:
        for g in self.guests.values():
            if g.phone == phone:
                return g
        return None


# ---------------------------------------------------------------------------
# BookingStore (SQLite)
# ---------------------------------------------------------------------------

class BookingStore:
    """Persists bookings so state survives across conversation turns.

    Idempotent by ``booking_key``: writing the same key twice returns the
    existing row rather than creating a duplicate (Law 2).
    """

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = str(db_path)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id TEXT PRIMARY KEY,
                booking_key TEXT UNIQUE NOT NULL,
                state TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def get(self, booking_id: str) -> Optional[Booking]:
        row = self._conn.execute(
            "SELECT data FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
        return Booking.from_dict(json.loads(row["data"])) if row else None

    def get_by_key(self, booking_key: str) -> Optional[Booking]:
        row = self._conn.execute(
            "SELECT data FROM bookings WHERE booking_key = ?", (booking_key,)
        ).fetchone()
        return Booking.from_dict(json.loads(row["data"])) if row else None

    def upsert(self, booking: Booking) -> Booking:
        payload = json.dumps(booking.to_dict())
        self._conn.execute(
            """
            INSERT INTO bookings (id, booking_key, state, data, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                state = excluded.state,
                data = excluded.data,
                updated_at = excluded.updated_at
            """,
            (
                booking.id,
                booking.booking_key,
                booking.state,
                payload,
                booking.created_at or booking.updated_at or "",
                booking.updated_at or "",
            ),
        )
        self._conn.commit()
        return booking

    def list(self) -> list[Booking]:
        rows = self._conn.execute("SELECT data FROM bookings ORDER BY created_at").fetchall()
        return [Booking.from_dict(json.loads(r["data"])) for r in rows]

    def clear(self) -> None:
        """Wipe all bookings (used by tests for a hermetic start)."""
        self._conn.execute("DELETE FROM bookings")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


class PostgresBookingStore:
    """Durable booking store backed by Postgres (Neon/Supabase).

    Same interface as BookingStore. Bookings survive restarts and deploys, so
    the dashboard reflects real history. Keeps ONE persistent connection and
    reuses it across calls, reconnecting only if it turns out to be dead
    (idle-timed-out by Neon/Render). A fresh connection per call was costing
    ~2.5s per write (TCP+TLS+auth handshake, plus Neon's serverless wake-up)
    — on a voice call every one of those seconds is heard as dead air.
    """

    def __init__(self, dsn: str) -> None:
        import psycopg  # lazy import so local/tests don't require the driver

        self._psycopg = psycopg
        self.dsn = dsn
        self._conn = None
        self._init_schema()

    def _connect(self):
        if self._conn is None or self._conn.closed:
            self._conn = self._psycopg.connect(self.dsn)
        return self._conn

    def _run(self, fn):
        """Run fn(conn) on the persistent connection; reconnect once and
        retry if it turned out to be dead."""
        try:
            return fn(self._connect())
        except self._psycopg.OperationalError:
            self._conn = None
            return fn(self._connect())

    def _init_schema(self) -> None:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bookings (
                        id TEXT PRIMARY KEY,
                        booking_key TEXT UNIQUE NOT NULL,
                        state TEXT NOT NULL,
                        data JSONB NOT NULL,
                        created_at TEXT,
                        updated_at TEXT
                    )
                    """
                )
            conn.commit()
        self._run(op)

    def _one(self, sql: str, params: tuple) -> Optional[Booking]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchone()
        row = self._run(op)
        # jsonb comes back as a dict already.
        return Booking.from_dict(row[0]) if row else None

    def get(self, booking_id: str) -> Optional[Booking]:
        return self._one("SELECT data FROM bookings WHERE id = %s", (booking_id,))

    def get_by_key(self, booking_key: str) -> Optional[Booking]:
        return self._one("SELECT data FROM bookings WHERE booking_key = %s", (booking_key,))

    def upsert(self, booking: Booking) -> Booking:
        from psycopg.types.json import Json

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO bookings (id, booking_key, state, data, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        state = EXCLUDED.state,
                        data = EXCLUDED.data,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        booking.id, booking.booking_key, booking.state,
                        Json(booking.to_dict()),
                        booking.created_at or booking.updated_at or "",
                        booking.updated_at or "",
                    ),
                )
            conn.commit()
        self._run(op)
        return booking

    def list(self) -> list[Booking]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute("SELECT data FROM bookings ORDER BY created_at")
                return cur.fetchall()
        rows = self._run(op)
        return [Booking.from_dict(r[0]) for r in rows]

    def clear(self) -> None:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute("DELETE FROM bookings")
            conn.commit()
        self._run(op)

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()
        self._conn = None


def make_booking_store():
    """Pick the durable Postgres store when DATABASE_URL is set, else SQLite."""
    from app.config import settings

    if settings.database_url:
        try:
            store = PostgresBookingStore(settings.database_url)
            print("[store] bookings persistence: Postgres (Neon/Supabase)")
            return store
        except Exception as exc:  # never crash boot — fall back to SQLite
            print(f"[store] Postgres unavailable ({exc}); falling back to SQLite")
    else:
        print("[store] bookings persistence: SQLite (set DATABASE_URL for Supabase)")
    return BookingStore()


# ---------------------------------------------------------------------------
# Generic JSON document store (conversations, handoffs) — SQLite or Postgres
# ---------------------------------------------------------------------------

_ALLOWED_TABLES = {"conversations", "handoffs", "housr_calls"}  # table names are code constants


class SqliteDocStore:
    """Simple id -> JSON document table in the local SQLite file."""

    def __init__(self, table: str, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        assert table in _ALLOWED_TABLES, table
        self.table = table
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table} "
            "(id TEXT PRIMARY KEY, data TEXT NOT NULL, created_at TEXT, updated_at TEXT)"
        )
        self._conn.commit()

    def put(self, doc_id: str, data: dict, created_at: str = "", updated_at: str = "") -> None:
        self._conn.execute(
            f"INSERT INTO {self.table} (id, data, created_at, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
            (doc_id, json.dumps(data), created_at, updated_at),
        )
        self._conn.commit()

    def get(self, doc_id: str) -> Optional[dict]:
        row = self._conn.execute(
            f"SELECT data FROM {self.table} WHERE id = ?", (doc_id,)
        ).fetchone()
        return json.loads(row["data"]) if row else None

    def list(self) -> list[dict]:
        rows = self._conn.execute(
            f"SELECT data FROM {self.table} ORDER BY updated_at"
        ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def clear(self) -> None:
        self._conn.execute(f"DELETE FROM {self.table}")
        self._conn.commit()


class PostgresDocStore:
    """id -> JSONB document table in Postgres/Neon. Keeps one persistent
    connection (see PostgresBookingStore for why per-call connections were
    costing seconds each)."""

    def __init__(self, table: str, dsn: str) -> None:
        assert table in _ALLOWED_TABLES, table
        import psycopg

        self._psycopg = psycopg
        self.table = table
        self.dsn = dsn
        self._conn = None

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} "
                    "(id TEXT PRIMARY KEY, data JSONB NOT NULL, created_at TEXT, updated_at TEXT)"
                )
            conn.commit()
        self._run(op)

    def _connect(self):
        if self._conn is None or self._conn.closed:
            self._conn = self._psycopg.connect(self.dsn)
        return self._conn

    def _run(self, fn):
        try:
            return fn(self._connect())
        except self._psycopg.OperationalError:
            self._conn = None
            return fn(self._connect())

    def put(self, doc_id: str, data: dict, created_at: str = "", updated_at: str = "") -> None:
        from psycopg.types.json import Json

        def op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO {self.table} (id, data, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (id) DO UPDATE SET data=EXCLUDED.data, updated_at=EXCLUDED.updated_at",
                    (doc_id, Json(data), created_at, updated_at),
                )
            conn.commit()
        self._run(op)

    def get(self, doc_id: str) -> Optional[dict]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(f"SELECT data FROM {self.table} WHERE id = %s", (doc_id,))
                return cur.fetchone()
        row = self._run(op)
        return row[0] if row else None

    def list(self) -> list[dict]:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(f"SELECT data FROM {self.table} ORDER BY updated_at")
                return cur.fetchall()
        rows = self._run(op)
        return [r[0] for r in rows]

    def clear(self) -> None:
        def op(conn):
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {self.table}")
            conn.commit()
        self._run(op)


def make_doc_store(table: str):
    """Durable Postgres doc store when DATABASE_URL is set, else SQLite."""
    from app.config import settings

    if settings.database_url:
        try:
            return PostgresDocStore(table, settings.database_url)
        except Exception as exc:
            print(f"[store] {table}: Postgres unavailable ({exc}); using SQLite")
    return SqliteDocStore(table)


# ---------------------------------------------------------------------------
# Process-wide singletons
# ---------------------------------------------------------------------------

catalog = Catalog()
booking_store = make_booking_store()
conversation_store = make_doc_store("conversations")
handoff_store = make_doc_store("handoffs")
