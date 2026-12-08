"""Add built-in memory tables.

Revision ID: 006
Revises: 005
Create Date: 2026-12-07

Additive only. Every table carries the partition keys ``user_email`` and
``classification`` so that each query filters on both; memories of different
users or different compliance levels never share a row, an index entry or a
link. No database foreign keys, for DuckDB compatibility (the repository
enforces integrity).
"""

import sqlalchemy as sa

from alembic import op

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_topics",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_email", sa.String(255), nullable=False),
        sa.Column("classification", sa.String(100), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("description", sa.String(400), nullable=False),
        sa.Column("justification", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "user_email", "classification", "name", name="uq_memory_topic_partition_name"
        ),
    )

    op.create_table(
        "memories",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_email", sa.String(255), nullable=False),
        sa.Column("classification", sa.String(100), nullable=False),
        sa.Column("summary", sa.String(300), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("confidence", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidation_reason", sa.Text, nullable=True),
        sa.Column("superseded_by_id", sa.String(36), nullable=True),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("source_conversation_id", sa.String(36), nullable=True),
    )
    op.create_index(
        "ix_memories_partition_updated",
        "memories",
        ["user_email", "classification", "updated_at"],
    )

    op.create_table(
        "memory_topic_members",
        sa.Column("memory_id", sa.String(36), primary_key=True),
        sa.Column("topic_id", sa.String(36), primary_key=True),
        sa.Column("user_email", sa.String(255), nullable=False),
        sa.Column("classification", sa.String(100), nullable=False),
    )
    op.create_index(
        "ix_memory_topic_members_partition_topic",
        "memory_topic_members",
        ["user_email", "classification", "topic_id"],
    )

    op.create_table(
        "memory_revisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("memory_id", sa.String(36), nullable=False, index=True),
        sa.Column("user_email", sa.String(255), nullable=False),
        sa.Column("classification", sa.String(100), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("change_kind", sa.String(120), nullable=False),
        sa.Column("actor", sa.String(10), nullable=False),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("summary", sa.String(300), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("topics_json", sa.Text, nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("memory_id", "revision", name="uq_memory_revision_number"),
    )


def downgrade() -> None:
    op.drop_table("memory_revisions")
    op.drop_index("ix_memory_topic_members_partition_topic", table_name="memory_topic_members")
    op.drop_table("memory_topic_members")
    op.drop_index("ix_memories_partition_updated", table_name="memories")
    op.drop_table("memories")
    op.drop_table("memory_topics")
