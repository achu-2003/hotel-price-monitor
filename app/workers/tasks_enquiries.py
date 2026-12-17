"""Saving a room enquiry a guest finished on WhatsApp.

``enquiries.ingest`` is queued by the Sales Daddy webhook
(``api/v1/enquiries.py``) with nothing but the lead's id. The webhook body has
no answers in it, so this reads the lead back from Sales Daddy, turns it into
an enquiry (``services/booking_enquiry.py``), saves it, and tells Sales Daddy:
a note on the lead either way, and -- once saved -- the lead moved on to
"Enquiry received", so that guest's next "Book now" is a stage change again.

Redelivery is harmless: the row is unique on lead + room + dates, and the
"received" note is written only by the attempt that inserted it.
"""
from __future__ import annotations

from typing import Any

import httpx
from celery import shared_task
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.core.logging import get_logger
from app.db.models import BookingEnquiry
from app.db.session import sync_session
from app.services import booking_enquiry
from app.services.dates import local_today

log = get_logger("tasks.enquiries")

_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)


class Retryable(Exception):
    """Sales Daddy was down or busy; asking again later can work."""


def _key() -> str | None:
    s = get_settings()
    key = s.salesdaddy_leads_api_key or s.salesdaddy_api_key
    return key.get_secret_value() if key else None


def _call(method: str, path: str, key: str, body: dict | None = None) -> httpx.Response:
    url = get_settings().salesdaddy_base_url.rstrip("/") + path
    response = httpx.request(method, url, json=body, timeout=_TIMEOUT,
                             headers={"X-Api-Key": key})
    if response.status_code == 429 or response.status_code >= 500:
        raise Retryable(f"Sales Daddy answered {response.status_code} to {method} {path}")
    return response


def _note(lead_id: str, key: str, text: str) -> None:
    response = _call("POST", f"/v1/ext/leads/{lead_id}/notes", key, {"body": text[:2000]})
    if response.status_code >= 400:
        log.warning("enquiry_note_refused", lead_id=lead_id, status=response.status_code,
                    body=response.text[:300])


def _move_on(lead_id: str, key: str) -> None:
    status_id = get_settings().salesdaddy_enquiry_received_status_id.strip()
    if not status_id:
        return
    response = _call("POST", f"/v1/ext/leads/{lead_id}/status", key, {"statusId": status_id})
    if response.status_code >= 400:
        # Not fatal: the enquiry is saved. The cost is that this guest's next
        # "Book now" will not fire until somebody moves the lead by hand.
        log.warning("enquiry_status_refused", lead_id=lead_id, status=response.status_code,
                    body=response.text[:300])


@shared_task(
    name="enquiries.ingest", ignore_result=True,
    autoretry_for=(Retryable, httpx.TransportError),
    retry_backoff=30, retry_backoff_max=600, max_retries=6,
)
def ingest(lead_id: str) -> dict[str, Any]:
    settings = get_settings()
    hotel_id = settings.salesdaddy_booking_hotel_id
    key = _key()
    if hotel_id is None or key is None:
        log.error("enquiry_not_configured", lead_id=lead_id,
                  hotel=hotel_id is not None, key=key is not None)
        return {"status": "off"}

    response = _call("GET", f"/v1/ext/leads/{lead_id}", key)
    if response.status_code >= 400:
        # A key without the "leads" scope, or a lead deleted since: the same
        # answer every time, so not retried.
        log.error("enquiry_lead_unreadable", lead_id=lead_id, status=response.status_code,
                  body=response.text[:300])
        return {"status": "unreadable", "code": response.status_code}
    lead = (response.json() or {}).get("lead") or {}

    result = booking_enquiry.enquiry_from_lead(lead, today=local_today(settings.timezone))
    if isinstance(result, list):
        log.warning("enquiry_incomplete", lead_id=lead_id, problems=result)
        _note(lead_id, key, booking_enquiry.problem_note(result))
        return {"status": "incomplete", "problems": result}

    with sync_session() as session:
        inserted = session.execute(
            insert(BookingEnquiry)
            .values(
                hotel_id=hotel_id,
                salesdaddy_lead_id=result.lead_id,
                guest_name=result.guest_name,
                mobile=result.mobile,
                whatsapp=result.whatsapp,
                room=result.room,
                check_in=result.check_in,
                check_out=result.check_out,
                nights=result.nights,
                adults=result.adults,
                children=result.children,
                email=result.email,
                address=result.address,
                town=result.town or None,
                state=result.state or None,
                meal_plan=result.meal_plan,
                raw_answers=result.raw,
            )
            .on_conflict_do_nothing(constraint="uq_booking_enquiries_lead_stay")
            .returning(BookingEnquiry.id)
        ).scalar_one_or_none()
        session.commit()

    if inserted is not None:
        log.info("enquiry_saved", lead_id=lead_id, enquiry_id=inserted)
        _note(lead_id, key, booking_enquiry.received_note(result))
    else:
        log.info("enquiry_already_saved", lead_id=lead_id)
    _move_on(lead_id, key)
    return {"status": "saved" if inserted is not None else "duplicate", "id": inserted}


# -- RMS Quick Quote ------------------------------------------------------
#
# The enquiry walked into RMS with the login the rate updates already use:
# the same saved password, the same trusted-device cookie, and the same
# lock, so the two never drive RMS for one owner at once. An automatic rate
# run that comes due meanwhile is not lost: it leaves its note and runs as
# soon as this lets go (``tasks_repricing._ask_rerun``).

def _rms_finish(enquiry_id: int, state_: str, message: str, run=None, details_path=None,
                res_no: str | None = None) -> dict[str, Any]:
    from datetime import UTC, datetime

    with sync_session() as session:
        row = session.get(BookingEnquiry, enquiry_id)
        if row is not None:
            row.rms_state = state_
            row.rms_message = message[:2000]
            if run is not None:
                row.rms_shots = run.shots
            if details_path:
                row.rms_details_path = details_path
            if res_no:
                row.rms_res_no = res_no[:40]
            row.rms_updated_at = datetime.now(UTC)
            session.commit()
    log.info("rms_quote_finished", enquiry_id=enquiry_id, state=state_, message=message[:300])
    return {"status": state_, "message": message}


def _rooms_wanted(answers: dict | None) -> int:
    """How many rooms the guest asked for: an answer named like "rooms", else 1.

    The WhatsApp flow does not ask yet (15 Dec 2026), so this is 1 for now.
    """
    for key, value in (answers or {}).items():
        k = str(key).lower()
        if "room" in k and any(w in k for w in ("count", "number", "how many", "rooms", "no of")):
            try:
                n = int(str(value).strip().split()[0])
            except (ValueError, IndexError):
                continue
            if 1 <= n <= 20:
                return n
    return 1


#: How often a quote that found a rate update driving RMS looks again, and
#: how long it keeps looking. A rate run holds RMS for at most
#: ``tasks_repricing._LOCK_SECONDS`` (11 min), and while a quote waits no
#: new automatic run starts (``tasks_repricing.quote_waiting``), so 15
#: minutes is enough for the one already going to finish.
_QUOTE_WAIT_STEP = 20
_QUOTE_WAIT_MAX = 15 * 60


def _rms_waiting(enquiry_id: int, waited: int) -> None:
    """Keep the enquiry "running", with a message that says what it waits for."""
    from datetime import UTC, datetime

    so_far = f" ({waited // 60} min so far)" if waited >= 60 else ""
    with sync_session() as session:
        row = session.get(BookingEnquiry, enquiry_id)
        if row is not None:
            row.rms_state = "running"
            row.rms_message = (f"Waiting for a rate update to finish{so_far}; "
                               "the quote starts by itself straight after.")
            row.rms_updated_at = datetime.now(UTC)
            session.commit()


@shared_task(name="enquiries.rms_quote", ignore_result=True, soft_time_limit=660, time_limit=720)
def rms_quote(enquiry_id: int, waited: int = 0) -> dict[str, Any]:
    import json
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import select

    from app.core.crypto import decrypt, encrypt
    from app.db.models import Hotel, RateApplication
    from app.services import rate_app_test_state as state
    from app.services import rms_reservation as rms
    from app.services.rate_app_login import attempt_login
    from app.workers import tasks_repricing as repricing

    with sync_session() as session:
        enquiry = session.get(BookingEnquiry, enquiry_id)
        if enquiry is None:
            return {"status": "gone"}
        hotel = session.get(Hotel, enquiry.hotel_id)
        owner = hotel.owner_user_id if hotel else None
        app = session.scalar(select(RateApplication).where(RateApplication.owner_user_id == owner)) \
            if owner is not None else None
        if app is None:
            return _rms_finish(enquiry_id, "failed", "No RMS login is saved for this hotel's owner "
                                                     "(Rate app page).")
        stay = dict(check_in=enquiry.check_in, check_out=enquiry.check_out, adults=enquiry.adults,
                    children=enquiry.children, room=enquiry.room,
                    rooms=_rooms_wanted(enquiry.raw_answers),
                    guest=dict(name=enquiry.guest_name, mobile=enquiry.mobile, email=enquiry.email,
                               address=enquiry.address, town=enquiry.town or "",
                               state=enquiry.state or "", meal_plan=enquiry.meal_plan or ""))
        if enquiry.rms_res_no:
            return _rms_finish(enquiry_id, "done", f"Already saved in RMS as Res No {enquiry.rms_res_no}; "
                                                   "not booked again.")
        login = dict(login_url=app.login_url, client_number=app.client_number, username=app.username)
        try:
            password = decrypt(app.encrypted_password)
        except Exception:  # noqa: BLE001
            return _rms_finish(enquiry_id, "failed", "The saved RMS password could not be read. "
                                                     "Save it again on the Rate app page.")
        storage_state = None
        if app.encrypted_session_state:
            try:
                storage_state = json.loads(decrypt(app.encrypted_session_state))
            except Exception:  # noqa: BLE001
                storage_state = None

    busy = state.read(owner, repricing.KIND)
    if (busy and busy.get("status") == "running") or not repricing._take_lock(owner):
        # A rate update is driving RMS. Wait for it rather than fail: look
        # again shortly, and meanwhile hold back any new automatic run so
        # this one gets RMS next (it starts that run itself when done).
        if waited >= _QUOTE_WAIT_MAX:
            repricing.quote_done_waiting(owner)
            return _rms_finish(enquiry_id, "failed",
                               f"RMS stayed busy with rate updates for {_QUOTE_WAIT_MAX // 60} minutes. "
                               "Press the button again.")
        repricing.quote_waiting(owner, _QUOTE_WAIT_STEP * 3)
        _rms_waiting(enquiry_id, waited)
        rms_quote.apply_async(args=[enquiry_id], kwargs={"waited": waited + _QUOTE_WAIT_STEP},
                              countdown=_QUOTE_WAIT_STEP, queue="browser")
        log.info("rms_quote_waiting", enquiry_id=enquiry_id, waited=waited)
        return {"status": "waiting", "waited": waited}
    repricing.quote_done_waiting(owner)
    if waited:  # the wait is over: say what is happening now
        with sync_session() as session:
            row = session.get(BookingEnquiry, enquiry_id)
            if row is not None:
                row.rms_message = "Signing in to RMS…"
                row.rms_updated_at = datetime.now(UTC)
                session.commit()
    run = rms.QuoteRun()
    tag = f"e{enquiry_id}"
    try:
        def walk(page, probe):
            try:
                rms.quick_quote(page, run, tag=tag, **stay)
            except rms.QuoteStepFailed as exc:
                run.details["failed"] = str(exc)
                rms.fail_snapshot(page, run, tag)
            except Exception as exc:  # noqa: BLE001 -- a surprise is reported like a miss
                run.details["failed"] = f"unexpected: {str(exc).splitlines()[0][:300]}"
                rms.fail_snapshot(page, run, tag)
            return probe

        probe = attempt_login(**login, password=password, owner_user_id=owner,
                              storage_state=storage_state, after_login=walk)
        del password
        if probe.ok and probe.storage_state is not None:
            with sync_session() as session:
                app = session.scalar(select(RateApplication).where(RateApplication.owner_user_id == owner))
                if app is not None:
                    app.encrypted_session_state = encrypt(json.dumps(probe.storage_state))
                    app.session_state_saved_at = datetime.now(UTC)
                    session.commit()
        details = rms.save_details(run, tag)
        if not probe.ok:
            if probe.screenshot_path:
                run.shots.append({"label": "RMS login", "path": probe.screenshot_path})
            return _rms_finish(enquiry_id, "failed", f"Could not sign in to RMS: {probe.message}", run, details)
        if run.details.get("failed"):
            done = "; ".join(f"{s['step']} ({s['detail']})" if s["detail"] else s["step"] for s in run.steps)
            # What got in the way of a click, so the message alone can say why.
            snags = "; ".join(f"{k}: {v.get('box', '')}"
                              for k, v in (run.details.get("click_problems") or {}).items())
            return _rms_finish(enquiry_id, "failed",
                               f"Stopped at: {run.details['failed']}. Done before that: {done or 'nothing'}."
                               + (f" Clicks that did not land: {snags}." if snags else ""),
                               run, details, res_no=run.details.get("res_no"))
        picked = {s["step"]: s["detail"] for s in run.steps}
        res_no = run.details.get("res_no")
        return _rms_finish(
            enquiry_id, "done",
            (f"Saved in RMS as Res No {res_no}: " if res_no else "Filled the reservation page: ")
            + f"{picked.get('Room Type', stay['room'])}, "
            f"{picked.get('Rate row', 'rate')}, {picked.get('Rooms to book', '')}, Bkg Source "
            f"{picked.get('Bkg Source', rms.BOOKING_SOURCE)}, Meal Plan {picked.get('Meal Plan', 'as RMS had it')}; guest "
            + ", ".join(f"{k} {picked[k]}" for k in ("Surname", "Given", "Email", "Address Line 1", "Town",
                                                    "State", "Post Code", "Mobile", "Res By") if k in picked)
            + (". MORE GUESTS THAN THE ROOM HOLDS -- RMS asked and the run pressed Yes; sort out "
               "the beds or a second room with the guest" if run.details.get("over_capacity") else "")
            + (". Status Unconfirmed; the room rate is RMS's own -- check it in RMS." if res_no
               else ". Not saved in RMS -- see the last picture."),
            run, details, res_no=res_no,
        )
    finally:
        repricing._release_lock(owner)
        if repricing._take_rerun(owner):
            repricing.run_repricing.apply_async(
                args=[owner, "auto"], kwargs={"trigger": "rerun", "trigger_id": uuid4().hex},
                queue="browser",
            )
