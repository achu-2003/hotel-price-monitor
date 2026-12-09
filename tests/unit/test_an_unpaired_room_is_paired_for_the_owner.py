"""A room with no pair on a website gets one: the same room it follows
elsewhere, else the competitor room nearest our price there (9 Dec 2026)."""
from decimal import Decimal
from types import SimpleNamespace

from app.services.auto_pairing import Candidate, Suggestion, save, suggest

D = Decimal
STERLING, ANANTHYAM, MSB = 10, 1, 5
AGODA_ROOMS = [
    Candidate(STERLING, "Sterling", "Classic Room", D("3450")),
    Candidate(ANANTHYAM, "Ananthyam Resort", "Suite", D("14000")),
    Candidate(ANANTHYAM, "Ananthyam Resort", "Villa with Garden View", D("10600")),
    Candidate(MSB, "MSB Silver Spring Resort", "VIP Suite", D("12500")),
]


def test_the_same_room_it_follows_elsewhere_comes_first():
    hit = suggest(23, "Luxury villa", D("14868"),
                  [("Goibibo", ANANTHYAM, "Villa with Garden View")], AGODA_ROOMS, "Agoda")
    assert (hit.hotel, hit.their_room) == ("Ananthyam Resort", "Villa with Garden View")
    assert hit.why == "same room as on Goibibo"


def test_else_the_room_nearest_our_price():
    hit = suggest(22, "Superior King Room", D("12000"), [], AGODA_ROOMS, "Agoda")
    assert (hit.hotel, hit.their_room) == ("MSB Silver Spring Resort", "VIP Suite")
    assert hit.why == "nearest price"


def test_a_room_elsewhere_this_site_does_not_list_falls_through():
    hit = suggest(22, "Superior King Room", D("3500"),
                  [("Agoda", ANANTHYAM, "Deluxe")], AGODA_ROOMS, "Goibibo")
    assert hit.their_room == "Classic Room"


def test_no_price_of_ours_no_guess():
    assert suggest(22, "Superior King Room", None, [], AGODA_ROOMS, "Agoda") is None


def test_saved_as_ordinary_pairs():
    settings = SimpleNamespace(channel="Booking.com", benchmark_hotel_id=STERLING,
                               benchmark_room_pairs={"21": "Classic Room"})
    goibibo = SimpleNamespace(channel="Goibibo", room_pairs={"22": {"ours": "Private Pool Villa"}})
    picks = [
        Suggestion("Booking.com", 24, "X", STERLING, "Sterling", "Mountain View Classic Room", D(1), ""),
        Suggestion("Goibibo", 22, "Superior King Room", ANANTHYAM, "Ananthyam Resort", "Family Room",
                   D(1), ""),
    ]
    assert save(settings, [goibibo], picks) == 2
    assert settings.benchmark_room_pairs == {"21": "Classic Room", "24": "Mountain View Classic Room"}
    assert goibibo.room_pairs["22"] == {"ours": "Private Pool Villa", "theirs": "Family Room",
                                        "hotel_id": ANANTHYAM}
