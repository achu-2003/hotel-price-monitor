"""A followed room that is not on sale on our site is followed where it is.

Since 2 Dec 2026 Ananthyam takes no bookings on Booking.com and shows sold
out on Agoda. ASG's Family Suite and Junior Suite follow Ananthyam's Family
Room and Villa, so on those two sites they were held every run, while
Goibibo went on selling both rooms. The owner's rule (7 Dec 2026): follow
the same room on the site that still sells it.

What must hold:

    the same room   only the room the owner paired, never another of theirs;
    a fresh price   a reading older than the stale limit is not followed --
                    the lane's own stale guard does not look at other sites;
    our site first  when our site has the room on sale, nothing changes;
    said so         the proposal names the site the price came from.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services import repricing as rule

D = Decimal
NIGHT = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
OURS = SimpleNamespace(id=9, name="ASG HOLIDAY RESORTS")
STERLING = SimpleNamespace(id=10, name="Sterling")
ANANTHYAM = SimpleNamespace(id=1, name="Ananthyam Resort")
BOOKING_COM, GOIBIBO, AGODA = 2, 8, 6
FAMILY_SUITE = 29
OPEN = rule.Rule(max_step_pct=D("100"), floor_pct=D("10"), ceiling_pct=D("500"), round_to=10)


def _series(room_type_id, excl, *, hotel, source=BOOKING_COM, available=True,
            read=NOW - timedelta(minutes=10)):
    return SimpleNamespace(
        room_type_id=room_type_id, is_available=available, source_id=source, meal_plan=None,
        last_price_exclusive=D(excl), last_taxes_fees=D("0"), last_price_inclusive=None,
        current_price=None, currency="INR", offer_key=f"{hotel}-{room_type_id}-{source}",
        check_in=NIGHT, check_out=NIGHT + timedelta(days=1), last_checked_at=read,
    )


def _bench():
    return rule.Benchmark(hotel_id=10, hotel="Sterling", undercut=D("100"), with_tax=False,
                          room_pairs={FAMILY_SUITE: "Family Room"},
                          room_hotels={FAMILY_SUITE: (1, "Ananthyam Resort")})


def _propose(theirs, *, now=NOW):
    rows = [(_series(FAMILY_SUITE, "10500", hotel=9), OURS, "Family Suite"), *theirs]
    [p] = rule.propose(rows, own_hotel_id=OURS.id, rule=OPEN,
                       room_type_ids={FAMILY_SUITE}, benchmark=_bench(), now=now)
    return p


def test_sold_out_on_our_site_follows_the_same_room_where_it_sells():
    p = _propose([
        (_series(31, "15000", hotel=1, available=False), ANANTHYAM, "Family Room"),
        (_series(31, "12000", hotel=1, source=GOIBIBO), ANANTHYAM, "Family Room"),
    ])
    assert p.held is None
    assert p.market == D("12000")
    assert p.target == D("11900")
    assert p.their_site_id == GOIBIBO
    assert p.benchmark == "Ananthyam Resort"


def test_only_the_room_the_owner_paired():
    p = _propose([
        (_series(33, "6000", hotel=1, source=GOIBIBO), ANANTHYAM, "Superior Room"),
    ])
    assert p.target is None
    assert "not on sale tonight" in p.held
    assert "nor on any other site" in p.held


def test_an_old_reading_elsewhere_is_not_followed():
    """Goibibo last read Ananthyam two days ago: that is not tonight's price."""
    p = _propose([
        (_series(31, "12000", hotel=1, source=GOIBIBO, read=NOW - timedelta(days=2)),
         ANANTHYAM, "Family Room"),
    ])
    assert p.target is None
    assert p.their_site_id is None


def test_our_own_site_is_still_preferred():
    p = _propose([
        (_series(31, "15000", hotel=1), ANANTHYAM, "Family Room"),
        (_series(31, "12000", hotel=1, source=GOIBIBO), ANANTHYAM, "Family Room"),
    ])
    assert p.market == D("15000")
    assert p.their_site_id is None


def test_the_cheapest_fresh_site_when_several_sell_it():
    p = _propose([
        (_series(31, "13000", hotel=1, source=AGODA), ANANTHYAM, "Family Room"),
        (_series(31, "12000", hotel=1, source=GOIBIBO), ANANTHYAM, "Family Room"),
    ])
    assert p.their_site_id == GOIBIBO


def test_without_a_clock_nothing_crosses_sites():
    """Callers that pass no ``now`` keep the old behaviour: held."""
    p = _propose([(_series(31, "12000", hotel=1, source=GOIBIBO), ANANTHYAM, "Family Room")],
                 now=None)
    assert p.target is None
