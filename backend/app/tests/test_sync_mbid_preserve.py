"""A backfilled recording MBID must survive the next library sync.

Navidrome's Subsonic API reports no `musicBrainzId` for a large part of this
library (58% of recently played tracks had none). `full_sync` rebuilds every
Track from the API response and `db.merge` writes NULL into any column the new
object lacks, so an offline MBID backfill — matched against MusicBrainz by
artist, title and duration — would be wiped the first time the scheduled sync
ran. `_build_track` therefore takes the locally-stored id as a fallback, with
upstream always winning when it is present.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.models.database import Album, Artist, Base, Track, User
from app.services.sync import SyncService, _build_track, _known_recording_mbids


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:",
                           connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _fk(dbapi_connection, connection_record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _client(song: dict) -> MagicMock:
    client = MagicMock()
    client.get_artists = AsyncMock(return_value=[{"id": "a1", "name": "A", "albumCount": 1}])
    client.get_album_list2 = AsyncMock(side_effect=[
        [{"id": "al1", "name": "Al", "artistId": "a1", "artist": "A", "songCount": 1}],
        [],
        [],  # `recent` listing used only by incremental sync
    ])
    client.get_album = AsyncMock(return_value={"album": {"id": "al1", "name": "Al", "song": [song]}})
    client.close = AsyncMock()
    return client


def _song(**overrides) -> dict:
    song = {
        "id": "t1", "title": "海闊天空", "parent": "al1", "artist": "Beyond",
        "artistId": "a1", "album": "Al", "duration": 324,
    }
    song.update(overrides)
    return song


class TestBuildTrackFallback:
    def test_local_mbid_fills_a_gap_in_upstream_tags(self):
        track = _build_track(_song(), {}, fallback_mbid="local-mbid")
        assert track.recording_mbid == "local-mbid"

    def test_upstream_mbid_wins_over_a_local_one(self):
        track = _build_track(_song(musicBrainzId="upstream-mbid"), {},
                             fallback_mbid="local-mbid")
        assert track.recording_mbid == "upstream-mbid"

    def test_no_mbid_anywhere_stays_none(self):
        track = _build_track(_song(), {})
        assert track.recording_mbid is None
        assert _build_track(_song(), {}, fallback_mbid="") is not None


class TestKnownRecordingMbidMap:
    def test_loads_only_rows_that_have_an_mbid(self, db):
        db.add(Track(id="t1", title="A", artist_name="A", recording_mbid="keep"))
        db.add(Track(id="t2", title="B", artist_name="B", recording_mbid=None))
        db.commit()
        assert _known_recording_mbids(db) == {"t1": "keep"}


class TestFullSyncPreservesBackfill:
    def _seed(self, db, mbid):
        db.add(User(id=1, username="sze", navidrome_url="http://nav",
                    navidrome_password="p"))
        db.add(Artist(id="a1", name="A"))
        db.add(Album(id="al1", name="Al", artist_id="a1", artist_name="A"))
        db.add(Track(id="t1", title="海闊天空", artist_name="Beyond",
                     album_id="al1", recording_mbid=mbid))
        db.commit()

    @pytest.mark.asyncio
    async def test_backfilled_mbid_survives_a_sync_without_upstream_tag(self, db, monkeypatch):
        self._seed(db, "keep-me")
        service = SyncService(_client(_song()), user_id=1)
        monkeypatch.setattr(service, "_sync_album_mbids", AsyncMock(return_value=0))
        stats = await service.full_sync(db)

        assert stats["tracks"] == 1
        assert db.get(Track, "t1").recording_mbid == "keep-me"

    @pytest.mark.asyncio
    async def test_upstream_tag_still_overwrites_when_present(self, db, monkeypatch):
        self._seed(db, "stale")
        service = SyncService(_client(_song(musicBrainzId="fresh")), user_id=1)
        monkeypatch.setattr(service, "_sync_album_mbids", AsyncMock(return_value=0))
        await service.full_sync(db)

        assert db.get(Track, "t1").recording_mbid == "fresh"
