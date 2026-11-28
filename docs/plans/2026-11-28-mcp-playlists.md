# Plan: MCP server for chat-generated Navidrome playlists

**Date:** 2026-11-28 (saturday)
**Repo:** `szehui/localsync-ai` (local, on hui-server at `/home/sze/localsync-ai`)
**Goal:** Let chat generate Navidrome playlists, reusing localsync-ai's existing playlist machinery + ListenBrainz similarity instead of Navidrome's weak `getSimilarSongs2`.

## Problem

Chat needs to say "make me a 90s alt playlist for a rainy Sunday drive" and get a playlist pushed to Navidrome. The MCP server should *not* know music — it translates English into a JSON build spec and hands it to localsync-ai, which does selection against the local library + Navidrome push.

## What already exists (HEAD `85d5b6a`)

- `POST /api/playlists/generate` — seed-track similarity via Navidrome only; saves local row, does not push.
- `POST /api/playlists/generate-from-playlist` — seed-playlist similarity via Navidrome only.
- `POST /api/playlists/push` — arbitrary `track_ids` → Navidrome; updates in place when a local row owns the name.
- `services/curation.py` — pure seeded-RNG + weighted-sample + diversity + aging primitives (pure, no DB, no network).
- `services/scheduler.py:771` `_lb_similar_for_track` — ListenBrainz Labs similar-recordings per seed, resolved to local IDs via `services/resolver.py` (MBID → text-key fallback). Primary path in heavy_rotation trigger; Navidrome PATH A, Last.fm PATH B.
- `services/lb_cache.py` — per-recording 7-day cache for Labs similar-recordings; global (not per-user).
- Tests: 1,034 backend tests passing (2026-11-28).

## Gap

No criteria-based `build` endpoint (genre/year/familiarity/exclude-recent/seeds → preview), and no `similarity: listenbrainz` option in the playlist build path. The MCP is just a thin shim over two new endpoint shapes.

## Deliverables

### 1. `services/similarity.py` (new)

Extract seed-similarity resolution out of `services/scheduler.py` so the playlists router can use it without pulling in the APScheduler job registry:

- `similar_track_ids(db, track_id, source, limit)` → list[str]
  - `source`: "listenbrainz" | "navidrome" | "lastfm" | "auto"
  - listenbrainz: Labs `/similar-recordings/json` for `Track.recording_mbid`, cached 7d, resolved via `resolve_entries` (MBID → text), optional Navidrome `search3` fallback per unresolved entry (capped)
  - navidrome: `NavidromeClient.get_similar_songs2(track_id, count)`
  - lastfm: `LastfmClient.get_similar(artist, title)` → Navidrome `search3` fallback per result
  - auto: ladder listenbrainz → navidrome → lastfm per seed (matching heavy_rotation's existing ordering)
- `_entry_from_similar` moves here from scheduler.py (it is pure).
- Rationale: no import cycle between `routers.playlists` and `services.scheduler`; scheduler already imports `_passes_strictness` from the playlists router.

### 2. `POST /api/playlists/build` in `routers/playlists.py`

New schemas in `models/schemas.py`:

```python
class PlaylistBuildRequest(BaseModel):
    name: str
    size: int = 20
    genres: Optional[list[str]] = None
    year_min: Optional[int] = None
    year_max: Optional[int] = None
    familiarity: Optional[str] = None   # known | lightly_known | deep | any
    unplayed_only: bool = False
    exclude_played_last_days: Optional[int] = None
    seed_tracks: Optional[list[str]] = None   # local track ids
    seed_playlist: Optional[str] = None       # navidrome playlist id
    similarity: Optional[str] = "auto"        # auto | listenbrainz | navidrome | lastfm
    diversity: Optional[str] = "medium"       # low | medium | high
    strictness: int = 3                       # 1-5, only with seeds
    duration_min: Optional[int] = None        # seconds
    duration_max: Optional[int] = None        # total seconds cap

class PlaylistBuildResponse(BaseModel):
    name: str
    tracks: list[TrackResponse]
    track_count: int
    build_id: str   # opaque idempotency key for publish step
    source_used: str  # which similarity source actually resolved seeds
```

Behaviour:
- Auth required (same `get_current_user` + `get_navidrome_client` deps as existing playlist routes).
- If `seed_tracks`/`seed_playlist` given: resolve similar tracks via `similarity.similar_track_ids`, apply strictness filter, prepend seeds.
- Else: criteria query on local `tracks` + `track_annotations` (genre, year, play_count for familiarity, `last_played_at` for exclude window, unplayed_only), random-seeded sample sized to `size`.
- Apply `curation.diversify` + `curation.normalize_scores` for ordering/dedup.
- Return preview only — no write to Navidrome, no local `GeneratedPlaylist` row yet.
- Idempotency: same spec → same `build_id` (seeded hash), preview reproducible.

### 3. MCP server shim (new file, stdio, Python)

`mcp_servers/navidrome_playlists/server.py` (or similar path under the repo):

5 tools:
- `build_playlist(spec: dict)` → preview (calls `/api/playlists/build`)
- `publish_playlist(name, build_id|track_ids, replace=false)` → push via `/api/playlists/push` AND record a local `GeneratedPlaylist` row so curation aging sees it
- `search_tracks(search, genre, year_min, year_max, limit)` → compact rows
- `list_playlists(scope=local|navidrome)`
- `delete_playlist(name, confirm=true)` — owner only, explicit confirmation required

Logs into Navidrome with the configured account (per-user creds in `mcp_servers.<name>.env`, passed through Hermes's filtered env). Runs as stdio subprocess on hui-server pointing at `http://192.168.4.205:4535`.

### 4. Hermes config

Add to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  navidrome_playlists:
    command: "python3"
    args: ["/home/sze/localsync-ai/mcp_servers/navidrome_playlists/server.py"]
    env:
      NAVIDROME_URL: "..."
      NAVIDROME_USERNAME: "..."
      NAVIDROME_PASSWORD: "..."
```

Requires `pip install mcp` (MCP SDK) in the environment the server runs under.

### 5. Tests

- `backend/app/tests/test_similarity.py` — unit tests for `similar_track_ids` (mock LB/navidrome/lastfm clients).
- Add endpoint tests for `/api/playlists/build` (preview + idempotency).
- Keep `./venv/bin/python -m pytest app/tests -q` green.

## Ordering

1. Extract `services/similarity.py` + move `_entry_from_similar`; update scheduler imports.
2. Add schemas + `/api/playlists/build` endpoint; wire curation.
3. Add endpoint + similarity tests; run full suite.
4. Write MCP server shim; add config entry; restart Hermes; smoke-test `build_playlist` + `publish_playlist` via chat.

## Non-goals (this ticket)

- Audio features (valence/energy/BPM) — not in the DB; mood maps to genre+year+familiarity.
- MBID backfill for untagged albums — LB text-key fallback covers it; backfill is its own ticket.
- Encrypting Navidrome passwords at rest — open item, unrelated.
