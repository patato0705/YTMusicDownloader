# backend/services/export.py
"""
Export / import of library manifests and admin backups.

Export builds a plain dict matching schemas.export.ExportDocument. Import
replays the document through the existing service functions (subscribe,
enqueue jobs, upsert rows, set settings) so it works the same regardless of
the database backend. A dry run walks the exact same code and rolls back
instead of committing, which is what keeps the preview honest.
"""
from __future__ import annotations
import logging
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config
from .. import settings as settings_module
from ..models import (
    Artist, Album, Track, ArtistSubscription, User, Setting,
    ArtistLike, ChartSighting, DismissedRecommendation, Playlist, PlaylistEntry,
)
from ..schemas.export import (
    FORMAT_VERSION,
    CreatedUser,
    ExportDocument,
    ExportedUser,
    ImportResult,
    ImportWarning,
    LibraryImportResult,
    CatalogImportResult,
    UsersImportResult,
    SettingsImportResult,
)
from ..time_utils import now_utc
# Everything a restore queues is BULK (see jobs/priorities.py): a whole
# library's worth of work, which shouldn't hold up what users ask for while
# it runs. Users and settings are written directly, never queued.
from ..jobs.jobqueue import enqueue_job, pending_jobs
from ..jobs.priorities import Origin
from . import exclusions as exclusions_svc
from . import subscriptions as subs_svc
from . import artists as artists_svc
from . import folders as folders_svc
from . import albums as albums_svc
from . import tracks as tracks_svc
from . import charts as charts_svc
from . import auth as auth_svc
from . import playlists as playlists_svc
from . import recommendations as recommendations_svc

logger = logging.getLogger("services.export")


# ============================================================================
# PATH HELPERS
# ============================================================================

def _music_root() -> Path:
    return Path(str(config.MUSIC_DIR)).resolve()


def relativize_path(value: Optional[str]) -> Optional[str]:
    """
    Turn an absolute path stored in the DB into a path relative to the music
    directory (posix separators). Anything outside the music directory is
    dropped: it can't be carried over to another instance anyway.
    """
    if not value:
        return None
    try:
        rel = Path(value).resolve().relative_to(_music_root())
    except (ValueError, OSError):
        return None
    return PurePosixPath(rel).as_posix()


def resolve_music_path(value: Optional[str]) -> Optional[Path]:
    """
    Turn a relative path from a document back into an absolute path under the
    music directory. Rejects absolute paths and anything escaping the root.
    Returns None when the value is unusable.
    """
    if not value:
        return None
    rel = PurePosixPath(value)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    root = _music_root()
    try:
        full = (root / Path(*rel.parts)).resolve()
        full.relative_to(root)
    except (ValueError, OSError):
        return None
    return full


# ============================================================================
# EXPORT
# ============================================================================

def _document_shell() -> Dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "app_version": config.APP_VERSION,
        "exported_at": now_utc().isoformat(),
    }


def build_library_section(session: Session) -> Dict[str, Any]:
    """
    What this instance follows: artists, explicitly downloaded albums, charts
    and playlists, and what it keeps out (exclusions). Nothing personal:
    likes and dismissed recommendations go with the users (build_users_section).
    """
    artists = session.execute(
        select(Artist, ArtistSubscription)
        .join(ArtistSubscription, ArtistSubscription.artist_id == Artist.id)
        .where(ArtistSubscription.enabled == True)  # noqa: E712
        .order_by(Artist.name)
    ).all()

    # Albums of a full-mode artist are implied: sync_artist re-imports every
    # one of them. Only list albums downloaded on their own.
    full_artist_ids = {artist.id for artist, sub in artists if sub.mode == "full"}
    albums = [
        (album, artist)
        for album, artist in session.execute(
            select(Album, Artist)
            .outerjoin(Artist, Artist.id == Album.artist_id)
            .where(Album.mode == "download")
            .order_by(Album.title)
        ).all()
        if album.artist_id not in full_artist_ids
    ]

    charts = charts_svc.list_chart_subscriptions(session, include_disabled=True)
    playlists = session.execute(select(Playlist).order_by(Playlist.title)).scalars().all()

    return {
        "artists": [
            {"id": artist.id, "name": artist.name, "mode": sub.mode, "chart_followed": bool(sub.chart_followed)}
            for artist, sub in artists
        ],
        "albums": [
            {
                "id": album.id,
                "title": album.title,
                "artist_id": album.artist_id,
                "artist_name": artist.name if artist else None,
            }
            for album, artist in albums
        ],
        "charts": [
            {
                "country_code": sub.country_code,
                "top_n_artists": sub.top_n_artists,
                "enabled": bool(sub.enabled),
                "keep_weeks": sub.keep_weeks,
                "sightings": [
                    {"artist_id": s.artist_id, "last_seen_at": s.last_seen_at.isoformat()}
                    for s in session.scalars(
                        select(ChartSighting).where(ChartSighting.country_code == sub.country_code).order_by(ChartSighting.artist_id)
                    )
                ],
            }
            for sub in charts
        ],
        "playlists": [
            {
                "id": p.id,
                "title": p.title,
                # A one-time playlist is never fetched again: its cover and
                # author come back from here only
                "author": p.author,
                "thumbnail": p.thumbnail,
                "mode": p.mode,
                "followed": bool(p.followed),
                "m3u": bool(p.m3u),
                "m3u_name": p.m3u_name,
                "entries": [
                    {
                        "video_id": e.video_id, "title": e.title,
                        "artist_id": e.artist_id, "artist_name": e.artist_name,
                        "album_id": e.album_id, "album_title": e.album_title,
                        "duration": e.duration,
                    }
                    for e in p.entries
                ],
            }
            for p in playlists
        ],
        "exclusions": exclusions_svc.export_rows(session),
    }


def build_catalog_section(session: Session) -> Dict[str, Any]:
    """
    Every artist, plus every download-mode album and its tracks, with paths
    relative to the music directory. Metadata-only albums are cache that
    sync_artist rebuilds, so they stay out of the file.
    """
    artists = session.execute(select(Artist).order_by(Artist.id)).scalars().all()
    albums = session.execute(
        select(Album).where(Album.mode == "download").order_by(Album.id)
    ).scalars().all()
    tracks = session.execute(
        select(Track)
        .join(Album, Album.id == Track.album_id)
        .where(Album.mode == "download")
        .order_by(Track.id)
    ).scalars().all()

    return {
        "artists": [
            {
                "id": a.id,
                "name": a.name,
                "folder": a.folder,
                "image_local": relativize_path(a.image_local),
                "banner_local": relativize_path(a.banner_local),
                "description": a.description,
            }
            for a in artists
        ],
        "albums": [
            {
                "id": al.id,
                "title": al.title,
                "folder": al.folder,
                "type": al.type,
                "artist_id": al.artist_id,
                "artists": al.artists,
                "playlist_id": al.playlist_id,
                "year": al.year,
                "image_local": relativize_path(al.image_local),
                "cover_id": al.cover_id,
                "on_artist_page": bool(al.on_artist_page),
                "removed_at": al.removed_at.isoformat() if al.removed_at else None,
                "mode": al.mode,
                "download_status": al.download_status,
            }
            for al in albums
        ],
        "tracks": [
            {
                "id": t.id,
                "title": t.title,
                "duration": t.duration,
                "artists": t.artists,
                "album_id": t.album_id,
                "track_number": t.track_number,
                "lyrics": t.lyrics,
                "lyrics_local": relativize_path(t.lyrics_local),
                "file_path": relativize_path(t.file_path),
                "status": t.status,
                "artist_valid": bool(t.artist_valid),
                "removed_at": t.removed_at.isoformat() if t.removed_at else None,
            }
            for t in tracks
        ],
    }


def build_users_section(session: Session) -> List[Dict[str, Any]]:
    users = session.execute(select(User).order_by(User.id)).scalars().all()
    liked: Dict[int, List[str]] = {}
    for like in session.execute(select(ArtistLike).order_by(ArtistLike.created_at)).scalars():
        liked.setdefault(like.user_id, []).append(like.artist_id)
    dismissed: Dict[int, List[Dict[str, Any]]] = {}
    for d in session.execute(select(DismissedRecommendation).order_by(DismissedRecommendation.dismissed_at)).scalars():
        dismissed.setdefault(d.user_id, []).append({"id": d.artist_id, "name": d.name, "thumbnail": d.thumbnail})
    return [
        {
            "username": u.username,
            "password_hash": u.password_hash,
            "oidc_issuer": u.oidc_issuer,
            "oidc_subject": u.oidc_subject,
            "role": u.role,
            "is_active": bool(u.is_active),
            "must_change_password": bool(u.must_change_password),
            "onboarding_seen": u.onboarding_seen,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "liked_artists": liked.get(u.id, []),
            "dismissed_recommendations": dismissed.get(u.id, []),
        }
        for u in users
    ]


def build_settings_section(session: Session) -> List[Dict[str, Any]]:
    settings = session.execute(select(Setting).order_by(Setting.key)).scalars().all()
    # Internal keys (e.g. download.paused_until) are transient state, not
    # preferences -- carrying them over to another install makes no sense.
    return [
        {"key": s.key, "value": s.get_typed_value()}
        for s in settings
        if not settings_module.is_internal(s.key)
    ]


def build_library_export(session: Session) -> Dict[str, Any]:
    doc = _document_shell()
    doc["library"] = build_library_section(session)
    return doc


def build_backup_export(
    session: Session,
    include_library: bool = True,
    include_charts: bool = True,
    include_catalog: bool = True,
    include_users: bool = True,
    include_settings: bool = True,
) -> Dict[str, Any]:
    doc = _document_shell()
    if include_library or include_charts:
        # Charts live inside the library section; either half can be left out
        library = build_library_section(session)
        if not include_library:
            library["artists"] = []
            library["albums"] = []
            library["playlists"] = []
        if not include_charts:
            library["charts"] = []
        doc["library"] = library
    if include_catalog:
        doc["catalog"] = build_catalog_section(session)
    if include_users:
        doc["users"] = build_users_section(session)
    if include_settings:
        doc["settings"] = build_settings_section(session)
    return doc


# ============================================================================
# IMPORT
# ============================================================================

def _import_settings(session: Session, doc: ExportDocument, user_id: Optional[int], warnings: List[ImportWarning]) -> SettingsImportResult:
    result = SettingsImportResult()
    for item in doc.settings or []:
        # Only the keys this build knows about, and not its bookkeeping, each
        # through the same validation the settings panel uses. Unknown keys
        # are the compatibility story between app versions.
        if not settings_module.is_user_setting(item.key):
            result.ignored.append(item.key)
            continue
        try:
            settings_module.set_setting(session, item.key, item.value, user_id=user_id, commit=False)
            result.applied += 1
        except ValueError as e:
            result.ignored.append(item.key)
            warnings.append(ImportWarning(code="invalid_setting", detail=f"{item.key}: {e}"))
    if result.ignored:
        warnings.append(ImportWarning(code="settings_ignored", detail=", ".join(result.ignored)))
    return result


def _import_users(
    session: Session, doc: ExportDocument, warnings: List[ImportWarning],
) -> tuple[UsersImportResult, List[tuple[int, List[str]]]]:
    """
    Also returns each account's liked artists, to like once the library is
    in (only artists of the library can be liked).
    """
    result = UsersImportResult()
    likes: List[tuple[int, List[str]]] = []
    for item in doc.users or []:
        # Never change an existing account (that includes the admin running
        # the import): conflicts are reported, not resolved. Its likes and
        # dismissals are still added, which only adds to its recommendations.
        user = auth_svc.get_user_by_username(session, item.username) or (
            session.execute(
                select(User).where(User.oidc_issuer == item.oidc_issuer, User.oidc_subject == item.oidc_subject)
            ).scalars().first()
            if item.oidc_subject else None
        )
        if user is not None:
            result.skipped.append(item.username)
        else:
            user = _create_user(session, item)
            result.created_users.append(
                CreatedUser(username=user.username, role=user.role, single_sign_on=user.is_oidc)
            )
        likes.append((user.id, item.liked_artists))
        for d in item.dismissed_recommendations:
            if session.get(DismissedRecommendation, (user.id, d.id)) is None:
                session.add(DismissedRecommendation(user_id=user.id, artist_id=d.id, name=d.name, thumbnail=d.thumbnail))
                session.flush()  # a duplicate in the list finds this one
                result.dismissed += 1
    if result.skipped:
        warnings.append(ImportWarning(code="users_skipped", detail=", ".join(result.skipped)))
    # Whoever wrote the file chose these accounts' passwords (or provider
    # identities): the preview must make new administrators impossible to miss
    admins = [u.username for u in result.created_users if u.role == config.ROLE_ADMINISTRATOR]
    if admins:
        warnings.append(ImportWarning(code="administrators_created", detail=", ".join(admins)))
    return result, likes


def _import_likes(session: Session, likes: List[tuple[int, List[str]]], result: UsersImportResult) -> None:
    session.flush()  # autoflush=False: like() looks for the subscriptions just restored
    for user_id, artist_ids in likes:
        for artist_id in artist_ids:
            if recommendations_svc.is_liked(session, user_id, artist_id):
                continue
            if recommendations_svc.like(session, user_id, artist_id):
                session.flush()
                result.likes += 1
            else:
                result.likes_skipped += 1


def _create_user(session: Session, item: ExportedUser) -> User:
    user = User(
        username=item.username,
        password_hash=item.password_hash,
        oidc_issuer=item.oidc_issuer,
        oidc_subject=item.oidc_subject,
        role=item.role,
        is_active=item.is_active,
        must_change_password=item.must_change_password,
        onboarding_seen_at=now_utc() if item.onboarding_seen else None,
        # Not the exported date: tokens issued before an account's creation
        # are refused (auth.token_revoked), which is what keeps a token of the
        # old instance (same signing key copied over, ids reassigned here)
        # from opening another user's account
        created_at=now_utc(),
    )
    session.add(user)
    session.flush()
    return user


def _import_catalog(session: Session, doc: ExportDocument, user_id: Optional[int]) -> CatalogImportResult:
    result = CatalogImportResult()
    catalog = doc.catalog
    assert catalog is not None

    for a in catalog.artists:
        image = resolve_music_path(a.image_local)
        banner = resolve_music_path(a.banner_local)
        obj = artists_svc.upsert_artist(
            session,
            artist_id=a.id,
            name=a.name,
            image_local=str(image) if image and image.exists() else None,
            banner_local=str(banner) if banner and banner.exists() else None,
            description=a.description,
        )
        if a.folder:
            folders_svc.restore_folder(session, obj, a.folder)
        result.artists += 1
    session.flush()

    # Only download-mode albums are restored as rows. Metadata-only albums
    # are cache: their covers live outside the music dir (so they never make
    # it into an export) and sync_artist rebuilds them, covers included.
    download_albums: Dict[str, Optional[str]] = {}
    albums_needing_import: set[str] = set()
    # Deleted from this library since the backup: they stay out
    blocked_albums = exclusions_svc.blocked_album_ids(session, {al.id: al.artist_id for al in catalog.albums})
    for al in catalog.albums:
        if al.mode != "download" or al.id in blocked_albums:
            continue
        # An artist missing from the document can't be pointed at (foreign
        # key): its import_album finds the album's artist instead
        artist_id = al.artist_id if al.artist_id and session.get(Artist, al.artist_id) else None
        image = resolve_music_path(al.image_local)
        cover_on_disk = bool(image and image.exists())
        obj = albums_svc.upsert_album(
            session,
            album_id=al.id,
            title=al.title,
            artist_id=artist_id,
            image_local=str(image) if cover_on_disk else None,
            year=al.year,
            album_type=al.type,
            playlist_id=al.playlist_id,
        )
        obj.mode = "download"
        if al.artists:
            obj.artists = al.artists
        # The picture that cover is: one YouTube Music changed since is
        # told apart at the next sync (albums_svc.ensure_album_cover)
        if cover_on_disk:
            obj.cover_id = al.cover_id
        # What tells a reissue or a removal at the next sync (services/reissues.py)
        obj.on_artist_page = al.on_artist_page
        obj.removed_at = al.removed_at
        if al.folder:
            folders_svc.restore_folder(session, obj, al.folder)
        download_albums[al.id] = artist_id
        result.albums += 1
        if not cover_on_disk and not (obj.image_local and Path(obj.image_local).exists()):
            albums_needing_import.add(al.id)
    session.flush()

    for t in catalog.tracks:
        if t.album_id not in download_albums:
            continue
        audio = resolve_music_path(t.file_path)
        on_disk = bool(audio and audio.exists())
        lrc = resolve_music_path(t.lyrics_local) if on_disk else None
        lrc_on_disk = bool(lrc and lrc.exists())
        # Instrumental tracks have no .lrc: the kind alone carries over
        instrumental = on_disk and t.lyrics == "instrumental"

        obj = tracks_svc.upsert_track(
            session,
            track_id=t.id,
            title=t.title or "",
            track_number=t.track_number,
            duration_seconds=t.duration,
            artists_list=t.artists,
            album_id=t.album_id,
            status="done" if on_disk else "available",
            file_path=str(audio) if on_disk else None,
            artist_valid=t.artist_valid,
            lyrics=t.lyrics if lrc_on_disk or instrumental else None,
            lyrics_local=str(lrc) if lrc_on_disk else None,
        )
        obj.removed_at = t.removed_at
        result.tracks += 1

        if on_disk:
            # Disk usage sums these; only a download sets them otherwise
            try:
                obj.file_size = audio.stat().st_size
            except OSError:
                obj.file_size = None
            result.tracks_on_disk += 1
            continue

        # upsert_track leaves file_path/lyrics untouched when passed None, so a
        # row already present on this instance keeps its own file if it has one.
        if obj.file_path and Path(obj.file_path).exists():
            obj.status = "done"
            result.tracks_on_disk += 1
            continue

        obj.file_path = None
        obj.file_size = None
        obj.lyrics = None
        obj.lyrics_local = None
        obj.status = "available"
        if obj.removed_at is not None:
            continue  # no longer on YouTube Music: nothing to download
        result.tracks_to_download += 1
        albums_needing_import.add(t.album_id)
    session.flush()

    # The exported download_status describes the old instance's queue, not
    # this one: recompute it from the tracks just restored.
    for album_id in download_albums:
        subs_svc.check_and_update_album_download_status(session, album_id)

    # One import_album per album rather than a download_track per track: it
    # re-fetches the cover (download_track only reuses whatever the album row
    # points at), writes album.nfo, keeps tracks that already have a file and
    # queues downloads for the rest.
    for album_id in sorted(albums_needing_import):
        result.albums_to_import += subs_svc.queue_album_imports(
            session, [album_id], artist_id=download_albums[album_id], user_id=user_id,
            origin=Origin.BULK,
        )

    # Files from before they listed every artist (tasks.tag_artists)
    if result.tracks_on_disk and not pending_jobs(session, "tag_artists", statuses=("queued",)):
        enqueue_job(session, "tag_artists", origin=Origin.BULK, user_id=user_id, commit=False)

    return result


def _import_library(session: Session, doc: ExportDocument, user_id: Optional[int], warnings: List[ImportWarning]) -> LibraryImportResult:
    result = LibraryImportResult()
    library = doc.library
    assert library is not None

    # --- Exclusions first: what they keep out is skipped below ---
    result.exclusions_added = exclusions_svc.import_rows(session, library.exclusions)
    session.flush()
    excluded_artists = exclusions_svc.excluded_artist_ids(session)
    blocked_albums = exclusions_svc.blocked_album_ids(session, {a.id: a.artist_id for a in library.albums})

    # --- Artists: replay follow ---
    full_artists: set[str] = set()
    for item in library.artists:
        if item.id in excluded_artists:
            result.artists_excluded += 1
            continue
        existing = subs_svc.get_artist_subscription(session, item.id)
        old_mode = existing.mode if existing else None
        if old_mode == "full" or old_mode == item.mode:
            if old_mode == "full":
                full_artists.add(item.id)
            result.artists_existing += 1
            continue

        if item.mode == "full":
            # A light one upgraded: its sync switches the albums to download
            subs_svc.follow_artist(
                session, item.id, item.name, user_id=user_id, origin=Origin.BULK, by_chart=item.chart_followed,
            )
            full_artists.add(item.id)
        else:
            artists_svc.upsert_artist(session, artist_id=item.id, name=item.name)
            subs_svc.subscribe_to_artist(session, artist_id=item.id, mode="light")
            subs_svc.queue_artist_sync(session, item.id, user_id=user_id, origin=Origin.BULK)
        result.artists_followed += 1
    session.flush()

    # --- Albums: replay download ---
    for item in library.albums:
        if item.id in blocked_albums:
            result.albums_excluded += 1
            continue
        album = session.get(Album, item.id)
        if album and album.mode == "download":
            result.albums_existing += 1
            continue
        if item.artist_id and item.artist_id in full_artists:
            # sync_artist imports every album of a full-mode artist
            result.albums_covered_by_artist += 1
            continue

        if item.artist_id:
            artists_svc.upsert_artist(session, artist_id=item.artist_id, name=item.artist_name)
            if not subs_svc.get_artist_subscription(session, item.artist_id):
                subs_svc.subscribe_to_artist(session, artist_id=item.artist_id, mode="light")
                subs_svc.queue_artist_sync(session, item.artist_id, user_id=user_id, origin=Origin.BULK)

        album = albums_svc.upsert_album(session, album_id=item.id, title=item.title, artist_id=item.artist_id)
        album.mode = "download"
        subs_svc.queue_album_imports(
            session, [item.id], artist_id=item.artist_id, user_id=user_id, origin=Origin.BULK
        )
        result.albums_queued += 1
    session.flush()

    # --- Charts ---
    if library.charts:
        if not settings_module.feature_enabled(session, "charts"):
            result.charts_skipped = len(library.charts)
            warnings.append(ImportWarning(code="charts_disabled"))
        else:
            for item in library.charts:
                code = item.country_code.upper()
                if charts_svc.get_chart_subscription(session, code):
                    result.charts_existing += 1
                    continue
                try:
                    sub = charts_svc.create_chart_subscription(
                        session, country_code=code, top_n_artists=item.top_n_artists, created_by=user_id,
                        keep_weeks=item.keep_weeks,
                    )
                except ValueError as e:
                    result.charts_skipped += 1
                    warnings.append(ImportWarning(code="invalid_chart", detail=f"{code}: {e}"))
                    continue
                # What it listed, so the artists it followed age out on time
                for s in item.sightings:
                    session.add(ChartSighting(country_code=code, artist_id=s.artist_id, last_seen_at=s.last_seen_at))
                if item.enabled:
                    charts_svc.enqueue_chart_sync(session, code, user_id=user_id)
                else:
                    sub.enabled = False
                result.charts_created += 1

    # --- Playlists: their songs as exported, then a BULK scan that brings
    # in their albums or artists (and fetches a followed one again) ---
    seen_playlists: set[str] = set()
    for item in library.playlists:
        if item.id in seen_playlists or session.get(Playlist, item.id):
            result.playlists_existing += 1
            continue
        seen_playlists.add(item.id)
        name_taken = item.m3u_name and session.execute(
            select(Playlist.id).where(Playlist.m3u_name == item.m3u_name)
        ).first()
        playlist = Playlist(
            id=item.id, title=item.title, author=item.author, thumbnail=item.thumbnail, mode=item.mode,
            followed=item.followed, m3u=item.m3u, created_by=user_id,
            m3u_name=item.m3u_name if item.m3u and item.m3u_name and not name_taken
                and not item.m3u_name.startswith(".") else None,
        )
        session.add(playlist)
        for position, entry in enumerate(item.entries):
            session.add(PlaylistEntry(playlist_id=item.id, position=position, **entry.model_dump()))
        session.flush()
        playlists_svc.queue_sync(session, playlist, origin=Origin.BULK, fetch=True)
        result.playlists_added += 1

    return result


def run_import(
    session: Session,
    doc: ExportDocument,
    user_id: Optional[int],
    dry_run: bool,
) -> ImportResult:
    """
    Apply a document to this instance. Section order matters: settings first
    (charts flag gates the chart import), then users, then catalog rows so the
    library replay finds them, then library, then the users' likes (only
    artists of the library can be liked).

    With dry_run the whole thing is rolled back and the summary reports what
    would have happened.
    """
    result = ImportResult(dry_run=dry_run, format_version=doc.format_version)
    warnings = result.warnings

    try:
        if doc.settings is not None:
            result.settings = _import_settings(session, doc, user_id, warnings)
        likes: List[tuple[int, List[str]]] = []
        if doc.users is not None:
            result.users, likes = _import_users(session, doc, warnings)
        if doc.catalog is not None:
            result.catalog = _import_catalog(session, doc, user_id)
        if doc.library is not None:
            result.library = _import_library(session, doc, user_id, warnings)
        if result.users is not None:
            _import_likes(session, likes, result.users)
            if result.users.likes_skipped:
                warnings.append(ImportWarning(code="likes_skipped", detail=str(result.users.likes_skipped)))

        if dry_run:
            session.rollback()
            return result

        session.commit()
    except Exception:
        session.rollback()
        raise

    if result.settings and result.settings.applied:
        # Same as the settings endpoint: a language change needs a fresh client
        try:
            from ..ytm_service.client import reset_client
            reset_client()
        except Exception:
            logger.exception("Failed to reset YTMusic client after settings import")

    logger.info("Import applied: %s", result.model_dump(exclude={"warnings"}))
    return result
