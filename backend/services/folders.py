# backend/services/folders.py
"""
Where an artist's and an album's files go: MUSIC_DIR/<artist folder>/<album folder>.

Each folder is named after the artist or the album the first time a file is
written there, and keeps that name (Artist.folder, Album.folder). A name that
changes afterwards never splits the files across two folders: YouTube Music's
album page and artist page can spell the same artist differently ("CG5" and
"Cg5"), and the artist's sync replaces one with the other.

A name another artist (or another album of the same artist) already has gets
a number, "Name (2)", so two namesakes never share a folder: deleting one
would delete the other's files with it. Media servers read the names from
the tags and .nfo files, so the number only shows on disk. Names are compared
ignoring case, as on a Windows or macOS share.

An album without an artist in the library goes in a shared folder: "Various
Artists" for a compilation YouTube Music credits to that, "Unknown" otherwise.
"""
from __future__ import annotations
import logging
from pathlib import Path
from typing import Optional, Set, Union

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from .. import config
from ..downloader.core import fit_name, safe_name
from ..models import Album, Artist, Track
from ..ytm_service.normalizers import VARIOUS_ARTISTS
from . import credits as credits_svc
from . import playlists as playlists_svc
from .playlists import M3U_DIR_NAME

logger = logging.getLogger("services.folders")

# The folders of albums without an artist
NO_ARTIST = safe_name(None)
VARIOUS = safe_name(VARIOUS_ARTISTS)

# Folders in MUSIC_DIR that are no artist's
_SHARED = {M3U_DIR_NAME, NO_ARTIST, VARIOUS}


def _is_plain_name(folder: str) -> bool:
    """
    One folder inside its parent: not ".", "..", or a path. Names are made
    safe when they're picked, so a stored one that isn't comes from a row
    named before fit_name checked its cut, or edited by hand.
    """
    return folder not in ("", ".", "..") and "/" not in folder and "\0" not in folder


def _free_name(name: str, taken: Set[str]) -> str:
    """name, or "name (2)", "name (3)"...: the first not taken, ignoring case."""
    taken = {t.casefold() for t in taken}
    candidate, n = name, 1
    while candidate.casefold() in taken:
        n += 1
        suffix = f" ({n})"
        candidate = fit_name(name, len(suffix.encode())) + suffix
    return candidate


def _taken(session: Session, row: Union[Artist, Album]) -> Set[str]:
    """The folder names `row` can't have: those of its siblings, and for an artist the fixed ones."""
    if isinstance(row, Artist):
        siblings = select(Artist.folder).where(Artist.folder.is_not(None), Artist.id != row.id)
        reserved = _SHARED
    else:
        same_artist = Album.artist_id == row.artist_id if row.artist_id else Album.artist_id.is_(None)
        siblings = select(Album.folder).where(Album.folder.is_not(None), Album.id != row.id, same_artist)
        reserved = set()
    return set(session.execute(siblings).scalars()) | reserved


def _claim(session: Session, row: Union[Artist, Album], name: Optional[str]) -> str:
    """
    row.folder, named after `name` when it has none yet. Takes SQLite's write
    lock first, so no other writer names a folder between the check and the
    update: two workers writing an album's first files at once agree on its
    folder, and two namesakes never get the same one.
    """
    if not row.folder or not _is_plain_name(row.folder):
        model = type(row)
        session.flush()  # a row just created must be in the DB for the updates to find it
        # A write that changes nothing, for the lock
        session.execute(update(model).where(model.id == row.id).values(folder=model.folder))
        folder = session.execute(select(model.folder).where(model.id == row.id)).scalar_one()
        if folder is not None and not _is_plain_name(folder):
            logger.warning("%s %s had an unusable folder name %r: naming it again", model.__name__, row.id, folder)
            folder = None
        if folder is None:
            folder = _free_name(fit_name(safe_name(name)), _taken(session, row))
            session.execute(update(model).where(model.id == row.id).values(folder=folder))
        set_committed_value(row, "folder", folder)
    return row.folder


def artist_dir(session: Session, artist: Artist) -> Path:
    """
    The artist's folder, named now if nothing of it was written yet. Naming
    it takes SQLite's write lock: the caller commits soon after. Does not commit.
    """
    return config.MUSIC_DIR / _claim(session, artist, artist.name)


def _shared_dir(album: Album) -> Path:
    """
    The folder holding an album without an artist. A compilation filed
    before "Various Artists" had its own stays in "Unknown" until it's moved
    (file_compilation). The names of artist-less albums are unique across
    both (_taken), so a folder of that name there is this album's.
    """
    unknown = config.MUSIC_DIR / NO_ARTIST
    if not credits_svc.is_various(album) or (album.folder and (unknown / album.folder).is_dir()):
        return unknown
    return config.MUSIC_DIR / VARIOUS


def is_shared(folder: Path) -> bool:
    """Whether a folder of MUSIC_DIR holds more than one artist's files (an artist named like one got it before it was reserved)."""
    return folder.name.casefold() in {name.casefold() for name in _SHARED}


def album_dir(session: Session, album: Album) -> Path:
    """The album's folder, inside its artist's. Named like artist_dir. Does not commit."""
    if album.artist is not None:
        return artist_dir(session, album.artist) / _claim(session, album, album.title)
    folder = _claim(session, album, album.title)
    return _shared_dir(album) / folder


def restore_folder(session: Session, row: Union[Artist, Album], folder: str) -> None:
    """
    Give a row without a folder the one a backup had for it, so copied files
    and new ones stay together (numbered if another row here has that name).
    Takes the write lock like artist_dir. Does not commit.
    """
    if not row.folder:
        _claim(session, row, folder)


def move_album(session: Session, album: Album, artist: Artist) -> bool:
    """
    Hand an album to another artist (services/artist_ids.py), its folder
    moved into that artist's and the paths of its files with it. False when
    it can't be now: one of its tracks is downloading into the folder, or
    the move failed (logged); nothing changed then. Commits: a folder moved
    and its new paths saved are one step.
    """
    return _move_album(session, album, artist_dir(session, artist), artist)


def file_compilation(session: Session, album: Album) -> bool:
    """
    Move a "Various Artists" album still filed under "Unknown" to its own
    folder, as move_album does. False when it can't be now. Commits.
    """
    source = existing_album_dir(album)
    if not credits_svc.is_various(album) or source is None or source.parent.name != NO_ARTIST:
        return True
    if not _move_album(session, album, config.MUSIC_DIR / VARIOUS, None):
        return False
    logger.info("Album %s moved from %s to %s", album.id, source.parent.name, VARIOUS)
    try:
        source.parent.rmdir()
    except OSError:
        pass  # other albums in it
    playlists_svc.refresh_all(session)  # their M3U files list the old paths
    return True


def _move_album(session: Session, album: Album, destination: Path, artist: Optional[Artist]) -> bool:
    """move_album, into the folder `destination`; no artist: it still has none."""
    # The write lock, held from the check to the commit: a download starting
    # meanwhile waits to mark its track (_claim has it only for a new name)
    session.execute(update(Album).where(Album.id == album.id).values(folder=Album.folder))
    session.refresh(album)
    tracks = session.execute(
        select(Track.id, Track.status, Track.file_path, Track.lyrics_local).where(Track.album_id == album.id)
    ).all()
    if any(t.status == "downloading" for t in tracks):
        session.rollback()
        return False

    source = existing_album_dir(album)
    folder = album.folder
    if source is not None and source.parent != destination:
        taken = set(session.scalars(
            select(Album.folder).where(
                Album.artist_id == artist.id if artist else Album.artist_id.is_(None),
                Album.folder.is_not(None), Album.id != album.id,
            )
        ))
        if destination.is_dir():
            taken |= {p.name for p in destination.iterdir()}
        folder = _free_name(folder, taken)
        if source.is_dir():
            try:
                destination.mkdir(parents=True, exist_ok=True)
                source.rename(destination / folder)
            except OSError:
                logger.exception("Couldn't move %s into %s", source, destination)
                session.rollback()
                return False

    def moved(path: Optional[str]) -> Optional[str]:
        if not path or source is None or not Path(path).is_relative_to(source):
            return path
        return str(destination / folder / Path(path).relative_to(source))

    for t in tracks:
        session.execute(
            update(Track).where(Track.id == t.id)
            .values(file_path=moved(t.file_path), lyrics_local=moved(t.lyrics_local))
        )
    session.execute(
        update(Album).where(Album.id == album.id)
        .values(artist_id=artist.id if artist else None, folder=folder, image_local=moved(album.image_local))
    )
    session.commit()
    session.expire_all()
    return True


def existing_artist_dir(artist: Artist) -> Optional[Path]:
    """
    The artist's folder, or None when nothing of it was ever written (no
    folder named), or when its stored name isn't a plain one: deleting the
    artist removes this folder recursively, and "/data/.." is everything.
    """
    return config.MUSIC_DIR / artist.folder if artist.folder and _is_plain_name(artist.folder) else None


def existing_album_dir(album: Album) -> Optional[Path]:
    """The album's folder, or None when nothing of it was ever written (no folder named) or its name isn't a plain one."""
    if not album.folder or not _is_plain_name(album.folder):
        return None
    if album.artist is None:
        return _shared_dir(album) / album.folder
    artist_folder = existing_artist_dir(album.artist)
    return artist_folder / album.folder if artist_folder else None
