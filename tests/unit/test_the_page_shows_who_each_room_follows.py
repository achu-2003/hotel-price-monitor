"""One table says which room each of ours follows, on every website.

The pairs are kept per website, folded inside each one's settings; the
owner asked to see them side by side ("which room mapped with which").
"""
from decimal import Decimal
from types import SimpleNamespace

from app.services.repricing_data import Lane, pairing_overview


def _lane(channel, **kw):
    return Lane(channel=channel, source_id=1, main=channel == "Booking.com", auto=True,
                undercut=Decimal("100"), **kw)


ROOMS = [SimpleNamespace(id=1, name="Deluxe Double Room"),
         SimpleNamespace(id=2, name="Family Suite"),
         SimpleNamespace(id=3, name="Superior King Room"),
         SimpleNamespace(id=4, name="Not Mapped")]
MAPPINGS = {1: SimpleNamespace(rms_room="DELUXE", is_enabled=True),
            2: SimpleNamespace(rms_room="SUITE", is_enabled=True),
            3: SimpleNamespace(rms_room="HONEYMOON SUITE", is_enabled=False)}


def test_each_site_names_the_room_and_hotel_followed():
    main = _lane("Booking.com", pairs={1: "Classic Room", 2: "Family Room"}, hotels={2: 9})
    agoda = _lane("Agoda", pairs={1: "Classic Room"}, boards={1: "Breakfast"},
                  ours={2: "Suite Room"}, copies_main=frozenset({3}))
    rows = pairing_overview(ROOMS, MAPPINGS, [main, agoda], {9: "Ananthyam Resort"},
                            "Sterling", "Booking.com")

    assert [r.room for r in rows] == ["Deluxe Double Room", "Family Suite", "Superior King Room"]
    deluxe, family, king = rows
    assert deluxe.rms_room == "DELUXE"
    assert [(c.channel, c.theirs, c.hotel) for c in deluxe.sites] == [
        ("Booking.com", "Classic Room", "Sterling"), ("Agoda", "Classic Room", "Sterling")]
    assert deluxe.sites[1].board == "Breakfast"
    assert (family.sites[0].theirs, family.sites[0].hotel) == ("Family Room", "Ananthyam Resort")
    assert family.sites[1].theirs is None and family.sites[1].read_as == "Suite Room"
    assert king.sites[1].copies_main and not king.enabled


def test_a_site_with_no_pairs_follows_by_tier():
    rows = pairing_overview(ROOMS, MAPPINGS, [_lane("Goibibo")], {}, "Sterling", "Booking.com")
    assert all(r.sites[0].by_tier and r.sites[0].theirs is None for r in rows)
