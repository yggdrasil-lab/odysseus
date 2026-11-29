"""Add deduplication lookup indexes on bookings.confirmation_code and attachments.sha256.

Revision ID: 0009_booking_dedup_indexes
Revises: 0008_itinerary_item_leg_id
Create Date: 2026-11-29 20:05:00.000000

"""

from typing import Sequence, Union

from alembic import op

revision: str = "0009_booking_dedup_indexes"
down_revision: Union[str, None] = "0008_itinerary_item_leg_id"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create non-unique indexes for booking PNR and attachment sha256 deduplication."""
    op.create_index("ix_bookings_confirmation_code", "bookings", ["confirmation_code"])
    op.create_index("ix_attachments_sha256", "attachments", ["sha256"])


def downgrade() -> None:
    """Drop booking PNR and attachment sha256 deduplication indexes."""
    op.drop_index("ix_attachments_sha256", table_name="attachments")
    op.drop_index("ix_bookings_confirmation_code", table_name="bookings")
