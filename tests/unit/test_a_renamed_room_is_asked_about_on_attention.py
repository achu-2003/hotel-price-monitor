"""A site that renames one of our rooms is asked about on Attention.

Around 13 Nov 2026 Agoda began printing ASG's Standard Double as "Classic
Hotel Room" and its Superior King as "Honeymoon Suite - Non-Smoking". Ingest
filed both as new rooms (rightly: it does not guess), and the two mapped
rooms sat held on Repricing as "not on sale" for three weeks with nothing
anywhere linking the two facts. See app/services/room_renames.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.services import room_renames as rr

NOW = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
NOV_13 = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
LONG_AGO = datetime(2026, 10, 10, tzinfo=UTC)

DELUXE_DOUBLE, STANDARD_DOUBLE, SUPERIOR_KING, FAMILY_SUITE = 25, 27, 28, 29
SUITE_ROOM, POOL_VIEW, CLASSIC_HOTEL, HONEYMOON = 104, 109, 119, 120
NAMES = {DELUXE_DOUBLE: "Deluxe Double Room", STANDARD_DOUBLE: "Standard Double Room",
         SUPERIOR_KING: "Superior King Room", FAMILY_SUITE: "Family Suite",
         SUITE_ROOM: "Suite Room", POOL_VIEW: "Standard Room with Pool View",
         CLASSIC_HOTEL: "Classic Hotel Room", HONEYMOON: "Honeymoon Suite - Non-Smoking"}
CANONICAL = {k: v.lower() for k, v in NAMES.items()}
MAPPED = {DELUXE_DOUBLE, STANDARD_DOUBLE, SUPERIOR_KING, FAMILY_SUITE}


def _agoda(**extra):
    stats = {
        DELUXE_DOUBLE: (LONG_AGO, NOW),
        STANDARD_DOUBLE: (LONG_AGO, NOV_13),
        SUPERIOR_KING: (LONG_AGO, NOV_13 - timedelta(hours=5)),
        SUITE_ROOM: (LONG_AGO, NOW),
        CLASSIC_HOTEL: (NOV_13 + timedelta(hours=1), NOW),
        HONEYMOON: (NOV_13 + timedelta(hours=1), NOW),
    }
    stats.update(extra)
    return stats


def _ask(stats, **kw):
    kw.setdefault("read_as", {FAMILY_SUITE: {SUITE_ROOM}})
    return rr.suspects_on_site(stats, names=NAMES, canonical=CANONICAL, mapped=MAPPED, **kw)


def test_agoda_on_7_dec():
    gone, appeared = _ask(_agoda())
    assert {g.room_type_id for g in gone} == {STANDARD_DOUBLE, SUPERIOR_KING}
    assert {a.room_type_id for a in appeared} == {CLASSIC_HOTEL, HONEYMOON}


def test_a_room_read_under_the_lanes_own_name_is_neither_gone_nor_new():
    """Agoda's "Suite Room" is our Family Suite by the lane's own setting."""
    gone, appeared = _ask(_agoda())
    assert FAMILY_SUITE not in {g.room_type_id for g in gone}
    assert SUITE_ROOM not in {a.room_type_id for a in appeared}


def test_a_room_that_was_there_all_along_is_not_the_replacement():
    gone, appeared = _ask({**_agoda(), POOL_VIEW: (LONG_AGO, NOW)})
    assert POOL_VIEW not in {a.room_type_id for a in appeared}


def test_a_sell_out_alone_is_not_a_rename():
    stats = _agoda()
    del stats[CLASSIC_HOTEL], stats[HONEYMOON]
    assert _ask(stats) == ((), ())


def test_a_new_room_alone_is_not_a_rename():
    stats = _agoda()
    stats[STANDARD_DOUBLE] = (LONG_AGO, NOW)
    stats[SUPERIOR_KING] = (LONG_AGO, NOW)
    assert _ask(stats) == ((), ())


def test_one_night_unseen_is_not_gone():
    stats = _agoda()
    stats[STANDARD_DOUBLE] = (LONG_AGO, NOW - timedelta(hours=20))
    stats[SUPERIOR_KING] = (LONG_AGO, NOW - timedelta(hours=20))
    assert _ask(stats) == ((), ())


def test_a_room_the_site_never_sold_is_not_gone():
    stats = _agoda()
    del stats[STANDARD_DOUBLE], stats[SUPERIOR_KING]
    assert _ask(stats) == ((), ())


def test_an_answered_name_is_not_asked_again():
    gone, appeared = _ask(_agoda(), decided={CANONICAL[CLASSIC_HOTEL]})
    assert {a.room_type_id for a in appeared} == {HONEYMOON}
    gone, appeared = _ask(_agoda(), decided={CANONICAL[CLASSIC_HOTEL], CANONICAL[HONEYMOON]})
    assert (gone, appeared) == ((), ())
