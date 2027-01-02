# backend/services/credits.py
"""
Who an album and its tracks are by: what the app shows, and what goes in
the files' tags.

YouTube Music credits each track, and the album, to one or more artists,
kept as it gives them (Track.artists, Album.artists). An album belongs to
one of them all the same (Album.artist_id): its folder, its follow, and the
album artist of its files, as an album split between several would show up
several times in a media server.

  - a track's files list every artist it credits, one value each
  - the album artist is the album's artist; for an album without one in the
    library, whoever it credits ("Various Artists", or an artist YouTube
    Music has no page for)

An artist of the library goes by its name there, whatever a credit says:
YouTube Music's album pages can spell it differently ("Cg5" for "CG5"), and
a media server would make two artists of it.
"""
from __future__ import annotations
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from ..models import Album, Artist, Track
from ..ytm_service.normalizers import VARIOUS_ARTISTS
from . import artist_ids

Credit = Dict[str, Optional[str]]  # {"id", "name"}

# Ids looked up per query: SQLite limits a statement's parameters
_CHUNK = 500


class FileArtists(NamedTuple):
    """The artist tags of a track's file."""
    artists: List[str]
    album_artist: str


def is_various(album: Album) -> bool:
    """A compilation YouTube Music credits to "Various Artists", which is no artist of its own."""
    return album.artist_id is None and any(c.get("name") == VARIOUS_ARTISTS for c in album.artists or [])


def shown(session: Session, credits: Iterable[Optional[List[Credit]]]) -> List[List[Credit]]:
    """
    Each list of credits as the app shows it: main ids, the library's names,
    nobody twice, nobody without a name.
    """
    lists = [[c for c in credit or [] if c] for credit in credits]
    ids = sorted({c["id"] for credit in lists for c in credit if c.get("id")})
    main_ids: Dict[str, str] = {}
    names: Dict[str, str] = {}
    for start in range(0, len(ids), _CHUNK):
        main_ids.update(artist_ids.resolve_all(session, ids[start:start + _CHUNK]))
    wanted = sorted(set(main_ids.values()))
    for start in range(0, len(wanted), _CHUNK):
        names.update(session.execute(
            select(Artist.id, Artist.name).where(Artist.id.in_(wanted[start:start + _CHUNK]))
        ).all())

    out: List[List[Credit]] = []
    for credit in lists:
        kept: List[Credit] = []
        seen = set()
        for c in credit:
            artist_id = main_ids.get(c.get("id") or "")
            name = names.get(artist_id or "") or c.get("name")
            if not name or name.casefold() in seen or (artist_id and artist_id in seen):
                continue
            seen |= {name.casefold(), artist_id}
            kept.append({"id": artist_id, "name": name})
        out.append(kept)
    return out


def album_artists(session: Session, albums: List[Album]) -> Dict[str, List[Credit]]:
    """
    {album id: who it's by}, all of them: as credited, or just its artist
    while its credits haven't been read.
    """
    # Its own artist stands in when the credits don't name it: unread, or
    # listed on the page of an artist they leave out
    credits = shown(session, [
        *(album.artists for album in albums),
        *([{"id": album.artist_id, "name": None}] if album.artist_id else [] for album in albums),
    ])
    out = {}
    for album, credited, main in zip(albums, credits, credits[len(albums):]):
        named = {c["id"] for c in credited} | {c["name"] for c in credited}
        missing = [m for m in main if m["id"] not in named and m["name"] not in named]
        out[album.id] = missing + credited
    return out


def album_artist_name(session: Session, album: Album) -> Optional[str]:
    """The one name an album is filed under, None when nobody is credited."""
    if album.artist_id:
        artist = session.get(Artist, album.artist_id)
        if artist and artist.name:
            return artist.name
    credited = shown(session, [album.artists])[0]
    return credited[0]["name"] if credited else None


def file_artists(session: Session, album: Optional[Album], tracks: List[Track]) -> Dict[str, FileArtists]:
    """{track id: the artist tags of its file}. A track crediting nobody is by the album's artist."""
    album_artist = (album_artist_name(session, album) if album else None) or "Unknown"
    credits = shown(session, [track.artists for track in tracks])
    return {
        track.id: FileArtists([c["name"] for c in credited] or [album_artist], album_artist)
        for track, credited in zip(tracks, credits)
    }


def tags(wanted: FileArtists) -> Dict[str, Any]:
    """As embed.set_tags takes them."""
    return {"artists": wanted.artists, "album_artist": wanted.album_artist}


def albums_crediting(session: Session, artist_id: str) -> List[Album]:
    """The albums of the artist, and those with a track crediting it."""
    # The ids are quoted in the stored JSON
    guest = select(Track.album_id).where(cast(Track.artists, String).contains(f'"{artist_id}"', autoescape=True))
    return list(session.scalars(select(Album).where((Album.artist_id == artist_id) | Album.id.in_(guest))))
