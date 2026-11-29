"""Add nullable leg_id foreign key to itinerary_items for leg-scoped backlog.

Revision ID: 0008_itinerary_item_leg_id
Revises: 0007_inbound_email_bookings
Create Date: 2026-11-29 18:25:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0008_itinerary_item_leg_id"
down_revision: Union[str, None] = "0007_inbound_email_bookings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable leg_id FK and index on itinerary_items."""
    op.add_column(
        "itinerary_items",
        sa.Column("leg_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_itinerary_items_leg_id_legs",
        "itinerary_items",
        "legs",
        ["leg_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_itinerary_items_leg_id", "itinerary_items", ["leg_id"])


def downgrade() -> None:
    """Drop itinerary_items.leg_id index, FK constraint, and column."""
    op.drop_index("ix_itinerary_items_leg_id", table_name="itinerary_items")
    op.drop_constraint(
        "fk_itinerary_items_leg_id_legs",
        "itinerary_items",
        type_="foreignkey",
    )
    op.drop_column("itinerary_items", "leg_id")
