"""
An artist YouTube Music has under two ids (services/artist_ids.py): its main
one, which songs credit, and its official channel's, which some of its music
videos credit. The library has it once, whichever id brought it in, and two
copies made before are merged with their files.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend import config
from backend.db import SessionLocal
from backend.jobs import tasks
from backend.jobs.jobqueue import pending_jobs
from backend.jobs.priorities import Origin
from backend.models import Album, Artist, ArtistAlias, ArtistLike, Exclusion, Track, User
from backend.services import artist_ids
from backend.services import exclusions as exclusions_svc
from backend.services import folders as folders_svc
from backend.services import playlists as playlists_svc
from backend.services import subscriptions as subs_svc
from backend.ytm_service import adapter
from backend.ytm_service.client import _main_id


@pytest.fixture
def ids(client, monkeypatch):
    """One artist's two ids, each opening its page, on a YouTube Music that knows nothing else."""
    tag = uuid.uuid4().hex[:8]
    ids = SimpleNamespace(main=f"UCmain{tag}", other=f"UCother{tag}", name=f"Derivakat {tag}")
    ids.page = {"name": ids.name, "main_id": ids.main, "channel_id": ids.other}
    ids.pages = {ids.main: ids.page, ids.other: ids.page}

    def call(method, *args, **kwargs):
        assert method == "get_artist", method
        return dict(ids.pages[kwargs["channelId"]])

    monkeypatch.setattr(adapter, "call", call)
    return ids


def _add(artist_id, name, mode="full", albums=(), folder=None, synced=False):
    """An artist of the library, each album with one downloaded track on disk when it has a folder."""
    with SessionLocal() as session:
        session.add(Artist(id=artist_id, name=name, folder=folder))
        session.flush()
        subscription = subs_svc.subscribe_to_artist(session, artist_id, mode=mode)
        if synced:
            subscription.last_synced_at = tasks.now_utc()
        for title in albums:
            album_id = f"{artist_id}-{title}"
            session.add(Album(id=album_id, title=title, artist_id=artist_id, mode="download", folder=title))
            directory = config.MUSIC_DIR / folder / title
            directory.mkdir(parents=True)
            for file in ("01 - Song.opus", "01 - Song.lrc", "cover.jpg"):
                (directory / file).write_text(f"{album_id} {file}")
            session.flush()
            session.get(Album, album_id).image_local = str(directory / "cover.jpg")
            session.add(Track(
                id=f"{album_id}-1", title="Song", album_id=album_id, status="done",
                file_path=str(directory / "01 - Song.opus"), lyrics_local=str(directory / "01 - Song.lrc"),
            ))
        session.commit()


def _sync(artist_id):
    with SessionLocal() as session:
        return tasks.sync_artist(session, artist_id, origin="bulk")


def _mode(artist_id):
    with SessionLocal() as session:
        subscription = subs_svc.get_artist_subscription(session, artist_id)
        return subscription and subscription.mode


def test_the_other_id_opens_and_follows_the_main_one(client, auth_headers, ids):
    headers = auth_headers("member")
    page = client.get(f"/api/artists/{ids.other}", headers=headers).json()
    assert page["artist"]["id"] == ids.main

    followed = client.post(f"/api/artists/{ids.other}/follow", headers=headers, json={"name": ids.name}).json()
    assert followed["artist_id"] == ids.main
    assert (_mode(ids.main), _mode(ids.other)) == ("full", None)
    assert client.get(f"/api/artists/{ids.other}", headers=headers).json()["liked"] is True
    assert client.delete(f"/api/artists/{ids.other}/like", headers=headers).status_code == 200
    assert client.get(f"/api/artists/{ids.main}", headers=headers).json()["liked"] is False


def test_followed_under_the_other_id_it_moves_to_the_main_one(ids):
    _add(ids.other, ids.name, albums=["One"], folder=ids.name)
    assert _sync(ids.other)["ok"] is True
    with SessionLocal() as session:
        assert session.get(Artist, ids.other) is None
        assert session.get(Artist, ids.main).folder == ids.name
        assert session.get(Album, f"{ids.other}-One").artist_id == ids.main
        track = session.get(Track, f"{ids.other}-One-1")
        # Nothing to move: the artist keeps its folder
        assert track.file_path == str(config.MUSIC_DIR / ids.name / "One" / "01 - Song.opus")
        assert Path(track.file_path).is_file()
        assert pending_jobs(session, "sync_artist", artist_id=ids.main)
    assert _mode(ids.main) == "full"


def test_two_copies_are_merged_with_their_files(client, auth_headers, ids):
    auth_headers("member")
    duplicate = f"{ids.name} (2)"
    _add(ids.main, ids.name, albums=["One", "Same"], folder=ids.name, synced=True)
    _add(ids.other, ids.name, albums=["Two", "Same"], folder=duplicate, synced=True)
    (config.MUSIC_DIR / duplicate / "artist.nfo").write_text("nfo")
    with SessionLocal() as session:
        user_id = session.scalar(select(User.id).limit(1))
        session.add(ArtistLike(user_id=user_id, artist_id=ids.other))
        session.commit()

    assert _sync(ids.other)["ok"] is True
    with SessionLocal() as session:
        assert session.get(Artist, ids.other) is None
        assert session.get(ArtistLike, (user_id, ids.main)) is not None
        albums = {a.id: a for a in session.scalars(select(Album).where(Album.artist_id == ids.main))}
        assert len(albums) == 4
        assert albums[f"{ids.main}-Same"].folder == "Same"
        assert albums[f"{ids.other}-Same"].folder == "Same (2)"  # two albums, never one folder
        for album in albums.values():
            directory = config.MUSIC_DIR / ids.name / album.folder
            track = session.get(Track, f"{album.id}-1")
            assert (track.file_path, track.lyrics_local, album.image_local) == (
                str(directory / "01 - Song.opus"), str(directory / "01 - Song.lrc"), str(directory / "cover.jpg"),
            )
            assert Path(track.file_path).read_text() == f"{album.id} 01 - Song.opus"
    assert not (config.MUSIC_DIR / duplicate).exists()


def test_files_someone_else_put_there_stay(ids):
    duplicate = f"{ids.name} (2)"
    _add(ids.main, ids.name, albums=["One"], folder=ids.name)
    _add(ids.other, ids.name, albums=["Two"], folder=duplicate)
    theirs = config.MUSIC_DIR / duplicate / "notes.txt"
    theirs.write_text("mine")
    assert _sync(ids.other)["ok"] is True
    assert theirs.read_text() == "mine"


def test_an_album_being_downloaded_waits(ids):
    _add(ids.main, ids.name, albums=["One"], folder=ids.name)
    _add(ids.other, ids.name, albums=["Two"], folder=f"{ids.name} (2)")
    with SessionLocal() as session:
        session.get(Track, f"{ids.other}-Two-1").status = "downloading"
        session.commit()
    result = _sync(ids.other)
    assert result["ok"] is False and result["refund_attempt"] is True
    with SessionLocal() as session:
        assert session.get(Album, f"{ids.other}-Two").artist_id == ids.other
        session.get(Track, f"{ids.other}-Two-1").status = "done"
        session.commit()
    assert (config.MUSIC_DIR / f"{ids.name} (2)" / "Two" / "01 - Song.opus").is_file()
    assert _sync(ids.other)["ok"] is True
    assert (config.MUSIC_DIR / ids.name / "Two" / "01 - Song.opus").is_file()


@pytest.mark.parametrize("kept", [False, True])
def test_an_unfollowed_artist_only_comes_back_on_purpose(ids, kept):
    """Just brought in by a playlist under its other id: no. A copy that was being kept: yes."""
    with SessionLocal() as session:
        exclusions_svc.exclude_artist(session, ids.main, ids.name, exclusions_svc.DELETED)
        session.commit()
    _add(ids.other, ids.name, synced=kept)
    assert _sync(ids.other)["ok"] is True
    assert (_mode(ids.main), _mode(ids.other)) == ("full" if kept else None, None)
    with SessionLocal() as session:
        assert (exclusions_svc.get(session, exclusions_svc.ARTIST, ids.main) is None) is kept
        # Known from now on: not followed under the other id either
        assert subs_svc.follow_artist(session, ids.other, ids.name, origin=Origin.BULK) is False


def test_a_deleted_copy_doesnt_keep_the_artist_out(ids):
    _add(ids.main, ids.name)
    with SessionLocal() as session:
        exclusions_svc.exclude_artist(session, ids.other, ids.name, exclusions_svc.DELETED)
        session.commit()
    assert _sync(ids.main)["ok"] is True
    with SessionLocal() as session:
        assert session.scalar(select(Exclusion).where(Exclusion.item_id.in_([ids.main, ids.other]))) is None
    assert _mode(ids.main) == "full"


def test_the_main_ones_sync_has_the_other_merged(ids):
    _add(ids.main, ids.name)
    _add(ids.other, ids.name)
    assert _sync(ids.main)["ok"] is True
    with SessionLocal() as session:
        assert pending_jobs(session, "sync_artist", artist_id=ids.other)


def test_a_main_id_its_own_page_doesnt_confirm_is_not_taken(ids):
    """Another artist's page: a different channel."""
    ids.pages[ids.main] = {**ids.page, "channel_id": "UCsomeoneelse"}
    _add(ids.main, ids.name)
    _add(ids.other, ids.name)
    assert _sync(ids.other)["ok"] is True
    with SessionLocal() as session:
        assert session.get(ArtistAlias, ids.other) is None
    assert (_mode(ids.main), _mode(ids.other)) == ("full", "full")


def test_a_playlist_crediting_both_ids_credits_one(ids, monkeypatch):
    with SessionLocal() as session:
        artist_ids.learn(session, adapter.get_artist(ids.main), origin=Origin.USER)
        session.commit()
    tracks = [
        {"id": f"video{n}", "title": "Song", "artists": [{"id": artist_id, "name": ids.name}], "album": None}
        for n, artist_id in enumerate([ids.main, ids.other])
    ]
    monkeypatch.setattr(adapter, "get_playlist", lambda playlist_id: {"tracks": tracks})
    with SessionLocal() as session:
        data = playlists_svc.fetch_playlist(session, "PLtest")
    assert {a["id"] for t in data["tracks"] for a in t["artists"]} == {ids.main}
    assert {v["artist_id"] for v in data["videos_to_look_up"]} == {ids.main}


def _song(name, artist_id):
    run = {"text": name, "navigationEndpoint": {"browseEndpoint": {"browseId": artist_id}}}
    column = {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [run]}}}
    return {"musicResponsiveListItemRenderer": {"flexColumns": [column]}}


def test_the_main_id_is_read_from_the_page():
    songs = [{"musicShelfRenderer": {"contents": [_song("Ren", "UCmain"), _song("Ren", "UCmain"), _song("Chinchilla", "UCx")]}}]
    assert _main_id("Ren", songs, {}) == "UCmain"
    assert _main_id("Ren", songs, {"singles": {"browseId": "MPADUClist"}}) == "UClist"
    assert _main_id("Ren", songs, {"albums": {"browseId": "MPADUCa"}, "singles": {"browseId": "MPADUCb"}}) is None
    assert _main_id("Ren", [], {}) is None


def test_albums_keep_their_folder_name_when_free(ids):
    _add(ids.main, ids.name, albums=["One"], folder=ids.name)
    _add(ids.other, ids.name, albums=["Two"], folder=f"{ids.name} (2)")
    with SessionLocal() as session:
        moved = folders_svc.move_album(session, session.get(Album, f"{ids.other}-Two"), session.get(Artist, ids.main))
        assert moved is True
        assert session.get(Album, f"{ids.other}-Two").folder == "Two"
