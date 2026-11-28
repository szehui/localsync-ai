# navidrome-playlists MCP server

Generate playlists in the household Navidrome library from chat.

This is a **thin shim**. It holds no music logic: no similarity, no curation, no
Navidrome client. All of that lives in localsync-ai (`services/playlist_build.py`,
`services/similarity.py`), which already owns the library cache, per-user play
counts and the ListenBrainz similarity ladder. The shim translates a tool call
into a localsync API request and hands back compact JSON.

That split is deliberate. If playlist logic lived here, the aging penalty, the
diversity pass and the "what did we just play" bookkeeping would exist twice and
drift apart — and a playlist published through the shim would be invisible to the
next scheduled run.

## Tools

| Tool | What it does |
| --- | --- |
| `build_playlist(spec)` | Preview a tracklist from criteria and/or seed tracks. Writes nothing. Returns ids, `source_used`, and warnings. |
| `publish_playlist(name, track_ids)` | Push to Navidrome, replacing a playlist of the same name owned by this account, and record it locally. |
| `search_tracks(search, genre, year_min, year_max, limit)` | Find local library tracks to use as seeds. `limit` caps at 50. |
| `list_playlists(scope)` | `local` (built by localsync) or `navidrome` (everything on the server). |

No delete tool. Destructive operations deserve their own authenticated route and
an explicit confirmation, not a chat-reachable default.

### The spec

```json
{
  "name": "90s alt — rainy Sunday",
  "size": 20,
  "genres": ["alternative", "grunge", "indie"],
  "year_min": 1990, "year_max": 1999,
  "familiarity": "known",          // known | lightly_known | deep | any
  "unplayed_only": false,
  "exclude_played_last_days": 30,
  "seed_tracks": ["<navidrome song id>"],
  "seed_playlist": "<navidrome playlist id>",
  "similarity": "auto",            // auto | listenbrainz | navidrome | lastfm
  "diversity": "medium",           // low | medium | high
  "strictness": 3,                 // 1-5, only used with seeds
  "duration_min": null,
  "duration_max": null
}
```

`similarity: "auto"` takes the first rung that answers per seed — ListenBrainz
Labs similar-recordings (7-day cache), then Navidrome `getSimilarSongs2`, then
Last.fm. It does not blend rungs: Navidrome neighbours are the weak ones the
ladder exists to avoid.

Seeds are prepended; the rest of the playlist is curated for artist/genre
diversity. The same spec produces the same playlist (`build_id` is a checksum of
it), so re-previewing after a publish is not a lottery.

**No mood/energy matching.** The library has genre, year, duration, play counts,
ratings and last-played — no audio features. "Rainy Sunday" has to become genre
and year filters, or a few seed tracks whose neighbours are similar.

## Install

```bash
cd mcp_servers/navidrome_playlists
python3.14 -m venv .venv
.venv/bin/pip install mcp
```

## Credentials

The server logs in to localsync-ai, which delegates auth to Navidrome (the same
login the web UI uses). It reads them from the environment first, then from a
0600 file:

```
~/.config/localsync-mcp/credentials.json
{"username": "...", "password": "...",
 "navidrome_url": "https://navidrome.example.org",
 "localsync_url": "http://127.0.0.1:4535"}
```

Create it from the running container (prints no secret):

```bash
.venv/bin/python setup_credentials.py
```

Env override names: `LOCALSYNC_USERNAME`, `LOCALSYNC_PASSWORD`, `NAVIDROME_URL`,
`LOCALSYNC_URL`.

## Register with Hermes

`~/.hermes/config.yaml`:

```yaml
mcp_servers:
  navidrome_playlists:
    command: "/home/sze/localsync-ai/mcp_servers/navidrome_playlists/.venv/bin/python"
    args: ["/home/sze/localsync-ai/mcp_servers/navidrome_playlists/server.py"]
    timeout: 300
```

No secrets in that file — the server reads the credentials file itself. Restart
the agent afterwards (MCP servers are discovered at startup, no hot reload); the
tools arrive as `mcp_navidrome_playlists_*`.

## Verify without the agent

```bash
LOCALSYNC_USERNAME=... LOCALSYNC_PASSWORD=... NAVIDROME_URL=... \
  .venv/bin/python smoke_stdio.py
```

Spawns the server over stdio with the MCP client SDK, lists tools, searches for a
seed, builds from it, publishes, and confirms the playlist is visible in
Navidrome. Create-and-clean-up: delete the `MCP smoke` playlist afterwards.

## Layout

- `server.py` — the MCP server (stdlib `urllib`, no HTTP dependency).
- `setup_credentials.py` — one-time credential file writer.
- `smoke_stdio.py` — end-to-end check over the real MCP protocol.
