"""Exclude publishing from the one-active-job-per-drive unique index.

Revision ID: 0004_active_index
Revises: 0003_drop_firmware_flashing
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_active_index"
down_revision: str | None = "0003_drop_firmware_flashing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_ACTIVE_SQL = "status IN ('scanning','queued','ripping')"
OLD_ACTIVE_SQL = "status IN ('scanning','queued','ripping','publishing')"


def upgrade() -> None:
    op.drop_index("jobs_one_active_per_drive_idx", table_name="jobs")
    op.create_index(
        "jobs_one_active_per_drive_idx",
        "jobs",
        ["drive_id"],
        unique=True,
        postgresql_where=sa.text(NEW_ACTIVE_SQL),
        sqlite_where=sa.text(NEW_ACTIVE_SQL),
    )


def downgrade() -> None:
    op.drop_index("jobs_one_active_per_drive_idx", table_name="jobs")
    op.create_index(
        "jobs_one_active_per_drive_idx",
        "jobs",
        ["drive_id"],
        unique=True,
        postgresql_where=sa.text(OLD_ACTIVE_SQL),
        sqlite_where=sa.text(OLD_ACTIVE_SQL),
    )
