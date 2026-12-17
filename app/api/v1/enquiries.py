"""Room enquiries from WhatsApp: Sales Daddy's webhook, and the status staff set.

THE WEBHOOK
===========
Sales Daddy calls ``POST /webhooks/salesdaddy/enquiries`` when a lead in the
AGS workspace moves to "Room enquiry" -- which only the last step of the
"Book now" flow does, so only a guest who answered every question arrives.
It is checked and handed to ``enquiries.ingest`` straight away: reading the
lead back takes a call to Sales Daddy, and a webhook that waits on that is a
webhook that times out and is delivered again.

Answers 404 until the secret and the hotel are configured, like the price
feed, so a deployment that has not wired this up does not advertise it.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select

from app.api.deps import AdminUser, DbSession, record_audit
from app.config import get_settings
from app.core.logging import get_logger
from app.db.models import ENQUIRY_STATUSES, BookingEnquiry
from app.services import booking_enquiry
from app.services.ownership import owned_hotel_ids

router = APIRouter(tags=["enquiries"])
log = get_logger("api.enquiries")

#: Sales Daddy lead ids are UUIDs. Checked because the id goes into the path
#: of the API call that reads the lead back.
_LEAD_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


@router.post("/webhooks/salesdaddy/enquiries", status_code=status.HTTP_200_OK)
async def salesdaddy_enquiry_webhook(
    request: Request,
    x_sales_daddy_signature: str | None = Header(default=None),
    x_sales_daddy_timestamp: str | None = Header(default=None),
) -> dict[str, Any]:
    settings = get_settings()
    secret = settings.salesdaddy_booking_webhook_secret
    if secret is None or settings.salesdaddy_booking_hotel_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")

    raw = await request.body()
    refused = booking_enquiry.verify_signature(
        secret.get_secret_value(), x_sales_daddy_timestamp or "", raw,
        x_sales_daddy_signature or "", now_ms=int(time.time() * 1000),
    )
    if refused:
        log.warning("enquiry_webhook_refused", reason=refused)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Bad signature.")

    # Signed but not understood: 200, so a change on their side is a log
    # line here rather than six retries over six hours.
    try:
        body = json.loads(raw)
    except ValueError:
        log.warning("enquiry_webhook_unreadable")
        return {"status": "ignored"}
    if not isinstance(body, dict):
        return {"status": "ignored"}

    workspace = settings.salesdaddy_booking_workspace_id.strip()
    if workspace and str(body.get("workspaceId") or "") != workspace:
        log.warning("enquiry_webhook_other_workspace", workspace=body.get("workspaceId"))
        return {"status": "ignored"}

    # Only the "Room enquiry" automation's own delivery is an enquiry. An
    # endpoint registered in Sales Daddy also receives the workspace's plain
    # events (lead.created, message.received, ...) it subscribes to -- all of
    # them when its list is empty -- and every new lead must not be read here
    # as an enquiry and noted "NOT saved".
    if body.get("event") != "automation.fired":
        return {"status": "ignored"}

    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    lead = data.get("lead") if isinstance(data.get("lead"), dict) else {}
    lead_id = str(lead.get("id") or "")
    if not _LEAD_ID.match(lead_id):
        log.warning("enquiry_webhook_no_lead", sd_event=body.get("event"))
        return {"status": "ignored"}

    from app.workers.tasks_enquiries import ingest

    ingest.apply_async(args=[lead_id], queue="http")
    log.info("enquiry_webhook_queued", lead_id=lead_id, sd_event=body.get("event"))
    return {"status": "queued"}


class EnquiryStatusIn(BaseModel):
    status: str


@router.patch("/enquiries/{enquiry_id}")
async def set_enquiry_status(
    enquiry_id: int, payload: EnquiryStatusIn, request: Request,
    session: DbSession, user: AdminUser,
) -> dict[str, Any]:
    """Staff marking where an enquiry has got to: contacted, booked, cancelled."""
    if payload.status not in ENQUIRY_STATUSES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"status must be one of: {', '.join(ENQUIRY_STATUSES)}",
        )
    enquiry = await session.scalar(
        select(BookingEnquiry).where(
            BookingEnquiry.id == enquiry_id,
            BookingEnquiry.hotel_id.in_(owned_hotel_ids(user)),
        )
    )
    if enquiry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Enquiry not found.")
    before = enquiry.status
    if before != payload.status:
        enquiry.status = payload.status
        await record_audit(
            session, user=user, action="enquiry.status", entity="booking_enquiry",
            entity_id=enquiry.id, before={"status": before}, after={"status": payload.status},
            request=request,
        )
        await session.commit()
    return {"id": enquiry.id, "status": enquiry.status}


# -- RMS Quick Quote -------------------------------------------------------

#: A run older than this that never reported back died with its worker; the
#: button works again rather than waiting forever.
_RMS_STALE_SECONDS = 780


async def _owned_enquiry(session, user, enquiry_id: int) -> BookingEnquiry:
    enquiry = await session.scalar(
        select(BookingEnquiry).where(
            BookingEnquiry.id == enquiry_id,
            BookingEnquiry.hotel_id.in_(owned_hotel_ids(user)),
        )
    )
    if enquiry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Enquiry not found.")
    return enquiry


def _rms_out(e: BookingEnquiry) -> dict[str, Any]:
    return {
        "id": e.id, "state": e.rms_state, "message": e.rms_message,
        "updated_at": e.rms_updated_at.isoformat() if e.rms_updated_at else None,
        "shots": [{"n": i, "label": s.get("label", "")} for i, s in enumerate(e.rms_shots or [])],
        "has_details": bool(e.rms_details_path),
        "res_no": e.rms_res_no,
    }


@router.post("/enquiries/{enquiry_id}/rms-quote", status_code=status.HTTP_202_ACCEPTED)
async def start_rms_quote(
    enquiry_id: int, request: Request, session: DbSession, user: AdminUser,
) -> dict[str, Any]:
    """Walk this enquiry through RMS's Quick Quote and SAVE the reservation.

    Refused once a run has saved it: a second press would book twice.
    """
    from datetime import UTC, datetime

    enquiry = await _owned_enquiry(session, user, enquiry_id)
    if enquiry.rms_res_no:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"Already saved in RMS as Res No {enquiry.rms_res_no}.")
    if (enquiry.rms_state == "running" and enquiry.rms_updated_at is not None
            and (datetime.now(UTC) - enquiry.rms_updated_at).total_seconds() < _RMS_STALE_SECONDS):
        return _rms_out(enquiry)
    enquiry.rms_state = "running"
    enquiry.rms_message = "Signing in to RMS…"
    enquiry.rms_updated_at = datetime.now(UTC)
    # A new attempt shows only its own pictures and page details, never the
    # last attempt's (which made a "busy" stop look like an old failure).
    enquiry.rms_shots = []
    enquiry.rms_details_path = None
    await record_audit(
        session, user=user, action="enquiry.rms_quote", entity="booking_enquiry",
        entity_id=enquiry.id, before=None, after={"room": enquiry.room}, request=request,
    )
    await session.commit()

    from app.workers.tasks_enquiries import rms_quote

    rms_quote.apply_async(args=[enquiry.id], queue="browser")
    return _rms_out(enquiry)


@router.get("/enquiries/{enquiry_id}/rms")
async def rms_quote_status(enquiry_id: int, session: DbSession, user: AdminUser) -> dict[str, Any]:
    return _rms_out(await _owned_enquiry(session, user, enquiry_id))


def _artifact_file(stored: str | None) -> Path:
    """The stored path, only if it lies inside the artifact directory."""
    root = Path(get_settings().artifact_dir).resolve()
    path = Path(stored or "").resolve()
    if not stored or not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That file is no longer available.")
    return path


@router.get("/enquiries/{enquiry_id}/rms/shot/{n}")
async def rms_quote_shot(enquiry_id: int, n: int, session: DbSession, user: AdminUser):
    enquiry = await _owned_enquiry(session, user, enquiry_id)
    shots = enquiry.rms_shots or []
    if not 0 <= n < len(shots):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such picture.")
    return FileResponse(_artifact_file(shots[n].get("path")), media_type="image/png")


@router.get("/enquiries/{enquiry_id}/rms/details")
async def rms_quote_details(enquiry_id: int, session: DbSession, user: AdminUser):
    enquiry = await _owned_enquiry(session, user, enquiry_id)
    path = _artifact_file(enquiry.rms_details_path)
    return FileResponse(path, media_type="application/json",
                        filename=f"rms-quote-enquiry-{enquiry.id}.json")
