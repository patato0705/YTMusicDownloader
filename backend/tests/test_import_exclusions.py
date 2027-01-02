"""
Importing a backup's catalog leaves out the albums deleted from the library
since it was made (services/exclusions.py): deleting them must stick.
"""
from __future__ import annotations

import pytest

from backend.db import SessionLocal
from backend.jobs.jobqueue import pending_jobs
from backend.models import Album, Track
from backend.schemas.export import ExportDocument
from backend.services import exclusions as exclusions_svc
from backend.services import export as export_svc

ARTIST_ID = "UCimportexclusions"
DELETED_ID = "MPREb_import_deleted"
KEPT_ID = "MPREb_import_kept"

BACKUP = {
    "format_version": 1,
    "catalog": {
        "artists": [{"id": ARTIST_ID, "name": "Some Artist"}],
        "albums": [
            {"id": album_id, "title": album_id, "artist_id": ARTIST_ID, "mode": "download"}
            for album_id in (DELETED_ID, KEPT_ID)
        ],
        "tracks": [
            {"id": "deletedsong", "title": "Deleted", "album_id": DELETED_ID, "status": "done"},
            {"id": "keptsong001", "title": "Kept", "album_id": KEPT_ID, "status": "done"},
        ],
    },
}


@pytest.fixture
def session(client):
    """A session whose changes are undone: nothing here commits."""
    with SessionLocal() as db:
        yield db
        db.rollback()


def import_catalog(session):
    return export_svc._import_catalog(session, ExportDocument.model_validate(BACKUP), user_id=None)


def imports_queued(session):
    return {job.payload["browse_id"] for job in pending_jobs(session, "import_album", browse_id={DELETED_ID, KEPT_ID})}


def test_an_album_deleted_since_the_backup_stays_out(session):
    # As deleting it leaves it: its row kept as metadata, and excluded
    album = Album(id=DELETED_ID, title="Deleted", mode="metadata")
    session.add(album)
    exclusions_svc.exclude_album(session, album)
    session.flush()

    result = import_catalog(session)

    assert imports_queued(session) == {KEPT_ID}
    assert session.get(Album, DELETED_ID).mode == "metadata"
    assert session.get(Track, "deletedsong") is None
    assert (result.albums, result.tracks_to_download) == (1, 1)


def test_the_albums_of_an_artist_deleted_since_the_backup_stay_out(session):
    exclusions_svc.exclude_artist(session, ARTIST_ID, "Some Artist", exclusions_svc.DELETED)
    session.flush()

    import_catalog(session)

    assert imports_queued(session) == set()
    assert session.get(Album, KEPT_ID) is None


def test_the_albums_of_an_unfollowed_artist_are_restored(session):
    exclusions_svc.exclude_artist(session, ARTIST_ID, "Some Artist", exclusions_svc.UNFOLLOWED)
    session.flush()

    import_catalog(session)

    assert imports_queued(session) == {DELETED_ID, KEPT_ID}
