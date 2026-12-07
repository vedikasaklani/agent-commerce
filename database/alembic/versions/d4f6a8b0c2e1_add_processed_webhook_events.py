"""add processed Razorpay webhook event ids

Revision ID: d4f6a8b0c2e1
Revises: a1c9f4e7b2d3, c2b4b9ff0f91
Create Date: 2026-12-07 00:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d4f6a8b0c2e1"
down_revision: Union[str, Sequence[str], None] = ("a1c9f4e7b2d3", "c2b4b9ff0f91")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the event-id deduplication table."""
    op.create_table(
        "processed_webhook_events",
        sa.Column("event_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )


def downgrade() -> None:
    """Remove the event-id deduplication table."""
    op.drop_table("processed_webhook_events")
