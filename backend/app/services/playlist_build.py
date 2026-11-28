"""Criteria-based playlist building — the engine behind POST /api/playlists/build.

Chat asks for "20 tracks of 90s alt I know but have not heard lately". The MCP
shim turns that into a `PlaylistBuildRequest`; this module turns the request into
a tracklist. No LLM picks track ids: a 30k-track library is both a context
problem and a hallucination problem, and the curation primitives that make a
playlist listenable already live in `services/curation.py`.

Two modes, one pipeline:

1. **Seeded** — `seed_tracks` / `seed_playlist` are resolved to similar tracks by
   `services/similarity.py` (ListenBrainz Labs first, then Navidrome, then
   Last.fm). The spec's filters narrow what comes back. Filter first and Labs
   calls get spent on recordings the library does not own.
2. **Criteria** — no seeds, so the pool is a query over the local library plus
   this user's annotations.

Both then go through: rank-normalise scores -> `diversify` -> duration trim. The
RNG is seeded from the spec, so the same request twice produces the same list;
regenerating a preview after a `publish` is not a lottery.

Play state is per user. Every read here goes through `mixes.annotated_tracks`,
which left-joins the caller's annotations, because a track the user has never
played has no annotation row and must still be selectable.
"""
import hashlib
import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.database import Track, TrackAnnotation
from app.services.curation import (
    diversify,
    familiarity_weight,
    normalize_scores,
    passes_strictness,
    seeded_rng,
)
from app.services.mixes import annotated_tracks
from app.services.similarity import SOURCES, similar_track_ids

logger = logging.getLogger(__name__)

# "known" means the user has actually listened to it. Matches the Deep Cuts
# vocabulary in mixes.py rather than inventing a second definition of familiar.
KNOWN_MIN_PLAYS = 5
LIGHTLY_KNOWN_MAX_PLAYS = 4

# Seed tracks are prepended, but only so many: an explicit seed list is intent,
# a 200-track seed playlist is a source, not a setlist.
MAX_SEED_PREFIX = 10
MAX_POOL = 5000
DEFAULT_POOL_MULTIPLE = 4

DIVERSITY_PROFILES = {
    "low":    {"artist_penalty": 1.0, "genre_penalty": 0.5,
               "artist_penalty_cap": 5, "genre_window": 2},
    "medium": {},   # curation defaults
    "high":   {"artist_penalty": 8.0, "genre_penalty": 5.0,
               "artist_penalty_cap": 2, "genre_window": 6},
}


@dataclass
class BuildResult:
    name: str
    tracks: list = field(default_factory=list)   # ordered Track rows
    track_ids: list[str] = field(default_factory=list)
    build_id: str = ""
    source_used: str = "criteria"
    pool_size: int = 0
    warnings: list[str] = field(default_factory=list)


def spec_fingerprint(spec, user_id: int) -> str:
    """Stable checksum of a build spec, so callers can see "same request, same
    answer". Not a stored handle — the preview is reproducible from the spec."""
    payload = spec.model_dump() if hasattr(spec, "model_dump") else dict(spec)
    blob = json.dumps({"user": user_id, "spec": payload}, sort_keys=True, default=str)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()[:12]


# ── seeds ────────────────────────────────────────────────────────────────────

async def _resolve_seeds(db: Session, spec, client) -> tuple[list[Track], list[str]]:
    """Seed Track rows from explicit ids and/or a Navidrome playlist.

    Unknown ids are reported, not fatal: a chat client may have a stale id, and
    the rest of the request is still buildable.
    """
    warnings: list[str] = []
    wanted: list[str] = []
    for tid in spec.seed_tracks or []:
        if tid and tid not in wanted:
            wanted.append(tid)

    if spec.seed_playlist:
        try:
            playlist = await client.get_playlist(spec.seed_playlist)
            entries = (playlist or {}).get("playlist", {}).get("entry", [])
            for entry in entries:
                tid = entry.get("id")
                if tid and tid not in wanted:
                    wanted.append(tid)
        except Exception as e:
            warnings.append(f"could not read seed playlist: {e}")

    if not wanted:
        return [], warnings

    rows = db.query(Track).filter(Track.id.in_(wanted)).all()
    by_id = {row.id: row for row in rows}
    missing = [tid for tid in wanted if tid not in by_id]
    if missing:
        warnings.append(
            f"{len(missing)} seed track(s) not in the local library were ignored"
        )
    return [by_id[tid] for tid in wanted if tid in by_id], warnings


# ── pool ─────────────────────────────────────────────────────────────────────

def _plays():
    """This user's play count for a track, 0 when they have no annotation."""
    return func.coalesce(TrackAnnotation.play_count, 0)


def _played_artist_ids(db: Session, user_id: int) -> set[str]:
    """Artists this user has actually played something by."""
    rows = (
        db.query(Track.artist_id)
        .join(TrackAnnotation, TrackAnnotation.track_id == Track.id)
        .filter(
            TrackAnnotation.user_id == user_id,
            TrackAnnotation.play_count > 0,
            Track.artist_id.isnot(None),
        )
        .distinct()
        .all()
    )
    return {row[0] for row in rows}


def _candidate_rows(db: Session, user_id: int, spec, id_list=None):
    """Track rows for the pool, filtered by the spec. Returns annotated tuples."""
    from datetime import datetime, timedelta

    query = annotated_tracks(db, user_id)

    if id_list is not None:
        query = query.filter(Track.id.in_(id_list))

    if spec.genres:
        clauses = [Track.genre.ilike(f"%{g}%") for g in spec.genres if g]
        if clauses:
            query = query.filter(or_(*clauses))

    if spec.year_min is not None:
        query = query.filter(Track.year >= int(spec.year_min))
    if spec.year_max is not None:
        query = query.filter(Track.year <= int(spec.year_max))

    if spec.duration_min is not None:
        query = query.filter(Track.duration >= int(spec.duration_min))
    if spec.duration_max is not None:
        # Per-track ceiling only; the playlist total is enforced after curation.
        query = query.filter(Track.duration <= int(spec.duration_max))

    plays = _plays()
    last_played = TrackAnnotation.last_played_at

    if spec.unplayed_only or spec.familiarity == "deep":
        query = query.filter(plays == 0)

    if spec.familiarity == "known":
        query = query.filter(plays >= KNOWN_MIN_PLAYS)
    elif spec.familiarity == "lightly_known":
        query = query.filter(plays >= 1, plays <= LIGHTLY_KNOWN_MAX_PLAYS)

    if spec.exclude_played_last_days:
        cutoff = datetime.utcnow() - timedelta(days=int(spec.exclude_played_last_days))
        query = query.filter(or_(last_played.is_(None), last_played < cutoff))

    return query.order_by(Track.id).limit(MAX_POOL).all()


def _row_play_count(row) -> int:
    return int(row[1] or 0)


def _candidates_from_rows(rows, *, spec, order_by_similarity: bool) -> list[dict]:
    """Curation candidates: id, artist, genre, score.

    Seeded runs inherit the similarity order (first neighbour outranks the
    fiftieth); criteria runs score on familiarity. Both are then rank-normalised
    by `diversify`'s caller, so the absolute scale never matters.
    """
    out = []
    total = len(rows)
    mode = "deep" if spec.familiarity == "deep" else "neutral"
    for index, row in enumerate(rows):
        track = row[0]
        score = (
            float(total - index) if order_by_similarity
            else familiarity_weight(_row_play_count(row), mode)
        )
        out.append({
            "id": track.id,
            "artist": (track.artist_name or "").strip(),
            "genre": (track.genre or "").strip(),
            "score": float(score),
        })
    return out


# ── the build ────────────────────────────────────────────────────────────────

async def build_playlist(db: Session, user_id: int, spec, client,
                         lb_client=None, lastfm_client=None) -> BuildResult:
    """Turn a `PlaylistBuildRequest` into an ordered, curated tracklist."""
    if spec.size <= 0:
        raise ValueError("size must be at least 1")
    if spec.similarity not in SOURCES:
        raise ValueError(f"unknown similarity source: {spec.similarity!r}")
    if spec.diversity not in DIVERSITY_PROFILES:
        raise ValueError(f"unknown diversity level: {spec.diversity!r}")

    warnings: list[str] = []
    source_used = "criteria"
    seed_rows: list[Track] = []
    similar_ids: list[str] = []

    seed_rows, seed_warnings = await _resolve_seeds(db, spec, client)
    warnings.extend(seed_warnings)

    if seed_rows:
        result = await similar_track_ids(
            db, client, [row.id for row in seed_rows],
            source=spec.similarity,
            limit_per_seed=max(20, spec.size),
            lb_client=lb_client,
            lastfm_client=lastfm_client,
        )
        similar_ids = result.ids
        source_used = result.source
        if not similar_ids:
            warnings.append(
                f"no similar tracks found via {spec.similarity} — falling back to criteria"
            )

    rows = []
    if similar_ids:
        # Filter AFTER resolution: Labs neighbours often are not owned at all,
        # and genre/year filters are cheap once the ids are local.
        rows = _candidate_rows(db, user_id, spec, id_list=similar_ids)

        # Honour the seed's strictness profile only when it can still yield a
        # playlist; a strict filter on a thin pool is worse than a loose one.
        if seed_rows and spec.strictness > 1:
            reference = seed_rows[0]
            strict = [r for r in rows if passes_strictness(r[0], reference, spec.strictness)]
            if len(strict) >= min(spec.size, 10):
                rows = strict

    if not rows:
        # Criteria path — also the fallback when similarity came back empty,
        # which is why it is not an `else`.
        rows = _candidate_rows(db, user_id, spec)
        if seed_rows:
            # Keep the fallback related to the seed. Unfiltered criteria here
            # would mean "random songs from the library", which is not what was
            # asked for; a thin related list is the honest answer.
            source_used = "criteria-fallback"
            reference = seed_rows[0]
            level = max(3, int(spec.strictness))
            rows = [r for r in rows if passes_strictness(r[0], reference, level)]

    # "deep" means unplayed by an artist this user already plays, in both modes.
    # Without the artist gate, "deep" is just "unplayed", which is the Unplayed
    # mix and pulls in whole artists the user has never chosen to listen to.
    if rows and spec.familiarity == "deep":
        played = _played_artist_ids(db, user_id)
        if not played:
            warnings.append("no played artists yet, so 'deep' has no reference")
            rows = []
        else:
            rows = [r for r in rows if r[0].artist_id in played]

    if not rows:
        return BuildResult(
            name=spec.name, build_id=spec_fingerprint(spec, user_id),
            source_used=source_used, warnings=warnings + ["nothing matched the request"],
        )

    candidates = normalize_scores(
        _candidates_from_rows(rows, spec=spec, order_by_similarity=bool(similar_ids))
    )

    rng = seeded_rng(spec.name, spec_fingerprint(spec, user_id))
    profile = DIVERSITY_PROFILES[spec.diversity]
    chosen_ids = diversify(candidates, spec.size, rng=rng, **profile)

    # Explicit seeds lead the playlist: the user named them, so they are not
    # subject to the diversity pass that picked the rest.
    seed_ids = [row.id for row in seed_rows[:MAX_SEED_PREFIX]]
    chosen_ids = seed_ids + [cid for cid in chosen_ids if cid not in seed_ids]
    chosen_ids = chosen_ids[: max(spec.size, 0)]

    # Seeds can legitimately not be in `rows` (a genre or year filter may exclude
    # the seed itself), so the id map has to include them or an explicit seed
    # silently vanishes from the output.
    by_id = {row[0].id: row[0] for row in rows}
    by_id.update({row.id: row for row in seed_rows})
    ordered = [by_id[tid] for tid in chosen_ids if tid in by_id]

    # Total-length trim, applied last: dropping from the tail keeps the curated
    # order intact rather than re-running selection against a smaller budget.
    if spec.duration_max:
        budget = int(spec.duration_max)
        kept, used = [], 0
        for track in ordered:
            seconds = int(track.duration or 0)
            if seconds and used + seconds > budget:
                continue
            kept.append(track)
            used += seconds
        if not kept:
            kept = ordered[:1]
        ordered = kept

    if similar_ids and len(ordered) < spec.size:
        warnings.append(f"only {len(ordered)} of {spec.size} tracks available")

    logger.info(
        "Build '%s': %d/%d track(s), pool %d, source %s",
        spec.name, len(ordered), spec.size, len(rows), source_used,
    )
    return BuildResult(
        name=spec.name,
        tracks=ordered,
        track_ids=[t.id for t in ordered],
        build_id=spec_fingerprint(spec, user_id),
        source_used=source_used,
        pool_size=len(rows),
        warnings=warnings,
    )
