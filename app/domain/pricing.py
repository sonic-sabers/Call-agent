"""Deterministic pricing engine — Law 1.

Pure Python, no LLM, no I/O beyond the read-only catalog. Given a stay, it
returns a fully itemised ``Quote``. The agent may only ever state numbers that
came out of here. All math is integer paise, so totals are reproducible to the
rupee with zero float drift.
"""

from __future__ import annotations

from datetime import date
from typing import Optional

from app.domain.models import (
    NightLine,
    Offer,
    Quote,
    UpsellLine,
)
from app.domain.state import build_payment_schedule  # single source of split math
from app.domain.store import Catalog, catalog as default_catalog


class PricingError(ValueError):
    """Raised on inputs the agent must relay back to the guest as an error."""


def _round_div(numerator: int, denominator: int) -> int:
    """Integer division rounded half-up (defensive; catalog rates are whole
    rupees so GST is usually exact, but this keeps paise honest regardless)."""
    return (numerator + denominator // 2) // denominator


def _validate_dates(check_in: str, check_out: str) -> int:
    try:
        ci = date.fromisoformat(check_in)
        co = date.fromisoformat(check_out)
    except ValueError as exc:
        raise PricingError(f"Invalid date format: {exc}") from None
    nights = (co - ci).days
    if nights <= 0:
        raise PricingError("Check-out must be after check-in.")
    return nights


def _offer_discount_paise(
    offer: Offer,
    *,
    room_subtotal_paise: int,
    nights: int,
    property_id: str,
    check_in: str,
) -> int:
    """Validate an offer against the stay and return the discount in paise.

    Raises PricingError if the offer does not apply, so the agent can relay
    exactly why (Law 1: no invented discounts, no silent no-ops)."""
    if nights < offer.min_nights:
        raise PricingError(
            f"Offer {offer.code} needs a minimum of {offer.min_nights} nights."
        )
    if not (offer.valid_from <= check_in <= offer.valid_to):
        raise PricingError(f"Offer {offer.code} is not valid for these dates.")
    if offer.applies_to != "all" and offer.applies_to != property_id:
        raise PricingError(f"Offer {offer.code} does not apply to this property.")

    if offer.discount_type == "percent":
        raw = _round_div(room_subtotal_paise * offer.value, 100)
    elif offer.discount_type == "flat":
        raw = offer.value
    else:  # pragma: no cover - guarded by data
        raise PricingError(f"Unknown discount type for offer {offer.code}.")

    return min(raw, offer.max_discount_paise, room_subtotal_paise)


def quote(
    property_id: str,
    room_id: str,
    check_in: str,
    check_out: str,
    occupancy: int,
    offer_code: Optional[str] = None,
    upsells: Optional[list[str]] = None,
    *,
    cat: Catalog | None = None,
) -> Quote:
    """Price a stay. The only place money comes from."""
    cat = cat or default_catalog
    upsells = upsells or []

    prop = cat.get_property(property_id)
    if prop is None:
        raise PricingError(f"Unknown property: {property_id}")
    room = cat.get_room(room_id)
    if room is None or room.property_id != property_id:
        raise PricingError(f"Unknown room for this property: {room_id}")

    nights = _validate_dates(check_in, check_out)

    if occupancy < 1:
        raise PricingError("Occupancy must be at least 1.")
    if occupancy > room.max_occupancy:
        raise PricingError(
            f"{room.name} holds up to {room.max_occupancy} guests; "
            f"{occupancy} requested."
        )

    # --- room charges, night by night (rejects sold-out / unlisted dates) ---
    night_lines: list[NightLine] = []
    for d in cat.stay_dates(check_in, check_out):
        dr = cat.day_rate(room_id, d)
        if dr is None:
            raise PricingError(f"No rate loaded for {room.name} on {d}.")
        if not dr.available or dr.rooms_left <= 0:
            raise PricingError(f"{room.name} is sold out on {d}.")
        night_lines.append(NightLine(date=d, rate_paise=dr.rate_paise))

    room_subtotal = sum(n.rate_paise for n in night_lines)

    # --- offer (validated; applies to room charges only) --------------------
    offer_discount = 0
    applied_code: Optional[str] = None
    if offer_code:
        offer = cat.get_offer(offer_code)
        if offer is None:
            raise PricingError(f"Unknown offer code: {offer_code}")
        offer_discount = _offer_discount_paise(
            offer,
            room_subtotal_paise=room_subtotal,
            nights=nights,
            property_id=property_id,
            check_in=check_in,
        )
        applied_code = offer.code

    # --- upsells ------------------------------------------------------------
    upsell_lines: list[UpsellLine] = []
    for uid in upsells:
        item = cat.get_upsell(uid)
        if item is None:
            raise PricingError(f"Unknown upsell: {uid}")
        if item.property_id != property_id:
            raise PricingError(f"Upsell {uid} does not belong to this property.")
        qty = nights if item.unit == "per_night" else 1
        line_total = item.price_paise * qty
        upsell_lines.append(
            UpsellLine(
                id=item.id,
                name=item.name,
                unit=item.unit,
                quantity=qty,
                unit_price_paise=item.price_paise,
                total_paise=line_total,
            )
        )
    upsell_subtotal = sum(u.total_paise for u in upsell_lines)

    # --- tax + grand total --------------------------------------------------
    taxable = room_subtotal - offer_discount + upsell_subtotal
    gst = _round_div(taxable * prop.gst_rate_pct, 100)
    grand_total = taxable + gst

    return Quote(
        property_id=property_id,
        room_id=room_id,
        check_in=check_in,
        check_out=check_out,
        nights=nights,
        occupancy=occupancy,
        currency=prop.currency,
        night_lines=night_lines,
        room_subtotal_paise=room_subtotal,
        offer_code=applied_code,
        offer_discount_paise=offer_discount,
        upsell_lines=upsell_lines,
        upsell_subtotal_paise=upsell_subtotal,
        taxable_paise=taxable,
        gst_rate_pct=prop.gst_rate_pct,
        gst_paise=gst,
        grand_total_paise=grand_total,
    )


def split_quote(quote_obj: Quote, deposit_pct: int, *, check_in: Optional[str] = None):
    """Split-payment maths for a quote: deposit + balance on the grand total."""
    return build_payment_schedule(
        quote_obj.grand_total_paise,
        deposit_pct=deposit_pct,
        check_in=check_in or quote_obj.check_in,
    )
