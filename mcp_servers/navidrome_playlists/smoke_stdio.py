"""End-to-end smoke test of the MCP shim over stdio, using the MCP client SDK.

Credentials come from the environment (the caller exports them from the
container), so this script never contains or prints a secret.

    LOCALSYNC_USERNAME=... LOCALSYNC_PASSWORD=... NAVIDROME_URL=... \
        .venv/bin/python smoke_stdio.py
"""
import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))


async def main() -> int:
    params = StdioServerParameters(
        command=os.path.join(HERE, ".venv", "bin", "python"),
        args=[os.path.join(HERE, "server.py")],
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LOCALSYNC_URL": os.environ.get("LOCALSYNC_URL", "http://127.0.0.1:4535"),
            "LOCALSYNC_USERNAME": os.environ.get("LOCALSYNC_USERNAME", ""),
            "LOCALSYNC_PASSWORD": os.environ.get("LOCALSYNC_PASSWORD", ""),
            "NAVIDROME_URL": os.environ.get("NAVIDROME_URL", ""),
        },
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = sorted(t.name for t in tools.tools)
            print("tools:", names)

            result = await session.call_tool("search_tracks", {
                "search": "Radiohead", "limit": 5,
            })
            payload = json.loads(result.content[0].text)
            print("search count:", payload.get("count"),
                  "| error:", payload.get("error"))
            seeds = [t["id"] for t in payload.get("tracks", [])][:1]
            print("seed:", payload.get("tracks", [{}])[0].get("title"))

            if not seeds:
                print("no seed found — skipping build/publish")
                return 1

            result = await session.call_tool("build_playlist", {
                "spec": {"name": "MCP smoke", "size": 6,
                         "seed_tracks": seeds, "strictness": 1},
            })
            build = json.loads(result.content[0].text)
            print("build:", {k: build.get(k) for k in
                             ("track_count", "source_used", "build_id", "warnings")})
            print("error:", build.get("error"))
            ids = [t["id"] for t in build.get("tracks", [])]
            if build.get("error") or not ids:
                return 1

            result = await session.call_tool("publish_playlist", {
                "name": "MCP smoke", "track_ids": ids,
            })
            pushed = json.loads(result.content[0].text)
            print("publish:", pushed)

            result = await session.call_tool("list_playlists", {"scope": "navidrome"})
            listed = json.loads(result.content[0].text)
            mine = [p for p in listed if p.get("name") == "MCP smoke"]
            print("visible in navidrome:", bool(mine))
            return 0 if mine and not pushed.get("error") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
