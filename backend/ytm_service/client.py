# backend/ytm_service/client.py
from __future__ import annotations
import copy
import logging
import threading
import time
from collections import Counter
from typing import Any, Dict, List, Optional

from ytmusicapi import YTMusic
from ytmusicapi.helpers import parse_description_runs
from ytmusicapi.navigation import (
    CAROUSEL, CAROUSEL_TITLE, DESCRIPTION_RUN_LIST, SECTION_LIST, SINGLE_COLUMN, SINGLE_COLUMN_TAB,
    TAB_CONTENT, THUMBNAILS, TITLE_TEXT, TWO_COLUMN_RENDERER, find_object_by_key, nav,
)

from ..config import HEADERS_AUTH, YTM_MAX_CONC, YTM_BACKOFF_BASE, YTM_BACKOFF_MAX

logger = logging.getLogger("ytm_service.client")


def _main_id(name: Optional[str], results: List[Dict[str, Any]], sections: Dict[str, Any]) -> Optional[str]:
    """
    The id YouTube Music files an artist's releases under, from its page:
    the one its full albums or singles list is for ("MPAD<id>"), else the
    one its top songs credit under the page's name. None when the page says
    neither. Not always the id the page was opened with: an artist can also
    have its official channel's, which opens the same page.
    """
    lists = {str((sections.get(key) or {}).get("browseId") or "") for key in ("albums", "singles")}
    ids = {browse_id.removeprefix("MPAD") for browse_id in lists if browse_id.startswith("MPADUC")}
    if ids:
        return ids.pop() if len(ids) == 1 else None
    credited: Counter[str] = Counter()
    shelf = nav(results, [0, "musicShelfRenderer", "contents"], True) if results else None
    for item in shelf or []:
        for column in nav(item, ["musicResponsiveListItemRenderer", "flexColumns"], True) or []:
            for run in nav(column, ["musicResponsiveListItemFlexColumnRenderer", "text", "runs"], True) or []:
                browse_id = nav(run, ["navigationEndpoint", "browseEndpoint", "browseId"], True) or ""
                if run.get("text") == name and browse_id.startswith("UC"):
                    credited[browse_id] += 1
    return credited.most_common(1)[0][0] if credited else None


class _YTMusic(YTMusic):
    def get_lyrics(self, browseId: str, timestamps: Optional[bool] = False) -> Any:  # noqa: N803 (ytmusicapi's name)
        """
        ytmusicapi's get_lyrics, run on a copy of the client with its own
        context. For timed lyrics it switches the client to the mobile
        app's context while it asks (as_mobile, "not thread-safe"), and the
        client is shared by a process's threads: worker-lyrics runs beside
        the metadata workers (backend/background.py), whose requests would
        go out as the mobile app's meanwhile.
        """
        own = copy.copy(self)
        own.context = copy.deepcopy(self.context)
        return YTMusic.get_lyrics(own, browseId, timestamps)

    def get_artist(self, channelId: str) -> Dict[str, Any]:  # noqa: N803 (ytmusicapi's name)
        """
        An artist page, read where ytmusicapi's get_artist (1.12.3) fails:
          - a YouTube user's channel (a YouTuber credited on a video): its
            header is a musicVisualHeaderRenderer, not an artist's
            musicImmersiveHeaderRenderer, with the channel's round picture
            beside the wide banner; it has no albums or singles
          - a page with an untitled carousel (a "Watch the new music video"
            promo), which get_artist's section parser can't name
          - an empty page: a header and nothing under it (a second id of an
            artist whose releases are all on its main page)

        Returns only what the adapter reads: name, description, thumbnails
        (the banner), picture (the square picture's thumbnails: the banner's
        for an artist), channel (a YouTube user's channel, not an artist: the
        user's header, and no releases), empty (nothing under the header),
        main_id (_main_id), channel_id (the channel its Subscribe button is
        for, the same on every page of one artist) and the page's sections
        (albums, singles, related...).
        """
        response = self._send_request("browse", {"browseId": channelId.removeprefix("MPLA")})
        # Some artist pages are two-column (ytmusicapi #929)
        results = nav(response, SINGLE_COLUMN_TAB + SECTION_LIST, True)
        tab = nav(response, [*SINGLE_COLUMN, *TAB_CONTENT[:-1]], True)
        empty = tab is not None and TAB_CONTENT[-1] not in tab
        if empty:
            results = []
        elif results is None:
            results = nav(response, [*TWO_COLUMN_RENDERER, *TAB_CONTENT, *SECTION_LIST])
        headers = response["header"]
        header = headers.get("musicImmersiveHeaderRenderer") or headers["musicVisualHeaderRenderer"]
        banner = nav(header, THUMBNAILS, True) or []
        description_shelf = find_object_by_key(results, "musicDescriptionShelfRenderer", is_key=True)
        description, _ = parse_description_runs(nav(description_shelf or {}, DESCRIPTION_RUN_LIST, True))
        titled = [r for r in results if CAROUSEL[0] not in r or nav(r, CAROUSEL + CAROUSEL_TITLE, True)]
        sections = self.parser.parse_channel_contents(titled)
        name = nav(header, TITLE_TEXT)
        return {
            **sections,
            "name": name,
            "main_id": _main_id(name, results, sections),
            "channel_id": nav(header, ["subscriptionButton", "subscribeButtonRenderer", "channelId"], True),
            # Both, as an artist page without a banner may use the user's
            # header too: what's taken for a channel is unfollowed
            "channel": "musicImmersiveHeaderRenderer" not in headers
            and not sections.get("albums") and not sections.get("singles"),
            "empty": empty,
            "description": description or None,
            "thumbnails": banner,
            "picture": nav(header, ["foregroundThumbnail", "musicThumbnailRenderer", "thumbnail", "thumbnails"], True)
            or banner,
        }


# One client per process, created on first use; at most YTM_MAX_CONC calls at once
_ytm_lock = threading.Lock()
_ytm_client: Optional[YTMusic] = None
_ytm_sem = threading.BoundedSemaphore(YTM_MAX_CONC)

# The client's language, and when the setting was last read. Every process
# (web, download workers, background) has its own client, and only the web process
# hears about a change made in the admin panel (reset_client): the others
# re-read the setting this often and rebuild their client when it changed.
_ytm_language: Optional[str] = None
_ytm_language_checked_at = 0.0
LANGUAGE_RECHECK_SECONDS = 60

# YouTube Music errors can quote the whole page they couldn't parse (2 KB+)
_MAX_LOGGED_ERROR = 300


def _get_language() -> str:
    """The ytmusic.language setting, 'en' if it can't be read."""
    from ..db import SessionLocal
    from ..settings import get_setting
    try:
        with SessionLocal() as session:
            return str(get_setting(session, "ytmusic.language") or "en")
    except Exception:
        logger.exception("Failed to read ytmusic.language setting; falling back to 'en'")
        return "en"


def get_client() -> YTMusic:
    """
    The YTMusic instance, created on first use. HEADERS_AUTH, when set, is
    the path of a headers_auth.json to reuse an authenticated session;
    otherwise the client is anonymous. Rebuilt when the ytmusic.language
    setting changes (checked every LANGUAGE_RECHECK_SECONDS).
    """
    global _ytm_client, _ytm_language, _ytm_language_checked_at
    with _ytm_lock:
        now = time.monotonic()
        if _ytm_client is not None and now - _ytm_language_checked_at >= LANGUAGE_RECHECK_SECONDS:
            _ytm_language_checked_at = now
            language = _get_language()
            if language != _ytm_language:
                logger.info("ytmusic.language changed from %s to %s", _ytm_language, language)
                _ytm_client = None
        if _ytm_client is None:
            language = _get_language()
            _ytm_language, _ytm_language_checked_at = language, now
            if HEADERS_AUTH:
                logger.info("Initializing YTMusic with headers file: %s (language=%s)", HEADERS_AUTH, language)
                _ytm_client = _YTMusic(auth=HEADERS_AUTH, language=language)
            else:
                logger.info("Initializing anonymous YTMusic client (language=%s)", language)
                _ytm_client = _YTMusic(language=language)
        return _ytm_client


def reset_client() -> None:
    """
    Invalidate the cached YTMusic client. The next call to get_client() will
    re-initialize it, picking up any changed settings (e.g. language).
    """
    global _ytm_client
    with _ytm_lock:
        _ytm_client = None
    logger.info("YTMusic client cache cleared")


def call(method_name: str, *args: Any, max_retries: int = 4, **kwargs: Any) -> Any:
    """
    Call a YTMusic method, retrying with exponential backoff (YouTube Music
    sends empty or unparseable pages at times). Raises the last error once
    out of retries; the caller decides how to report it.

        call("get_playlist", playlistId="...")
    """
    method = getattr(get_client(), method_name)
    for attempt in range(1, max_retries + 1):
        try:
            with _ytm_sem:
                return method(*args, **kwargs)
        except Exception as e:
            if attempt == max_retries:
                raise
            backoff = min(YTM_BACKOFF_MAX, YTM_BACKOFF_BASE * (2 ** (attempt - 1)))
            logger.warning("YTMusic call %s failed (attempt %s/%s): %s, retrying in %.2fs",
                           method_name, attempt, max_retries, str(e)[:_MAX_LOGGED_ERROR], backoff)
            time.sleep(backoff)
