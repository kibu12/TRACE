"""Run from backend with python -m app.worker.run."""

import logging
import time
from threading import Event, Thread

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.worker.queue import INFRASTRUCTURE, Lease, LeaseLost, Queue


class TransientFailure(Exception):
    """A handler may signal a safe-to-retry failure without publishing raw details."""


def execute(queue: Queue, lease: Lease) -> str | None:
    if lease.stage == INFRASTRUCTURE and queue.development:
        queue.checkpoint(lease, {"infrastructure_test": "checkpoint_saved"})
        return None
    queue.checkpoint(lease, {**lease.checkpoint, "handler": "unconfigured"})
    return "AGENT_NOT_CONFIGURED"


def keep_alive(queue: Queue, lease: Lease, stop: Event) -> None:
    while not stop.wait(queue.lease_duration.total_seconds() / 3):
        try:
            queue.heartbeat(lease)
        except (LeaseLost, SQLAlchemyError):
            stop.set()
            return


def run_once(queue: Queue) -> bool:
    lease = queue.claim()
    if lease is None:
        return False
    stop = Event()
    renewer = Thread(target=keep_alive, args=(queue, lease, stop), daemon=True)
    try:
        queue.heartbeat(lease)  # Recheck cancellation immediately before dispatch.
        renewer.start()
        try:
            transient = False
            try:
                error = execute(queue, lease)
            except (TransientFailure, TimeoutError, ConnectionError):
                error, transient = "TRANSIENT_FAILURE", True
            except (LeaseLost, SQLAlchemyError):
                raise
            except Exception:
                error = "HANDLER_FAILED"
            if not stop.is_set():
                queue.finish(lease, error, transient=transient)
        finally:
            stop.set()
            renewer.join()
    except LeaseLost:
        logging.info("Discarded a fenced attempt")
    return True


def main() -> None:
    settings = get_settings()
    queue = Queue(SessionLocal, settings)
    logging.basicConfig(level=logging.INFO)
    logging.info("TRACE worker polling")
    while True:
        try:
            if run_once(queue):
                continue
        except SQLAlchemyError:
            logging.warning("Worker database operation failed. Will poll again.")
        time.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
