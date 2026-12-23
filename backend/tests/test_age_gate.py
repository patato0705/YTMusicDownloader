"""
Age-gated downloads: retrying can't help until an admin uploads account
cookies, so such a download fails for good at once, with what to do on the
track. Uploading cookies downloads every age-gated track again right away,
including one still waiting on a retry scheduled by an older version.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend import config
from backend.db import SessionLocal
from backend.jobs import tasks
from backend.jobs.jobqueue import enqueue_job, mark_job_failed, pending_jobs
from backend.jobs.priorities import Origin
from backend.models import Album, Artist, Job, Track
from backend.time_utils import ensure_timezone_aware, now_utc

ARTIST_ID = "UCagegateagegateagegatea"
ALBUM_ID = "MPREb_agegate"
AGE_ERROR = (
    "ERROR: [youtube] {id}: Sign in to confirm your age. This video may be inappropriate "
    "for some users. Use --cookies-from-browser or --cookies for the authentication."
)
COOKIES = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tvalue\n"


@pytest.fixture
def library(client):
    """A download-mode album with no account cookies uploaded; removed afterwards."""
    with SessionLocal() as session:
        session.add(Artist(id=ARTIST_ID, name="Age Gate"))
        session.add(Album(id=ALBUM_ID, title="Restricted", artist_id=ARTIST_ID, mode="download"))
        session.commit()
    config.YDL_USER_COOKIEFILE.unlink(missing_ok=True)
    yield
    config.YDL_USER_COOKIEFILE.unlink(missing_ok=True)
    with SessionLocal() as session:
        session.query(Job).filter(Job.type == "download_track").delete()
        session.query(Track).filter(Track.album_id == ALBUM_ID).delete()
        session.query(Album).filter(Album.id == ALBUM_ID).delete()
        session.query(Artist).filter(Artist.id == ARTIST_ID).delete()
        session.commit()


def _track(session, track_id, status="queued", last_error=None):
    track = Track(id=track_id, title=track_id, album_id=ALBUM_ID, status=status, last_error=last_error)
    session.add(track)
    return track


def _run_job(session, job, monkeypatch, error):
    """A worker running `job`, the download raising `error` (Worker._run)."""
    def fail(**kwargs):
        raise Exception(error)

    monkeypatch.setattr(tasks, "download_track_by_videoid", fail)
    job.status, job.reserved_by, job.attempts = "reserved", "test-worker", 1
    session.commit()
    result = tasks.download_track(session, job.payload["track_id"], origin="user")
    mark_job_failed(
        session, job.id, error_message=result["error"],
        retry_delay_seconds=result.get("retry_delay_seconds"),
        refund_attempt=bool(result.get("refund_attempt")), worker_name="test-worker",
    )
    session.expire_all()


def test_age_gated_download_fails_at_once_with_the_hint(library, monkeypatch):
    with SessionLocal() as session:
        _track(session, "agegated001")
        job = enqueue_job(session, "download_track", {"track_id": "agegated001"}, origin=Origin.USER)
        _run_job(session, job, monkeypatch, AGE_ERROR.format(id="agegated001"))

        assert session.get(Job, job.id).status == "failed"
        track = session.get(Track, "agegated001")
        assert track.status == "failed"
        assert "upload cookies" in track.last_error
        assert "Sign in to confirm your age" in track.last_error


def test_other_failures_still_retry(library, monkeypatch):
    with SessionLocal() as session:
        _track(session, "agegated002")
        job = enqueue_job(session, "download_track", {"track_id": "agegated002"}, origin=Origin.USER)
        _run_job(session, job, monkeypatch, "ERROR: [youtube] agegated002: Video unavailable")

        assert session.get(Job, job.id).status == "queued"
        assert session.get(Track, "agegated002").status == "queued"


def test_uploading_cookies_requeues_age_gated_tracks(library, client, auth_headers):
    later = now_utc() + timedelta(hours=20)
    with SessionLocal() as session:
        _track(session, "agegated003", status="failed", last_error=AGE_ERROR.format(id="agegated003"))
        _track(session, "agegated004", last_error=AGE_ERROR.format(id="agegated004"))
        _track(session, "agegated005", status="failed", last_error="ERROR: Video unavailable")
        enqueue_job(session, "download_track", {"track_id": "agegated004"}, scheduled_at=later, origin=Origin.AUTO)

    response = client.put("/api/admin/youtube-cookies", json={"content": COOKIES}, headers=auth_headers(config.ROLE_ADMINISTRATOR))
    assert response.status_code == 200, response.text

    with SessionLocal() as session:
        # Failed for its age: a new job, due now
        assert session.get(Track, "agegated003").status == "queued"
        (job3,) = pending_jobs(session, "download_track", track_id={"agegated003"})
        assert job3.scheduled_at is None
        # Waiting out an old 24 h retry: brought forward
        (job4,) = pending_jobs(session, "download_track", track_id={"agegated004"})
        assert ensure_timezone_aware(job4.scheduled_at) <= now_utc()
        assert job4.payload["origin"] == "user"
        # Failed for another reason: left alone
        assert session.get(Track, "agegated005").status == "failed"
        assert not pending_jobs(session, "download_track", track_id={"agegated005"})
