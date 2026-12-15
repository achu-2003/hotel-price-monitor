"""Room enquiries remember their last RMS Quick Quote

15 Dec 2026: an enquiry can be walked into RMS's Quick Quote from the
Enquiries page (app/services/rms_reservation.py); the outcome, its pictures
and what each screen showed are kept on the row.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0039_enquiry_rms_quote"
down_revision = "0038_booking_enquiries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("booking_enquiries", sa.Column("rms_state", sa.String(20)))
    op.add_column("booking_enquiries", sa.Column("rms_message", sa.Text()))
    op.add_column("booking_enquiries", sa.Column(
        "rms_shots", postgresql.JSONB(), nullable=False, server_default="[]"))
    op.add_column("booking_enquiries", sa.Column("rms_details_path", sa.String(500)))
    op.add_column("booking_enquiries", sa.Column("rms_updated_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    for column in ("rms_updated_at", "rms_details_path", "rms_shots", "rms_message", "rms_state"):
        op.drop_column("booking_enquiries", column)
