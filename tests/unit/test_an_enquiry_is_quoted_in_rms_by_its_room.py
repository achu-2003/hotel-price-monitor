"""The guest's room picks one RMS room type, or none when it is unclear."""
from datetime import date

from app.services.rms_reservation import _booking_source, _rms_date, room_choice

RMS = ["Room Type", "Classic Room", "Deluxe Room", "Suite Room", "Luxury Suite",
       "2 Bedroom Villa", "3 Bedroom Villa"]


def test_exact_name_wins_whatever_the_case():
    assert room_choice("classic room", RMS) == "Classic Room"


def test_distinguishing_word_finds_the_one_room():
    assert room_choice("Deluxe", RMS) == "Deluxe Room"
    assert room_choice("Luxury Suite", ["Suite", "Luxury Suite"]) == "Luxury Suite"


def test_suite_does_not_take_the_luxury_suite():
    assert room_choice("Suite Room", ["Luxury Suite", "Suite"]) == "Suite"


def test_two_villas_is_not_a_guess():
    assert room_choice("Villas (2BR / 3BR)", RMS) is None
    assert room_choice("Villa", RMS) is None


def test_placeholder_is_never_a_room():
    assert room_choice("Room Type", ["Room Type"]) is None


def test_booking_source_is_direct_phone():
    assert _booking_source(["Booking.com", "Direct - Walk In", "Direct - Phone"]) == "Direct - Phone"
    assert _booking_source(["Booking.com"]) is None


def test_dates_read_like_quick_quote_shows_them():
    assert _rms_date(date(2026, 12, 15)) == "Tue, 15 Dec 2026"
    assert _rms_date(date(2026, 12, 27)) == "Sun, 27 Dec 2026"


def test_rooms_wanted_is_one_until_the_guest_is_asked():
    from app.workers.tasks_enquiries import _rooms_wanted

    assert _rooms_wanted({}) == 1
    assert _rooms_wanted(None) == 1
    assert _rooms_wanted({"room": "Classic Room"}) == 1
    assert _rooms_wanted({"number_of_rooms": "3"}) == 3
    assert _rooms_wanted({"How many rooms?": "2 rooms"}) == 2
    assert _rooms_wanted({"rooms": "lots"}) == 1


def test_a_date_picker_keeps_its_own_style_and_time():
    from datetime import date

    from app.services.rms_reservation import _shown_date, restyle_date

    was = _shown_date("Tue, 15 Dec 2026 - 12:00 PM")
    assert was == date(2026, 12, 15)
    to = date(2026, 12, 27)
    assert restyle_date("Tue, 15 Dec 2026 - 12:00 PM", was, to) == "Sun, 27 Dec 2026 - 12:00 PM"
    assert restyle_date("15/12/2026 12:00 PM", was, to) == "27/12/2026 12:00 PM"
    assert restyle_date("15-Dec-2026", was, to) == "27-Dec-2026"
    assert restyle_date("", None, to) == "Sun, 27 Dec 2026"


def test_a_date_keeps_quick_quotes_own_time():
    from app.services.rms_reservation import _time_of, _with_time

    assert _time_of("Wed, 16 Dec 2026 - 12:00 PM") == "12:00 PM"
    assert _time_of("Wed, 16 Dec 2026") is None
    assert _with_time("Fri, 25 Dec 2026 - 12:00 AM", "12:00 PM") == "Fri, 25 Dec 2026 - 12:00 PM"
    assert _with_time("Fri, 25 Dec 2026", "10:00 AM") == "Fri, 25 Dec 2026 - 10:00 AM"
    assert _with_time("Fri, 25 Dec 2026 - 12:00 AM", None) == "Fri, 25 Dec 2026 - 12:00 AM"
