"""
Lyrics written by hand stay: a lookup that had found nothing waits a day for
its next try (jobs/tasks.py), which mustn't replace what was typed meanwhile.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend import config
from backend.db import SessionLocal
from backend.jobs import tasks
from backend.lyrics.base import Lyrics
from backend.models import Track

TRACK_ID = "handlyrics1"
BY_HAND = "[00:01.00] Typed by hand"


@pytest.fixture
def track(client):
    """A downloaded track with no lyrics yet."""
    audio = config.MUSIC_DIR / "Some Artist" / "Some Album" / "01 - Song.opus"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"audio")
    with SessionLocal() as session:
        session.add(Track(
            id=TRACK_ID, title="Song", artists=[{"id": None, "name": "Some Artist"}],
            status="done", file_path=str(audio),
        ))
        session.commit()
    yield audio
    with SessionLocal() as session:
        session.delete(session.get(Track, TRACK_ID))
        session.commit()
    audio.unlink()
    audio.with_suffix(".lrc").unlink(missing_ok=True)


def look_up(monkeypatch, answer: Lyrics) -> dict:
    """Run the track's lyrics job, LRCLIB answering `answer` and YouTube Music nothing."""
    monkeypatch.setattr(tasks.lrclib, "lookup", lambda query: answer)
    monkeypatch.setattr(tasks.ytmusic, "lookup", lambda query: Lyrics())
    with SessionLocal() as session:
        return tasks.download_lyrics(session, TRACK_ID, origin="auto")


def stored_lyrics(audio: Path) -> tuple:
    with SessionLocal() as session:
        return session.get(Track, TRACK_ID).lyrics, audio.with_suffix(".lrc").read_text(encoding="utf-8").strip()


@pytest.mark.parametrize(
    "answer", [Lyrics(synced="[00:02.00] Looked up"), Lyrics(instrumental=True)], ids=["synced", "instrumental"],
)
def test_a_retried_lookup_keeps_lyrics_written_by_hand(client, auth_headers, monkeypatch, track, answer):
    assert look_up(monkeypatch, Lyrics())["retry_delay_seconds"]  # not found: tried again later

    saved = client.put(f"/api/tracks/{TRACK_ID}/lyrics", json={"content": BY_HAND}, headers=auth_headers("member"))
    assert saved.status_code == 200

    assert look_up(monkeypatch, answer)["ok"]
    assert stored_lyrics(track) == ("synced", BY_HAND)


def test_a_retried_lookup_still_saves_missing_lyrics(monkeypatch, track):
    look_up(monkeypatch, Lyrics())
    assert look_up(monkeypatch, Lyrics(synced="[00:02.00] Looked up"))["ok"]
    assert stored_lyrics(track) == ("synced", "[00:02.00] Looked up")
