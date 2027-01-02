"""
The minimum time between downloads (jobs/gate.py) is shared by all download
workers: more of them never add up to more downloads an hour. After a quiet
spell a few start without waiting, so one album stays fast.
"""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from backend import config
from backend.db import SessionLocal
from backend.jobs import gate, tasks
from backend.jobs.worker import Worker
from backend.models import Track
from backend.settings import DEFAULT_SETTINGS, set_setting
from backend.time_utils import now_utc

INTERVAL = 15
KEYS = [key for key in DEFAULT_SETTINGS if key.startswith("download.")]


@pytest.fixture
def clock(client, monkeypatch):
    """The gate's clock, stopped: clock(seconds) moves it. Settings are put back afterwards."""
    now = [now_utc()]
    monkeypatch.setattr(gate, "now_utc", lambda: now[0])

    def advance(seconds: float) -> None:
        now[0] += timedelta(seconds=seconds)

    def reset() -> None:
        with SessionLocal() as session:
            for key in KEYS:
                set_setting(session, key, DEFAULT_SETTINGS[key]["value"], commit=False)
            session.commit()

    reset()
    yield advance
    reset()


def wait() -> float:
    with SessionLocal() as session:
        return gate.spacing_wait(session)


def start() -> None:
    with SessionLocal() as session:
        gate.note_download_started(session)


def use_up_burst() -> None:
    for _ in range(gate.SPACING_BURST):
        assert wait() == 0
        start()


def set_interval(seconds: int) -> None:
    with SessionLocal() as session:
        set_setting(session, "download.min_interval_seconds", seconds)


def started_in(clock, seconds: int, workers: int) -> int:
    """Downloads started by `workers` polling every 2 s, all at the same moment, each taking no time."""
    count = 0
    for _ in range(seconds // 2):
        free = [wait() == 0 for _ in range(workers)]  # all ask before any starts
        for _ in filter(None, free):
            start()
            count += 1
        clock(2)
    return count


def test_an_album_starts_at_once_and_a_long_queue_waits(clock):
    use_up_burst()
    assert wait() == pytest.approx(INTERVAL)
    clock(INTERVAL - 1)
    assert wait() == pytest.approx(1)
    clock(1)
    assert wait() == 0
    start()
    assert wait() == pytest.approx(INTERVAL)


@pytest.mark.parametrize("workers", [1, 3])
def test_more_workers_dont_start_more_downloads(clock, monkeypatch, workers):
    monkeypatch.setattr(config, "DOWNLOAD_WORKERS", 3)
    use_up_burst()
    assert started_in(clock, 3600, workers) == pytest.approx(3600 / INTERVAL, abs=workers)


def test_workers_starting_at_the_same_moment_all_count(clock):
    threads = [threading.Thread(target=start) for _ in range(gate.SPACING_BURST)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert wait() == pytest.approx(INTERVAL)


def test_the_burst_comes_back_after_a_quiet_spell(clock):
    use_up_burst()
    clock(gate.SPACING_BURST * INTERVAL)
    use_up_burst()
    assert wait() > 0


def test_zero_turns_it_off(clock):
    use_up_burst()
    set_interval(0)
    for _ in range(3 * gate.SPACING_BURST):
        assert wait() == 0
        start()


def test_a_lowered_setting_applies_at_once(clock):
    set_interval(600)
    use_up_burst()
    set_interval(1)
    assert wait() <= 1 + config.DOWNLOAD_WORKERS


def test_no_burst_right_after_a_rate_limit_pause(clock):
    with SessionLocal() as session:
        gate.pause_downloads(session, reason="test")
    clock(10 * 60)
    assert wait() == pytest.approx(INTERVAL)


def test_a_worker_leaves_downloads_alone_until_then(clock):
    downloads = Worker(worker_name="worker-download-0", job_types=["download_track"])
    everything = Worker(worker_name="worker-0")
    with SessionLocal() as session:
        assert downloads._reservable_types(session) == ["download_track"]
    use_up_burst()
    with SessionLocal() as session:
        assert downloads._reservable_types(session) == []
        others = everything._reservable_types(session)
    assert "download_track" not in others and "import_album" in others
    clock(INTERVAL)
    with SessionLocal() as session:
        assert downloads._reservable_types(session) == ["download_track"]


def test_a_download_counts_and_runs_outside_any_transaction(clock, monkeypatch):
    use_up_burst()
    clock(INTERVAL)
    seen = []

    def download(track_id, **metadata):
        seen.append((wait(), session.in_transaction()))
        raise RuntimeError("stopped here")

    monkeypatch.setattr(tasks, "_download_with_fallbacks", download)
    with SessionLocal() as session:
        session.add(Track(id="spacedtrack", title="Spaced", status="queued"))
        session.commit()
        try:
            tasks.download_track(session, "spacedtrack", origin="user")
        finally:
            session.delete(session.get(Track, "spacedtrack"))
            session.commit()
    assert seen == [(pytest.approx(INTERVAL), False)]
