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
