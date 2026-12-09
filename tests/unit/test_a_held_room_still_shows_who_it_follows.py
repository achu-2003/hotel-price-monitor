"""A room of ours that is held still says which room it follows, and its price.

The owner read three websites' tables and found "—" and "not shown" all
over them: a room of ours not on sale tonight showed no pair and no price
of theirs, though both were known. Display only -- nothing is proposed.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services import repricing as rule

D = Decimal
NIGHT = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
OURS = SimpleNamespace(id=9, name="ASG HOLIDAY RESORTS")
STERLING = SimpleNamespace(id=10, name="Sterling")
SITE = 2
STANDARD, KING, VILLA = 21, 22, 23
OPEN = rule.Rule(max_step_pct=D("100"), floor_pct=D("10"), ceiling_pct=D("500"), round_to=10)


def _series(room_type_id, excl, *, hotel, available=True):
    return SimpleNamespace(
        room_type_id=room_type_id, is_available=available, source_id=SITE, meal_plan=None,
        last_price_exclusive=D(excl), last_taxes_fees=D("0"), last_price_inclusive=None,
        current_price=None, currency="INR", offer_key=f"{hotel}-{room_type_id}",
        check_in=NIGHT, check_out=NIGHT + timedelta(days=1), last_checked_at=NOW,
    )


BENCH = rule.Benchmark(hotel_id=10, hotel="Sterling", undercut=D("100"), with_tax=False,
                       room_pairs={STANDARD: "Mountain View Classic Room", VILLA: "Cottage"})
THEIRS = [(_series(40, "5800", hotel=10), STERLING, "Mountain View Classic Room")]


def test_our_room_sold_out_still_names_their_room_and_price():
    rows = [(_series(STANDARD, "6000", hotel=9, available=False), OURS, "Standard Double Room"),
            *THEIRS]
    [p] = rule.propose(rows, own_hotel_id=9, rule=OPEN, benchmark=BENCH, now=NOW)
    assert p.held and p.target is None
    assert p.their_side.room == "Mountain View Classic Room"
    assert p.their_side.entry.price == D("5800")


def test_a_room_the_site_did_not_show_still_names_its_pair():
    [p_villa] = rule.with_unread_rooms([], {VILLA: "Luxury villa"}, "Goibibo", rows=THEIRS,
                                       own_hotel_id=9, benchmark=BENCH, source_id=SITE)
    assert p_villa.held.startswith("not on sale tonight")
    assert p_villa.their_side.room == "Cottage" and p_villa.their_side.entry is None
    [p_std] = rule.with_unread_rooms([], {STANDARD: "Standard Double Room"}, rows=THEIRS,
                                     own_hotel_id=9, benchmark=BENCH, source_id=SITE)
    assert p_std.their_side.entry.price == D("5800")


def test_an_unpaired_room_says_so():
    rows = [(_series(KING, "11000", hotel=9), OURS, "Superior King Room"), *THEIRS]
    [p] = rule.propose(rows, own_hotel_id=9, rule=OPEN, benchmark=BENCH, now=NOW)
    assert p.their_side.room is None and p.their_side.hotel == "Sterling"
