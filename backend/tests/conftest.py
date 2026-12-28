from collections.abc import Iterator
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.worker.queue import Queue


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    """Only migrate test-owned schemas on the configured local development server."""
    if (
        get_settings().app_env != "development" or engine.dialect.name != "postgresql"
        or engine.url.host not in ("localhost", "127.0.0.1", "::1")
    ):
        pytest.skip("Requires local development PostgreSQL")
    schema = "trace_test_" + uuid4().hex
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    isolated = create_engine(
        engine.url, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True,
    )
    try:
        with isolated.begin() as conn:
            assert conn.scalar(text("SELECT current_schema()")) == schema
            config = Config("alembic.ini")
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
        yield sessionmaker(isolated, autoflush=False, expire_on_commit=False)
    finally:
        isolated.dispose()
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


@pytest.fixture
def client(factory: sessionmaker[Session]) -> Iterator[TestClient]:
    def isolated_db() -> Iterator[Session]:
        with factory() as db:
            yield db

    original = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = isolated_db
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides = original


@pytest.fixture
def queue(factory: sessionmaker[Session]) -> Queue:
    return Queue(factory, get_settings())


@pytest.fixture
def created(client: TestClient) -> str:
    response = client.post(
        "/api/v1/sessions", headers={"Idempotency-Key": "create"},
        json={"question": "How are observations replicated?"},
    )
    assert response.status_code == 201, response.text
    return "/api/v1/sessions/" + response.json()["session_id"]


@pytest.fixture
def started(client: TestClient, created: str) -> str:
    response = client.post(
        created + "/start", headers={"Idempotency-Key": "start"}, json={"expected_revision": 1},
    )
    assert response.status_code == 202, response.text
    return created
