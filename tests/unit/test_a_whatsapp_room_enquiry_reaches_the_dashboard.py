"""A guest who finishes "Book now" on WhatsApp becomes one enquiry here.

14 Dec 2026: AGS Holiday Resort's WhatsApp (Sales Daddy) asks the guest for
name, mobile, room, dates, adults, children, email and address, saving each on
the lead. Only the flow's last step fires the webhook, so only complete
answers arrive; this side checks them again, works the typed dates into real
ones ("01 to 02" is the next 1st), and refuses anything it cannot read --
leaving a note on the lead saying what to ask the guest.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.v1 import enquiries as enquiries_api
from app.services.booking_enquiry import (
    Enquiry, enquiry_from_lead, meal_plan, problem_note, received_note, resolve_stay,
    verify_signature,
)
from app.workers import tasks_enquiries

TODAY = date(2026, 12, 14)
LEAD = "8f0c2b1e-1d2a-4c55-9a0b-3e4f5a6b7c8d"


def stay(check_in="", check_out="", dates=""):
    return resolve_stay(check_in, check_out, dates, today=TODAY)


# -- dates as guests type them ----------------------------------------


@pytest.mark.parametrize(
    "dates, expected",
    [
        ("24 Dec to 26 Dec", (date(2026, 12, 24), date(2026, 12, 26))),
        ("24 to 26 Dec", (date(2026, 12, 24), date(2026, 12, 26))),
        ("Dec 24 - Dec 26", (date(2026, 12, 24), date(2026, 12, 26))),
        ("24/12 to 26/12", (date(2026, 12, 24), date(2026, 12, 26))),
        ("30 Dec to 2 Jan", (date(2026, 12, 30), date(2027, 1, 2))),
        ("30th December to 2nd January", (date(2026, 12, 30), date(2027, 1, 2))),
        ("2026-12-20 to 2026-12-21", (date(2026, 12, 20), date(2026, 12, 21))),
    ],
)
def test_a_stay_is_read_the_ways_guests_write_it(dates, expected):
    assert stay(dates=dates) == expected


def test_a_date_with_no_month_is_the_next_time_it_comes_round():
    # The owner's example: "01 to 02" on 14 Dec is 1-2 January.
    assert stay(dates="01 to 02") == (date(2027, 1, 1), date(2027, 1, 2))
    assert stay(dates="20 to 22") == (date(2026, 12, 20), date(2026, 12, 22))


def test_a_check_out_with_no_month_rolls_past_the_month_end():
    assert stay(dates="30 to 2") == (date(2026, 12, 30), date(2027, 1, 2))


def test_a_month_with_no_year_is_the_next_one():
    assert stay(dates="5 Jan to 7 Jan") == (date(2027, 1, 5), date(2027, 1, 7))
    # Today itself is still bookable.
    assert stay(dates="14 Dec to 15 Dec") == (date(2026, 12, 14), date(2026, 12, 15))


def test_separate_check_in_and_check_out_answers_are_read_too():
    assert stay("24 Dec", "26 Dec") == (date(2026, 12, 24), date(2026, 12, 26))


@pytest.mark.parametrize(
    "dates, reason",
    [
        ("next weekend", "could not read"),
        ("01-02", "could not read"),          # 1 Feb, or the 1st to the 2nd?
        ("26 Dec to 24 Dec", "not after check-in"),
        ("1 Dec 2026 to 3 Dec 2026", "in the past"),
        ("1 Jan to 15 Feb", "longer than"),
        ("31 Feb to 2 Mar", "not a date"),
    ],
)
def test_a_stay_that_cannot_be_read_says_why(dates, reason):
    result = stay(dates=dates)
    assert isinstance(result, str) and reason in result


# -- the lead -----------------------------------------------------------


def lead(**custom):
    answers = {
        "guest_name": "Achuthan E",
        "mobile": "Use this number",
        "room": "Classic Room",
        "dates": "24 Dec to 26 Dec",
        "adults": "2",
        "children": "1",
        "email": "guest@example.com",
        "address": "12 Main Road, Vellore",
    }
    answers.update(custom)
    return {
        "id": LEAD, "name": "Achu", "phone_normalized": "+919876543210",
        "whatsapp_normalized": "+919876543210", "custom": answers,
    }


def test_a_complete_lead_is_an_enquiry():
    e = enquiry_from_lead(lead(), today=TODAY)
    assert isinstance(e, Enquiry)
    assert (e.guest_name, e.room, e.adults, e.children) == ("Achuthan E", "Classic Room", 2, 1)
    assert (e.check_in, e.check_out, e.nights) == (date(2026, 12, 24), date(2026, 12, 26), 2)
    assert e.email == "guest@example.com" and e.address.startswith("12 Main")


def test_use_this_number_means_the_whatsapp_number():
    e = enquiry_from_lead(lead(), today=TODAY)
    assert e.mobile == e.whatsapp == "+919876543210"


def test_a_typed_mobile_is_kept_in_one_format():
    for typed in ("98765 43211", "+91 98765-43211", "098765 43211"):
        assert enquiry_from_lead(lead(mobile=typed), today=TODAY).mobile == "+919876543211"


def test_counts_typed_as_words_are_read():
    e = enquiry_from_lead(lead(adults="2 adults", children="No"), today=TODAY)
    assert (e.adults, e.children) == (2, 0)


def test_every_problem_is_listed_at_once():
    problems = enquiry_from_lead(
        lead(mobile="12345", room="", dates="soon", adults="0", email="not-an-email",
             address=""),
        today=TODAY,
    )
    assert isinstance(problems, list)
    text = " | ".join(problems)
    for bit in ("mobile", "room", "dates", "adults", "email", "address"):
        assert bit in text
    assert problem_note(problems).startswith("Room enquiry NOT saved")


def test_the_name_falls_back_to_the_whatsapp_name():
    assert enquiry_from_lead(lead(guest_name=""), today=TODAY).guest_name == "Achu"


def test_the_received_note_reads_back_the_stay():
    note = received_note(enquiry_from_lead(lead(), today=TODAY))
    assert "Classic Room" in note and "24 Dec 2026 to 26 Dec 2026" in note
    assert "(2 nights)" in note and "2 adults, 1 child." in note


# -- the signature --------------------------------------------------------


def sign(secret: str, ts: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body,
                                hashlib.sha256).hexdigest()


def test_only_a_fresh_correctly_signed_delivery_is_accepted():
    body, now = b'{"event":"automation.fired"}', 1_765_700_000_000
    ts = str(now)
    assert verify_signature("s3cret", ts, body, sign("s3cret", ts, body), now_ms=now) is None
    assert verify_signature("s3cret", ts, body, sign("other", ts, body), now_ms=now) == "bad signature"
    assert verify_signature("s3cret", ts, body + b" ", sign("s3cret", ts, body), now_ms=now) == "bad signature"
    old = str(now - 10 * 60 * 1000)
    assert verify_signature("s3cret", old, body, sign("s3cret", old, body), now_ms=now) == "stale timestamp"
    assert verify_signature("s3cret", "", body, "", now_ms=now) == "unsigned"


# -- the webhook ------------------------------------------------------------


def _settings(secret="s3cret", hotel_id=7, workspace="ws-ags"):
    return SimpleNamespace(
        salesdaddy_booking_webhook_secret=SecretStr(secret) if secret else None,
        salesdaddy_booking_hotel_id=hotel_id,
        salesdaddy_booking_workspace_id=workspace,
    )


@pytest.fixture
def queued(monkeypatch):
    calls: list = []
    monkeypatch.setattr(tasks_enquiries.ingest, "apply_async",
                        lambda args, queue: calls.append((args, queue)))
    return calls


@pytest.fixture
def client(monkeypatch, queued):
    monkeypatch.setattr(enquiries_api, "get_settings", _settings)
    app = FastAPI()
    app.include_router(enquiries_api.router, prefix="/api/v1")
    return TestClient(app)


def deliver(client, payload: dict, *, secret="s3cret", ts: str | None = None):
    body = json.dumps(payload).encode()
    ts = ts or str(int(time.time() * 1000))
    return client.post(
        "/api/v1/webhooks/salesdaddy/enquiries", content=body,
        headers={"content-type": "application/json",
                 "x-sales-daddy-signature": sign(secret, ts, body),
                 "x-sales-daddy-timestamp": ts},
    )


def fired(workspace="ws-ags", lead_id=LEAD):
    return {"event": "automation.fired", "workspaceId": workspace, "attempt": 1,
            "data": {"automation": {"id": "a1", "name": "Room enquiry"},
                     "trigger": "lead.status_changed", "lead": {"id": lead_id}}}


def test_a_signed_delivery_queues_the_lead(client, queued):
    response = deliver(client, fired())
    assert response.status_code == 200 and response.json() == {"status": "queued"}
    assert queued == [([LEAD], "http")]


def test_a_badly_signed_delivery_is_refused(client, queued):
    assert deliver(client, fired(), secret="guess").status_code == 403
    assert queued == []


def test_another_workspace_is_never_read(client, queued):
    # Only the AGS workspace: another company's leads must not land here.
    response = deliver(client, fired(workspace="ws-someone-else"))
    assert response.status_code == 200 and response.json() == {"status": "ignored"}
    assert queued == []


@pytest.mark.parametrize("event", ["lead.created", "lead.status_changed", "message.received"])
def test_an_ordinary_workspace_event_is_not_an_enquiry(client, queued, event):
    # The endpoint also receives the workspace's plain events; a new lead
    # carries a leadId but has answered nothing.
    payload = {"event": event, "workspaceId": "ws-ags", "data": {"leadId": LEAD, "name": "Achu"}}
    assert deliver(client, payload).json() == {"status": "ignored"}
    assert queued == []


def test_a_lead_id_that_is_not_a_uuid_is_ignored(client, queued):
    assert deliver(client, fired(lead_id="../../admin")).json() == {"status": "ignored"}
    assert queued == []


def test_the_route_is_absent_until_configured(client, monkeypatch, queued):
    monkeypatch.setattr(enquiries_api, "get_settings", lambda: _settings(secret=None))
    assert deliver(client, fired()).status_code == 404
    monkeypatch.setattr(enquiries_api, "get_settings", lambda: _settings(hotel_id=None))
    assert deliver(client, fired()).status_code == 404
    assert queued == []


# -- the worker -------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code, self._body, self.text = status_code, body or {}, json.dumps(body or {})

    def json(self):
        return self._body


@pytest.fixture
def salesdaddy(monkeypatch):
    calls: list = []
    answers: dict = {"GET": FakeResponse(200, {"ok": True, "lead": lead()})}

    def request(method, url, json=None, timeout=None, headers=None):
        calls.append((method, url.split("/v1/ext")[1], json))
        return answers.get(method, FakeResponse(200, {"ok": True}))

    monkeypatch.setattr(tasks_enquiries.httpx, "request", request)
    monkeypatch.setattr(tasks_enquiries, "get_settings", lambda: SimpleNamespace(
        salesdaddy_booking_hotel_id=7, salesdaddy_leads_api_key=SecretStr("sd_live_x"),
        salesdaddy_api_key=None, salesdaddy_base_url="https://api.salesdaddy.in",
        salesdaddy_enquiry_received_status_id="status-received", timezone="Asia/Kolkata",
    ))
    monkeypatch.setattr(tasks_enquiries, "local_today", lambda _tz: TODAY)
    return SimpleNamespace(calls=calls, answers=answers)


@pytest.fixture
def saved(monkeypatch):
    rows: list = []

    class Session:
        def execute(self, statement):
            params = statement.compile().params
            rows.append(params)
            return SimpleNamespace(scalar_one_or_none=lambda: len(rows))

        def commit(self):
            pass

    class Ctx:
        def __enter__(self):
            return Session()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(tasks_enquiries, "sync_session", lambda: Ctx())
    return rows


def test_a_complete_enquiry_is_saved_noted_and_moved_on(salesdaddy, saved):
    result = tasks_enquiries.ingest.run(LEAD)
    assert result["status"] == "saved"
    assert saved[0]["hotel_id"] == 7 and saved[0]["nights"] == 2
    assert saved[0]["mobile"] == "+919876543210"
    paths = [(m, p) for m, p, _ in salesdaddy.calls]
    assert paths == [("GET", f"/leads/{LEAD}"), ("POST", f"/leads/{LEAD}/notes"),
                     ("POST", f"/leads/{LEAD}/status")]
    assert salesdaddy.calls[2][2] == {"statusId": "status-received"}


def test_an_incomplete_enquiry_is_not_saved_and_the_lead_says_why(salesdaddy, saved):
    salesdaddy.answers["GET"] = FakeResponse(200, {"ok": True, "lead": lead(email="")})
    result = tasks_enquiries.ingest.run(LEAD)
    assert result["status"] == "incomplete" and saved == []
    method, path, body = salesdaddy.calls[-1]
    assert path.endswith("/notes") and "email is missing" in body["body"]
    # Not moved on: staff fix it with the guest first.
    assert not any(p.endswith("/status") for _, p, _ in salesdaddy.calls)


def test_a_busy_sales_daddy_is_asked_again_later(salesdaddy, saved):
    salesdaddy.answers["GET"] = FakeResponse(503)
    with pytest.raises(tasks_enquiries.Retryable):
        tasks_enquiries.ingest.run(LEAD)
    assert saved == []


# -- town, state and meal plan (17 Dec 2026) -----------------------------------


def test_town_state_and_meal_plan_are_carried():
    e = enquiry_from_lead(lead(town="Tirupattur", state="Tamil Nadu", meal_plan="MAP"), today=TODAY)
    assert (e.town, e.state, e.meal_plan) == ("Tirupattur", "Tamil Nadu", "MAP")


def test_an_older_lead_without_them_is_still_an_enquiry():
    e = enquiry_from_lead(lead(), today=TODAY)
    assert (e.town, e.state, e.meal_plan) == ("", "", None)


def test_a_town_without_a_street_address_is_enough():
    e = enquiry_from_lead(lead(address="", town="Vellore"), today=TODAY)
    assert e.town == "Vellore" and e.address == ""


@pytest.mark.parametrize("typed, code", [
    ("CP", "CP"), ("cp - with breakfast", "CP"), ("Room only", "EP"),
    ("MAP – Breakfast + 1 meal", "MAP"), ("AP – All meals", "AP"), ("ap", "AP"),
])
def test_the_meal_plan_is_read_as_rmss_code(typed, code):
    assert meal_plan(typed) == code


def test_a_meal_plan_that_cannot_be_read_says_so():
    problems = enquiry_from_lead(lead(meal_plan="something nice"), today=TODAY)
    assert problems == ['could not read the meal plan "something nice"']
