"""Persist versioned source text, session corpora and exact pgvector embeddings.

Revision ID: 0004_evidence
Revises: 0003_worker_history
Create Date: 2026-12-30 11:05:24.892109

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '0004_evidence'
down_revision: Union[str, Sequence[str], None] = '0003_worker_history'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


class _Vector768(sa.types.UserDefinedType):
    # Phase 2 tests intentionally exclude public from their temporary search path.
    def get_col_spec(self, **kw):
        return "public.vector(768)"


def upgrade() -> None:
    op.create_table('documents',
        sa.Column('provider', sa.String(length=80), nullable=False),
        sa.Column('paper_key', sa.String(length=512), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'paper_key', name='uq_document_identity')
    )
    op.create_table('embedding_indexes',
        sa.Column('index_version', sa.Text(), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('model', sa.Text(), nullable=False),
        sa.Column('digest', sa.Text(), nullable=False),
        sa.Column('dimensions', sa.Integer(), nullable=False),
        sa.Column('preprocessing_version', sa.Text(), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('dimensions = 768', name='ck_index_dimension'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('index_version')
    )
    op.create_table('retrieval_runs',
        sa.Column('session_id', sa.Uuid(), nullable=False),
        sa.Column('input_revision', sa.Integer(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('plan', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['session_id'], ['research_sessions.id'], ),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_retrieval_runs_session_id'), 'retrieval_runs', ['session_id'], unique=False)
    op.create_table('session_documents',
        sa.Column('session_id', sa.Uuid(), nullable=False),
        sa.Column('document_id', sa.Uuid(), nullable=False),
        sa.Column('snapshots', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('jsonb_array_length(snapshots) > 0', name='ck_has_snapshot'),
        sa.ForeignKeyConstraint(['document_id'], ['documents.id'], ),
        sa.ForeignKeyConstraint(['session_id'], ['research_sessions.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('session_id', 'document_id', name='uq_session_document')
    )
    op.create_index(op.f('ix_session_documents_document_id'), 'session_documents', ['document_id'], unique=False)
    op.create_table('document_versions',
        sa.Column('membership_id', sa.Uuid(), nullable=False),
        sa.Column('kind', sa.String(length=16), nullable=False),
        sa.Column('fingerprint', sa.String(length=64), nullable=False),
        sa.Column('storage_key', sa.Text(), nullable=True),
        sa.Column('parser_version', sa.Text(), nullable=False),
        sa.Column('retrieved_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('source', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('pages', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('extracted_text', sa.Text(), nullable=False),
        sa.Column('failures', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("kind IN ('abstract', 'full_text')", name='ck_text_kind'),
        sa.ForeignKeyConstraint(['membership_id'], ['session_documents.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('membership_id', 'kind', 'fingerprint', 'parser_version', name='uq_evidence_version')
    )
    op.create_table('passages',
        sa.Column('version_id', sa.Uuid(), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('start_offset', sa.Integer(), nullable=False),
        sa.Column('end_offset', sa.Integer(), nullable=False),
        sa.Column('page_start', sa.Integer(), nullable=True),
        sa.Column('page_end', sa.Integer(), nullable=True),
        sa.Column('sections', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('search', postgresql.TSVECTOR(), sa.Computed("to_tsvector('english'::regconfig, text)", persisted=True), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('ordinal >= 0 AND start_offset >= 0 AND end_offset > start_offset AND end_offset - start_offset = char_length(text)', name='ck_passage_span'),
        sa.ForeignKeyConstraint(['version_id'], ['document_versions.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('version_id', 'ordinal', name='uq_passage_location')
    )
    op.create_index('ix_passages_search', 'passages', ['search'], unique=False, postgresql_using='gin')
    op.create_table('passage_embeddings',
        sa.Column('passage_id', sa.Uuid(), nullable=False),
        sa.Column('index_id', sa.Uuid(), nullable=False),
        sa.Column('embedding', _Vector768(), nullable=False),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('public.vector_norm(embedding) > 0', name='ck_nonzero_embedding'),
        sa.ForeignKeyConstraint(['index_id'], ['embedding_indexes.id'], ),
        sa.ForeignKeyConstraint(['passage_id'], ['passages.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('passage_id', 'index_id', name='uq_passage_embedding')
    )
    op.create_index(op.f('ix_passage_embeddings_index_id'), 'passage_embeddings', ['index_id'], unique=False)
    for table in ("documents", "document_versions", "passages", "embedding_indexes",
                  "passage_embeddings", "retrieval_runs"):
        op.execute(f"""
            CREATE TRIGGER preserve_evidence BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION trace_reject_mutation()
        """)


def downgrade() -> None:
    op.drop_index(op.f('ix_passage_embeddings_index_id'), table_name='passage_embeddings')
    op.drop_table('passage_embeddings')
    op.drop_index('ix_passages_search', table_name='passages', postgresql_using='gin')
    op.drop_table('passages')
    op.drop_table('document_versions')
    op.drop_index(op.f('ix_session_documents_document_id'), table_name='session_documents')
    op.drop_table('session_documents')
    op.drop_index(op.f('ix_retrieval_runs_session_id'), table_name='retrieval_runs')
    op.drop_table('retrieval_runs')
    op.drop_table('embedding_indexes')
    op.drop_table('documents')
