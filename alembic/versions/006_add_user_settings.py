"""Per-user settings document for cross-device working context (issue #1306).

Revision ID: 006
Revises: 005
Create Date: 2026-12-11

Additive only: one new table, no foreign keys (DuckDB compatibility).

``user_settings``
    One row per user holding a normalized JSON document of working-context
    preferences plus a ``version`` used for optimistic concurrency.
"""

import sqlalchemy as sa

from alembic import op

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_settings",
        sa.Column("user_email", sa.String(255), primary_key=True),
        sa.Column("settings_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_settings")
