"""Criteria-based playlist building (POST /api/playlists/build).

Runs against real in-memory SQLite: the whole point of `services/playlist_build`
is the SQL over `tracks` + `track_annotations`, so mocking the queries would test
nothing. Play state is per user, so fixtures write annotations — never the legacy
`Track.play_count` column, which sync stopped writing.
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.main import app
from app.models.database import Base, GeneratedPlaylist, Track, TrackAnnotation, User, get_db
from app.models.schemas import PlaylistBuildRequest
from app.routers.auth import get_navidrome_client
from app.services import playlist_build
from app.services.auth import create_access_token
from app.services.playlist_build import build_playlist
from app.services.similarity import SimilarResult


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def user(db):
    u = User(id=1, username="sze", display_name="sze",
             navidrome_url="http://nav", navidrome_password="pw")
    db.add(u)
    db.commit()
    return u


def add_track(db, track_id, *, artist_id="ar1", artist="Artist", genre="Alternative Rock",
              year=1995, plays=0, last_played_days=None, duration=240, user_id=1,
              album_id="al1", annotate=True):
    db.add(Track(
        id=track_id, title=f"Title {track_id}", album_id=album_id,
        album_name=f"Album {track_id}", artist_id=artist_id, artist_name=artist,
        genre=genre, year=year, duration=duration,
    ))
    if annotate:
        db.add(TrackAnnotation(
            user_id=user_id, track_id=track_id, play_count=plays,
            last_played_at=(datetime.utcnow() - timedelta(days=last_played_days)
                            if last_played_days is not None else None),
        ))
    db.commit()


def spec(**kwargs) -> PlaylistBuildRequest:
    kwargs.setdefault("name", "Rainy Sunday")
    return PlaylistBuildRequest(**kwargs)


async def build(db, s, **kwargs):
    kwargs.setdefault("client", MagicMock())
    return await build_playlist(db, 1, s, **kwargs)


# ── criteria ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_genre_and_year_filters_narrow_the_pool(db, user):
    add_track(db, "a", genre="Alternative Rock", year=1995)
    add_track(db, "b", genre="Grunge", year=1992)
    add_track(db, "c", genre="Pop", year=1995)
    add_track(db, "d", genre="Alternative Rock", year=2010)

    out = await build(db, spec(size=10, genres=["alternative", "grunge"],
                               year_min=1990, year_max=1999))

    assert sorted(out.track_ids) == ["a", "b"]
    assert out.source_used == "criteria"


@pytest.mark.asyncio
async def test_known_familiarity_needs_five_plays(db, user):
    add_track(db, "hot", plays=9)
    add_track(db, "warm", plays=5)
    add_track(db, "cold", plays=4)

    out = await build(db, spec(size=10, familiarity="known"))

    assert sorted(out.track_ids) == ["hot", "warm"]


@pytest.mark.asyncio
async def test_unplayed_only_ignores_played_tracks(db, user):
    add_track(db, "new", plays=0)
    add_track(db, "old", plays=3)

    out = await build(db, spec(size=10, unplayed_only=True))

    assert out.track_ids == ["new"]


@pytest.mark.asyncio
async def test_exclude_played_last_days_drops_recent_plays(db, user):
    add_track(db, "recent", plays=2, last_played_days=3)
    add_track(db, "stale", plays=2, last_played_days=90)
    add_track(db, "never", plays=0)

    out = await build(db, spec(size=10, exclude_played_last_days=30))

    assert sorted(out.track_ids) == ["never", "stale"]


@pytest.mark.asyncio
async def test_size_is_respected_and_never_exceeded(db, user):
    for i in range(30):
        add_track(db, f"t{i:02d}", artist_id=f"ar{i % 7}")
    out = await build(db, spec(size=12))
    assert len(out.track_ids) == 12
    assert len(set(out.track_ids)) == 12


@pytest.mark.asyncio
async def test_the_same_spec_twice_gives_the_same_playlist(db, user):
    for i in range(40):
        add_track(db, f"t{i:02d}", artist_id=f"ar{i % 9}")

    first = await build(db, spec(size=15))
    second = await build(db, spec(size=15))

    assert first.track_ids == second.track_ids
    assert first.build_id == second.build_id


@pytest.mark.asyncio
async def test_diversity_high_spreads_artists_further(db, user):
    """20 tracks by 2 artists: 'high' must not hand the whole playlist to one."""
    for i in range(20):
        add_track(db, f"t{i:02d}", artist_id="ar1" if i % 2 else "ar2")
    out = await build(db, spec(size=10, diversity="high"))
    artists = {t.artist_id for t in out.tracks}
    assert len(artists) == 2


@pytest.mark.asyncio
async def test_duration_max_trims_the_tail(db, user):
    for i in range(10):
        add_track(db, f"t{i:02d}", duration=600)   # 10 minutes each
    out = await build(db, spec(size=10, duration_max=1800))
    assert len(out.track_ids) <= 3


@pytest.mark.asyncio
async def test_deep_requires_a_played_artist(db, user):
    """'deep' is unplayed-by-an-artist-you-play, not merely unplayed."""
    add_track(db, "played", artist_id="ar1", plays=6)
    add_track(db, "unplayed_known_artist", artist_id="ar1", plays=0)
    add_track(db, "unplayed_stranger", artist_id="ar2", plays=0)

    out = await build(db, spec(size=10, familiarity="deep"))

    assert out.track_ids == ["unplayed_known_artist"]


@pytest.mark.asyncio
async def test_deep_with_no_history_says_so(db, user):
    add_track(db, "t1", plays=0)
    out = await build(db, spec(size=10, familiarity="deep"))
    assert out.track_ids == []
    assert any("no played artists" in w for w in out.warnings)


@pytest.mark.asyncio
async def test_empty_match_returns_a_warning_not_an_exception(db, user):
    add_track(db, "t1", genre="Pop", year=2020)
    out = await build(db, spec(size=5, genres=["zydeco"]))
    assert out.tracks == []
    assert "nothing matched" in out.warnings[-1]


@pytest.mark.asyncio
async def test_invalid_spec_values_are_rejected(db, user):
    with pytest.raises(ValueError):
        await build(db, spec(similarity="deezer"))
    with pytest.raises(ValueError):
        await build(db, spec(diversity="extreme"))
    with pytest.raises(ValueError):
        await build(db, spec(size=0))


# ── seeded ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_seeded_build_uses_similarity_and_puts_seeds_first(db, user, monkeypatch):
    add_track(db, "seed", plays=8)
    add_track(db, "sim1", plays=1)
    add_track(db, "sim2", plays=2)

    monkeypatch.setattr(playlist_build, "similar_track_ids", AsyncMock(
        return_value=SimilarResult(ids=["sim1", "sim2"], source="listenbrainz")
    ))

    out = await build(db, spec(size=5, seed_tracks=["seed"]))

    assert out.track_ids[0] == "seed"
    assert set(out.track_ids) == {"seed", "sim1", "sim2"}
    assert out.source_used == "listenbrainz"


@pytest.mark.asyncio
async def test_seeded_build_falls_back_to_criteria_when_similarity_is_empty(
        db, user, monkeypatch):
    add_track(db, "seed", plays=8)
    add_track(db, "cousin", plays=1, artist_id="ar9", genre="Alternative Rock")
    add_track(db, "stranger", plays=1, artist_id="ar2", genre="Pop")
    monkeypatch.setattr(playlist_build, "similar_track_ids", AsyncMock(
        return_value=SimilarResult(ids=[], source="none")
    ))

    out = await build(db, spec(size=5, seed_tracks=["seed"]))

    # The fallback stays related to the seed (same genre) instead of returning
    # arbitrary library tracks, and the seed itself leads.
    assert out.track_ids[0] == "seed"
    assert "stranger" not in out.track_ids
    assert "cousin" in out.track_ids
    assert out.source_used == "criteria-fallback"
    assert any("no similar tracks" in w for w in out.warnings)


@pytest.mark.asyncio
async def test_unknown_seed_track_is_reported_not_fatal(db, user):
    add_track(db, "real", plays=2)
    out = await build(db, spec(size=5, seed_tracks=["ghost"]))
    assert any("not in the local library" in w for w in out.warnings)


# ── endpoints ────────────────────────────────────────────────────────────────

def auth_header(user):
    token = create_access_token(
        data={"sub": user.username, "url": user.navidrome_url, "uid": user.id}
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(db, user):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_navidrome_client] = lambda: MagicMock()
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_navidrome_client, None)


def test_build_endpoint_previews_without_writing(client, db, user):
    add_track(db, "t1", genre="Grunge", year=1993)

    response = client.post("/api/playlists/build", headers=auth_header(user), json={
        "name": "Preview", "size": 5, "genres": ["grunge"],
    })

    assert response.status_code == 200
    body = response.json()
    assert body["track_count"] == 1
    assert body["tracks"][0]["id"] == "t1"
    assert body["build_id"]
    assert db.query(GeneratedPlaylist).count() == 0, "build must not write"


def test_build_endpoint_404s_with_the_reason(client, db, user):
    add_track(db, "t1", genre="Pop", year=2020)
    response = client.post("/api/playlists/build", headers=auth_header(user), json={
        "name": "Nothing", "size": 5, "genres": ["zydeco"],
    })
    assert response.status_code == 404
    assert "nothing matched" in response.json()["detail"]


def test_push_records_a_local_row_for_a_new_name(client, db, user):
    """The aging penalty and the cooldown read this table; a playlist that only
    exists in Navidrome is invisible to them."""
    fake = app.dependency_overrides[get_navidrome_client] and MagicMock()
    fake.create_playlist = AsyncMock(return_value={"playlist": {"id": "np1"}})
    fake.update_playlist = AsyncMock(return_value={"playlist": {"id": "np1"}})
    app.dependency_overrides[get_navidrome_client] = lambda: fake

    response = client.post("/api/playlists/push", headers=auth_header(user), json={
        "name": "Chat Build", "track_ids": ["t1", "t2"],
    })

    assert response.status_code == 200
    row = db.query(GeneratedPlaylist).filter(GeneratedPlaylist.name == "Chat Build").one()
    assert row.owner_id == user.id
    assert row.navidrome_playlist_id == "np1"
    assert row.track_count == 2


def test_push_updates_in_place_rather_than_duplicating(client, db, user):
    fake = MagicMock()
    fake.create_playlist = AsyncMock(return_value={"playlist": {"id": "np1"}})
    fake.update_playlist = AsyncMock(return_value={"playlist": {"id": "np1"}})
    app.dependency_overrides[get_navidrome_client] = lambda: fake

    for ids in (["t1"], ["t1", "t2"]):
        response = client.post("/api/playlists/push", headers=auth_header(user), json={
            "name": "Chat Build", "track_ids": ids,
        })
        assert response.status_code == 200

    assert db.query(GeneratedPlaylist).filter(
        GeneratedPlaylist.name == "Chat Build").count() == 1
    fake.update_playlist.assert_awaited()   # second push replaced, not recreated


def test_push_refuses_an_empty_playlist(client, db, user):
    app.dependency_overrides[get_navidrome_client] = lambda: MagicMock()
    response = client.post("/api/playlists/push", headers=auth_header(user), json={
        "name": "Empty", "track_ids": [],
    })
    assert response.status_code == 400
