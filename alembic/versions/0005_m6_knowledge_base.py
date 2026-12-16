"""Add local knowledge documents, chunks, and vector index."""

from alembic import op
import sqlalchemy as sa


revision = "0005_m6_knowledge_base"
down_revision = "0004_m5_llm_gateway"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("content_bytes", sa.Integer(), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("source", name="uq_knowledge_document_source"),
        sa.CheckConstraint("content_bytes>=0", name="ck_knowledge_document_bytes"),
        sa.CheckConstraint("chunk_count>=0", name="ck_knowledge_document_chunks"),
    )
    op.create_index("ix_knowledge_documents_hash", "knowledge_documents", ["content_hash"])
    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("document_id", sa.Text(), sa.ForeignKey("knowledge_documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding_json", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("document_id", "ordinal", name="uq_knowledge_chunk_ordinal"),
        sa.CheckConstraint("ordinal>=0", name="ck_knowledge_chunk_ordinal"),
    )
    op.create_index("ix_knowledge_chunks_document", "knowledge_chunks", ["document_id", "ordinal"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_chunks_document", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_index("ix_knowledge_documents_hash", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")
