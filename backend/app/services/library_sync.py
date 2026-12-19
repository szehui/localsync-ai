"""Periodic library refresh for every tenant.

Play counts, last-played timestamps and the track list only move when a sync
runs. Sync used to happen only on login or on an explicit
``POST /api/auth/sync``, so a user who stayed logged in kept a frozen mirror —
measured live, Navidrome reported 19 plays across the Cantopop playlist's
tracks while the local annotations held 10, six days after the last sync.
Heavy rotation, library mixes and the recency trigger's local-play seeds all
read those annotations.

Each tenant gets its own session and client because users may point at
different Navidrome servers, and one user's failure is logged and skipped so
it cannot stop the rest.
"""
import logging

from app.models.database import SessionLocal, User
from app.services.sync import SyncService
from app.services.users import build_client

logger = logging.getLogger(__name__)


async def sync_all_users_job() -> dict:
    """APScheduler entry: full-sync every user's library mirror.

    A background job must never take the scheduler down, so every exception is
    logged and swallowed here rather than propagated.
    """
    stats: dict[int, dict] = {}

    db = SessionLocal()
    try:
        user_ids = [row[0] for row in db.query(User.id).all()]
    except Exception as exc:  # noqa: BLE001 - never propagate out of a job
        logger.error("Scheduled library sync: could not list users: %s", exc)
        return {"error": str(exc)}
    finally:
        db.close()

    for user_id in user_ids:
        user_db = SessionLocal()
        client = None
        try:
            client = build_client(user_db, user_id)
            service = SyncService(client, user_id)
            stats[user_id] = await service.full_sync(user_db)
            logger.info("Scheduled library sync for user %s: %s", user_id, stats[user_id])
        except Exception as exc:  # noqa: BLE001 - one user must not stop the rest
            logger.warning("Scheduled library sync failed for user %s: %s", user_id, exc)
            try:
                user_db.rollback()
            except Exception:  # noqa: BLE001
                pass
            stats[user_id] = {"error": str(exc)}
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    pass
            user_db.close()

    return stats
