"""
Every artist of a track and album is kept, shown, and listed in the files'
tags, and compilations are filed under "Various Artists"
(services/credits.py).
"""
from __future__ import annotations

import struct

import pytest
from mutagen.oggopus import OggOpus
from sqlalchemy import delete

from backend import config
from backend.db import SessionLocal
from backend.downloader import embed
from backend.jobs import tasks
from backend.jobs.jobqueue import pending_jobs
from backend.models import Album, Artist, Job, Track
from backend.services import albums as albums_svc
from backend.services import credits as credits_svc
from backend.services import folders as folders_svc
from backend.ytm_service import adapter
from backend.ytm_service import normalizers as N

SNOOP = {"id": "UCcredits-snoop", "name": "Snoop Dogg"}
ADO = {"id": "UCcredits-ado", "name": "Ado"}
NOBODYS = {"id": None, "name": "No Page"}
VARIOUS = {"id": None, "name": "Various Artists"}


def ogg_page(data: bytes, sequence: int, flags: int, granule: int) -> bytes:
    """One Ogg page holding one packet, with its checksum."""
    lacing = bytes([255] * (len(data) // 255) + [len(data) % 255])
    page = struct.pack("<4sBBqIII", b"OggS", 0, flags, granule, 1, sequence, 0) + bytes([len(lacing)]) + lacing + data
    crc = 0
    for byte in page:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return page[:22] + struct.pack("<I", crc) + page[26:]


def opus_file(path, artist: str = "Unknown"):
    """The smallest Opus file, tagged with one artist as files used to be."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 2, 0, 48000, 0, 0)
    comments = b"OpusTags" + struct.pack("<I", 4) + b"test" + struct.pack("<I", 0)
    path.write_bytes(ogg_page(head, 0, 2, 0) + ogg_page(comments, 1, 0, 0) + ogg_page(b"\xf8\xff\xfe", 2, 4, 960))
    embed.embed_tags(path, title="Song", album="Album", artists=[artist], album_artist=artist)
    return path


def artists_of(path):
    tags = OggOpus(path)
    return tags["ARTIST"], tags["ALBUMARTIST"]


@pytest.fixture
def session(client):
    """Rows and jobs committed here are deleted afterwards."""
    with SessionLocal() as db:
        db.execute(delete(Job))
        db.commit()
        yield db
        db.rollback()
        db.expunge_all()
        db.execute(delete(Track).where(Track.id.like("credits%")))
        db.execute(delete(Album).where(Album.id.like("MPREb_credits%")))
        db.execute(delete(Artist).where(Artist.id.like("UCcredits-%")))
        db.execute(delete(Job))
        db.commit()


def add_album(session, key, *, artist=None, artists=None, tracks=(), folder=None):
    album = Album(id=f"MPREb_credits{key}", title=key, folder=folder, mode="download", artist_id=artist and artist["id"])
    if artists:
        album.artists = artists
    if artist and session.get(Artist, artist["id"]) is None:
        session.add(Artist(**artist, folder=artist["name"]))
        session.flush()
    session.add(album)
    for n, (credited, path) in enumerate(tracks, 1):
        session.add(Track(
            id=f"credits{key[:3]}{n}", title=f"Song {n}", track_number=n, artists=credited, album_id=album.id,
            status="done" if path else "available", file_path=str(path) if path else None,
        ))
    session.commit()
    return album


def page(album, artists, tracks):
    """An album as adapter.get_album gives it."""
    return {
        "id": album.id, "title": album.title, "artists": artists, "year": None, "type": "Album",
        "playlistId": None, "thumbnails": [], "cover": None,
        "tracks": [
            {"id": t.id, "title": t.title, "artists": credited, "track_number": t.track_number, "duration_seconds": 1}
            for t, credited in tracks
        ],
    }


def test_various_artists_has_one_name_in_every_language():
    assert N.normalize_artist_entry({"name": "群星", "id": None}) == VARIOUS
    assert N.normalize_artist_entry("various artists") == VARIOUS
    # An artist with a page is its own, whatever its name
    assert N.normalize_artist_entry({"name": "群星", "id": "UCx"}) == {"id": "UCx", "name": "群星"}


def test_search_keeps_every_artist_of_an_album():
    item = {"resultType": "album", "browseId": "b", "title": "t", "artists": [SNOOP, ADO]}
    found = N.normalize_search_item(item, {"album"})
    assert found["artists"] == [SNOOP, ADO]
    assert (found["artist"], found["artist_id"]) == (SNOOP["name"], SNOOP["id"])


def test_files_list_every_artist_under_one_album_artist(session):
    album = add_album(session, "Duo", artist=SNOOP, tracks=[
        ([{**SNOOP, "name": "SNOOP dogg"}, ADO], None), ([], None), ([ADO, ADO, {"id": None, "name": None}], None),
    ])
    tracks = sorted(album.tracks, key=lambda t: t.track_number)
    wanted = credits_svc.file_artists(session, album, tracks)
    assert [wanted[t.id] for t in tracks] == [
        (["Snoop Dogg", "Ado"], "Snoop Dogg"),  # the library's spelling
        (["Snoop Dogg"], "Snoop Dogg"),         # crediting nobody
        (["Ado"], "Snoop Dogg"),
    ]


def test_an_album_shows_its_own_artist_even_uncredited(session):
    unread = add_album(session, "Unread", artist=SNOOP)
    other = add_album(session, "Other", artist=SNOOP, artists=[ADO])
    both = add_album(session, "Both", artist=SNOOP, artists=[ADO, SNOOP])
    nobody = add_album(session, "Nobody")
    shown = credits_svc.album_artists(session, [unread, other, both, nobody])
    assert shown == {unread.id: [SNOOP], other.id: [SNOOP, ADO], both.id: [ADO, SNOOP], nobody.id: []}


def test_an_import_writes_changed_credits_to_the_files(session, monkeypatch, tmp_path):
    file = opus_file(tmp_path / "a.opus", "Snoop Dogg")
    album = add_album(session, "Import", artist=SNOOP, tracks=[([SNOOP], file)])
    data = page(album, [SNOOP, ADO], [(album.tracks[0], [SNOOP, ADO])])

    result = albums_svc.fetch_and_upsert_album(session, album.id, album_data=data)
    assert result["retag"] == [(str(file), {"artists": ["Snoop Dogg", "Ado"], "album_artist": "Snoop Dogg"})]
    assert album.artists == [SNOOP, ADO]
    session.commit()
    embed.set_tags(*result["retag"][0][:1], **result["retag"][0][1])
    assert artists_of(file) == (["Snoop Dogg", "Ado"], ["Snoop Dogg"])
    # Read again with nothing new: nothing to write
    assert albums_svc.fetch_and_upsert_album(session, album.id, album_data=data)["retag"] == []


def test_a_rename_keeps_the_other_artists(session, tmp_path):
    """And reaches the albums the artist is a guest on."""
    own, guest = opus_file(tmp_path / "own.opus"), opus_file(tmp_path / "guest.opus")
    add_album(session, "Own", artist=ADO, tracks=[([ADO, SNOOP], own)])
    add_album(session, "Guest", artist=SNOOP, tracks=[([SNOOP, ADO], guest)])
    artist = session.get(Artist, ADO["id"])
    artist.name = "ADO!"
    session.commit()

    tasks._follow_artist_rename(session, artist, "Ado")

    assert artists_of(own) == (["ADO!", "Snoop Dogg"], ["ADO!"])
    assert artists_of(guest) == (["Snoop Dogg", "ADO!"], ["Snoop Dogg"])


def test_existing_files_are_tagged_once(session, tmp_path):
    duo, solo = opus_file(tmp_path / "duo.opus", "Snoop Dogg"), opus_file(tmp_path / "solo.opus", "Snoop Dogg")
    add_album(session, "Old", artist=SNOOP, tracks=[([SNOOP, ADO], duo), ([SNOOP], solo)])
    before = solo.read_bytes()

    assert tasks.tag_artists(session, origin="bulk")["files_retagged"] == 1
    assert artists_of(duo) == (["Snoop Dogg", "Ado"], ["Snoop Dogg"])
    assert solo.read_bytes() == before
    assert tasks.tag_artists(session, origin="bulk")["files_retagged"] == 0


def test_a_compilation_filed_under_unknown_moves(session, monkeypatch):
    """Files, lyrics and cover, without touching its neighbour or downloading anything."""
    unknown = config.MUSIC_DIR / folders_svc.NO_ARTIST
    song = opus_file(unknown / "Mix" / "01 - Song 1.opus")
    lyrics = song.with_suffix(".lrc")
    lyrics.write_text("[00:00.00]la")
    neighbour = opus_file(unknown / "Alone" / "01 - Song 1.opus")
    mix = add_album(session, "Mix", tracks=[([SNOOP, ADO], song)], folder="Mix")
    add_album(session, "Alone", tracks=[([NOBODYS], neighbour)], folder="Alone")
    mix.tracks[0].lyrics_local = str(lyrics)
    session.commit()
    monkeypatch.setattr(albums_svc, "ensure_album_cover", lambda *a: False)

    # Its credits were never kept: read by an import
    assert tasks.tag_artists(session, origin="bulk")["imports_queued"] == 2
    pages = {
        a.id: page(a, credited, [(a.tracks[0], a.tracks[0].artists)])
        for a, credited in ((session.get(Album, "MPREb_creditsMix"), [VARIOUS]), (session.get(Album, "MPREb_creditsAlone"), [NOBODYS]))
    }
    monkeypatch.setattr(adapter, "get_album", lambda browse_id: pages[browse_id])
    for album_id in pages:
        assert tasks.import_album(session, album_id, origin="bulk")["ok"]

    moved = config.MUSIC_DIR / "Various Artists" / "Mix" / "01 - Song 1.opus"
    assert artists_of(moved) == (["Snoop Dogg", "Ado"], ["Various Artists"])
    assert moved.with_suffix(".lrc").is_file() and not song.parent.exists()
    assert "<artist>Various Artists</artist>" in (moved.parent / "album.nfo").read_text()
    session.expire_all()
    track = session.get(Track, "creditsMix1")
    assert (track.file_path, track.lyrics_local) == (str(moved), str(moved.with_suffix(".lrc")))
    assert folders_svc.existing_album_dir(session.get(Album, "MPREb_creditsMix")) == moved.parent
    # An artist YouTube Music has no page for: named in its files, left in place
    assert artists_of(neighbour) == (["No Page"], ["No Page"])
    assert pending_jobs(session, "download_track") == []


def test_a_compilation_being_downloaded_moves_later(session):
    song = opus_file(config.MUSIC_DIR / folders_svc.NO_ARTIST / "Busy" / "01 - Song 1.opus")
    album = add_album(session, "Busy", artists=[VARIOUS], tracks=[([ADO], song), ([ADO], None)], folder="Busy")
    session.get(Track, "creditsBus2").status = "downloading"
    session.commit()

    assert folders_svc.file_compilation(session, album) is False
    assert song.is_file()
    # The running download and the album still agree on the folder
    assert folders_svc.album_dir(session, album) == song.parent


def test_new_compilations_go_to_their_own_folder(session):
    album = add_album(session, "Fresh", artists=[VARIOUS])
    assert folders_svc.album_dir(session, album) == config.MUSIC_DIR / "Various Artists" / "Fresh"
    # An artist of that name doesn't get it: deleting one removes its folder
    namesake = Artist(id="UCcredits-va", name="Various Artists")
    session.add(namesake)
    session.flush()
    assert folders_svc.artist_dir(session, namesake).name == "Various Artists (2)"


def test_the_album_page_and_the_library_list_every_artist(session, client, auth_headers):
    album = add_album(session, "Page", artist=SNOOP, artists=[SNOOP, ADO], tracks=[([SNOOP, ADO], None)])
    mix = add_album(session, "Hits", artists=[VARIOUS], tracks=[([ADO], None)])
    headers = auth_headers("visitor")

    shown = client.get(f"/api/albums/{album.id}", headers=headers).json()
    assert shown["album"]["artists"] == [SNOOP, ADO]
    assert shown["tracks"][0]["artists"] == [SNOOP, ADO]
    listed = {a["id"]: a for a in client.get("/api/library/albums", headers=headers).json()["albums"]}
    assert listed[album.id]["artists"] == [SNOOP, ADO]
    assert listed[mix.id]["artists"] == [VARIOUS] and listed[mix.id]["artist"] is None
