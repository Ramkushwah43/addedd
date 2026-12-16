"""Persistent M4 background jobs, schedules, and resumable upload sessions."""

from alembic import op
import sqlalchemy as sa


revision = "0003_m4_jobs_and_uploads"
down_revision = "0002_m3_api_support"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "background_jobs",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("available_at", sa.Text(), nullable=False),
        sa.Column("scheduled_at", sa.Text()),
        sa.Column("schedule_id", sa.Text()),
        sa.Column("missed_policy", sa.Text(), nullable=False, server_default="run_late"),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("result_json", sa.Text()),
        sa.Column("error", sa.Text()),
        sa.Column("cancel_requested", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Text()),
        sa.Column("finished_at", sa.Text()),
        sa.CheckConstraint("priority BETWEEN -100 AND 100", name="ck_jobs_priority"),
        sa.CheckConstraint("status IN ('queued','running','succeeded','failed','dead','cancelled','dropped')", name="ck_jobs_status"),
        sa.CheckConstraint("missed_policy IN ('run_late','drop','merge')", name="ck_jobs_missed_policy"),
        sa.CheckConstraint("progress BETWEEN 0 AND 100", name="ck_jobs_progress"),
        sa.CheckConstraint("attempts >= 0 AND max_attempts BETWEEN 1 AND 20", name="ck_jobs_attempts"),
    )
    op.create_index("ix_jobs_ready", "background_jobs", ["status", "available_at", "priority", "created_at"])
    op.create_index("ix_jobs_schedule", "background_jobs", ["schedule_id", "scheduled_at"])
    op.create_table(
        "job_schedules",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("local_time", sa.Text(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("frequency", sa.Text(), nullable=False),
        sa.Column("weekdays_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("missed_policy", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("next_run_at", sa.Text(), nullable=False),
        sa.Column("last_enqueued_for", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.CheckConstraint("frequency IN ('daily','weekly')", name="ck_schedules_frequency"),
        sa.CheckConstraint("missed_policy IN ('run_late','drop','merge')", name="ck_schedules_missed_policy"),
        sa.CheckConstraint("enabled IN (0,1)", name="ck_schedules_enabled"),
    )
    op.create_index("ix_schedules_due", "job_schedules", ["enabled", "next_run_at"])
    op.create_table(
        "upload_sessions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("workspace", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("expected_size", sa.Integer(), nullable=False),
        sa.Column("offset", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("temp_path", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="uploading"),
        sa.Column("sha256", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("expected_size BETWEEN 1 AND 52428800", name="ck_upload_expected_size"),
        sa.CheckConstraint("offset BETWEEN 0 AND expected_size", name="ck_upload_offset"),
        sa.CheckConstraint("status IN ('uploading','queued','imported','cancelled','rejected')", name="ck_upload_status"),
    )
    op.create_index("ix_upload_status", "upload_sessions", ["status", "updated_at"])


def downgrade() -> None:
    op.drop_index("ix_upload_status", table_name="upload_sessions")
    op.drop_table("upload_sessions")
    op.drop_index("ix_schedules_due", table_name="job_schedules")
    op.drop_table("job_schedules")
    op.drop_index("ix_jobs_schedule", table_name="background_jobs")
    op.drop_index("ix_jobs_ready", table_name="background_jobs")
    op.drop_table("background_jobs")
