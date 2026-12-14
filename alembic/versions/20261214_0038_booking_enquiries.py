"""Room enquiries guests completed on WhatsApp

14 Dec 2026: AGS Holiday Resort's WhatsApp (Sales Daddy) gains a "Book now"
flow. A guest who answers every question is sent here and saved as one row;
see app/services/booking_enquiry.py.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0038_booking_enquiries"
down_revision = "0037_room_automatic_off"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_enquiries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("hotel_id", sa.Integer(),
                  sa.ForeignKey("hotels.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("salesdaddy_lead_id", sa.String(64), nullable=False),
        sa.Column("guest_name", sa.String(200), nullable=False),
        sa.Column("mobile", sa.String(20), nullable=False),
        sa.Column("whatsapp", sa.String(20)),
        sa.Column("room", sa.String(120), nullable=False),
        sa.Column("check_in", sa.Date(), nullable=False),
        sa.Column("check_out", sa.Date(), nullable=False),
        sa.Column("nights", sa.Integer(), nullable=False),
        sa.Column("adults", sa.Integer(), nullable=False),
        sa.Column("children", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("raw_answers", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("salesdaddy_lead_id", "room", "check_in", "check_out",
                            name="uq_booking_enquiries_lead_stay"),
    )
    op.create_index("ix_booking_enquiries_hotel_created", "booking_enquiries",
                    ["hotel_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_booking_enquiries_hotel_created", table_name="booking_enquiries")
    op.drop_table("booking_enquiries")
