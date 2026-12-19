"""Recent listening must actually reach the recency trigger's seeds.

Production logged `1000 candidate(s) ... + 0 seed(s) (of 124 listens)` on every
run: the CF recommendation rows filled `entries` first and the per-listen seed
loop broke on `len(entries) >= LB_CANDIDATE_TARGET` before its first
iteration. Two other gaps sat behind it — the seed budget was newest-first so
one long session crowded out the rest of the week, and most recent listens
carry no recording MBID at all. These tests pin the fixes.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.database import Base, Track, TrackAnnotation, User
import app.services.scheduler as scheduler


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _listen(i: int, mbid: str | None = "auto") -> dict:
    return {
        "artist": f"Artist {i}",
        "title": f"Track {i}",
        "recording_mbid": f"m{i}" if mbid == "auto" else mbid,
    }


class TestSpreadRecentSeeds:
    def test_drops_listens_without_an_mbid(self):
        listens = [_listen(0, "m0"), _listen(1, None), _listen(2, "m2")]
        seeds = scheduler._spread_recent_seeds(listens, limit=10)
        assert [s["recording_mbid"] for s in seeds] == ["m0", "m2"]

    def test_collapses_repeat_spins_of_one_recording(self):
        listens = [_listen(0, "same"), _listen(1, "other"), _listen(2, "same")]
        seeds = scheduler._spread_recent_seeds(listens, limit=10)
        assert [s["recording_mbid"] for s in seeds] == ["same", "other"]

    def test_samples_across_the_whole_window_not_just_the_newest(self):
        listens = [_listen(i) for i in range(100)]
        seeds = scheduler._spread_recent_seeds(listens, limit=10)
        mbids = [s["recording_mbid"] for s in seeds]
        assert len(seeds) == 10
        assert mbids[0] == "m0"
        # The oldest stretch of the window is represented: a 4-day-old play is
        # not crowded out by this afternoon's session.
        assert any(int(m[1:]) >= 85 for m in mbids), mbids

    def test_returns_everything_when_under_the_limit(self):
        listens = [_listen(i) for i in range(3)]
        assert len(scheduler._spread_recent_seeds(listens, limit=10)) == 3


class TestGatherLbCandidates:
    def _lb(self, listens, recs, similar):
        lb = MagicMock()
        lb.get_recent_listens = AsyncMock(return_value=listens)
        lb.get_recommendations = AsyncMock(return_value=list(recs))
        lb.get_similar_recordings = AsyncMock(
            side_effect=lambda mbid: similar.get(mbid, [])
        )
        lb.close = AsyncMock()
        return lb

    def _wire(self, monkeypatch, lb):
        monkeypatch.setattr(scheduler, "get_listenbrainz_config", lambda db, uid: MagicMock())
        monkeypatch.setattr(scheduler, "ListenBrainzClient", lambda *a, **k: lb)
        monkeypatch.setattr(scheduler, "get_cached_similar", lambda db, mbid: None)
        monkeypatch.setattr(scheduler, "put_similar", lambda *a, **k: None)
        monkeypatch.setattr(scheduler, "get_cached_recommendations", lambda db, uid: None)
        monkeypatch.setattr(scheduler, "put_recommendations", lambda *a, **k: None)

    @pytest.mark.asyncio
    async def test_recent_listens_seed_even_when_cf_recommendations_exist(self, monkeypatch):
        listens = [_listen(i) for i in range(50)]
        recs = [{"recording_mbid": f"rec{i}"} for i in range(1000)]
        similar = {f"m{i}": [{"artist_name": "Neighbour", "track_name": f"N{i}",
                              "recording_mbid": f"n{i}"}] for i in range(50)}
        lb = self._lb(listens, recs, similar)
        self._wire(monkeypatch, lb)

        entries = await scheduler._gather_lb_candidates(MagicMock(), MagicMock(), 1)

        # Seed rows come FIRST, so callers seeding Navidrome similarity from the
        # top of the list use this week's listening rather than a CF profile.
        assert entries[0]["recording_mbid"].startswith("n")
        assert entries[0]["artist"] == "Neighbour"
        assert lb.get_similar_recordings.await_count == scheduler.LB_SEED_LIMIT

    @pytest.mark.asyncio
    async def test_cf_rows_are_capped_so_they_cannot_swamp_seeds(self, monkeypatch):
        listens = [_listen(i) for i in range(30)]
        recs = [{"recording_mbid": f"rec{i}"} for i in range(1000)]
        similar = {f"m{i}": [] for i in range(30)}
        lb = self._lb(listens, recs, similar)
        self._wire(monkeypatch, lb)

        entries = await scheduler._gather_lb_candidates(MagicMock(), MagicMock(), 1)

        rec_entries = [e for e in entries if e["recording_mbid"].startswith("rec")]
        assert len(rec_entries) == scheduler.LB_RECOMMENDATION_LIMIT

    @pytest.mark.asyncio
    async def test_lb_requests_the_full_window_in_one_call(self, monkeypatch):
        lb = self._lb([], [], {})
        self._wire(monkeypatch, lb)
        await scheduler._gather_lb_candidates(MagicMock(), MagicMock(), 1)
        lb.get_recent_listens.assert_awaited_once_with(
            days=scheduler.LB_RECENCY_DAYS, count=1000
        )


class TestLocalPlaySeeds:
    def _seed_db(self, db, count: int = 40, days: int = 0):
        db.add(User(id=1, username="sze", navidrome_url="http://nav", navidrome_password="p"))
        now = datetime.utcnow()
        for i in range(count):
            db.add(Track(id=f"t{i}", title=f"Song {i}", artist_name="Artist"))
            db.add(TrackAnnotation(
                user_id=1, track_id=f"t{i}", play_count=1,
                last_played_at=now - timedelta(hours=i),
            ))
        db.commit()

    def test_samples_recent_plays_across_the_window(self, db):
        self._seed_db(db, count=40)
        seeds = scheduler._local_play_seeds(db, 1, limit=10)
        assert len(seeds) == 10
        assert seeds[0] == "t0"
        # Plays from earlier in the day still get a seed instead of the newest
        # ten minute-ago plays taking the whole budget.
        assert any(int(s[1:]) >= 30 for s in seeds), seeds

    def test_ignores_plays_outside_the_window(self, db):
        db.add(User(id=1, username="sze", navidrome_url="http://nav", navidrome_password="p"))
        db.add(Track(id="old", title="Old", artist_name="A"))
        db.add(Track(id="new", title="New", artist_name="A"))
        db.add(TrackAnnotation(
            user_id=1, track_id="old", play_count=5,
            last_played_at=datetime.utcnow() - timedelta(days=scheduler.LOCAL_PLAY_WINDOW_DAYS + 3),
        ))
        db.add(TrackAnnotation(
            user_id=1, track_id="new", play_count=1, last_played_at=datetime.utcnow(),
        ))
        db.commit()
        assert scheduler._local_play_seeds(db, 1) == ["new"]

    def test_scopes_seeds_to_the_calling_user(self, db):
        self._seed_db(db, count=3)
        db.add(User(id=2, username="rebecca", navidrome_url="http://nav", navidrome_password="p"))
        db.add(Track(id="hers", title="Hers", artist_name="A"))
        db.add(TrackAnnotation(user_id=2, track_id="hers", play_count=1,
                               last_played_at=datetime.utcnow()))
        db.commit()
        assert "hers" not in scheduler._local_play_seeds(db, 1)

    @pytest.mark.asyncio
    async def test_similarity_pools_stay_split_by_source(self, monkeypatch, db):
        self._seed_db(db, count=5)
        result = SimpleNamespace(
            ids=["a", "b", "c"], per_source={"listenbrainz": 1, "navidrome": 2},
            ids_by_source={"listenbrainz": ["a"], "navidrome": ["b", "c"]},
        )
        fake = AsyncMock(return_value=result)
        import app.services.similarity as similarity
        monkeypatch.setattr(similarity, "similar_track_ids", fake)

        pools = await scheduler._gather_local_play_similarity(db, MagicMock(), 1)

        assert pools == {"listenbrainz": ["a"], "navidrome": ["b", "c"]}
        _, kwargs = fake.call_args
        assert kwargs["source"] == "auto"
        assert kwargs["limit_per_seed"] == scheduler.LOCAL_PLAY_SIMILAR_LIMIT
