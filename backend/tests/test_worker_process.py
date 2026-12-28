"""Run the real module entry point against this test's private schema."""

import os
import subprocess
import sys
import time

from sqlalchemy import text


def test_worker_entry_point(client, started, factory):
    with factory() as db:
        schema = db.scalar(text("SELECT current_schema()"))
        assert schema.startswith("trace_test_")
        url = db.get_bind().url.update_query_dict({"options": f"-csearch_path={schema}"})

    # Keep credentials out of process arguments and test output.
    process = subprocess.Popen(
        [sys.executable, "-m", "app.worker.run"],
        env={
            **os.environ,
            "DATABASE_URL": url.render_as_string(hide_password=False),
            "WORKER_POLL_SECONDS": "0.1",
        },
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        stop_at = time.monotonic() + 20
        while time.monotonic() < stop_at:
            assert process.poll() is None
            status = client.get(started).json()
            if status["state"] == "FAILED":
                assert status["last_job"]["error_code"] == "AGENT_NOT_CONFIGURED"
                return
            time.sleep(0.1)
        raise AssertionError("Worker did not handle the queued job")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)
