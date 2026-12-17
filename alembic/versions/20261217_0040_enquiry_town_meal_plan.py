"""Room enquiries carry town, state and meal plan, and the saved RMS Res No

17 Dec 2026: the WhatsApp flow asks the guest's town and state and the meal
plan separately, for RMS's reservation page; and the RMS run now saves the
reservation, so the row keeps its Res No (and the button stops there).
"""

import sqlalchemy as sa
from alembic import op

revision = "0040_enquiry_town_meal_plan"
down_revision = "0039_enquiry_rms_quote"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("booking_enquiries", sa.Column("town", sa.String(120)))
    op.add_column("booking_enquiries", sa.Column("state", sa.String(80)))
    op.add_column("booking_enquiries", sa.Column("meal_plan", sa.String(10)))
    op.add_column("booking_enquiries", sa.Column("rms_res_no", sa.String(40)))


def downgrade() -> None:
    for column in ("rms_res_no", "meal_plan", "state", "town"):
        op.drop_column("booking_enquiries", column)
