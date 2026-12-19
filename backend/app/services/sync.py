"""Library sync service — pulls metadata from Navidrome into local SQLite cache."""
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from app.models.database import Artist, Album, Track, TrackAnnotation, SessionLocal
from app.services.navidrome import NavidromeClient

logger = logging.getLogger(__name__)

# Commit the track/annotation writes every N albums instead of holding one
# SQLite write transaction across all ~3,000 albums. Big enough to keep commit
# overhead negligible, small enough that the write lock is never held long.
SYNC_COMMIT_EVERY_ALBUMS = 25


class SyncService:
    def __init__(self, client: NavidromeClient, user_id: int):
        # Play counts / ratings / stars are per Subsonic account, so every sync
        # is attributed to exactly one user. There is deliberately no default:
        # a silent fallback would attribute one person's listening history to
        # another, which is the bug this refactor exists to remove.
        self.client = client
        self.user_id = user_id
        self.is_syncing = False
        self.last_sync: datetime | None = None
        self.last_stats: dict | None = None

    async def full_sync(self, db: Session) -> dict:
        """Full library sync: artists → albums → tracks, then prune vanished rows."""
        self.is_syncing = True
        stats = {
            "artists": 0, "albums": 0, "tracks": 0,
            "pruned_artists": 0, "pruned_albums": 0, "pruned_tracks": 0,
        }

        try:
            logger.info("Starting full library sync...")

            # 1. Sync artists
            seen_artist_ids: set = set()
            artists = await self.client.get_artists()
            for artist_data in artists:
                artist = Artist(
                    id=artist_data["id"],
                    name=artist_data.get("name", "Unknown"),
                    album_count=artist_data.get("albumCount", 0),
                    cover_art=artist_data.get("coverArt"),
                    last_synced=datetime.utcnow(),
                )
                db.merge(artist)
                seen_artist_ids.add(artist_data["id"])
                stats["artists"] += 1
            db.commit()
            logger.info(f"Synced {stats['artists']} artists")

            # 2. Sync albums — paginated fetch to handle large libraries
            seen_album_ids: set = set()
            offset = 0
            page_size = 500
            while True:
                albums = await self.client.get_album_list2(type_="alphabeticalByName", size=page_size, offset=offset)
                if not albums:
                    break
                for album_data in albums:
                    album = Album(
                        id=album_data["id"],
                        name=album_data.get("name", "Unknown"),
                        artist_id=album_data.get("artistId"),
                        artist_name=album_data.get("artist"),
                        year=album_data.get("year"),
                        genre=album_data.get("genre"),
                        cover_art=album_data.get("coverArt"),
                        song_count=album_data.get("songCount", 0),
                        play_count=album_data.get("playCount", 0),
                        rating=album_data.get("rating", 0),
                        created_at=_parse_datetime(album_data.get("created")),
                        last_synced=datetime.utcnow(),
                    )
                    db.merge(album)
                    seen_album_ids.add(album_data["id"])
                    stats["albums"] += 1
                db.commit()
                if len(albums) < page_size:
                    break
                offset += page_size
            logger.info(f"Synced {stats['albums']} albums")

            # 3. Sync tracks — iterate the albums Navidrome actually returned
            #    this run (not every album row in the DB, which may be stale).
            seen_track_ids: set = set()
            local_mbids = _known_recording_mbids(db)
            processed_albums = 0
            for album_id in sorted(seen_album_ids):
                try:
                    album_detail = await self.client.get_album(album_id)
                    album = album_detail.get("album", {})
                    for song_data in album.get("song", []):
                        db.merge(_build_track(
                            song_data, album,
                            fallback_mbid=local_mbids.get(song_data["id"]),
                        ))
                        # TrackAnnotation FKs tracks.id; SQLAlchemy's unit of
                        # work sorts by table dependency, so the track insert
                        # lands first within the same flush.
                        db.merge(_annotation_from_song(self.user_id, song_data))
                        seen_track_ids.add(song_data["id"])
                        stats["tracks"] += 1
                except Exception as e:
                    logger.warning(f"Failed to sync album {album_id}: {e}")
                    continue
                processed_albums += 1
                # Commit in batches: this loop touches ~30k rows and used to
                # hold one SQLite write transaction for its whole duration.
                # A background sync now runs every few hours, and a transaction
                # that long blocks any concurrent write ("database is locked").
                # Per-album commits would be 3,000 tiny transactions; every
                # SYNC_COMMIT_EVERY_ALBUMS keeps the lock short without that
                # churn.
                if processed_albums % SYNC_COMMIT_EVERY_ALBUMS == 0:
                    db.commit()
            db.commit()
            logger.info(f"Synced {stats['tracks']} tracks")

            # 4. Prune rows Navidrome no longer returns (children first).
            stats["pruned_tracks"] = _prune(db, Track, seen_track_ids)
            stats["pruned_albums"] = _prune(db, Album, seen_album_ids)
            stats["pruned_artists"] = _prune(db, Artist, seen_artist_ids)
            if any(stats[k] for k in ("pruned_tracks", "pruned_albums", "pruned_artists")):
                logger.info(
                    "Pruned %d tracks / %d albums / %d artists no longer in Navidrome",
                    stats["pruned_tracks"], stats["pruned_albums"], stats["pruned_artists"],
                )

            # 5. Enrichment: copy release-group MBIDs from Navidrome's own API.
            # Subsonic only exposes the release MBID, which is a different id
            # space and never matches Lidarr. Best-effort: a library sync that
            # succeeded must not be reported as failed because enrichment could
            # not run.
            stats["mbid_tagged"] = await self._sync_album_mbids(db)

            self.last_sync = datetime.utcnow()
            self.last_stats = stats
            return stats

        except Exception as e:
            db.rollback()
            logger.error(f"Full sync failed: {e}")
            raise
        finally:
            self.is_syncing = False

    async def _sync_album_mbids(self, db: Session) -> int:
        """Best-effort release-group MBID pass via Navidrome's native API.

        Returns the number of albums that ended up tagged. Any failure is logged
        and swallowed: this runs at the tail of a successful library sync, and
        losing an enrichment pass must not discard a sync that already worked.
        """
        from app.models.database import User
        from app.services.navidrome_native import NavidromeNative, sync_album_mbids

        user = db.get(User, self.user_id)
        if user is None:
            return 0

        native = NavidromeNative(user.navidrome_url, user.username,
                                 user.navidrome_password)
        try:
            stats = await sync_album_mbids(db, native)
            return stats.get("tagged", 0)
        except Exception as exc:  # noqa: BLE001 - enrichment is optional
            logger.warning("Album MBID enrichment skipped: %s", exc)
            return 0
        finally:
            await native.close()

    async def incremental_sync(self, db: Session) -> dict:
        """Incremental sync: only recently added albums/tracks."""
        self.is_syncing = True
        stats = {"albums": 0, "tracks": 0}

        try:
            logger.info("Starting incremental sync...")

            # Get recently added albums
            local_mbids = _known_recording_mbids(db)
            recent_albums = await self.client.get_album_list2(type_="newest", size=100)
            for album_data in recent_albums:
                album_id = album_data["id"]
                # Check if we already have this album
                existing = db.query(Album).filter(Album.id == album_id).first()
                if existing:
                    # Update metadata
                    existing.name = album_data.get("name", existing.name)
                    existing.play_count = album_data.get("playCount", existing.play_count)
                    existing.rating = album_data.get("rating", existing.rating)
                    existing.last_synced = datetime.utcnow()
                    stats["albums"] += 1
                    continue

                # New album — fetch full details
                try:
                    album_detail = await self.client.get_album(album_id)
                    album = Album(
                        id=album_data["id"],
                        name=album_data.get("name", "Unknown"),
                        artist_id=album_data.get("artistId"),
                        artist_name=album_data.get("artist"),
                        year=album_data.get("year"),
                        genre=album_data.get("genre"),
                        cover_art=album_data.get("coverArt"),
                        song_count=album_data.get("songCount", 0),
                        play_count=album_data.get("playCount", 0),
                        rating=album_data.get("rating", 0),
                        created_at=_parse_datetime(album_data.get("created")),
                        last_synced=datetime.utcnow(),
                    )
                    db.merge(album)
                    stats["albums"] += 1

                    # Sync tracks for this album
                    songs = album_detail.get("album", {}).get("song", [])
                    inner_album = album_detail.get("album", {})
                    for song_data in songs:
                        db.merge(_build_track(
                            song_data, inner_album,
                            fallback_mbid=local_mbids.get(song_data["id"]),
                        ))
                        db.merge(_annotation_from_song(self.user_id, song_data))
                        stats["tracks"] += 1
                except Exception as e:
                    logger.warning(f"Failed to sync new album {album_id}: {e}")
                    continue

            # Update play counts and ratings for existing tracks
            await self._update_play_counts(db)

            db.commit()
            self.last_sync = datetime.utcnow()
            logger.info(f"Incremental sync: {stats['albums']} albums, {stats['tracks']} tracks")
            return stats

        except Exception as e:
            db.rollback()
            logger.error(f"Incremental sync failed: {e}")
            raise
        finally:
            self.is_syncing = False

    async def _update_play_counts(self, db: Session):
        """Refresh play counts and ratings from recent albums.

        Play counts are per Subsonic account — the same library row has a
        different number for each listener — so this is deliberately scoped to
        self.user_id. Another user's sync must never overwrite these numbers,
        which is why the state goes to TrackAnnotation and not onto Track.
        """
        try:
            recent = await self.client.get_album_list2(type_="recent", size=50)
            for album_data in recent:
                album_id = album_data["id"]
                try:
                    album_detail = await self.client.get_album(album_id)
                    songs = album_detail.get("album", {}).get("song", [])
                    for song_data in songs:
                        # Annotation FKs tracks.id: skip songs the library
                        # sync has not stored yet or an FK violation aborts
                        # the whole batch.
                        exists = (
                            db.query(Track.id)
                            .filter(Track.id == song_data["id"])
                            .first()
                        )
                        if exists:
                            db.merge(_annotation_from_song(self.user_id, song_data))
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"Play count update failed: {e}")


def build_search_key(artist, title) -> str:
    """Normalized "<artist>|<title>" key for MBID-free track resolution.

    ListenBrainz listens always carry artist_name + track_name, so this key is
    what resolves the ~50% of the library that has no musicBrainzId. Applied
    identically at sync time and at query time — the two must never diverge.

    Strips accents (NFKD -> ASCII), lowercases, and drops every non-alphanumeric
    character so spacing/hyphen/slash differences do not break the match:
        ("AC/DC", "Back In Black") -> "acdc|backinblack"
        ("Röyksopp", "Some Resolve") -> "royksopp|someresolve"
    """
    return f"{_normalize_text(artist)}|{_normalize_text(title)}"


def _normalize_text(value) -> str:
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _annotation_from_song(user_id: int, song_data: dict) -> TrackAnnotation:
    """The per-listener half of a Navidrome song object."""
    return TrackAnnotation(
        user_id=user_id,
        track_id=song_data["id"],
        play_count=song_data.get("playCount", 0) or 0,
        rating=song_data.get("rating", 0) or 0,
        starred=_parse_starred(song_data.get("starred")),
        last_played_at=_parse_naive_utc(song_data.get("played")),
    )


def _known_recording_mbids(db: Session) -> dict[str, str]:
    """Recording MBIDs already stored locally, keyed by track id.

    Loaded once per sync so the track loop can keep an offline backfill alive
    without a SELECT per track. Only rows that have one are returned; the map
    is a plain dict of strings so it stays valid across the batch commits.
    """
    rows = (
        db.query(Track.id, Track.recording_mbid)
        .filter(Track.recording_mbid.isnot(None))
        .all()
    )
    return {track_id: mbid for track_id, mbid in rows if track_id and mbid}


def _build_track(song_data: dict, album: dict,
                 *, fallback_mbid: str | None = None) -> Track:
    """Build a Track from a Subsonic song dict.

    Single construction site for both full and incremental sync so the MBID /
    search_key logic cannot drift between the two paths.

    `album` is the inner album dict from a getAlbum response
    ({"album": {...}}), used as a fallback for album_name.

    `fallback_mbid` is the recording MBID already held locally (from an offline
    backfill, e.g. a MusicBrainz match for a file Navidrome has no tags for).
    Upstream wins whenever Navidrome supplies one; the local id only fills the
    gap. Without this, `db.merge` would reset every backfilled id to NULL on
    the next sync.

    Library metadata only: play_count / rating / starred / last_played_at are
    per Subsonic account, so they are captured separately by
    `_annotation_from_song` and stored on TrackAnnotation.
    """
    title = song_data.get("title")
    artist = song_data.get("artist")
    mbid = (song_data.get("musicBrainzId") or "").strip() or None
    if mbid is None:
        mbid = fallback_mbid or None
    return Track(
        id=song_data["id"],
        title=title or "Unknown",
        album_id=song_data.get("parent"),
        album_name=song_data.get("album", album.get("name", "")),
        artist_id=song_data.get("artistId"),
        artist_name=artist,
        genre=song_data.get("genre"),
        year=song_data.get("year"),
        duration=song_data.get("duration"),
        track_number=song_data.get("track"),
        disc_number=song_data.get("discNumber"),
        created_at=_parse_datetime(song_data.get("created")),
        last_synced=datetime.utcnow(),
        recording_mbid=mbid,
        search_key=build_search_key(artist, title),
    )


def _prune(db: Session, model, seen_ids: set) -> int:
    """Delete rows of `model` whose id was not returned by Navidrome this run.

    A full sync is an authoritative snapshot, so vanished rows must go. When
    Navidrome re-scans a library it can reassign song IDs; without this, the old
    rows linger forever. That is not cosmetic — they land in `tracks.search_key`,
    so the ListenBrainz resolver can match a dead ID, and duplicate keys make it
    ambiguous which copy is live.

    Refuses to run on an empty `seen_ids`: an empty or failed fetch must never
    wipe the local library.
    """
    if not seen_ids:
        logger.warning("Prune skipped for %s: nothing seen this run", model.__name__)
        return 0

    existing = [row[0] for row in db.query(model.id).all()]
    stale = [row_id for row_id in existing if row_id not in seen_ids]
    if not stale:
        return 0

    deleted = 0
    # Batch the IN clause: SQLite caps bound parameters well below library size.
    for start in range(0, len(stale), 500):
        batch = stale[start:start + 500]
        deleted += db.query(model).filter(model.id.in_(batch)).delete(
            synchronize_session=False
        )
    db.commit()
    logger.info("Pruned %d stale %s row(s)", deleted, model.__name__)
    return deleted


def _parse_datetime(value) -> datetime | None:
    """Parse Navidrome datetime string to Python datetime."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    # Navidrome returns ISO format like "2024-01-15T10:30:00Z"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _parse_starred(value) -> bool:
    """Navidrome returns datetime string for starred items, False otherwise."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value:
        return True
    return False


def _parse_naive_utc(value) -> datetime | None:
    """Parse Navidrome's `played` timestamp into a naive UTC datetime.

    Subsonic returns e.g. ``2026-10-02T01:22:45.697086102Z``. SQLite's DATETIME
    type silently drops tzinfo on write, so an aware datetime would read back
    naive and blow up when compared to `datetime.utcnow()`. Normalising at the
    boundary keeps every stored timestamp comparable.

    Also tolerates >6 fractional digits (Python's `fromisoformat` rejects 9).
    """
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            # Truncate over-long fractional seconds and retry once.
            match = re.match(r"^(.*\.\d{6})\d*(\+\d{2}:\d{2})?$", text)
            if not match:
                return None
            try:
                parsed = datetime.fromisoformat(match.group(1) + (match.group(2) or ""))
            except ValueError:
                return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed
