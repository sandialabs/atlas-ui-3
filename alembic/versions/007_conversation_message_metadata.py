"""Persistent conversation and message metadata (issue #1328).

Revision ID: 007
Revises: 006
Create Date: 2026-12-19

Additive only, and nothing is backfilled: every new column is nullable with
no server default, so existing conversations stay readable as they are and
report their new metadata as unknown (NULL), never as zero.

``conversations``
    ``user_oid`` (stable directory object id), ``pinned_at`` /
    ``archived_at`` (owner-set state) and usage totals over the
    conversation's messages (``total_input_tokens``, ``total_output_tokens``,
    ``total_cached_tokens``, ``total_reasoning_tokens``, ``llm_call_count``).

``conversation_messages``
    The frequently queried part of a message's ``metadata.llm_usage``:
    provider, model, input/output/cached/reasoning tokens, LLM call count,
    latency, time to first token, finish reason and response status; plus
    the owner's feedback rating, comment and time.

``conversation_files``
    One row per file a conversation used, with its storage key, type, size,
    source, owner and the prompt it was first saved with. No foreign keys
    (DuckDB compatibility); the repository removes rows with their
    conversation.
"""

import sqlalchemy as sa

from alembic import op

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None

_CONVERSATION_COLUMNS = (
    ("user_oid", sa.String(64)),
    ("pinned_at", sa.DateTime(timezone=True)),
    ("archived_at", sa.DateTime(timezone=True)),
    ("total_input_tokens", sa.Integer),
    ("total_output_tokens", sa.Integer),
    ("total_cached_tokens", sa.Integer),
    ("total_reasoning_tokens", sa.Integer),
    ("llm_call_count", sa.Integer),
)

_MESSAGE_COLUMNS = (
    ("llm_provider", sa.String(100)),
    ("llm_model", sa.String(255)),
    ("input_tokens", sa.Integer),
    ("output_tokens", sa.Integer),
    ("cached_tokens", sa.Integer),
    ("reasoning_tokens", sa.Integer),
    ("llm_call_count", sa.Integer),
    ("latency_ms", sa.Integer),
    ("time_to_first_token_ms", sa.Integer),
    ("finish_reason", sa.String(50)),
    ("response_status", sa.String(20)),
    ("feedback_rating", sa.Integer),
    ("feedback_comment", sa.Text),
    ("feedback_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, type_ in _CONVERSATION_COLUMNS:
        op.add_column("conversations", sa.Column(name, type_, nullable=True))
    for name, type_ in _MESSAGE_COLUMNS:
        op.add_column("conversation_messages", sa.Column(name, type_, nullable=True))
    op.create_table(
        "conversation_files",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("conversation_id", sa.String(36), nullable=False),
        sa.Column("message_id", sa.String(36), nullable=True),
        sa.Column("user_email", sa.String(255), nullable=False),
        sa.Column("filename", sa.String(500), nullable=False),
        sa.Column("file_key", sa.String(1024), nullable=False),
        sa.Column("content_type", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger, nullable=True),
        sa.Column("source", sa.String(10), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("conversation_id", "file_key", name="uq_conversation_file_key"),
    )
    op.create_index(
        "ix_conversation_files_conversation_id", "conversation_files", ["conversation_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_conversation_files_conversation_id", table_name="conversation_files")
    op.drop_table("conversation_files")
    with op.batch_alter_table("conversation_messages") as batch:
        for name, _ in reversed(_MESSAGE_COLUMNS):
            batch.drop_column(name)
    with op.batch_alter_table("conversations") as batch:
        for name, _ in reversed(_CONVERSATION_COLUMNS):
            batch.drop_column(name)
