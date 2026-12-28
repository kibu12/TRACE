from alembic import command
from alembic.config import Config
from sqlalchemy import text


def test_audit_cursor_survives_round_trip(created, factory):
    with factory.begin() as db:
        conn = db.connection()
        config = Config("alembic.ini")
        config.attributes["connection"] = conn
        before = conn.execute(text("SELECT sequence, event_type FROM audit_events")).one()
        command.downgrade(config, "0002_research_orchestration")
        assert conn.execute(text("SELECT id, event_type FROM audit_events")).one() == before
        command.upgrade(config, "head")
        assert conn.execute(text("SELECT sequence, event_type FROM audit_events")).one() == before
        assert conn.scalar(text("SELECT id FROM audit_events")) is not None
