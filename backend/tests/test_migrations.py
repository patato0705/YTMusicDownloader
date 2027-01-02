"""
Every change to backend/models.py comes with a migration (README >
Development > Database schema changes).
"""
from __future__ import annotations

import json

from alembic import command

from backend.migrations import dev, runner


def test_models_match_the_migrations(capsys):
    # The same check as `python -m backend.migrations.dev check`
    assert dev.cmd_check() == 0, capsys.readouterr().err


def test_0003_fills_album_artists_and_queues_one_retag(tmp_path):
    """Only where every track credits the same artists; the others wait for their page."""
    duo, solo = [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}], [{"id": "a", "name": "A"}]
    albums = {"all": [duo, duo], "mixed": [duo, solo], "solo": [solo], "uncredited": [duo, None]}
    engine = runner.migration_engine(tmp_path / "old.sqlite")
    try:
        with engine.connect() as conn, conn.begin():
            cfg = runner.alembic_config()
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0002")
            now = "2027-01-01 00:00:00"
            conn.exec_driver_sql("INSERT INTO artists (id, name, created_at) VALUES ('a', 'A', ?)", (now,))
            for album_id, tracks in albums.items():
                conn.exec_driver_sql(
                    "INSERT INTO albums (id, title, artist_id, on_artist_page, mode, created_at) VALUES (?, 'T', 'a', 0, 'download', ?)",
                    (album_id, now),
                )
                for n, artists in enumerate(tracks):
                    conn.exec_driver_sql(
                        "INSERT INTO tracks (id, title, artists, album_id, status, file_path, artist_valid, created_at) "
                        "VALUES (?, 'T', ?, ?, 'done', '/x', 1, ?)",
                        (f"{album_id}{n}", json.dumps(artists), album_id, now),
                    )
            command.upgrade(cfg, "0003")

            stored = dict(conn.exec_driver_sql("SELECT id, artists FROM albums").all())
            assert json.loads(stored.pop("all")) == duo
            assert set(stored.values()) == {None}
            jobs = conn.exec_driver_sql("SELECT type, status, payload FROM jobs").all()
            assert [(type_, status, json.loads(payload)) for type_, status, payload in jobs] == [
                ("tag_artists", "queued", {"origin": "bulk"}),
            ]
    finally:
        engine.dispose()
