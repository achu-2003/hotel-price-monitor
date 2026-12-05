"""A site that refuses us is read one page at a time, at the pace it accepts.

Goibibo, 10-13 Nov 2026: loads under ten minutes after the previous one got
rooms about half the time, loads ten minutes or more after it about 80%.

Runs against an in-memory stand-in by default. With ``TEST_REDIS_URL`` set it
runs the same tests against that Redis (database flushed first), which is the
only way the Lua script itself is exercised -- the stand-in mirrors it.
"""
from __future__ import annotations

import os

import pytest

from app.core import ratelimit


class FakeRedis:
    """Just enough Redis: plain keys, hashes, and the pacing script in Python."""

    def __init__(self):
        self.values: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def get(self, key):
        v = self.values.get(key)
        return v.encode() if v is not None else None

    def set(self, key, value, ex=None):
        self.values[key] = str(value)

    def delete(self, *keys):
        for k in keys:
            self.values.pop(k, None)
            self.hashes.pop(k, None)

    def eval(self, script, numkeys, gap_key, last_key, waiting_key, loaded_key,
             now, ttl, me, grace, stale):
        assert script is ratelimit._PACE_TAKE_LUA
        waiting = self.hashes.setdefault(waiting_key, {})
        loaded = self.hashes.setdefault(loaded_key, {})
        if gap_key not in self.values:
            if me:
                waiting.pop(me, None)
            return "0"
        if me:
            waiting[me] = str(now)
        last = float(self.values.get(last_key, "0"))
        wait = last + float(self.values[gap_key]) - now
        if wait > 0:
            return str(wait)
        open_for = now - (last + float(self.values[gap_key]))
        if open_for < grace:
            best = None
            for who, at in sorted(waiting.items()):
                if now - float(at) > stale:
                    del waiting[who]
                    continue
                key = (float(loaded.get(who, "0")), who)
                if best is None or key < best:
                    best = key
            if best is not None and best[1] != me:
                return str(grace - open_for)
        self.values[last_key] = str(now)
        if me:
            waiting.pop(me, None)
            loaded[me] = str(now)
        return "0"


@pytest.fixture
def clock(monkeypatch):
    url = os.environ.get("TEST_REDIS_URL")
    if url:
        import redis

        fake = redis.Redis.from_url(url)
        fake.flushdb()
    else:
        fake = FakeRedis()
    now = [1_000_000.0]
    monkeypatch.setattr(ratelimit, "get_redis", lambda: fake)
    monkeypatch.setattr(ratelimit.time, "time", lambda: now[0])
    return now


def test_a_site_that_never_refused_is_not_paced(clock):
    assert ratelimit.pace_take(7) == 0
    assert ratelimit.pace_take(7) == 0


def test_a_refusal_spaces_the_next_load_at_least_five_minutes(clock):
    assert ratelimit.pace_refused(7) == 300
    assert ratelimit.pace_take(7) == pytest.approx(300)
    clock[0] += 300
    assert ratelimit.pace_take(7) == 0


def test_one_load_at_a_time_while_paced(clock):
    """Three hotels due together: the first goes, the others wait their turn."""
    ratelimit.pace_refused(7)
    clock[0] += 300
    assert ratelimit.pace_take(7) == 0
    assert ratelimit.pace_take(7) == pytest.approx(300)
    assert ratelimit.pace_take(7) == pytest.approx(300)


def test_refusals_double_the_gap_up_to_two_hours(clock):
    # Doubles from five minutes and tops out at two hours -- a quiet window
    # long enough for a deep data-centre-IP penalty to lapse, instead of the
    # old half-hour ceiling that just kept probing back into it (16 Nov 2026).
    gaps = [ratelimit.pace_refused(7) for _ in range(7)]
    assert gaps == [300, 600, 1200, 2400, 4800, 7200, 7200]


def test_successes_narrow_it_until_pacing_switches_itself_off(clock):
    ratelimit.pace_refused(7)
    ratelimit.pace_succeeded(7, base_seconds=60)
    assert ratelimit.pace_gap(7) == pytest.approx(150)
    for _ in range(3):
        ratelimit.pace_succeeded(7, base_seconds=60)
    assert ratelimit.pace_gap(7) == 0
    assert ratelimit.pace_take(7) == 0


def test_other_sources_are_not_paced(clock):
    ratelimit.pace_refused(7)
    assert ratelimit.pace_take(8) == 0


# -- whose turn --------------------------------------------------------
# Production, 30 Nov - 1 Dec 2026: Goibibo paced, ASG loaded ten times,
# Ananthyam ten, Sterling -- the hotel the Goibibo rules follow -- twice.

def _paced(source=7):
    """Paced from now: the gap (five minutes) opens 300 s later."""
    ratelimit.pace_refused(source)


def test_the_hotel_loaded_longest_ago_goes_first(clock):
    _paced()
    clock[0] += 300
    # ASG (24) and Ananthyam (29) were loaded recently, Sterling (25) not.
    assert ratelimit.pace_take(7, 24) == 0
    clock[0] += 300
    assert ratelimit.pace_take(7, 29) == 0
    clock[0] += 100
    # All three ask while the gap runs ...
    for who in (24, 29, 25):
        assert ratelimit.pace_take(7, who) > 0
    clock[0] += 200
    # ... then ASG and Ananthyam knock first when it opens. Sterling's turn.
    assert ratelimit.pace_take(7, 24) == pytest.approx(ratelimit.PACE_TURN_GRACE_SECONDS)
    assert ratelimit.pace_take(7, 29) > 0
    assert ratelimit.pace_take(7, 25) == 0


def test_a_hotel_that_never_loaded_goes_before_one_that_did(clock):
    _paced()
    clock[0] += 300
    assert ratelimit.pace_take(7, 24) == 0
    clock[0] += 100
    assert ratelimit.pace_take(7, 24) > 0
    assert ratelimit.pace_take(7, 25) > 0
    clock[0] += 200
    assert ratelimit.pace_take(7, 24) > 0
    assert ratelimit.pace_take(7, 25) == 0


def test_turns_go_round_rather_than_to_the_fastest_knocker(clock):
    _paced()
    loads = {24: 0, 25: 0, 29: 0}
    for _ in range(9):
        clock[0] += 100
        for who in loads:
            assert ratelimit.pace_take(7, who) > 0
        clock[0] += 200
        # The same knocking order every time; the turn still rotates.
        for who in (24, 29, 25):
            if ratelimit.pace_take(7, who) == 0:
                loads[who] += 1
                break
    assert loads == {24: 3, 25: 3, 29: 3}


def test_a_waiter_that_does_not_come_back_gives_up_its_turn(clock):
    _paced()
    clock[0] += 300
    assert ratelimit.pace_take(7, 24) == 0
    clock[0] += 60
    assert ratelimit.pace_take(7, 25) > 0      # Sterling waits, then is switched off
    clock[0] += 240 + ratelimit.PACE_TURN_GRACE_SECONDS
    assert ratelimit.pace_take(7, 24) == 0     # the slot is not left idle


def test_a_check_with_no_hotel_named_still_waits_for_a_waiting_hotel(clock):
    _paced()
    clock[0] += 300
    assert ratelimit.pace_take(7, 24) == 0
    clock[0] += 60
    assert ratelimit.pace_take(7, 25) > 0
    clock[0] += 240
    assert ratelimit.pace_take(7) > 0
    assert ratelimit.pace_take(7, 25) == 0


def test_unpaced_a_hotel_is_never_held_for_a_turn(clock):
    assert ratelimit.pace_take(7, 24) == 0
    assert ratelimit.pace_take(7, 25) == 0
    assert ratelimit.pace_take(7, 24) == 0


# -- one page refused is not the site -------------------------------------

def test_one_hotels_refusal_after_another_was_served_keeps_the_gap(clock):
    for _ in range(3):
        ratelimit.pace_refused(7, 29)
    assert ratelimit.pace_gap(7) == 1200
    ratelimit.pace_succeeded(7, 60, 24)                  # ASG served
    assert ratelimit.pace_refused(7, 29) == pytest.approx(600)  # Ananthyam refused: kept


def test_ananthyams_refusals_between_served_pages_do_not_climb_to_two_hours(clock):
    """The 1 Dec pattern: every refusal Ananthyam's, the others served."""
    ratelimit.pace_refused(7, 29)
    for _ in range(10):
        ratelimit.pace_succeeded(7, 60, 24)
        ratelimit.pace_succeeded(7, 60, 25)
        ratelimit.pace_refused(7, 29)
    assert ratelimit.pace_gap(7) == ratelimit.PACE_MIN_AFTER_REFUSAL


def test_two_hotels_refused_in_a_row_is_the_site(clock):
    ratelimit.pace_succeeded(7, 60, 24)
    assert ratelimit.pace_refused(7, 29) == 300
    assert ratelimit.pace_refused(7, 25) == 600


def test_the_same_hotel_refused_after_its_own_success_is_the_site(clock):
    ratelimit.pace_refused(7, 29)
    ratelimit.pace_refused(7, 29)
    ratelimit.pace_succeeded(7, 60, 29)
    assert ratelimit.pace_refused(7, 29) == 600


def test_a_site_serving_most_loads_walks_back_down_from_the_ceiling(clock):
    """Production, 4-5 Dec 2026: Goibibo served ~6 loads in 10 at the
    two-hour ceiling and the 15% shrink never brought the gap down."""
    for _ in range(6):
        ratelimit.pace_refused(7)
    assert ratelimit.pace_gap(7) == 7200
    for outcome in "ok ok no ok ok no ok ok no ok".split():
        if outcome == "ok":
            ratelimit.pace_succeeded(7, base_seconds=60)
        else:
            ratelimit.pace_refused(7)
    assert ratelimit.pace_gap(7) < 1200


def test_a_site_refusing_every_load_still_reaches_the_ceiling(clock):
    ratelimit.pace_refused(7)
    ratelimit.pace_succeeded(7, base_seconds=60)
    for _ in range(8):
        ratelimit.pace_refused(7)
    assert ratelimit.pace_gap(7) == 7200
