"""
An artist page YouTube Music serves with a header and nothing under it: a
second id some songs credit for an artist, whose releases are all on its
main page.

It opens, pointing to the artists of the same name, and isn't kept as
followed. An artist that has albums is never unfollowed for it: YouTube
Music sends an empty page by mistake at times.
"""
from __future__ import annotations

import pytest

from backend.db import SessionLocal
from backend.jobs import tasks
from backend.models import Album, Artist, UserChannel
from backend.services import subscriptions as subs_svc
from backend.ytm_service import adapter
from backend.ytm_service.client import _YTMusic

EMPTY_ID = "UCemptyemptyemptyemptyem"


def _page(tab):
    return {
        "header": {"musicImmersiveHeaderRenderer": {"title": {"runs": [{"text": "Sting"}]}}},
        "contents": {"singleColumnBrowseResultsRenderer": {"tabs": [{"tabRenderer": tab}]}},
    }


@pytest.fixture
def ytmusic(monkeypatch):
    """YouTube Music answering with the empty page, and one artist of that name."""
    client = _YTMusic(language="en")  # no request is sent until the first call
    monkeypatch.setattr(_YTMusic, "_send_request", lambda self, endpoint, body: _page({"title": "Music"}))
    namesake = {"resultType": "artist", "artist": "Sting", "browseId": "UCmain", "thumbnails": []}

    def call(method, *args, **kwargs):
        return [namesake] if method == "search" else getattr(client, method)(*args, **kwargs)

    monkeypatch.setattr(adapter, "call", call)


@pytest.fixture
def followed(client):
    """The empty page's id, followed in full; removed afterwards."""
    with SessionLocal() as session:
        session.add(Artist(id=EMPTY_ID, name="Sting"))
        session.flush()
        subs_svc.subscribe_to_artist(session, EMPTY_ID, mode="full")
        session.commit()
    yield
    with SessionLocal() as session:
        for model in (Artist, UserChannel):
            row = session.get(model, EMPTY_ID)
            if row is not None:
                session.delete(row)
        session.commit()


def test_the_page_opens_and_points_to_the_namesakes(client, auth_headers, ytmusic):
    response = client.get(f"/api/artists/{EMPTY_ID}", headers=auth_headers("member"))
    assert response.status_code == 200
    page = response.json()
    assert page["empty"] is True
    assert page["artist"]["name"] == "Sting"
    assert page["albums"] == []
    assert [n["id"] for n in page["namesakes"]] == ["UCmain"]
    # Opening a page decides nothing: it may be empty by mistake
    with SessionLocal() as session:
        assert session.get(UserChannel, EMPTY_ID) is None


def test_following_it_is_undone_by_its_sync(followed, ytmusic):
    with SessionLocal() as session:
        result = tasks.sync_artist(session, EMPTY_ID, origin="bulk")
    assert result["ok"] is True
    with SessionLocal() as session:
        assert session.get(Artist, EMPTY_ID) is None
        assert session.get(UserChannel, EMPTY_ID) is not None


def test_an_artist_with_albums_stays_followed(followed, ytmusic):
    with SessionLocal() as session:
        session.add(Album(id="MPREb_kept", title="Kept", artist_id=EMPTY_ID))
        session.commit()
        result = tasks.sync_artist(session, EMPTY_ID, origin="bulk")
    assert result["ok"] is False
    assert "came back empty" in result["error"]
    with SessionLocal() as session:
        assert subs_svc.get_artist_subscription(session, EMPTY_ID).mode == "full"
        assert session.get(Album, "MPREb_kept").removed_at is None


def test_a_page_of_an_unknown_shape_is_still_an_error(ytmusic, monkeypatch):
    monkeypatch.setattr(_YTMusic, "_send_request", lambda self, endpoint, body: {**_page({}), "contents": {}})
    with pytest.raises(adapter.YTMusicUnavailable):
        adapter.get_artist(EMPTY_ID)
