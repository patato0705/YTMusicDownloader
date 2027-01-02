"""add album artists, list every artist in the files

Created 2027-01-02
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


# Forward only: going back means restoring the copy taken before the
# upgrade (config/db-backups/) and running the previous image.
def upgrade() -> None:
    with op.batch_alter_table('albums', schema=None) as batch_op:
        batch_op.add_column(sa.Column('artists', sa.JSON(), nullable=True))

    albums = sa.table('albums', sa.column('id', sa.String), sa.column('artist_id', sa.String), sa.column('artists', sa.JSON))
    tracks = sa.table(
        'tracks', sa.column('album_id', sa.String), sa.column('artists', sa.JSON),
        sa.column('status', sa.String), sa.column('file_path', sa.String),
    )
    jobs = sa.table(
        'jobs', sa.column('type', sa.String), sa.column('payload', sa.JSON), sa.column('status', sa.String),
        sa.column('attempts', sa.Integer), sa.column('max_attempts', sa.Integer), sa.column('priority', sa.Integer),
        sa.column('created_at', sa.DateTime),
    )
    conn = op.get_bind()

    # An album whose tracks all credit the same artists is credited to them.
    # The others get theirs when their page is next read (monthly)
    credits: dict[str, list] = {}
    mixed = set()
    for album_id, artists in conn.execute(
        sa.select(tracks.c.album_id, tracks.c.artists)
        .join(albums, albums.c.id == tracks.c.album_id)
        .where(albums.c.artist_id.is_not(None))
    ):
        if not artists or credits.setdefault(album_id, artists) != artists:
            mixed.add(album_id)
    for album_id, artists in credits.items():
        if album_id not in mixed and len(artists) > 1:
            conn.execute(sa.update(albums).where(albums.c.id == album_id).values(artists=artists))

    # Files named their album's artist alone: one job goes over them
    # (jobs/tasks.py, tag_artists), at the lowest priority
    if conn.execute(sa.select(tracks.c.album_id).where(tracks.c.status == 'done', tracks.c.file_path.is_not(None)).limit(1)).first():
        conn.execute(sa.insert(jobs).values(
            type='tag_artists', payload={'origin': 'bulk'}, status='queued', attempts=0, max_attempts=5,
            priority=100, created_at=datetime.now(timezone.utc),
        ))
