"""A followed hotel sold out everywhere lifts our rate off ITS last price.

On 7 Dec 2026 Ananthyam was full on Goibibo and took no bookings on
Booking.com or Agoda, so the three rooms of ASG's that follow it had nothing
to follow anywhere and sat held at whatever rate they had. The owner's rule
(7 Dec): a sell-out is demand -- lift by the rule's sold-out percentage.

What must hold:

    anchored       on THEIR last price less the gap, never on our own rate,
                   so a second run (or a second night full) cannot add the
                   lift again: the ratcheting that walked RMS to 23k;
    on evidence    a fresh reading that says full -- the room shown
                   unavailable, or a check of the hotel that said sold out.
                   A room merely missing from the page is held as before;
    on sale wins   if any site still sells the room, that price is followed;
    limits stay    the step cap and the ceiling still apply.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services import repricing as rule
from app.services import repricing_data as data
from app.services.room_matching import normalize_room_name

D = Decimal
NIGHT = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
OURS = SimpleNamespace(id=9, name="ASG HOLIDAY RESORTS")
ANANTHYAM = SimpleNamespace(id=1, name="Ananthyam Resort")
BOOKING_COM, GOIBIBO = 2, 8
FAMILY_SUITE = 29
OPEN = rule.Rule(max_step_pct=D("100"), floor_pct=D("10"), ceiling_pct=D("500"), round_to=10,
                 sold_out_pct=D("10"))


def _series(room_type_id, excl, *, hotel, source=BOOKING_COM, available=True,
            read=NOW - timedelta(minutes=10), night=NIGHT, meal_plan=None):
    return SimpleNamespace(
        room_type_id=room_type_id, hotel_id=hotel, is_available=available, source_id=source,
        meal_plan=meal_plan, last_price_exclusive=D(excl), last_taxes_fees=D("0"),
        last_price_inclusive=None, current_price=None, currency="INR",
        offer_key=f"{hotel}-{room_type_id}-{source}-{night}",
        check_in=night, check_out=night + timedelta(days=1), last_checked_at=read,
    )


def _bench(**kw):
    return rule.Benchmark(hotel_id=10, hotel="Sterling", undercut=D("100"), with_tax=False,
                          room_pairs={FAMILY_SUITE: "Family Room"},
                          room_hotels={FAMILY_SUITE: (1, "Ananthyam Resort")}, **kw)


def _last_sold(*series):
    """What the run loads: their on-sale rows of earlier nights."""
    full = data.with_sold_out(_bench(), [], [(s, "Ananthyam Resort", "Family Room") for s in series])
    return full.last_sold


def _propose(theirs, *, ours="10500", rules=OPEN, **bench):
    rows = [(_series(FAMILY_SUITE, ours, hotel=9), OURS, "Family Suite"), *theirs]
    [p] = rule.propose(rows, own_hotel_id=OURS.id, rule=rules, room_type_ids={FAMILY_SUITE},
                       benchmark=_bench(**bench), now=NOW)
    return p


def test_full_on_goibibo_lifts_off_their_last_price():
    """Ananthyam's Family Room last sold at 12,000; full tonight on Goibibo."""
    p = _propose([], full={1: "Goibibo"},
                 last_sold=_last_sold(_series(31, "12000", hotel=1, source=GOIBIBO,
                                              night=NIGHT - timedelta(days=2))))
    assert p.held is None
    assert p.market == D("12000")
    assert p.wanted == D("13090.00")            # (12,000 - 100) + 10%
    assert p.target == D("13090.00")
    assert p.demand_pct == D("10")
    assert "sold out tonight" in p.demand_note and "Goibibo" in p.demand_note
    assert p.their_site_id == GOIBIBO


def test_a_room_shown_sold_out_tonight_is_anchored_on_tonights_last_price():
    p = _propose([(_series(31, "14000", hotel=1, available=False), ANANTHYAM, "Family Room")])
    assert p.market == D("14000")
    assert p.target == D("15290.00")            # (14,000 - 100) + 10%
    assert p.their_site_id is None


def test_the_lift_does_not_ratchet():
    """Run again after the rate was written: the same target, not +10% more."""
    bench = dict(full={1: "Goibibo"},
                 last_sold=_last_sold(_series(31, "12000", hotel=1, source=GOIBIBO,
                                              night=NIGHT - timedelta(days=2))))
    first = _propose([], **bench)
    again = _propose([], ours=str(first.target), **bench)
    assert again.target == first.target


def test_missing_from_the_page_is_not_sold_out():
    """No evidence of a sell-out: held, as before."""
    p = _propose([], last_sold=_last_sold(_series(31, "12000", hotel=1, source=GOIBIBO,
                                                  night=NIGHT - timedelta(days=2))))
    assert p.target is None
    assert "not on sale tonight" in p.held


def test_full_but_never_priced_is_held():
    p = _propose([], full={1: "Goibibo"})
    assert p.target is None


def test_an_old_sold_out_reading_is_not_evidence():
    p = _propose([(_series(31, "14000", hotel=1, available=False,
                           read=NOW - timedelta(hours=5)), ANANTHYAM, "Family Room")])
    assert p.target is None


def test_a_site_still_selling_it_is_followed_instead():
    p = _propose([(_series(31, "12000", hotel=1, source=GOIBIBO), ANANTHYAM, "Family Room")],
                 full={1: "Booking.com"})
    assert p.market == D("12000")
    assert p.target == D("11900")
    assert p.demand_pct == D("0")


def test_the_step_cap_still_applies():
    capped = rule.Rule(max_step_pct=D("5"), floor_pct=D("10"), ceiling_pct=D("500"),
                       round_to=10, sold_out_pct=D("10"))
    p = _propose([(_series(31, "14000", hotel=1, available=False), ANANTHYAM, "Family Room")],
                 rules=capped)
    assert p.target <= D("10500") * D("1.05")
    assert p.capped


def test_no_lift_when_the_owner_set_none():
    none = rule.Rule(max_step_pct=D("100"), floor_pct=D("10"), ceiling_pct=D("500"),
                     round_to=10, sold_out_pct=D("0"))
    p = _propose([(_series(31, "14000", hotel=1, available=False), ANANTHYAM, "Family Room")],
                 rules=none)
    assert p.target is None


def test_the_newest_night_wins_then_the_cheapest_site():
    last = _last_sold(
        _series(31, "9000", hotel=1, source=GOIBIBO, night=NIGHT - timedelta(days=6)),
        _series(31, "12500", hotel=1, source=BOOKING_COM, night=NIGHT - timedelta(days=2)),
        _series(31, "12000", hotel=1, source=GOIBIBO, night=NIGHT - timedelta(days=2)),
    )
    assert last[(1, normalize_room_name("Family Room"), None)].price == D("12000")
