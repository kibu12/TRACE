"""PostgreSQL integration tests. The success path is an infrastructure probe only."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event, current_thread, main_thread
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.models import ResearchJob, ResearchSession, StageRun
from app.services.jobs import database_time, enqueue
from app.worker import run
from app.worker.queue import INFRASTRUCTURE, LeaseLost, Queue


def test_development_worker_infrastructure(client, created, factory, queue, monkeypatch):
    """No research stage executes. The session must remain CREATED."""
    assert get_settings().app_env == "development"
    with factory.begin() as db:
        session = db.get(ResearchSession, UUID(created.split("/")[-1]), with_for_update=True)
        job_id = enqueue(db, session, INFRASTRUCTURE, 1).id

    production = get_settings().model_copy(update={"app_env": "production"})
    assert Queue(factory, production).claim() is None
    original = run.execute
    observed = []

    def inspect_probe(q, lease):
        with factory.begin() as db:
            job = db.get(ResearchJob, job_id, with_for_update={"nowait": True})
            assert job.id == lease.job_id and job.status == "RUNNING"
            assert job.lease_token == lease.token and job.lease_expires_at > job.heartbeat_at
            assert job.heartbeat_at > job.attempt_started_at
        result = original(q, lease)
        with factory() as db:
            observed.append(db.get(ResearchJob, job_id).checkpoint_json)
        return result

    monkeypatch.setattr(run, "execute", inspect_probe)
    assert run.run_once(queue)
    assert observed == [{"infrastructure_test": "checkpoint_saved"}]
    status = client.get(created).json()
    assert status["state"] == "CREATED"
    assert status["last_job"]["stage"] == INFRASTRUCTURE
    assert status["last_job"]["status"] == "SUCCEEDED"
    with factory() as db:
        stage = db.scalars(select(StageRun)).one()
        assert stage.run_status == "SUCCEEDED" and stage.output_refs["checkpoint"] == observed[0]
        assert db.get(ResearchJob, job_id).lease_token is None


def test_concurrent_claim_is_exclusive(started, queue):
    barrier = Barrier(5)

    def claim(_):
        barrier.wait(timeout=10)
        return queue.claim()

    with ThreadPoolExecutor(5) as pool:
        winners = [lease for lease in pool.map(claim, range(5)) if lease]
    assert len(winners) == 1
    assert str(winners[0].session_id) in started


def test_skip_locked_claims_another_job(client, started, factory, queue):
    second = client.post(
        "/api/v1/sessions", headers={"Idempotency-Key": "extra"},
        json={"question": "Second independent research question"},
    ).json()["session_id"]
    assert client.post(
        f"/api/v1/sessions/{second}/start", headers={"Idempotency-Key": "start2"},
        json={"expected_revision": 1},
    ).status_code == 202
    with factory.begin() as db:
        locked = db.scalar(select(ResearchJob).where(
            ResearchJob.session_id == UUID(started.split("/")[-1]),
        ).with_for_update())
        # Bound the test if a regression removes SKIP LOCKED.
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(queue.claim)
            try:
                assert str(future.result(timeout=5).session_id) == second
            finally:
                first_id = locked.id
                db.rollback()
    assert queue.claim().job_id == first_id


def expire(factory, lease, *, deadline=False):
    with factory.begin() as db:
        job = db.get(ResearchJob, lease.job_id)
        job.lease_expires_at = database_time(db) - timedelta(milliseconds=1)
        if deadline:
            job.attempt_started_at = job.lease_expires_at - timedelta(
                seconds=get_settings().limits.active_deadline_seconds,
            )


def make_due(factory):
    with factory.begin() as db:
        db.execute(update(ResearchJob).values(next_run_at=func.now()))


def test_expiry_recovery_token_fencing_and_history(started, factory, queue):
    with factory.begin() as db:
        db.execute(update(ResearchJob).values(max_attempts=2))
    old = queue.claim()
    queue.checkpoint(old, {"position": 2})
    with pytest.raises(LeaseLost):
        queue.finish(replace(old, token=uuid4()), "HANDLER_FAILED")
    expire(factory, old)
    with pytest.raises(LeaseLost):
        queue.heartbeat(old)
    with pytest.raises(LeaseLost):
        queue.finish(old, "HANDLER_FAILED")
    assert queue.claim() is None
    with factory() as db:
        job = db.get(ResearchJob, old.job_id)
        assert job.status == "RETRY_WAIT" and job.error_code == "LEASE_EXPIRED"
    make_due(factory)
    new = queue.claim()
    assert new.job_id == old.job_id and new.token != old.token
    assert new.checkpoint == {"position": 2}
    for action in (
        lambda: queue.checkpoint(old, {}), lambda: queue.heartbeat(old),
        lambda: queue.finish(old, "HANDLER_FAILED"),
    ):
        with pytest.raises(LeaseLost):
            action()
    expire(factory, new)
    assert queue.claim() is None
    with factory() as db:
        job = db.get(ResearchJob, old.job_id)
        assert job.attempt == 2 and job.status == "FAILED" and job.finished_at
        assert db.scalar(select(func.count()).select_from(StageRun)) == 2
    with pytest.raises(IntegrityError), factory.begin() as db:
        db.execute(update(StageRun).values(run_status="tampered"))


def test_transient_retry_exhaustion(client, started, factory, queue, monkeypatch):
    with factory.begin() as db:
        db.execute(update(ResearchJob).values(max_attempts=2))

    def timeout(q, lease):
        raise TimeoutError("sensitive transport details")

    monkeypatch.setattr(run, "execute", timeout)
    assert run.run_once(queue)
    with factory() as db:
        job = db.scalar(select(ResearchJob))
        assert job.next_run_at > job.heartbeat_at
        assert job.status == "RETRY_WAIT" and job.lease_token is None and job.finished_at is None
    make_due(factory)
    assert run.run_once(queue)
    assert not run.run_once(queue)
    status = client.get(started).json()
    assert status["state"] == "FAILED"
    assert status["last_job"]["attempt"] == 2
    assert status["last_job"]["error_code"] == "TRANSIENT_FAILURE"
    assert "sensitive" not in client.get(started + "/events").text


def test_cancel_during_execution(client, started, factory, queue, monkeypatch):
    def cancel(q, lease):
        response = client.post(
            started + "/cancel", headers={"Idempotency-Key": "abort"}, json={"expected_revision": 2},
        )
        assert response.status_code == 202
        return "AGENT_NOT_CONFIGURED"

    monkeypatch.setattr(run, "execute", cancel)
    assert run.run_once(queue)
    status = client.get(started).json()
    assert status["state"] == "CANCELLED" and status["cancel_requested"]
    assert status["last_job"]["status"] == "CANCELLED"
    with factory() as db:
        assert db.scalars(select(StageRun.run_status)).one() == "CANCELLED"
    assert not run.run_once(queue)


def test_active_deadline_is_terminal(client, started, factory, queue):
    lease = queue.claim()
    expire(factory, lease, deadline=True)
    assert queue.claim() is None
    status = client.get(started).json()
    assert status["last_job"]["error_code"] == "DEADLINE_EXCEEDED"
    assert client.post(
        started + "/resume", headers={"Idempotency-Key": "resume"}, json={"expected_revision": 3},
    ).status_code == 409


def test_late_recovery_counts_only_leased_time(started, factory, queue):
    lease = queue.claim()
    with factory.begin() as db:
        job = db.get(ResearchJob, lease.job_id)
        job.max_attempts = 2
        job.session.limits_json = {"active_deadline_seconds": 1200}
        job.attempt_started_at = database_time(db) - timedelta(hours=1)
        job.lease_expires_at = job.attempt_started_at + timedelta(seconds=30)
    assert queue.claim() is None
    with factory() as db:
        job = db.get(ResearchJob, lease.job_id)
        assert job.status == "RETRY_WAIT" and job.error_code == "LEASE_EXPIRED"
        assert job.session.active_seconds == 30


def test_periodic_heartbeat_renews_while_handler_runs(started, factory, monkeypatch):
    queue = Queue(factory, get_settings().model_copy(update={"worker_lease_seconds": 3}))
    renewed = Event()
    original = queue.heartbeat

    def heartbeat(lease):
        original(lease)
        if current_thread() is not main_thread():
            renewed.set()

    def handler(q, lease):
        with factory() as db:
            before = db.get(ResearchJob, lease.job_id).lease_expires_at
        assert renewed.wait(timeout=5)
        with factory() as db:
            assert db.get(ResearchJob, lease.job_id).lease_expires_at > before
        return "AGENT_NOT_CONFIGURED"

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    monkeypatch.setattr(run, "execute", handler)
    assert run.run_once(queue)
    with factory() as db:
        assert db.scalar(select(ResearchJob.error_code)) == "AGENT_NOT_CONFIGURED"


def test_unimplemented_research_cannot_succeed(started, queue):
    lease = queue.claim()
    with pytest.raises(ValueError, match="success handler"):
        queue.finish(lease, None)
    queue.finish(lease, "AGENT_NOT_CONFIGURED")
