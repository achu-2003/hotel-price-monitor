"""A listing closed to bookings, and a page the site says does not exist, are
not a broken configuration.

WHAT ATTENTION SHOWED ON 4 DEC 2026
===================================
* Forty-one rows of ``parse_schema_drift`` -- "almost certainly a redesign" --
  for Ananthyam on Booking.com, whose page said, in red, under Booking.com's
  own string key ``copy_fd_sold_out``:

      We’re sorry, but this property isn’t taking reservations on our site
      right now.

  No marker matched it, and its apostrophe is the typographic one.

* Five rows of ``adapter_config`` -- "run probe_site.py" -- for three Agoda
  hotels whose pages had, once, come back as Agoda's 404 screen ("Sorry! We
  looked everywhere, but couldn't find the page you requested", titled
  "404"). All three read normally on the next check, but a config error is
  never cleared by a success, so the rows stayed.
"""
from __future__ import annotations

from datetime import date

import pytest

from app.adapters.base import FetchContext
from app.adapters.parsing import looks_sold_out
from app.adapters.playwright_direct_site import PlaywrightDirectSiteAdapter
from app.core.errors import (
    AdapterConfigError,
    ErrorClass,
    PageNotFoundError,
    SchemaDriftError,
)
from app.services.dates import StayWindow
from app.services.rediscovery import REPAIRABLE

BOOKING_NOTICE = (
    "We’re sorry, but this property isn’t taking reservations on our site "
    "right now. Don’t worry, you can find tons of other nearby properties right here."
)

AGODA_404 = (
    "404 Bundle and save! Flight + Hotel Hotels & Homes Sign in Create account "
    "Sorry! We looked everywhere, but couldn't find the page you requested. "
    "Shall we start a new exploration? 12 Dec 2026 Saturday SEARCH Back to home"
)

CONTEXT = FetchContext(
    hotel_source_id=2, hotel_name="Ananthyam Resort",
    url="https://www.booking.com/hotel/in/ananthyam-resort-by-anukulas.html",
    external_id=None, stay=StayWindow(date(2026, 12, 4), date(2026, 12, 5)),
    adults=2, children=0, currency="INR",
)

WITH_SELECTORS = {
    "room_card": "tr.js-rt-block-row",
    "selectors": {"room_name": ".hprt-roomtype-link", "price": ".prco-valign-middle-helper"},
}
#: An Agoda-style source: read from the page's JSON, no DOM selectors at all.
JSON_ONLY = {"json_url_contains": ["/api/cronos/property"], "fields": {"room_name": "name"}}


class _Page:
    def __init__(self, body: str, title: str = "Hotel"):
        self._body, self._title = body, title

    def query_selector_all(self, _selector) -> list:
        return []

    def inner_text(self, _selector, timeout=None) -> str:  # noqa: ARG002
        return self._body

    def title(self) -> str:
        return self._title

    def wait_for_timeout(self, _ms) -> None:
        pass


class _Fetch:
    def __init__(self, page: _Page, status: int | None = 200):
        self.page, self.status = page, status
        self.json_responses: list = []


def extract(body, config, *, title="Hotel", status=200):
    config = {**config, "sold_out_wait_ms": 0}
    return PlaywrightDirectSiteAdapter()._extract_dom(
        _Fetch(_Page(body, title), status), config, CONTEXT)


# -- a listing closed to bookings ----------------------------------------

def test_booking_com_s_closed_notice_reads_as_sold_out():
    assert looks_sold_out(BOOKING_NOTICE)


def test_either_apostrophe_matches():
    assert looks_sold_out("this property isn't taking reservations on our site")
    assert looks_sold_out("this property isn’t taking reservations on our site")


def test_the_closed_page_is_recorded_not_alerted():
    offers, sold_out = extract("Ananthyam Resort by Anukulas " + BOOKING_NOTICE, WITH_SELECTORS)
    assert sold_out is True and offers == []


def test_a_page_that_mentions_reservations_in_passing_is_not_closed():
    assert not looks_sold_out("Free cancellation on most reservations. Reserve now, pay later.")


# -- a page the site says does not exist ------------------------------

def test_a_404_page_on_a_json_source_is_not_a_config_fault():
    with pytest.raises(PageNotFoundError) as caught:
        extract(AGODA_404, JSON_ONLY, title="404", status=200)
    assert caught.value.context["status_code"] == 404


def test_a_404_status_alone_is_enough():
    with pytest.raises(PageNotFoundError):
        extract("Something went wrong", JSON_ONLY, title="Agoda", status=404)


def test_a_404_page_on_a_selector_source_is_not_drift():
    with pytest.raises(PageNotFoundError):
        extract(AGODA_404, WITH_SELECTORS, title="404", status=404)


def test_a_410_is_read_as_gone():
    with pytest.raises(PageNotFoundError) as caught:
        extract("Gone", JSON_ONLY, status=410)
    assert caught.value.context["status_code"] == 410


def test_a_real_page_with_nothing_configured_is_still_a_config_fault():
    with pytest.raises(AdapterConfigError):
        extract("Deluxe Room ₹4,200 Book now", JSON_ONLY, title="Ananthyam Resort")


def test_a_real_page_whose_selectors_miss_is_still_drift():
    with pytest.raises(SchemaDriftError):
        extract("Deluxe Room ₹4,200 Book now", WITH_SELECTORS, title="Ananthyam Resort")


def test_a_hotel_title_that_mentions_404_is_not_a_404():
    """Only a title that BEGINS with it -- "Room 404 Suite" is a hotel page."""
    with pytest.raises(AdapterConfigError):
        extract("Room 404 Suite ₹9,000", JSON_ONLY, title="Room 404 Suite - Ananthyam")


def test_page_not_found_clears_itself_and_is_not_retried_on_the_spot():
    error = PageNotFoundError("404", status_code=404)
    # Transient: the next good read resolves it (record_success), and
    # Attention waits two intervals before showing it.
    assert error.is_transient
    # A missing page will be missing ninety seconds later too.
    assert error.max_retries == 0
    # Rediscovery against a 404 screen has nothing to learn.
    assert str(error.error_class.value) not in REPAIRABLE
    assert error.error_class == ErrorClass.HTTP_STATUS
