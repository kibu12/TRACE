from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.api.auth import current_subject
from app.core.config import get_settings
from app.main import app
from app.models import AuditEvent, ResearchJob, ResearchSession
from app.worker.run import run_once

ROOT = "/api/v1/sessions"
BODY = {"question": "Which observations are reproducible?", "scope": {"b": 1, "a": 2}}


def post(client, url, key, revision):
    return client.post(url, headers={"Idempotency-Key": key}, json={"expected_revision": revision})


def test_scope_round_trip_preserves_whitespace(client):
    scope = {
        " x": " first ",
        "x": "\tsecond\n",
        "nested": [{" y ": "  ", "y": " unchanged "}, None, False, 3],
    }
    response = client.post(
        ROOT, headers={"Idempotency-Key": "scope-round-trip"},
        json={"question": " \tWhich observations are reproducible?\n ", "scope": scope},
    )
    assert response.status_code == 201
    status = client.get(ROOT + "/" + response.json()["session_id"])
    assert status.status_code == 200
    saved = status.json()
    assert saved["question"] == "Which observations are reproducible?"
    assert saved["scope"] == scope


@pytest.mark.parametrize("question", [" \t\n" * 5, "       short       ", 1234567890])
def test_invalid_question_after_trimming(client, question):
    response = client.post(
        ROOT, headers={"Idempotency-Key": "invalid-question"}, json={"question": question},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["fields"][0]["loc"] == ["body", "question"]


def test_idempotency_distinguishes_scope_key_whitespace(client):
    headers = {"Idempotency-Key": "scope-keys"}
    original = client.post(ROOT, headers=headers, json={**BODY, "scope": {" x": "same"}})
    assert original.status_code == 201
    changed = client.post(ROOT, headers=headers, json={**BODY, "scope": {"x": "same"}})
    assert changed.status_code == 409
    assert changed.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_create_replay_and_payload_conflict(client):
    headers = {"Idempotency-Key": "request-1"}
    original = client.post(ROOT, headers=headers, json=BODY)
    assert original.status_code == 201
    assert original.json()["state"] == "CREATED"
    assert original.json()["state_version"] == 1
    url = ROOT + "/" + original.json()["session_id"]
    assert post(client, url + "/start", "start", 1).status_code == 202
    replay = client.post(ROOT, headers=headers, json={**BODY, "scope": {"a": 2, "b": 1}})
    assert replay.status_code == 201 and replay.content == original.content
    conflict = client.post(ROOT, headers=headers, json={**BODY, "scope": {}})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    status = client.get(url).json()
    assert status["state_version"] == 2 and status["scope"] == BODY["scope"]
    assert status["last_job"]["status"] == "PENDING"
    assert status["limits"] == get_settings().limits.model_dump()


def test_validation_and_identity(client, created):
    for suffix in ("/start", "/cancel", "/resume"):
        assert client.post(created + suffix, json={"expected_revision": 1}).status_code == 422
    assert client.post(ROOT, json=BODY).status_code == 422
    response = client.post(
        ROOT, json={**BODY, "owner_subject": "spoofed"}, headers={"Idempotency-Key": "mine"},
    )
    assert response.status_code == 422 and "spoofed" not in response.text
    app.dependency_overrides[current_subject] = lambda: "another-owner"
    assert client.get(created).status_code == client.get(created + "/events").status_code == 404
    for suffix in ("/start", "/cancel", "/resume"):
        assert post(client, created + suffix, "key", 1).status_code == 404
    second = client.post(ROOT, json=BODY, headers={"Idempotency-Key": "create"})
    assert second.status_code == 201 and second.json()["session_id"] not in created


def test_fail_closed_in_production(client, created):
    production = get_settings().model_copy(update={"app_env": "production"})
    app.dependency_overrides[get_settings] = lambda: production
    response = client.get(created, headers={"Authorization": "Bearer arbitrary"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "AUTH_NOT_CONFIGURED"


def test_revision_conflicts_and_cancellation(client, started, queue):
    stale = post(client, started + "/cancel", "old", 1)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "STALE_REVISION"
    assert post(client, started + "/start", "again", 2).status_code == 409
    assert post(client, started + "/resume", "early", 2).status_code == 409
    cancelled = post(client, started + "/cancel", "stop", 2)
    assert cancelled.status_code == 202 and cancelled.json()["state"] == "CANCELLED"
    assert post(client, started + "/cancel", "stop", 2).content == cancelled.content
    assert post(client, started + "/resume", "late", 3).status_code == 409
    assert client.get(started).json()["last_job"]["status"] == "CANCELLED"
    assert queue.claim() is None


def test_planner_missing_audit_and_manual_resume(client, started, queue):
    assert run_once(queue)
    failed = client.get(started).json()
    assert failed["state"] == "FAILED" and failed["state_version"] == 3
    job = failed["last_job"]
    assert job["error_code"] == "AGENT_NOT_CONFIGURED"
    assert "lease_token" not in job and job["status"] == "FAILED"
    assert not run_once(queue)
    accepted = post(client, started + "/resume", "retry", 3)
    assert accepted.status_code == 202 and accepted.json()["job_id"] != job["job_id"]
    assert post(client, started + "/resume", "retry", 3).content == accepted.content
    resumed = client.get(started).json()
    assert resumed["last_job"]["checkpoint"] == job["checkpoint"]
    assert resumed["state_version"] == 4 and resumed["evidence_revision"] == 1
    first = client.get(started + "/events?limit=2").json()
    second = client.get(started + "/events", params={"cursor": first["next_cursor"]}).json()
    items = first["items"] + second["items"]
    assert second["next_cursor"] is None
    assert len({UUID(e["id"]) for e in items}) == len(items)
    assert [e["event_type"] for e in items] == [
        "SESSION_CREATED", "SESSION_STARTED", "JOB_QUEUED", "JOB_CLAIMED",
        "JOB_CHECKPOINT", "JOB_FAILED", "SESSION_RESUMED", "JOB_QUEUED",
    ]


def test_concurrent_requests(client, factory):
    def create(_):
        return client.post(ROOT, json=BODY, headers={"Idempotency-Key": "same"})

    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(create, range(4)))
        assert all(r.status_code == 201 and r.content == replies[0].content for r in replies)
        url = ROOT + "/" + replies[0].json()["session_id"] + "/start"
        starts = list(pool.map(lambda i: post(client, url, str(i), 1), range(4)))
        assert sorted(r.status_code for r in starts) == [202, 409, 409, 409]
    with factory() as db:
        for model in (ResearchSession, ResearchJob):
            assert db.scalar(select(func.count()).select_from(model)) == 1


def test_immutable_completed_and_audit(client, created, factory):
    with factory.begin() as db:
        db.execute(update(ResearchSession).values(state="COMPLETED"))
    for action in ("cancel", "resume", "start"):
        assert post(client, created + "/" + action, action, 1).status_code == 409
    for statement in (
        update(ResearchSession).values(question="tampered"),
        update(AuditEvent).values(event_type="tampered"),
    ):
        with pytest.raises(IntegrityError), factory.begin() as db:
            db.execute(statement)
