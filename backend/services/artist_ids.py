# backend/services/artist_ids.py
"""
One artist, one id.

YouTube Music can have two ids for an artist: the main one, which its songs,
albums and search results credit, and its official channel's, which some of
its music videos credit. Both open the same page, so following both (a
playlist in artists mode does, when its songs credit one and its videos the
other) made two artists of one, the second without any album.

Each artist page read teaches its other ids (learn), kept in ArtistAlias.
Ids coming in from YouTube Music or a request are turned into the main one
(resolve): playlists, charts, follows, likes, albums. One already in the
library under another id is merged into the main one at its next sync
(merge, from tasks.sync_artist).
"""
from __future__ import annotations
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..jobs.priorities import Origin
from ..models import (
    Album, Artist, ArtistAlias, ArtistLike, ChartSighting, DismissedRecommendation, Exclusion, PlaylistEntry,
    RelatedArtist,
)

logger = logging.getLogger("services.artist_ids")


def resolve_all(session: Session, artist_ids: Iterable[str]) -> Dict[str, str]:
    """
    {id: the artist's main id} for each, itself when it's the main one or
    nothing is known of it. An artist still in the library under another id
    keeps it until it's merged.
    """
    ids = set(artist_ids)
    known = dict(session.execute(
        select(ArtistAlias.id, ArtistAlias.artist_id).where(
            ArtistAlias.id.in_(ids), ArtistAlias.id.not_in(select(Artist.id)),
        )
    ).all()) if ids else {}
    return {artist_id: known.get(artist_id, artist_id) for artist_id in ids}


def resolve(session: Session, artist_id: Optional[str]) -> Optional[str]:
    """The artist's main id (resolve_all, for one)."""
    return resolve_all(session, {artist_id})[artist_id] if artist_id else artist_id


def learn(session: Session, artist_data: Dict[str, Any], *, origin: Origin) -> None:
    """
    Keep the ids an artist page gives (adapter.get_artist's "main_id" and
    "other_ids"). What was stored under another id moves to the main one; an
    artist of the library under it is left to its own sync, queued here,
    whose page has the last word. Does not commit.
    """
    from . import exclusions as exclusions_svc
    from . import subscriptions as subs_svc

    asked_id, main_id = artist_data["id"], artist_data["main_id"]
    if asked_id == main_id:
        session.execute(delete(ArtistAlias).where(ArtistAlias.id == main_id))
    for other_id in artist_data["other_ids"]:
        alias = session.get(ArtistAlias, other_id)
        if alias is None:
            # Two workers can read pages of one artist at once
            session.execute(
                sqlite_insert(ArtistAlias).values(id=other_id, artist_id=main_id).on_conflict_do_nothing()
            )
            logger.info("Artist %s is another id of %s (%s)", other_id, main_id, artist_data["name"])
        elif other_id == asked_id:
            alias.artist_id = main_id  # its own page knows best
        elif alias.artist_id != main_id:
            continue
        if session.get(Artist, other_id) is None:
            # Again when a copy not merged yet was deleted from the library
            if alias is None or exclusions_svc.get(session, exclusions_svc.ARTIST, other_id) is not None:
                _repoint(session, other_id, main_id)
        elif other_id != asked_id and subs_svc.get_artist_subscription(session, other_id) is not None:
            subs_svc.queue_artist_sync(session, other_id, origin=origin)
    session.flush()


def _repoint(session: Session, old_id: str, new_id: str) -> None:
    """
    What refers to the artist under its other id (besides its own row, its
    albums and likes: merge) refers to the main one. Does not commit.
    """
    from . import exclusions as exclusions_svc
    from . import subscriptions as subs_svc

    session.flush()
    session.execute(update(PlaylistEntry).where(PlaylistEntry.artist_id == old_id).values(artist_id=new_id))
    # One row per artist and chart, user or artist: a main one already there stays
    for column in (ChartSighting.artist_id, DismissedRecommendation.artist_id, RelatedArtist.related_id):
        session.execute(
            update(column.class_).where(column == old_id).values({column.key: new_id}).prefix_with("OR IGNORE")
        )
        session.execute(delete(column.class_).where(column == old_id))

    # Kept out of the library under the other id: the artist is, unless it's
    # in the library (one of two copies deleted, the other kept)
    if subs_svc.get_artist_subscription(session, new_id) is not None:
        exclusions_svc.lift_artist(session, old_id)
    else:
        session.execute(
            update(Exclusion).where(Exclusion.kind == exclusions_svc.ARTIST, Exclusion.item_id == old_id)
            .values(item_id=new_id).prefix_with("OR IGNORE")
        )
        exclusions_svc.lift(session, exclusions_svc.ARTIST, old_id)
    session.execute(update(Exclusion).where(Exclusion.artist_id == old_id).values(artist_id=new_id))
    session.flush()
    session.expire_all()


def merge(session: Session, old_id: str, main_id: str, name: Optional[str], *, origin: Origin) -> bool:
    """
    Move an artist of the library to its main id, or into the artist already
    there under it: its albums and their files, its follow, everyone's like
    of it, what refers to it. The main one is then synced. Its folder stays
    the same unless both have one: the albums then move into the main one's.

    An excluded main artist (unfollowed, deleted) comes back only if the
    other id was followed on purpose or kept (liked, or synced before), not
    when a playlist just brought it in.

    Commits, album by album. False when some albums can't move yet
    (folders.move_album): the rest is left for the next try.
    """
    from . import exclusions as exclusions_svc
    from . import folders
    from . import playlists as playlists_svc
    from . import subscriptions as subs_svc

    old = session.get(Artist, old_id)
    follow = subs_svc.get_artist_subscription(session, old_id)
    if old is None or follow is None:
        return True
    albums = list(session.scalars(select(Album).where(Album.artist_id == old_id)))
    exclusion = exclusions_svc.get(session, exclusions_svc.ARTIST, main_id)
    kept = follow.last_synced_at is not None or session.scalar(
        select(ArtistLike.user_id).where(ArtistLike.artist_id == old_id).limit(1)
    ) is not None
    full = follow.mode == "full" and (exclusion is None or kept)
    main = session.get(Artist, main_id)

    if full or albums or exclusion is None:
        if main is None:
            main = Artist(id=main_id, name=name or old.name)
            session.add(main)
        if main.folder is None:
            # Its files stay where they are
            for field in (
                "folder", "image_local", "banner_local", "description", "genres", "musicbrainz_id", "deezer_id",
                "genres_checked_at",
            ):
                if getattr(main, field) is None:
                    setattr(main, field, getattr(old, field))
        session.commit()

        moved = [folders.move_album(session, album, main) for album in albums]
        if not all(moved):
            logger.info("Artist %s: %s albums can't move to %s yet", old_id, moved.count(False), main_id)
            return False

        subscription = subs_svc.get_artist_subscription(session, main_id)
        if full:
            exclusions_svc.lift_artist(session, main_id)
            if subscription is None or subscription.mode != "full":
                subs_svc.subscribe_to_artist(session, main_id, mode="full").chart_followed = follow.chart_followed
            elif not follow.chart_followed:
                subscription.chart_followed = False
        else:
            if subscription is None:
                subs_svc.subscribe_to_artist(session, main_id, mode="light")
            if albums and exclusion is not None and exclusion.reason == exclusions_svc.DELETED:
                # Like an album downloaded by hand: in the library, not followed
                exclusion.reason = exclusions_svc.UNFOLLOWED
        session.flush()
        session.execute(
            update(ArtistLike).where(ArtistLike.artist_id == old_id).values(artist_id=main_id).prefix_with("OR IGNORE")
        )
        subs_svc.queue_artist_sync(session, main_id, origin=origin)

    old_dir = folders.existing_artist_dir(old)
    pictures = [old.image_local, old.banner_local]
    _repoint(session, old_id, main_id)
    # Not through the ORM: its cascade would take the albums the old row
    # still holds in the session along with it
    session.expunge_all()
    # Unless an import running meanwhile just gave it another album
    gone = session.execute(
        delete(Artist).where(Artist.id == old_id, ~select(Album.id).where(Album.artist_id == old_id).exists())
    ).rowcount
    session.commit()
    if not gone:
        return False
    logger.info("Artist %s (%s) is now %s: merged, %s albums moved", old_id, name, main_id, len(albums))

    main = session.get(Artist, main_id)
    if old_dir is not None and (main is None or main.folder != old_dir.name):
        for path in (*(Path(p) for p in pictures if p), old_dir / "artist.nfo"):
            if path.is_relative_to(old_dir):
                path.unlink(missing_ok=True)
        try:
            old_dir.rmdir()
        except OSError:
            pass  # not empty (files someone else put there) or already gone
        if albums:
            playlists_svc.refresh_all(session)
            session.commit()
    return True
