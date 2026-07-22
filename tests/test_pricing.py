"""Phase 3 tests: pricing is deterministic and reproducible to the rupee.

Anchored to the seeded 2026 calendar. Rates: deluxe base Rs. 8,000 (weekday),
Rs. 10,000 (Fri/Sat), Rs. 12,800 (high-demand). Polo Orchid GST = 12%.
"""

import pytest

from app.domain.pricing import PricingError, quote, split_quote


# --- 1. plain 2-night weekday stay ------------------------------------------

def test_plain_two_night_stay():
    q = quote("polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2)
    assert q.nights == 2
    assert [n.rate_paise for n in q.night_lines] == [800_000, 800_000]
    assert q.room_subtotal_paise == 1_600_000
    assert q.offer_discount_paise == 0
    assert q.gst_rate_pct == 12
    assert q.gst_paise == 192_000
    assert q.grand_total_paise == 1_792_000  # Rs. 17,920


# --- 2. stay crossing a high-demand date ------------------------------------

def test_stay_crossing_high_demand_date():
    # 08-13 Thu (Rs. 8,000) + 08-14 Fri high-demand (Rs. 12,800).
    q = quote("polo-orchid", "polo-orchid-deluxe", "2026-08-13", "2026-08-15", 2)
    assert [n.rate_paise for n in q.night_lines] == [800_000, 1_280_000]
    assert q.room_subtotal_paise == 2_080_000
    assert q.gst_paise == 249_600
    assert q.grand_total_paise == 2_329_600  # Rs. 23,296


# --- 3. offer code applied ---------------------------------------------------

def test_offer_code_applied():
    # MONSOON15 now needs 3+ nights. Superior x3 = Rs. 16,500; 15% = Rs. 2,475,
    # under the Rs. 2,500 cap, so the full percent applies.
    q = quote(
        "polo-towers", "polo-towers-superior", "2026-07-27", "2026-07-30", 2,
        offer_code="MONSOON15",
    )
    assert q.offer_code == "MONSOON15"
    assert q.room_subtotal_paise == 1_650_000
    assert q.offer_discount_paise == 247_500  # 15% of Rs. 16,500
    assert q.taxable_paise == 1_402_500
    assert q.gst_paise == 168_300
    assert q.grand_total_paise == 1_570_800


def test_offer_max_discount_cap():
    # Deluxe x3 = Rs. 24,000. 15% = Rs. 3,600, capped at the stricter Rs. 2,500.
    q = quote(
        "polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-30", 2,
        offer_code="MONSOON15",
    )
    assert q.room_subtotal_paise == 2_400_000
    assert q.offer_discount_paise == 250_000  # capped at Rs. 2,500


def test_offer_below_min_nights_raises():
    # 2 nights no longer qualifies (minimum is now 3).
    with pytest.raises(PricingError, match="minimum of 3 nights"):
        quote(
            "polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2,
            offer_code="MONSOON15",
        )


# --- 4. split payment --------------------------------------------------------

def test_split_payment_maths():
    q = quote("polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2)
    sched = split_quote(q, deposit_pct=50)
    assert sched.kind == "split"
    assert sched.deposit_paise == 896_000
    assert sched.balance_paise == 896_000
    assert sched.deposit_paise + sched.balance_paise == q.grand_total_paise


# --- upsells -----------------------------------------------------------------

def test_upsells_priced_by_unit():
    # Breakfast Rs. 900 per_night x2 = Rs. 1,800; late checkout Rs. 1,200 per_stay.
    q = quote(
        "polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2,
        upsells=["polo-orchid-breakfast", "polo-orchid-late-checkout"],
    )
    lines = {u.id: u for u in q.upsell_lines}
    assert lines["polo-orchid-breakfast"].quantity == 2
    assert lines["polo-orchid-breakfast"].total_paise == 180_000
    assert lines["polo-orchid-late-checkout"].quantity == 1
    assert lines["polo-orchid-late-checkout"].total_paise == 120_000
    assert q.upsell_subtotal_paise == 300_000
    # GST applies to room + upsells: (1,600,000 + 300,000) * 12% = 228,000.
    assert q.taxable_paise == 1_900_000
    assert q.gst_paise == 228_000
    assert q.grand_total_paise == 2_128_000


# --- impossible inputs -------------------------------------------------------

def test_checkout_before_checkin_raises():
    with pytest.raises(PricingError, match="Check-out must be after"):
        quote("polo-orchid", "polo-orchid-deluxe", "2026-07-29", "2026-07-27", 2)


def test_occupancy_over_max_raises():
    with pytest.raises(PricingError, match="holds up to 2 guests"):
        quote("polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 3)


def test_sold_out_date_raises():
    # Inventory is seeded fully available now, so inject a sold-out night and
    # confirm the engine still refuses to price it.
    from dataclasses import replace
    from app.domain.store import catalog

    room, day = "polo-orchid-suite", "2026-08-15"
    original = catalog.availability[room][day]
    catalog.availability[room][day] = replace(original, available=False, rooms_left=0)
    try:
        with pytest.raises(PricingError, match="sold out"):
            quote("polo-orchid", room, "2026-08-15", "2026-08-17", 2)
    finally:
        catalog.availability[room][day] = original


def test_reproducible_to_the_rupee():
    # Same inputs -> byte-identical totals, every time.
    a = quote("polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2)
    b = quote("polo-orchid", "polo-orchid-deluxe", "2026-07-27", "2026-07-29", 2)
    assert a.grand_total_paise == b.grand_total_paise == 1_792_000
