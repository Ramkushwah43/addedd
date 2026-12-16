"""Create the M2 records, history, links, messages, and FTS index."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0001_m2_data_layer"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "records",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("deleted_at", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('task','event','note','conversation','workflow','memory')",
            name="ck_records_kind",
        ),
        sa.CheckConstraint("json_valid(payload)", name="ck_records_payload_json"),
        sa.CheckConstraint("version > 0", name="ck_records_version_positive"),
        sa.PrimaryKeyConstraint("kind", "id", name="pk_records"),
    )
    op.create_index("ix_records_kind_updated", "records", ["kind", "updated_at"])

    op.create_table(
        "messages",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("conversation_kind", sa.Text(), nullable=False, server_default="conversation"),
        sa.Column("conversation_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "conversation_kind = 'conversation'", name="ck_messages_conversation_kind"
        ),
        sa.ForeignKeyConstraint(
            ["conversation_kind", "conversation_id"],
            ["records.kind", "records.id"],
            name="fk_messages_conversation",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_messages"),
    )
    op.create_index("ix_messages_conversation_time", "messages", ["conversation_id", "created_at", "id"])

    op.create_table(
        "record_history",
        sa.Column("sequence", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("record_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("snapshot", sa.Text(), nullable=False),
        sa.Column("changed_at", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "operation IN ('create','update','delete','restore')",
            name="ck_history_operation",
        ),
        sa.CheckConstraint("json_valid(snapshot)", name="ck_history_snapshot_json"),
        sa.PrimaryKeyConstraint("sequence", name="pk_record_history"),
        sa.UniqueConstraint("kind", "record_id", "version", name="uq_history_record_version"),
    )
    op.create_index("ix_history_record_sequence", "record_history", ["kind", "record_id", "sequence"])

    op.create_table(
        "record_links",
        sa.Column("source_kind", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("target_kind", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=False),
        sa.Column("relation", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["source_kind", "source_id"],
            ["records.kind", "records.id"],
            name="fk_links_source",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_kind", "target_id"],
            ["records.kind", "records.id"],
            name="fk_links_target",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "source_kind", "source_id", "target_kind", "target_id", "relation",
            name="pk_record_links",
        ),
    )
    op.create_index("ix_links_target", "record_links", ["target_kind", "target_id"])

    op.execute(
        "CREATE VIRTUAL TABLE search_index USING "
        "fts5(kind UNINDEXED, record_id UNINDEXED, title, body, tokenize='unicode61')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS search_index")
    op.drop_index("ix_links_target", table_name="record_links")
    op.drop_table("record_links")
    op.drop_index("ix_history_record_sequence", table_name="record_history")
    op.drop_table("record_history")
    op.drop_index("ix_messages_conversation_time", table_name="messages")
    op.drop_table("messages")
    op.drop_index("ix_records_kind_updated", table_name="records")
    op.drop_table("records")
