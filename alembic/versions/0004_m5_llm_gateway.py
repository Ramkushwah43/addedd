"""Persist provider-safe model registry, gateway policy, usage, and user profile."""

from alembic import op
import sqlalchemy as sa


revision = "0004_m5_llm_gateway"
down_revision = "0003_m4_jobs_and_uploads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_models",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("api_key_env", sa.Text(), nullable=False, server_default=""),
        sa.Column("input_cost_per_1k", sa.Text(), nullable=False),
        sa.Column("output_cost_per_1k", sa.Text(), nullable=False),
        sa.Column("strength", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("provider", "model_name", name="uq_llm_provider_model"),
        sa.CheckConstraint("strength BETWEEN 1 AND 5", name="ck_llm_model_strength"),
        sa.CheckConstraint("enabled IN (0,1)", name="ck_llm_model_enabled"),
    )
    op.create_table(
        "llm_gateway_config",
        sa.Column("singleton_id", sa.Integer(), primary_key=True),
        sa.Column("default_model_id", sa.Text()),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("retry_wait_seconds", sa.Text(), nullable=False, server_default="1"),
        sa.Column("retry_on_json", sa.Text(), nullable=False, server_default='["timeout","rate_limit","provider_error"]'),
        sa.Column("fallback_on_json", sa.Text(), nullable=False, server_default='["timeout","rate_limit","provider_error","invalid_response"]'),
        sa.Column("fallback_order_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("warning_cost_multiplier", sa.Text(), nullable=False, server_default="2"),
        sa.Column("warning_strength_delta", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("singleton_id=1", name="ck_llm_config_singleton"),
        sa.CheckConstraint("retry_count BETWEEN 0 AND 5", name="ck_llm_retry_count"),
        sa.CheckConstraint("warning_strength_delta BETWEEN 1 AND 4", name="ck_llm_strength_warning"),
    )
    op.create_table(
        "llm_usage_records",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("assistant", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("input_text", sa.Text(), nullable=False),
        sa.Column("output_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Text(), nullable=False, server_default="0"),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("failure_class", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint("input_tokens>=0 AND output_tokens>=0", name="ck_llm_usage_tokens"),
        sa.CheckConstraint("status IN ('succeeded','failed')", name="ck_llm_usage_status"),
    )
    op.create_index("ix_llm_usage_request", "llm_usage_records", ["request_id", "created_at"])
    op.create_index("ix_llm_usage_created", "llm_usage_records", ["created_at"])
    op.create_table(
        "assistant_profiles",
        sa.Column("profile_id", sa.Integer(), primary_key=True),
        sa.Column("profile_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("profile_id=1", name="ck_assistant_profile_singleton"),
    )
    op.execute("INSERT INTO llm_gateway_config(singleton_id,updated_at) VALUES(1,CURRENT_TIMESTAMP)")
    op.execute("INSERT INTO assistant_profiles(profile_id,profile_text,updated_at) VALUES(1,'',CURRENT_TIMESTAMP)")


def downgrade() -> None:
    op.drop_table("assistant_profiles")
    op.drop_index("ix_llm_usage_created", table_name="llm_usage_records")
    op.drop_index("ix_llm_usage_request", table_name="llm_usage_records")
    op.drop_table("llm_usage_records")
    op.drop_table("llm_gateway_config")
    op.drop_table("llm_models")
