"""Tools a user set to Always allow (issue #1310).

Revision ID: 007
Revises: 006
Create Date: 2026-12-26

Additive only: one new table, no foreign keys (DuckDB compatibility).

``tool_approvals``
    One row per user and tool, holding the fingerprint of the tool definition
    the user approved. Removing an approval deletes the row.
"""

import sqlalchemy as sa

from alembic import op

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tool_approvals",
        sa.Column("user_email", sa.String(255), primary_key=True),
        sa.Column("tool_name", sa.String(256), primary_key=True),
        sa.Column("fingerprint", sa.String(128), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("tool_approvals")
