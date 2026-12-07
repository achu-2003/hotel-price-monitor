"""Attention names the site, lists each problem once, and counts what it lists.

Read on 4 Dec 2026, the page had four faults:

* "Gone quiet", "Paused" and the errors named the hotel only. A hotel is
  watched on Goibibo, Booking.com and Agoda, so "Sterling went quiet" did not
  say where to look.
* A paused target was also stale three intervals later, so it was listed
  twice -- once under "these are not erroring" -- and the badge counted it
  twice.
* A target on a switched-off or manual-entry source is never fetched, yet it
  was judged "gone quiet" by the same clock as one that is, and its leftover
  throttle errors could never be cleared by a next success.
* The badge counted every row; the page drew a hundred and did not say so.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.dashboard.routes import AttentionLists, WatchedTarget, templates
from app.db.models import CircuitState
from app.db.models.monitoring import MonitorTarget
from app.services.monitoring import gone_quiet, is_fetched, needs_a_person

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def target(*, quiet_minutes=420, circuit=CircuitState.CLOSED, target_id=1):
    ns = SimpleNamespace(
        id=target_id,
        interval_minutes=30,
        is_enabled=True,
        last_success_at=NOW - timedelta(minutes=quiet_minutes),
        created_at=NOW - timedelta(days=30),
        circuit_state=circuit,
        circuit_opened_at=NOW - timedelta(minutes=20),
        consecutive_failures=5,
    )
    ns.is_stale = lambda now: MonitorTarget.is_stale(ns, now)
    return ns


# -- listed once ------------------------------------------------------------

def test_a_paused_target_is_not_also_gone_quiet():
    for state in (CircuitState.OPEN, CircuitState.HALF_OPEN):
        assert not gone_quiet(target(circuit=state), NOW, source_paced=False)


def test_a_stale_target_with_a_closed_circuit_still_is():
    assert gone_quiet(target(), NOW, source_paced=False)


def test_the_badge_counts_exactly_the_rows_listed():
    row = WatchedTarget(target(), 7, "Sterling", 3, "Goibibo")
    lists = AttentionLists(stale=[row], paused=[], errors=[("e", "Sterling", "Goibibo")] * 3,
                           unmatched_total=140)
    assert lists.counts() == {"stale": 1, "paused": 0, "errors": 3,
                              "unmatched": 140, "renamed": 0, "total": 144}


def test_the_badge_counts_each_renamed_room_asked_about():
    from app.services.room_renames import Appeared, RenameSuspect
    when = NOW
    suspect = RenameSuspect(hotel_id=9, hotel_name="ASG", source_id=6, source_name="Agoda",
                            gone=(), appeared=(Appeared(119, "Classic Hotel Room", when),
                                               Appeared(120, "Honeymoon Suite", when)))
    lists = AttentionLists(stale=[], paused=[], errors=[], unmatched_total=0, renamed=[suspect])
    assert lists.counts()["renamed"] == 2
    assert lists.counts()["total"] == 2


# -- never fetched, never "gone quiet" ---------------------------------------

def test_a_manual_entry_source_is_not_fetched():
    assert not is_fetched("manual_entry")
    assert is_fetched("goibibo")


def test_an_adapter_the_registry_does_not_know_counts_as_fetched():
    """The dispatcher skips it with a warning; the silence is real and shows."""
    assert is_fetched("no_such_adapter")


def test_a_throttle_on_a_target_nobody_fetches_any_more_is_left_off():
    throttle = SimpleNamespace(is_transient=True)
    assert not needs_a_person(throttle, target(), NOW, watched=False)
    assert needs_a_person(throttle, target(), NOW, watched=True)


def test_what_a_person_must_read_shows_even_on_a_target_switched_off():
    block = SimpleNamespace(is_transient=False)
    assert needs_a_person(block, target(), NOW, watched=False)


# -- the page ------------------------------------------------------------

def _error(error_id=1):
    return SimpleNamespace(
        id=error_id, occurred_at=NOW, is_transient=False, message="Blocked by a bot wall",
        error_class=SimpleNamespace(value="blocked"), retry_count=0, context=None,
        monitor_target_id=1, check_run_id=None, screenshot_path=None, html_path=None,
    )


def render(**overrides) -> str:
    context = {
        "request": SimpleNamespace(url=SimpleNamespace(path="/attention")),
        "user": SimpleNamespace(username="ops", full_name="Ops"),
        "is_admin": True,
        "attention": {"total": 1},
        "stale": [], "paused": [], "unmatched": [], "unmatched_total": 0,
        "rooms_by_hotel": {}, "errors": [], "errors_total": 0, "by_class": {},
        "now": NOW,
    }
    context.update(overrides)
    return templates.get_template("attention.html").render(**context)


def test_gone_quiet_names_the_site():
    page = render(stale=[WatchedTarget(target(), 7, "Sterling", 3, "Goibibo")])
    assert "Sterling" in page and "Goibibo" in page


def test_a_refusing_site_is_told_apart_from_a_stopped_one():
    refused = render(stale=[WatchedTarget(target(), 7, "Sterling", 3, "Goibibo", paced=True)])
    stopped = render(stale=[WatchedTarget(target(), 7, "Sterling", 4, "Booking.com")])
    assert "site refusing us" in refused and "not being checked" not in refused
    assert "not being checked" in stopped and "site refusing us" not in stopped
    # The old heading said "These are not erroring" over both.
    assert "not erroring" not in refused


def test_paused_names_the_site():
    page = render(paused=[WatchedTarget(target(circuit=CircuitState.OPEN), 7, "ASG", 5, "Agoda")])
    assert "Agoda" in page


def test_an_error_names_the_site():
    page = render(errors=[(_error(), "ASG", "Booking.com")], errors_total=1)
    assert "Booking.com" in page


def test_a_capped_list_says_how_many_it_is_showing():
    page = render(errors=[(_error(i), "ASG", "Goibibo") for i in range(100)], errors_total=140)
    assert "Showing the newest 100 of 140" in page
    assert "Showing the newest" not in render(errors=[(_error(), "ASG", "Goibibo")],
                                              errors_total=1)
