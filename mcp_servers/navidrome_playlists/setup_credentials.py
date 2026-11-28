#!/usr/bin/env python3
"""One-time setup: give the MCP server this account's localsync credentials.

The MCP server has to log in to localsync-ai (which delegates auth to Navidrome).
Rather than duplicating a password into `~/.hermes/config.yaml`, it reads a 0600
JSON file:

    ~/.config/localsync-mcp/credentials.json
    {"username": "...", "password": "...", "navidrome_url": "...",
     "localsync_url": "http://127.0.0.1:4535"}

This helper copies the values out of the running localsync container's own
database (where they already live, because scheduled generation needs them while
you are logged out). It prints the username and URL — never the password.

Run:  .venv/bin/python setup_credentials.py
"""
import json
import os
import subprocess
from pathlib import Path

CONTAINER = os.environ.get("LOCALSYNC_CONTAINER", "localsync-ai-localsync-1")
USER_ID = int(os.environ.get("LOCALSYNC_USER_ID", "1"))
TARGET = Path.home() / ".config" / "localsync-mcp" / "credentials.json"
LOCALSYNC_URL = os.environ.get("LOCALSYNC_URL", "http://127.0.0.1:4535")

SNIPPET = (
    "import json;"
    "from app.models.database import SessionLocal, User;"
    f"db = SessionLocal(); u = db.get(User, {USER_ID});"
    "print(json.dumps({'username': u.username,"
    " 'password': u.navidrome_password,"
    " 'navidrome_url': u.navidrome_url}))"
)


def main() -> int:
    try:
        proc = subprocess.run(
            ["docker", "exec", "-w", "/app/backend", CONTAINER, "python", "-c", SNIPPET],
            capture_output=True, text=True, check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"could not read credentials from container '{CONTAINER}': {e}")
        return 1

    # The container may print log lines before the JSON; take the last line.
    payload = proc.stdout.strip().splitlines()[-1]
    creds = json.loads(payload)
    creds["localsync_url"] = LOCALSYNC_URL

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(json.dumps(creds, indent=2))
    os.chmod(TARGET, 0o600)
    print(f"wrote {TARGET} (0600) for user '{creds['username']}' "
          f"@ {creds['navidrome_url']} -> {creds['localsync_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
