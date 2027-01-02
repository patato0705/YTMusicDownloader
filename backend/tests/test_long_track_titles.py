"""
A track whose title is longer than a file name can be still downloads: its
file name is cut, like the folders' (services/folders.py), its tags aren't.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yt_dlp

from backend.downloader import core


@pytest.fixture
def download(monkeypatch, tmp_path):
    """download(title) -> (the file's path, the title it was tagged with), yt-dlp writing a fake song."""
    tagged = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.song = Path(options["outtmpl"].replace("%(ext)s", "opus"))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def download(self, urls):
            self.song.write_bytes(b"audio")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(core, "DOWNLOAD_DIR", tmp_path / "downloads")
    monkeypatch.setattr(core.embed_mod, "embed_tags", lambda path, title, **tags: tagged.append(title))

    def run(title: str):
        path, _cover = core.download_track_by_videoid(
            "abcdefghijk", tmp_path / "cookies.txt", tmp_path / "Album", track_title=title, track_number=1,
        )
        return Path(path), tagged[-1]

    return run


# 100 Japanese characters are 300 bytes: the limit is in bytes
@pytest.mark.parametrize("title", ["a" * 300, "あ" * 100], ids=["ascii", "japanese"])
def test_a_title_too_long_for_a_file_name_is_cut(download, title):
    path, tagged_title = download(title)
    assert path.read_bytes() == b"audio"
    assert path.name.startswith("01 - " + title[:10])
    assert path.suffix == ".opus"
    assert tagged_title == title

    # Downloaded again next to it: there's room for the time added to the name
    again, _ = download(title)
    assert again != path
    assert again.read_bytes() == b"audio"


def test_a_title_that_fits_is_kept_whole(download):
    path, _ = download("Short Title")
    assert path.name == "01 - Short Title.opus"
