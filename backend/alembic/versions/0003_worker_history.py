"""Keep ordered audit cursors while adding UUIDs, attempt timing and history guards."""

import sqlalchemy as sa
from alembic import op

revision = "0003_worker_history"
down_revision = "0002_research_orchestration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("research_sessions", sa.Column(
        "active_seconds", sa.Float(), server_default="0", nullable=False,
    ))
    op.add_column("research_jobs", sa.Column("attempt_started_at", sa.DateTime(timezone=True)))
    op.create_index(
        "uq_research_jobs_active", "research_jobs", ["session_id"], unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'RUNNING', 'RETRY_WAIT')"),
    )
    op.create_index("ix_stage_runs_job_id", "stage_runs", ["job_id"])

    # Retain the serial default and all original cursor values, including gaps.
    op.alter_column("audit_events", "id", new_column_name="sequence")
    op.drop_constraint("audit_events_pkey", "audit_events", type_="primary")
    op.create_unique_constraint("uq_audit_sequence", "audit_events", ["sequence"])
    op.add_column("audit_events", sa.Column(
        "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False,
    ))
    op.create_primary_key("audit_events_pkey", "audit_events", ["id"])
    op.create_index("ix_audit_events_session_sequence", "audit_events", ["session_id", "sequence"])

    op.execute("""
        CREATE FUNCTION trace_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Immutable TRACE history' USING ERRCODE = '23514';
        END
        $$
    """)
    for table in ("stage_runs", "audit_events"):
        op.execute(f"""
            CREATE TRIGGER preserve_history BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION trace_reject_mutation()
        """)
    op.execute("""
        CREATE TRIGGER preserve_completed BEFORE UPDATE OR DELETE ON research_sessions
        FOR EACH ROW WHEN (OLD.state = 'COMPLETED') EXECUTE FUNCTION trace_reject_mutation()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER preserve_completed ON research_sessions")
    for table in ("stage_runs", "audit_events"):
        op.execute(f"DROP TRIGGER preserve_history ON {table}")
    op.execute("DROP FUNCTION trace_reject_mutation()")
    op.drop_index("ix_audit_events_session_sequence", table_name="audit_events")
    op.drop_column("audit_events", "id")
    op.drop_constraint("uq_audit_sequence", "audit_events", type_="unique")
    op.alter_column("audit_events", "sequence", new_column_name="id")
    op.create_primary_key("audit_events_pkey", "audit_events", ["id"])
    op.drop_index("ix_stage_runs_job_id", table_name="stage_runs")
    op.drop_index("uq_research_jobs_active", table_name="research_jobs")
    op.drop_column("research_jobs", "attempt_started_at")
    op.drop_column("research_sessions", "active_seconds")
