"""Seed-track similarity across the three sources, resolved to local track ids.

This module exists so that both the scheduler (background triggers) and the
playlists router (interactive builds) can ask "what sounds like this track?"
without one importing the other. The scheduler owns the APScheduler job
registry; a request handler must not drag that in.

Source ladder, matching what the heavy_rotation trigger already does:

1. **listenbrainz** — Labs ``/similar-recordings/json`` for the seed's
   ``Track.recording_mbid``. Cached 7 days per recording (global, not per-user:
   neighbours of a recording are a property of the recording). Neighbours are
   matched back to the local library by MBID first, then by the normalized
   ``artist|title`` search key, then — capped — by a Navidrome search. Labs
   needs no authentication, so this works for a user who never linked an
   account.
2. **navidrome** — Subsonic ``getSimilarSongs2``. Local and free, but low
   quality; it is the fallback, not the primary.
3. **lastfm** — ``track.getSimilar`` when an API key is configured, resolved to
   local ids through Navidrome search.

A seed with no ``recording_mbid`` cannot use ListenBrainz at all (one Labs call
needs a MBID). That is not an error: the ladder simply moves to the next rung
for that seed.
"""
import logging
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models.database import Track
from app.services.lb_cache import get_cached_similar, put_similar
from app.services.listenbrainz import ListenBrainzClient
from app.services.navidrome import NavidromeClient
from app.services.resolver import resolve_entries

logger = logging.getLogger(__name__)

# Navidrome search3 calls spent resolving entries that no local index matched.
# Capped because each one is a network round trip and the tail is mostly
# recordings the library genuinely does not hold.
LB_SEARCH_FALLBACK_CAP = 10

SOURCES = ("auto", "listenbrainz", "navidrome", "lastfm")


@dataclass
class SimilarResult:
    """Resolved similar tracks plus which source actually produced them.

    ``source`` is what worked, so a caller can be honest with the user instead
    of claiming ListenBrainz quality when the fallback ran. On a mixed run it is
    the rung that contributed the most ids. ``ids_by_source`` keeps the same
    ids split per rung, for callers that feed each rung into a separate pool.
    """

    ids: list[str] = field(default_factory=list)
    source: str = "none"
    per_source: dict[str, int] = field(default_factory=dict)
    ids_by_source: dict[str, list[str]] = field(default_factory=dict)


# ── ListenBrainz ─────────────────────────────────────────────────────────────

def entry_from_similar(row: dict) -> dict | None:
    """Normalize a Labs similar-recordings row into a resolver entry."""
    artist = (row.get("artist_credit_name") or row.get("artist_name") or "").strip()
    title = (row.get("recording_name") or row.get("track_name") or "").strip()
    mbid = (row.get("recording_mbid") or "").strip() or None
    if not mbid and not (artist and title):
        return None
    return {"artist": artist, "title": title, "recording_mbid": mbid}


async def resolve_via_search(client: NavidromeClient, unresolved,
                             cap: int = LB_SEARCH_FALLBACK_CAP) -> list[str]:
    """Last resort: ask Navidrome to search for entries nothing else matched.

    Capped because each call hits Navidrome, and MBID-only entries (no names)
    have nothing to search on anyway.
    """
    found: list[str] = []
    for entry in unresolved[:cap]:
        artist = (entry.get("artist") or "").strip()
        title = (entry.get("title") or "").strip()
        if not artist or not title:
            continue
        try:
            result = await client.search(
                f"{artist} {title}", artist_count=0, album_count=0, song_count=1,
            )
            songs = (result or {}).get("searchResult3", {}).get("song", [])
            if songs:
                found.append(songs[0]["id"])
        except Exception as e:
            logger.debug("search fallback failed for '%s - %s': %s", artist, title, e)
    return found


async def lb_similar_for_track(
    db: Session,
    lb: ListenBrainzClient,
    client: NavidromeClient,
    song_id: str,
    limit: int = 20,
) -> list[str]:
    """ListenBrainz similar tracks for one local track, resolved to local ids.

    Requires the track's recording MBID from the local index (captured at sync
    time), so this costs one Labs call at most — cached for 7 days.
    """
    row = db.query(Track).filter(Track.id == song_id).first()
    mbid = (getattr(row, "recording_mbid", None) or "").strip() if row else ""
    if not mbid:
        return []

    try:
        rows = get_cached_similar(db, mbid)
        if rows is None:
            rows = await lb.get_similar_recordings(mbid)
            put_similar(db, mbid, rows)
    except Exception as e:
        logger.warning("ListenBrainz similarity failed for track %s: %s", song_id, e)
        return []

    entries = [entry for entry in (entry_from_similar(r) for r in rows) if entry]
    if not entries:
        return []

    ids, unresolved = resolve_entries(db, entries)
    ids.extend(await resolve_via_search(client, unresolved))
    return list(dict.fromkeys(ids))[:limit]


# ── the ladder ───────────────────────────────────────────────────────────────

async def _navidrome_similar(client: NavidromeClient, track_id: str,
                             limit: int) -> list[str]:
    try:
        songs = await client.get_similar_songs2(track_id, count=max(limit, 20))
    except Exception as e:
        logger.warning("Navidrome similarity failed for track %s: %s", track_id, e)
        return []
    return [s["id"] for s in (songs or []) if s.get("id") and s["id"] != track_id][:limit]


async def _lastfm_similar(db: Session, client: NavidromeClient, track_id: str,
                          lastfm, limit: int) -> list[str]:
    """Last.fm neighbours for one seed, resolved through Navidrome search.

    Capped hard: every candidate is a search3 call, and Last.fm's tail is
    mostly music the library does not hold.
    """
    if lastfm is None:
        return []
    row = db.query(Track).filter(Track.id == track_id).first()
    if row is None:
        return []
    try:
        neighbours = await lastfm.get_similar(row.artist_name or "", row.title, limit=50)
    except Exception as e:
        logger.warning("Last.fm similarity failed for track %s: %s", track_id, e)
        return []

    found: list[str] = []
    for n in neighbours[:15]:
        artist = (n.get("artist") or {}).get("#text", "")
        title = n.get("name", "")
        if not artist or not title:
            continue
        try:
            result = await client.search(
                f"{artist} {title}", artist_count=0, album_count=0, song_count=1,
            )
            songs = (result or {}).get("searchResult3", {}).get("song", [])
            if songs and songs[0]["id"] != track_id:
                found.append(songs[0]["id"])
        except Exception:
            continue
        if len(found) >= limit:
            break
    return found


async def similar_track_ids(
    db: Session,
    client: NavidromeClient,
    track_ids: list[str],
    *,
    source: str = "auto",
    limit_per_seed: int = 20,
    lb_client: ListenBrainzClient | None = None,
    lastfm_client=None,
) -> SimilarResult:
    """Similar local track ids for a set of seed tracks.

    ``source="auto"`` walks the ladder per seed: ListenBrainz, then Navidrome,
    then Last.fm. An explicit source is tried alone (and may legitimately return
    nothing). Seeds themselves are never in the output.

    An unauthenticated ``ListenBrainzClient`` is created when none is passed,
    because the Labs endpoint needs no token — that is what makes ListenBrainz
    similarity available to a household member who never linked an account.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown similarity source: {source!r}")

    seeds = [t for t in dict.fromkeys(track_ids) if t]
    if not seeds:
        return SimilarResult()

    owns_lb: ListenBrainzClient | None = None
    lb = lb_client
    if lb is None and source in ("auto", "listenbrainz"):
        # Labs accepts unauthenticated calls; an empty token is deliberate.
        lb = ListenBrainzClient(user_token="", username="")
        owns_lb = lb

    counts: dict[str, int] = {}
    ids_by_source: dict[str, list[str]] = {}
    collected: list[str] = []
    seen: set[str] = set(seeds)

    def _add(ids: list[str], label: str) -> None:
        added = 0
        for sid in ids:
            if sid in seen:
                continue
            seen.add(sid)
            collected.append(sid)
            ids_by_source.setdefault(label, []).append(sid)
            added += 1
        if added:
            counts[label] = counts.get(label, 0) + added

    try:
        for seed in seeds:
            # "auto" takes the first rung that answers for this seed, rather than
            # accumulating from every rung: Navidrome neighbours are exactly the
            # weak ones this ladder exists to avoid, and mixing them into a good
            # Labs result dilutes it. Last.fm is only reached when both are empty.
            if source in ("auto", "listenbrainz") and lb is not None:
                ids = await lb_similar_for_track(db, lb, client, seed,
                                                 limit=limit_per_seed)
                if ids:
                    _add(ids, "listenbrainz")
                    continue
                if source == "listenbrainz":
                    continue

            if source in ("auto", "navidrome"):
                ids = await _navidrome_similar(client, seed, limit_per_seed)
                if ids:
                    _add(ids, "navidrome")
                    continue
                if source == "navidrome":
                    continue

            if source in ("auto", "lastfm"):
                ids = await _lastfm_similar(db, client, seed, lastfm_client,
                                            limit_per_seed)
                if ids:
                    _add(ids, "lastfm")
    finally:
        if owns_lb is not None:
            await owns_lb.close()

    if not counts:
        return SimilarResult(ids=collected, source="none", per_source={},
                             ids_by_source=ids_by_source)

    winner = max(counts, key=lambda k: counts[k])
    logger.info(
        "Similarity: %d seed(s) -> %d track(s) (%s)", len(seeds), len(collected),
        ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
    )
    return SimilarResult(ids=collected, source=winner, per_source=counts,
                         ids_by_source=ids_by_source)
