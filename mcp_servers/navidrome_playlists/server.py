#!/usr/bin/env python3
"""MCP server: generate Navidrome playlists from chat.

A deliberately thin shim. It knows nothing about music, curation or similarity —
that all lives in localsync-ai (`services/playlist_build.py`), which already owns
the library cache, the per-user play counts, the ListenBrainz similarity ladder
and the Navidrome client. This process only:

  1. logs in to localsync-ai (which delegates auth to Navidrome),
  2. forwards a build spec / publish request,
  3. hands back a compact JSON result an LLM can read in one screen.

The split matters: if playlist logic lived here, the aging penalty and diversity
pass would exist twice and drift. It also means a published playlist lands in the
local `generated_playlists` table, so tomorrow's scheduled trigger knows the
tracks were just used.

Tools:
  build_playlist    preview a tracklist from criteria and/or seed tracks (no write)
  publish_playlist  push a tracklist to Navidrome and record it locally
  search_tracks     find local library tracks to use as seeds
  list_playlists    what exists locally / in Navidrome

Credentials (in priority order):
  env LOCALSYNC_USERNAME / LOCALSYNC_PASSWORD / NAVIDROME_URL / LOCALSYNC_URL
  else ~/.config/localsync-mcp/credentials.json (chmod 600):
       {"username": "...", "password": "...",
        "navidrome_url": "http://192.168.4.205:4533", "localsync_url": "..."}

Run: stdio transport, spawned by the MCP client.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mcp.server.mcpserver import MCPServer

DEFAULT_LOCALSYNC_URL = "http://127.0.0.1:4535"
CREDENTIALS_FILE = Path.home() / ".config" / "localsync-mcp" / "credentials.json"
USER_AGENT = "localsync-mcp/1.0"
DEFAULT_TIMEOUT = 120


# ── config / auth ────────────────────────────────────────────────────────────

def _load_config() -> dict:
    """Credentials + endpoints from env, falling back to a 0600 JSON file."""
    cfg = {
        "localsync_url": os.environ.get("LOCALSYNC_URL", DEFAULT_LOCALSYNC_URL),
        "navidrome_url": os.environ.get("NAVIDROME_URL", ""),
        "username": os.environ.get("LOCALSYNC_USERNAME", ""),
        "password": os.environ.get("LOCALSYNC_PASSWORD", ""),
    }
    if not (cfg["username"] and cfg["password"]):
        if CREDENTIALS_FILE.exists():
            try:
                stored = json.loads(CREDENTIALS_FILE.read_text())
            except (OSError, ValueError) as e:
                raise RuntimeError(f"cannot read {CREDENTIALS_FILE}: {e}")
            for key in ("localsync_url", "navidrome_url", "username", "password"):
                if not cfg.get(key) and stored.get(key):
                    cfg[key] = stored[key]
        else:
            raise RuntimeError(
                "no credentials: set LOCALSYNC_USERNAME/LOCALSYNC_PASSWORD or create "
                f"{CREDENTIALS_FILE} (chmod 600)"
            )
    if not cfg["navidrome_url"]:
        raise RuntimeError("NAVIDROME_URL is required (the URL localsync logs in with)")
    cfg["localsync_url"] = cfg["localsync_url"].rstrip("/")
    return cfg


class Client:
    """Minimal JSON client for localsync-ai, with lazy login and one re-auth."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.token: str | None = None

    def _request(self, method: str, path: str, payload=None, timeout=DEFAULT_TIMEOUT):
        url = f"{self.cfg['localsync_url']}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read()
        return json.loads(body) if body else None

    def login(self) -> None:
        result = self._request("POST", "/api/auth/login", {
            "url": self.cfg["navidrome_url"],
            "username": self.cfg["username"],
            "password": self.cfg["password"],
        })
        token = (result or {}).get("access_token")
        if not token:
            raise RuntimeError("localsync login returned no access_token")
        self.token = token

    def call(self, method: str, path: str, payload=None, timeout=DEFAULT_TIMEOUT):
        if self.token is None:
            self.login()
        try:
            return self._request(method, path, payload, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            # Token expired (24h) — log in again once and retry.
            self.login()
            return self._request(method, path, payload, timeout)


_config: dict | None = None
_client: Client | None = None


def client() -> Client:
    global _config, _client
    if _client is None:
        _config = _load_config()
        _client = Client(_config)
    return _client


def _error(message: str) -> str:
    return json.dumps({"error": message})


def _http_error(e: urllib.error.HTTPError) -> str:
    """Navidrome/localsync errors come back as {"detail": ...}; surface it."""
    try:
        body = json.loads(e.read())
        detail = body.get("detail", body) if isinstance(body, dict) else body
    except Exception:
        detail = e.reason
    return json.dumps({"error": f"HTTP {e.code}: {detail}"})


# ── tools ────────────────────────────────────────────────────────────────────

server = MCPServer(
    name="navidrome-playlists",
    instructions=(
        "Generate playlists in the household Navidrome library. Build a preview "
        "with build_playlist (criteria and/or seed tracks), then publish it with "
        "publish_playlist using the returned track ids. Mathematics of selection "
        "is done server-side; do not invent track ids — use search_tracks to find "
        "real ones when you need seeds."
    ),
)


@server.tool(description=(
    "Preview a playlist from a spec. Writes nothing. Returns up to `size` tracks "
    "with ids, plus source_used (listenbrainz|navidrome|lastfm|criteria) and "
    "warnings. Feed the ids to publish_playlist to make it real."
))
def build_playlist(spec: dict) -> str:
    try:
        result = client().call("POST", "/api/playlists/build", spec)
    except urllib.error.HTTPError as e:
        return _http_error(e)
    except Exception as e:
        return _error(str(e))

    tracks = [
        {
            "id": t.get("id"),
            "title": t.get("title"),
            "artist": t.get("artist_name"),
            "album": t.get("album_name"),
            "year": t.get("year"),
            "genre": t.get("genre"),
            "duration_s": t.get("duration"),
            "plays": t.get("play_count"),
        }
        for t in (result or {}).get("tracks", [])
    ]
    return json.dumps({
        "name": result.get("name"),
        "build_id": result.get("build_id"),
        "track_count": result.get("track_count"),
        "source_used": result.get("source_used"),
        "pool_size": result.get("pool_size"),
        "warnings": result.get("warnings", []),
        "tracks": tracks,
    })


@server.tool(description=(
    "Push a tracklist to Navidrome under `name`, replacing a playlist of the same "
    "name owned by this account. Records the playlist locally so scheduled "
    "generation knows those tracks were just used."
))
def publish_playlist(name: str, track_ids: list[str]) -> str:
    if not track_ids:
        return _error("track_ids is empty — nothing to publish")
    try:
        result = client().call("POST", "/api/playlists/push", {
            "name": name, "track_ids": track_ids,
        })
    except urllib.error.HTTPError as e:
        return _http_error(e)
    except Exception as e:
        return _error(str(e))
    return json.dumps(result)


@server.tool(description=(
    "Search the local library. Returns compact track rows for use as seeds or to "
    "check what is owned. year_min/year_max are applied client-side because the "
    "API has no year filter."
))
def search_tracks(search: str = "", genre: str = "", year_min: int = 0,
                  year_max: int = 0, limit: int = 25) -> str:
    limit = max(1, min(int(limit or 25), 50))
    params = [f"limit={limit}", "sort=title"]
    if search:
        params.append("search=" + urllib.parse.quote(search))
    if genre:
        params.append("genre=" + urllib.parse.quote(genre))
    try:
        rows = client().call("GET", "/api/library/tracks?" + "&".join(params)) or []
    except urllib.error.HTTPError as e:
        return _http_error(e)
    except Exception as e:
        return _error(str(e))

    filtered = []
    for t in rows:
        year = t.get("year") or 0
        if year_min and year < int(year_min):
            continue
        if year_max and year > int(year_max):
            continue
        filtered.append({
            "id": t.get("id"),
            "title": t.get("title"),
            "artist": t.get("artist_name"),
            "album": t.get("album_name"),
            "year": t.get("year"),
            "genre": t.get("genre"),
            "plays": t.get("play_count"),
        })
    return json.dumps({"count": len(filtered), "tracks": filtered})


@server.tool(description=(
    "List playlists. scope=local (built by localsync) or navidrome (everything on "
    "the server, which is what the household sees in the app)."
))
def list_playlists(scope: str = "local") -> str:
    if scope not in ("local", "navidrome"):
        return _error("scope must be 'local' or 'navidrome'")
    path = "/api/playlists/" if scope == "local" else "/api/playlists/navidrome"
    try:
        return json.dumps(client().call("GET", path))
    except urllib.error.HTTPError as e:
        return _http_error(e)
    except Exception as e:
        return _error(str(e))


# ── entrypoint ───────────────────────────────────────────────────────────────

def main() -> None:
    try:
        client()  # fail fast on missing credentials, not on the first tool call
    except Exception as e:
        print(f"navidrome-playlists: {e}", file=sys.stderr)
        # Still start: the client may be configured after the process launches,
        # and a dead server is harder to diagnose than a tool that says why.
    server.run("stdio")


if __name__ == "__main__":
    main()
