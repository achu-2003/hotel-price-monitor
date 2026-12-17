"""A quote pressed while a rate update drives RMS waits its turn, not fails.

16 Dec 14:34: "RMS is busy with a rate update" stopped a quote before it
reached RMS, and the 12:22 run's page details stayed attached, so it read
like the old failure.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.workers import tasks_enquiries as te
from app.workers import tasks_repricing as tr


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    def exists(self, key):
        return int(key in self.data)


OWNER = 7


@pytest.fixture
def world(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(tr, "get_redis", lambda: redis)
    row = SimpleNamespace(id=1, hotel_id=3, rms_state="running", rms_message="", rms_updated_at=None,
                          rms_shots=[], rms_details_path=None, check_in=None, check_out=None,
                          adults=2, children=0, room="Classic Room", raw_answers={},
                          guest_name="Ravi Kumar", mobile="+919876543210", email="r@x.in",
                          address="Ooty, Tamil Nadu 643001", town=None, state=None,
                          meal_plan="CP", rms_res_no=None)
    hotel = SimpleNamespace(owner_user_id=OWNER)
    app = SimpleNamespace(login_url="u", client_number="c", username="n", encrypted_password="p",
                          encrypted_session_state=None)

    class Session:
        def get(self, model, key):
            return hotel if model.__name__ == "Hotel" else row

        def scalar(self, _query):
            return app

        def commit(self):
            pass

    @contextmanager
    def session():
        yield Session()

    monkeypatch.setattr(te, "sync_session", session)
    monkeypatch.setattr("app.core.crypto.decrypt", lambda _v: "secret")
    monkeypatch.setattr("app.services.rate_app_test_state.read", lambda *_a, **_k: None)
    queued = []
    monkeypatch.setattr(te.rms_quote, "apply_async", lambda **kw: queued.append(kw))
    logins = []

    def login(**kw):
        logins.append(kw)
        return SimpleNamespace(ok=False, message="stop here", storage_state=None, screenshot_path=None)

    monkeypatch.setattr("app.services.rate_app_login.attempt_login", login)
    monkeypatch.setattr("app.services.rms_reservation.save_details", lambda run, tag: None)
    return SimpleNamespace(redis=redis, row=row, queued=queued, logins=logins)


def test_a_busy_rms_makes_the_quote_wait_and_look_again(world):
    assert tr._take_lock(OWNER)  # a rate update holds RMS

    result = te.rms_quote.run(1)

    assert result["status"] == "waiting"
    assert world.row.rms_state == "running"
    assert "Waiting for a rate update" in world.row.rms_message
    assert world.queued == [{"args": [1], "kwargs": {"waited": te._QUOTE_WAIT_STEP},
                             "countdown": te._QUOTE_WAIT_STEP, "queue": "browser"}]
    assert world.logins == []


def test_a_waiting_quote_holds_back_the_next_automatic_rate_update(world):
    assert tr._take_lock(OWNER)
    te.rms_quote.run(1)
    tr._release_lock(OWNER)  # the rate update finishes

    assert tr._quote_is_waiting(OWNER)
    deferred = tr.run_repricing.run(OWNER, "auto", trigger="rerun", trigger_id="x")
    assert deferred["status"] == "deferred"
    assert tr._take_rerun(OWNER)  # it runs again after the quote


def test_once_rms_is_free_the_quote_runs_and_lets_go(world):
    assert tr._take_lock(OWNER)
    te.rms_quote.run(1)
    tr._release_lock(OWNER)

    te.rms_quote.run(1, waited=te._QUOTE_WAIT_STEP)

    assert len(world.logins) == 1  # it went to RMS
    assert not tr._quote_is_waiting(OWNER)
    assert tr._take_lock(OWNER)  # and released RMS afterwards


def test_it_gives_up_after_fifteen_minutes(world):
    assert tr._take_lock(OWNER)

    result = te.rms_quote.run(1, waited=te._QUOTE_WAIT_MAX)

    assert result["status"] == "failed"
    assert "15 minutes" in world.row.rms_message
    assert world.queued == []
    assert not tr._quote_is_waiting(OWNER)


def test_a_new_attempt_drops_the_last_attempts_pictures_and_details():
    import inspect

    from app.api.v1 import enquiries

    source = inspect.getsource(enquiries.start_rms_quote)
    assert "enquiry.rms_shots = []" in source
    assert "enquiry.rms_details_path = None" in source
