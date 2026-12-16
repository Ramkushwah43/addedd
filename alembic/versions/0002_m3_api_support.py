"""Persist idempotency responses for safe API write retries."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0002_m3_api_support"
down_revision = "0001_m2_data_layer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("response_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("completed_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("key", "scope", name="pk_idempotency_keys"),
        sa.CheckConstraint(
            "(status_code IS NULL AND response_json IS NULL) OR "
            "(status_code IS NOT NULL AND response_json IS NOT NULL)",
            name="ck_idempotency_response_pair",
        ),
    )
    op.create_index("ix_idempotency_created_at", "idempotency_keys", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_idempotency_created_at", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
