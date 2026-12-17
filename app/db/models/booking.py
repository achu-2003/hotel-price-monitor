"""Room enquiries guests completed on WhatsApp (Sales Daddy).

See ``app/services/booking_enquiry.py`` for how a lead becomes one of these.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

#: What staff have done about an enquiry. Plain strings rather than a native
#: enum: the list is the owner's to change, and a new step should not need
#: ``ALTER TYPE``.
ENQUIRY_STATUSES = ("new", "contacted", "booked", "cancelled")


class BookingEnquiry(Base, TimestampMixin):
    """One completed "Book now" from one guest, for one stay.

    UNIQUE ON LEAD + ROOM + DATES, so Sales Daddy retrying the same webhook,
    or the automation firing twice, saves one row. The same guest asking
    again for other dates is a second row: a new enquiry, not an update.

    ``hotel_id`` is the hotel the Sales Daddy workspace sells (configured, not
    sent), and the page shows only enquiries for hotels the viewer owns.
    """

    __tablename__ = "booking_enquiries"
    __table_args__ = (
        UniqueConstraint(
            "salesdaddy_lead_id", "room", "check_in", "check_out",
            name="uq_booking_enquiries_lead_stay",
        ),
        Index("ix_booking_enquiries_hotel_created", "hotel_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[int] = mapped_column(
        ForeignKey("hotels.id", ondelete="CASCADE"), nullable=False
    )
    salesdaddy_lead_id: Mapped[str] = mapped_column(String(64), nullable=False)
    guest_name: Mapped[str] = mapped_column(String(200), nullable=False)
    mobile: Mapped[str] = mapped_column(String(20), nullable=False)
    whatsapp: Mapped[str | None] = mapped_column(String(20))
    room: Mapped[str] = mapped_column(String(120), nullable=False)
    check_in: Mapped[date] = mapped_column(Date, nullable=False)
    check_out: Mapped[date] = mapped_column(Date, nullable=False)
    nights: Mapped[int] = mapped_column(Integer, nullable=False)
    adults: Mapped[int] = mapped_column(Integer, nullable=False)
    children: Mapped[int] = mapped_column(Integer, nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    # 17 Dec 2026: asked separately for RMS's reservation page (migration 0040).
    town: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(80))
    #: EP / CP / MAP / AP, as RMS names them; empty on older enquiries.
    meal_plan: Mapped[str | None] = mapped_column(String(10))
    #: The answers exactly as the guest gave them, for when a date was read
    #: in a way somebody wants to check.
    raw_answers: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="new", nullable=False)

    # -- RMS Quick Quote (15 Dec 2026), see app/services/rms_reservation.py --
    #: ``running``, ``done`` or ``failed``; empty until someone presses
    #: "Get RMS quote".
    rms_state: Mapped[str | None] = mapped_column(String(20))
    rms_message: Mapped[str | None] = mapped_column(Text)
    #: The pictures of the last run, in order: ``[{"label", "path"}]``.
    rms_shots: Mapped[list] = mapped_column(JSONB, default=list, nullable=False, server_default="[]")
    #: Every field each RMS screen showed, for fixing a step that missed.
    rms_details_path: Mapped[str | None] = mapped_column(String(500))
    rms_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: RMS's Res No once a run has SAVED the reservation (17 Dec 2026). Set,
    #: the button no longer runs: a second press would book the room twice.
    rms_res_no: Mapped[str | None] = mapped_column(String(40))
