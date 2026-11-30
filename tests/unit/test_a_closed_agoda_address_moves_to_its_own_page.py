"""A listing whose address robots.txt closes is moved to an open one.

From 28 Nov 2026 about 21:00 IST Agoda's robots.txt said
``Disallow: /accom/property`` for every visitor. That was the address of all
three Agoda listings, and for two days every check was refused and every
target paused, though each property's own page, ``/<slug>/hotel/<city>.html``,
stayed open and loads the same room feed. Agoda's room feed names that page
for a property id, so the move needs nothing but the id.
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.adapters.engines import detect
from app.adapters.open_address import open_address
from app.adapters.robots import rule_allows

UA = "Mozilla/5.0 test"
ROBOTS = "User-agent: *\nDisallow: /accom/property\nDisallow: /*/accom/property\nDisallow: /book/\n"

QUERY = ("propertyId=463100&countryId=35&finalPriceView=1&adults={adults}&children={children}"
         "&rooms={rooms}&checkIn={check_in}&currencyCode=INR&los={nights}")
STERLING_CLOSED = f"https://www.agoda.com/accom/property?{QUERY}"
STERLING_OPEN = f"https://www.agoda.com/sterling-yelagiri_2/hotel/yelagiri-in.html?{QUERY}"


class Robots:
    def __init__(self, text=ROBOTS):
        self.text = text

    def check(self, url):
        return SimpleNamespace(allowed=rule_allows(self.text, UA, url))


def feed(named: str, asked: list[str] | None = None):
    """Agoda's GetSecondaryData answer, trimmed to the one field read."""
    def fetch(url, headers):
        if asked is not None:
            asked.append(url)
        return '{"x":1,"defaultSearchURL":"' + named + '","y":2}'
    return fetch


def test_the_closed_address_really_is_closed_and_the_page_is_not():
    robots = Robots()
    assert not robots.check(STERLING_CLOSED).allowed
    assert not robots.check(STERLING_CLOSED.replace(".com/", ".com/en-in/")).allowed
    assert robots.check(STERLING_OPEN).allowed


def test_sterling_moves_to_the_page_agoda_names_keeping_its_query():
    """Sterling's page ends in _2: not guessable from the name, so it is asked for."""
    asked: list[str] = []
    moved = open_address(
        STERLING_CLOSED, user_agent=UA, robots=Robots(),
        fetch=feed("/sterling-yelagiri_2/hotel/yelagiri-in.html?checkIn=2026-11-30&los=1", asked),
    )
    assert moved == STERLING_OPEN
    # The placeholders came through untouched, so the target still follows dates.
    assert "{check_in}" in moved and "{nights}" in moved
    # Asked of the open feed, by id -- never of the closed address itself.
    assert asked == ["https://www.agoda.com/api/cronos/property/BelowFoldParams/"
                     "GetSecondaryData?hotel_id=463100&all=false"]
    assert Robots().check(asked[0]).allowed


def test_the_locale_prefix_is_kept():
    """Ananthyam was attached as /en-in/accom/property."""
    closed = ("https://www.agoda.com/en-in/accom/property?propertyId=59460797"
              "&checkIn={check_in}&los={nights}")
    moved = open_address(closed, user_agent=UA, robots=Robots(),
                         fetch=feed("/ananthyam-resort-by-anukulas/hotel/yelagiri-in.html"))
    assert moved == ("https://www.agoda.com/en-in/ananthyam-resort-by-anukulas/hotel/"
                     "yelagiri-in.html?propertyId=59460797&checkIn={check_in}&los={nights}")


@pytest.mark.parametrize("named", [
    "",                                        # 4779210: the feed names no page
    "https://evil.example/x/hotel/y.html",     # not a path on this host
    "/book/123/hotel/x.html",                  # shaped wrongly for a property page
    "/sterling/hotel/../../accom/property",    # not a plain page path
])
def test_no_page_named_means_no_move(named):
    assert open_address(STERLING_CLOSED, user_agent=UA, robots=Robots(), fetch=feed(named)) is None


def test_a_feed_that_does_not_answer_means_no_move():
    def down(url, headers):
        raise TimeoutError("feed down")
    assert open_address(STERLING_CLOSED, user_agent=UA, robots=Robots(), fetch=down) is None


def test_it_never_moves_to_an_address_that_is_closed_too():
    closed_both = Robots(ROBOTS + "Disallow: /*/hotel/\n")
    assert open_address(STERLING_CLOSED, user_agent=UA, robots=closed_both,
                        fetch=feed("/sterling-yelagiri_2/hotel/yelagiri-in.html")) is None


@pytest.mark.parametrize("url", [
    "https://www.agoda.com/sterling-yelagiri_2/hotel/yelagiri-in.html?checkIn={check_in}",
    "https://www.booking.com/accom/property?propertyId=1",
    "https://www.agoda.com/accom/property?checkIn={check_in}",   # no id to ask about
])
def test_only_a_closed_agoda_property_address_is_touched(url):
    def never(url, headers):
        raise AssertionError("nothing to look up")
    assert open_address(url, user_agent=UA, robots=Robots(), fetch=never) is None


def test_both_forms_of_one_property_have_one_id():
    """Otherwise "change link" calls the moved listing a different hotel."""
    assert detect(STERLING_CLOSED).external_id == "463100"
    assert detect(STERLING_OPEN).external_id == "463100"
    assert detect("https://www.agoda.com/en-in/accom/property?cid=1&propertyId=59460797"
                  ).external_id == "59460797"
    # A page link with no id in it still yields its slug, as before.
    assert detect("https://www.agoda.com/en-in/msb-silver-spring-resort/hotel/yelagiri-in.html"
                  "?checkIn=2026-12-01").external_id == "msb-silver-spring-resort"


# -- the failure path ------------------------------------------------------
def test_a_refusal_with_an_open_address_is_moved_not_recorded(monkeypatch):
    """No error row, no circuit opened: the refused address is no longer ours."""
    from app.core.errors import RobotsDisallowedError
    from app.workers import tasks_fetch

    moved, recorded, runs = [], [], []
    monkeypatch.setattr(tasks_fetch, "_move_to_open_address",
                        lambda payload, now, logger: moved.append(payload) or STERLING_OPEN)
    monkeypatch.setattr(tasks_fetch.monitoring, "record_error",
                        lambda *a, **k: recorded.append("error"))
    monkeypatch.setattr(tasks_fetch.monitoring, "record_failure",
                        lambda *a, **k: recorded.append("failure"))
    monkeypatch.setattr(tasks_fetch, "_update_check_run",
                        lambda session, run_id, **fields: runs.append(fields))

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(tasks_fetch, "sync_session", lambda: Session())

    task = SimpleNamespace(request=SimpleNamespace(retries=0, kwargs={}, args=[]))
    logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    payload = {"hotel_source_id": 21, "source_id": 6, "hotel_id": 3}
    result = tasks_fetch._handle_failure(
        task, RobotsDisallowedError("robots.txt disallows fetching " + STERLING_CLOSED),
        payload, None, [21], "run-1", datetime.now(UTC), "scheduler", logger,
    )
    assert moved == [payload]
    assert recorded == []
    assert result["moved_to"] == STERLING_OPEN
    assert "moved to" in runs[0]["error_summary"]


def test_a_refusal_with_no_open_address_is_recorded_as_before(monkeypatch):
    from app.core.errors import RobotsDisallowedError
    from app.workers import tasks_fetch

    recorded = []
    monkeypatch.setattr(tasks_fetch, "_move_to_open_address", lambda payload, now, logger: None)
    monkeypatch.setattr(tasks_fetch.monitoring, "record_error",
                        lambda *a, **k: recorded.append("error"))
    monkeypatch.setattr(tasks_fetch.monitoring, "record_failure",
                        lambda *a, **k: recorded.append("failure"))
    monkeypatch.setattr(tasks_fetch, "_update_check_run", lambda *a, **k: None)

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(tasks_fetch, "sync_session", lambda: Session())
    task = SimpleNamespace(request=SimpleNamespace(retries=0, kwargs={}, args=[]))
    logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    result = tasks_fetch._handle_failure(
        task, RobotsDisallowedError("no"), {"hotel_source_id": 21, "source_id": 6, "hotel_id": 3},
        None, [21], "run-1", datetime.now(UTC), "scheduler", logger,
    )
    assert recorded == ["error", "failure"]
    assert "moved_to" not in result
