"""The periodic library sync, and its registration.

Play counts and last_played_at are only written by a sync. Until this job
existed the only triggers were login and `POST /api/auth/sync`, so a user who
stayed logged in kept a mirror that was days stale (live Navidrome: 19 plays,
local annotations: 10). These tests pin registration and tenant isolation.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import library_sync, scheduler


@pytest.fixture
def _reset_scheduler_ref():
    original = scheduler._scheduler
    scheduler._scheduler = None
    try:
        yield
    finally:
        scheduler._scheduler = original


class TestRegistration:
    def test_registers_interval_job_with_guards(self, _reset_scheduler_ref):
        sched = MagicMock()
        scheduler._scheduler = sched

        assert scheduler.add_library_sync_job() is True

        args, kwargs = sched.add_job.call_args
        assert kwargs["trigger"] == "interval"
        assert kwargs["hours"] == scheduler.LIBRARY_SYNC_HOURS
        assert kwargs["id"] == scheduler.LIBRARY_SYNC_JOB_ID
        assert kwargs["coalesce"] is True
        assert kwargs["max_instances"] == 1
        assert kwargs["replace_existing"] is True
        assert args[0] is library_sync.sync_all_users_job

    def test_returns_false_when_scheduler_is_not_running(self, _reset_scheduler_ref):
        assert scheduler.add_library_sync_job() is False

    def test_sync_interval_is_hours_not_minutes(self):
        # The request reconciler runs every 5 minutes; a full library sync must
        # not run at that cadence.
        assert scheduler.LIBRARY_SYNC_HOURS >= 1


class TestSyncAllUsers:
    @pytest.mark.asyncio
    async def test_one_users_failure_does_not_stop_the_rest(self, monkeypatch):
        class FakeSession:
            def query(self, *a, **k):
                m = MagicMock()
                m.all.return_value = [(1,), (2,)]
                return m

            def close(self):
                pass

            def rollback(self):
                pass

        monkeypatch.setattr(library_sync, "SessionLocal", FakeSession)
        monkeypatch.setattr(library_sync, "build_client", lambda db, uid: MagicMock())

        calls = []

        class FakeSync:
            def __init__(self, client, user_id):
                self.user_id = user_id

            async def full_sync(self, db):
                calls.append(self.user_id)
                if self.user_id == 1:
                    raise RuntimeError("navidrome 500")
                return {"tracks": 42}

        monkeypatch.setattr(library_sync, "SyncService", FakeSync)

        stats = await library_sync.sync_all_users_job()

        assert calls == [1, 2]
        assert "error" in stats[1]
        assert stats[2] == {"tracks": 42}

    @pytest.mark.asyncio
    async def test_listing_users_never_raises_out_of_the_job(self, monkeypatch):
        class BrokenSession:
            def query(self, *a, **k):
                raise RuntimeError("db gone")

            def close(self):
                pass

        monkeypatch.setattr(library_sync, "SessionLocal", BrokenSession)

        stats = await library_sync.sync_all_users_job()

        assert "error" in stats
