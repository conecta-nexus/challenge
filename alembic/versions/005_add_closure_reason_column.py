"""Persist closure_reason column on challenges table (HAL-006).

Revision ID: 005
Revises: 004
Create Date: 2026-12-02
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "005"
down_revision: Union[str, None] = "004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "challenges",
        sa.Column("closure_reason", sa.Text(), nullable=True),
    )
    # Backfill existing closed/cancelled challenges that already have audit log entries.
    op.execute(
        """
        UPDATE challenges c
        SET closure_reason = latest.closure_reason
        FROM (
            SELECT DISTINCT ON (challenge_id) challenge_id, closure_reason
            FROM challenge_closure_logs
            ORDER BY challenge_id, created_at DESC
        ) AS latest
        WHERE c.id = latest.challenge_id
          AND c.closure_reason IS NULL
        """
    )


def downgrade() -> None:
    op.drop_column("challenges", "closure_reason")
