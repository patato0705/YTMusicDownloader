"""
The background process: the workers other than downloads, and the
scheduler, as threads of one process (backend/background.py).

Each thread is stopped by a SIGTERM and stops the others when it ends, and
keeps its own log file. The YouTube Music client they share is never
switched to the mobile app's context under another thread's requests.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time

import pytest

from backend import background, config
from backend.jobs.tasks import ALL_JOB_TYPES
from backend.jobs.worker import Worker
from backend.logging_config import configure_logging
from backend.ytm_service.client import _YTMusic


class _Scheduler:
    """Stands in for the scheduler: runs until stopped, or fails at once."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.stopped = threading.Event()

    def run(self) -> None:
        if self.fail:
            raise RuntimeError("scheduler failed")
        self.stopped.wait()

    def stop(self) -> None:
        self.stopped.set()


@pytest.fixture
def workers(client):
    """Idle workers (nothing queued for them) and the signal handlers restored afterwards."""
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield {name: Worker(worker_name=name, job_types=["test_nothing"]) for name in ("test-a", "test-b")}
    for s, handler in handlers.items():
        signal.signal(s, handler)


def test_every_job_type_has_a_worker():
    """With the download workers' download_track, and no worker name the start of another's log file's."""
    names = [name for name, _ in background.WORKERS] + [background.SCHEDULER]
    assert len(set(names)) == len(names)
    assert not [(a, b) for a in names for b in names if b.startswith(f"{a}-")]
    covered = {t for _, types in background.WORKERS for t in types} | {"download_track"}
    assert covered == set(ALL_JOB_TYPES)


def test_a_signal_stops_every_thread_at_once(workers):
    scheduler = _Scheduler()
    threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
    started = time.monotonic()
    assert background.run(workers, scheduler) == 0
    # Idle workers sleep 2 s between polls; stop() cuts that short
    assert time.monotonic() - started < 2
    assert scheduler.stopped.is_set()
    assert not [t for t in threading.enumerate() if t.name.startswith(("test-", background.SCHEDULER))]


def test_a_thread_that_ends_stops_the_others(workers, caplog):
    assert background.run(workers, _Scheduler(fail=True)) == 1
    assert "scheduler stopped on an error" in caplog.text
    assert not [t for t in threading.enumerate() if t.name.startswith("test-")]


def test_timed_lyrics_leave_the_shared_client_alone(monkeypatch):
    client = _YTMusic(language="en")  # no request is sent until the first call
    sent = []

    def send(self, endpoint, body):
        # What _send_request would send (self: the client the call runs on)
        sent.append((self.context["context"]["client"]["clientName"], client.context["context"]["client"]["clientName"]))
        return {}

    monkeypatch.setattr(_YTMusic, "_send_request", send)
    assert client.get_lyrics("MPLYt_test", timestamps=True) is None
    # Sent as the mobile app, while the shared client stayed the web one
    assert sent == [("ANDROID_MUSIC", "WEB_REMIX")]
    assert client.context["context"]["client"]["clientName"] == "WEB_REMIX"


def test_each_thread_logs_to_its_own_file():
    root = logging.getLogger()
    saved = root.handlers, root.level
    try:
        configure_logging(process_name="background", threads=["test-log-a", "test-log-b"])

        def log(message):
            logging.getLogger("test").info(message)

        for name, message in (("test-log-a", "from a"), ("test-log-a-heartbeat", "from a's heartbeat"),
                              ("test-log-b", "from b"), ("test-log-c", "from an unnamed thread")):
            t = threading.Thread(target=log, args=(message,), name=name)
            t.start()
            t.join()
        log("from the main thread")
        for handler in root.handlers:
            handler.flush()
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers, root.level = saved

    def lines(name):
        return [line.split(": ", 1)[1] for line in (config.LOG_DIR / f"{name}.log").read_text().splitlines()]

    assert lines("test-log-a") == ["from a", "from a's heartbeat", "from the main thread"]
    assert lines("test-log-b") == ["from b", "from the main thread"]
