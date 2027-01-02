# backend/downloader/core.py
from __future__ import annotations
import functools
import logging
import shutil
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from ..config import DOWNLOAD_DIR, YDL_FORMAT, YDL_PREFERRED_CODEC
from ..text_utils import is_video_id
from . import cover as cover_mod
from . import embed as embed_mod

logger = logging.getLogger("downloader.core")


def safe_name(s: Optional[str]) -> str:
    """
    Sanitize a string (artist/album/track name) for use as a filesystem
    path component. Security-relevant: this is what keeps metadata-derived
    strings from injecting path traversal or special characters into
    download destination paths. Keep it in one place (also used by
    services/folders.py and services/playlists.py) rather than drifting copies.
    """
    name = "".join(c for c in s or "" if c.isalnum() or c in " .-_()").strip()
    return name if not _only_dots(name) else "Unknown"


def _only_dots(name: str) -> bool:
    """
    Nothing, or only dots: "." and ".." would point at the folder itself or
    its parent, and "..." is no better a name.
    """
    return not name.strip(".")


# Longest file name most filesystems allow, in bytes
MAX_NAME_BYTES = 255


def fit_name(name: str, reserve: int = 0) -> str:
    """
    name cut to fit the filesystem's limit, leaving `reserve` bytes for a
    suffix. Security-relevant like safe_name: the cut can leave only dots of
    a name safe_name let through (".." then 253 spaces then a letter is
    ".." once cut), so such a result is "Unknown". An empty name stays
    empty, for callers with their own fallback.
    """
    cut = name.encode()[: MAX_NAME_BYTES - reserve].decode(errors="ignore").rstrip()
    return "Unknown" if cut and _only_dots(cut) else cut


def _job_download_dir(video_id: str) -> Path:
    """
    Scratch directory for one download. Each download gets its own so that
    several download workers (deploy/supervisord.conf) can run at once
    without clobbering each other's song.* / .part files. Wiped before use
    so a retry never picks up a stale file from a previous attempt.
    """
    d = DOWNLOAD_DIR / safe_name(video_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _find_downloaded_file(download_dir: Path) -> Optional[Path]:
    for f in download_dir.iterdir():
        if f.name.startswith("song.") and not f.name.endswith(".part"):
            return f
    return None


def download_track_by_videoid(
    video_id: str,
    cookiefile: Union[str, Path],
    dest_dir: Path,
    artists: Optional[List[str]] = None,
    album_artist: Optional[str] = None,
    album_name: Optional[str] = None,
    track_title: Optional[str] = None,
    track_number: Optional[int] = None,
    year: Optional[str] = None,
    cover_path: Optional[Union[str, Path]] = None,
    genres: Optional[List[str]] = None,
) -> Tuple[str, Optional[str]]:
    """
    Download a track with yt-dlp into dest_dir, tagged.

    Args:
        cookiefile: yt-dlp cookie jar to read from and write back to.
            Concurrent download workers each pass their own (see jobs.tasks)
        dest_dir: the album's folder (services/folders.py)
        cover_path: the album's cover (Album.image_local). The first track
            of an album moves it from COVERS_DIR into the album folder as
            cover.jpg; later tracks find it there.
        genres: The album's genres, for the genre tag
        artists, album_artist: the artist tags (services/credits.py)

    Returns:
        (file path, the cover's new path when this call moved it, else None)
    """
    # Checked where ids come in (YouTube Music, backup import); this is the
    # backstop that keeps anything else out of yt-dlp's URL
    if not is_video_id(video_id):
        raise ValueError(f"not a YouTube video id: {video_id!r}")
    # Imported here, not at the top: yt-dlp is large, and only the download
    # workers download (other processes import this module for safe_name)
    from yt_dlp import YoutubeDL

    job_dir = _job_download_dir(video_id)
    try:
        with YoutubeDL(_ydl_options(job_dir, cookiefile)) as ydl:
            logger.info("Downloading %s", video_id)
            ydl.download([f"https://www.youtube.com/watch?v={video_id}"])

        downloaded = _find_downloaded_file(job_dir)
        if not downloaded:
            raise FileNotFoundError("Downloaded file not found in downloads directory")

        dest_dir.mkdir(parents=True, exist_ok=True)
        title = safe_name(track_title or f"track_{video_id}")
        filename = f"{track_number:02d} - {title}" if track_number and track_number > 0 else title
        # Room for the time added below when the name is taken, and the extension
        filename = fit_name(filename, len(f"_{int(time.time())}{downloaded.suffix}"))
        dest_path = dest_dir / f"{filename}{downloaded.suffix}"
        if dest_path.exists():
            dest_path = dest_dir / f"{filename}_{int(time.time())}{downloaded.suffix}"
        dest_path = cover_mod.move_file(downloaded, dest_path)
        if dest_path is None:
            raise OSError(f"Failed to move the download into {dest_dir}")
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)

    # The album's cover goes into its folder once, with its first track
    album_cover = dest_dir / "cover.jpg"
    cover = Path(cover_path) if cover_path else None
    moved_cover: Optional[str] = None
    if cover and cover != album_cover and cover.is_file():
        moved = cover_mod.move_file(cover, album_cover)
        if moved:
            moved_cover = str(moved)
            logger.info("Moved cover to album folder: %s", moved)
    # Another download of the album may have moved it a moment ago
    if not album_cover.is_file():
        album_cover = None

    embed_mod.embed_tags(
        dest_path,
        title=track_title or f"track_{video_id}",
        album=album_name or "Unknown Album",
        artists=artists or [album_artist or "Unknown"],
        album_artist=album_artist or "Unknown",
        cover_path=album_cover,
        track_number=track_number,
        year=year,
        genres=genres,
    )

    try:
        dest_path.chmod(0o644)
        if album_cover:
            album_cover.chmod(0o644)
    except OSError:
        pass

    return str(dest_path), moved_cover


@functools.cache
def _ipv4_only() -> bool:
    """
    Whether downloads use IPv4 only: when this container has no IPv6 route,
    checked once per process. Docker bridge networks have none by default,
    and yt-dlp, trying each address in turn and raising only the last
    error, then reports an IPv4 timeout as "[Errno 101] Network is
    unreachable" from the IPv6 attempt. Connecting a UDP socket sends
    nothing: it only looks for a route, and fails at once without one.

    Two switches, one per yt-dlp HTTP handler: source_address (yt-dlp's
    --force-ipv4, set in _ydl_options) filters the addresses its urllib
    handler tries, but its requests handler passes it on to urllib3, which
    still tries IPv6 and fails to bind 0.0.0.0 there ("Failed to resolve").
    urllib3 looks up IPv4 addresses only once told the host has no IPv6,
    which holds for the whole process: without a route, no IPv6 attempt of
    anything else in it could work either.
    """
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.connect(("2001:4860:4860::8888", 53))
    except OSError:
        import urllib3.util.connection
        urllib3.util.connection.HAS_IPV6 = False
        logger.info("No IPv6 route: downloads use IPv4 only")
        return True
    return False


def _ydl_options(job_dir: Path, cookiefile: Union[str, Path]) -> Dict[str, Any]:
    options = {
        "format": YDL_FORMAT,
        "cookiefile": str(cookiefile),
        "outtmpl": str(job_dir / "song.%(ext)s"),
        # Route yt-dlp's own messages through logging so they reach the log
        # file, not just stdout. Its progress lines arrive at DEBUG (i.e.
        # dropped at INFO); its "ERROR: [youtube] ..." lines at ERROR.
        "logger": logging.getLogger("yt_dlp"),
        "quiet": False,
        "no_warnings": True,
        "noplaylist": True,
        # The YouTube extractor alone: a URL it doesn't take fails instead of
        # falling through to the generic one, which would fetch anything
        "allowed_extractors": ["youtube"],
        # visionos first, then yt-dlp's own defaults. YouTube attaches a
        # pre-roll ad to the default clients' (tv_samsung, web) responses,
        # and yt-dlp then waits out the ad before downloading, since the
        # stream is refused until then: 6 to 15 s per track for a ~0.3 s
        # download. visionos gets no ad and serves the same formats (Opus 251, AAC 140),
        # and yt-dlp keeps the first client's copy of a format, so it wins
        # whenever it has one. The defaults stay behind it for whatever
        # visionos can't serve, and with account cookies (age-gated tracks)
        # yt-dlp drops visionos by itself since it takes no cookies.
        "extractor_args": {"youtube": {"player_client": ["visionos", "default"]}},
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": YDL_PREFERRED_CODEC}
        ],
        "retries": 3,
        # Half yt-dlp's default of 20 s: a video server that doesn't answer
        # costs one connect timeout per try (4 with "retries": 3), so about
        # 43 s instead of 83 s. Measured over a home connection: connect
        # ~10 ms, first byte ~100 ms, and in 16,000 downloads only two
        # waits ran out, both stalls that the retry got past. 10 s leaves
        # room for slower links (a VPN). It's also the longest wait for the
        # next bytes once connected.
        "socket_timeout": 10,
        "continuedl": True,
    }
    if _ipv4_only():
        # Errors then show the real IPv4 failure (see _ipv4_only)
        options["source_address"] = "0.0.0.0"
    return options
