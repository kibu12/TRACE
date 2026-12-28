from fastapi.testclient import TestClient

from app.api.routes import health
from app.main import app

client = TestClient(app)


def test_liveness_endpoint() -> None:
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


def test_readiness_endpoint_when_database_and_vector_are_available(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        health,
        "get_database_readiness_checks",
        lambda: {"database": "connected", "pgvector": "enabled"},
    )

    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "connected", "pgvector": "enabled"},
    }


def test_readiness_endpoint_when_database_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        health,
        "get_database_readiness_checks",
        lambda: {"database": "unavailable", "pgvector": "not_checked"},
    )

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["detail"]["status"] == "not_ready"
