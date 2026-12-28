"""Ensure the pgvector extension is present.

Revision ID: 0001_enable_pgvector
Revises:
Create Date: 2026-12-28
"""
from alembic import op

revision = "0001_enable_pgvector"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    # Do not drop pgvector: other database objects or applications may depend on it.
    pass
