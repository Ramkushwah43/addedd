"""Persist durable M7 assistant runs, meetings, templates, drafts, and memory."""

from alembic import op
import sqlalchemy as sa


revision = "0006_m7_durable_agents_memory"
down_revision = "0005_m6_knowledge_base"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("request_key", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("state_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("result_json", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("parent_run_id", sa.Text(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text()),
        sa.UniqueConstraint("kind", "request_key", name="uq_agent_run_request"),
        sa.CheckConstraint("status IN ('queued','running','retry_wait','succeeded','partial','failed','cancelled')", name="ck_agent_run_status"),
    )
    op.create_index("ix_agent_runs_created", "agent_runs", ["created_at"])
    op.create_index("ix_agent_runs_parent", "agent_runs", ["parent_run_id"])
    op.create_table(
        "agent_run_steps",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("run_id", sa.Text(), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("output_json", sa.Text()),
        sa.Column("error_class", sa.Text()),
        sa.Column("error", sa.Text()),
        sa.Column("started_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text()),
        sa.UniqueConstraint("run_id", "name", name="uq_agent_run_step"),
        sa.CheckConstraint("status IN ('running','succeeded','partial','failed')", name="ck_agent_step_status"),
    )
    op.create_index("ix_agent_steps_run", "agent_run_steps", ["run_id", "started_at"])
    op.create_table(
        "agent_run_events",
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.Text(), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_agent_events_run", "agent_run_events", ["run_id", "sequence"])
    op.create_table(
        "meeting_records",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("transcript_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("run_id", sa.Text(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL")),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("transcript", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("participants_json", sa.Text(), nullable=False),
        sa.Column("topics_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_meetings_created", "meeting_records", ["created_at"])
    op.create_table(
        "meeting_commitments",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("meeting_id", sa.Text(), sa.ForeignKey("meeting_records.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False, server_default=""),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("due_at", sa.Text()),
        sa.Column("source_statement", sa.Text(), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="open"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint("confidence>=0 AND confidence<=1", name="ck_commitment_confidence"),
        sa.CheckConstraint("status IN ('open','completed','cancelled')", name="ck_commitment_status"),
    )
    op.create_index("ix_commitments_meeting", "meeting_commitments", ["meeting_id"])
    op.create_table(
        "presentation_templates",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("parent_id", sa.Text(), sa.ForeignKey("presentation_templates.id", ondelete="SET NULL")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("style_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("version>0", name="ck_template_version"),
    )
    op.create_table(
        "presentation_brand_rules",
        sa.Column("singleton_id", sa.Integer(), primary_key=True),
        sa.Column("rules_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("singleton_id=1", name="ck_brand_rules_singleton"),
    )
    op.create_table(
        "agent_email_drafts",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("run_id", sa.Text(), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("recipient", sa.Text(), nullable=False, server_default=""),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("risk_notes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "long_term_memories",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("fact_key", sa.Text(), nullable=False),
        sa.Column("fact_text", sa.Text(), nullable=False),
        sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("fact_key", "normalized_text", name="uq_memory_dedup"),
        sa.CheckConstraint("confidence>=0 AND confidence<=1", name="ck_memory_confidence"),
        sa.CheckConstraint("status IN ('active','conflict','superseded','expired','withdrawn')", name="ck_memory_status"),
    )
    op.create_index("ix_memory_status_expiry", "long_term_memories", ["status", "expires_at"])
    op.create_table(
        "memory_sources",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("memory_id", sa.Text(), sa.ForeignKey("long_term_memories.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("excerpt", sa.Text(), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("memory_id", "source_type", "source_id", name="uq_memory_evidence"),
        sa.CheckConstraint("confidence>=0 AND confidence<=1", name="ck_memory_source_confidence"),
    )
    op.create_index("ix_memory_sources_fact", "memory_sources", ["memory_id", "created_at"])
    op.create_table(
        "memory_audit_events",
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("memory_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("detail_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "assistant_memory_settings",
        sa.Column("singleton_id", sa.Integer(), primary_key=True),
        sa.Column("auto_capture", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("singleton_id=1", name="ck_memory_settings_singleton"),
        sa.CheckConstraint("auto_capture IN (0,1)", name="ck_memory_auto_capture"),
    )
    op.execute("INSERT INTO presentation_brand_rules(singleton_id,rules_json,updated_at) VALUES(1,'{}',CURRENT_TIMESTAMP)")
    op.execute("INSERT INTO assistant_memory_settings(singleton_id,auto_capture,updated_at) VALUES(1,0,CURRENT_TIMESTAMP)")


def downgrade() -> None:
    op.drop_table("assistant_memory_settings")
    op.drop_table("memory_audit_events")
    op.drop_index("ix_memory_sources_fact", table_name="memory_sources")
    op.drop_table("memory_sources")
    op.drop_index("ix_memory_status_expiry", table_name="long_term_memories")
    op.drop_table("long_term_memories")
    op.drop_table("agent_email_drafts")
    op.drop_table("presentation_brand_rules")
    op.drop_table("presentation_templates")
    op.drop_index("ix_commitments_meeting", table_name="meeting_commitments")
    op.drop_table("meeting_commitments")
    op.drop_index("ix_meetings_created", table_name="meeting_records")
    op.drop_table("meeting_records")
    op.drop_index("ix_agent_events_run", table_name="agent_run_events")
    op.drop_table("agent_run_events")
    op.drop_index("ix_agent_steps_run", table_name="agent_run_steps")
    op.drop_table("agent_run_steps")
    op.drop_index("ix_agent_runs_parent", table_name="agent_runs")
    op.drop_index("ix_agent_runs_created", table_name="agent_runs")
    op.drop_table("agent_runs")
