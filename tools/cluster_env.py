"""Create per-installation credentials once, never replace an existing .env."""
from pathlib import Path
import os
import secrets

path = Path(__file__).resolve().parents[1] / ".env"
if not path.exists():
    port = int(os.environ.get("COURSE_PORT", "8080"))
    if not 1 <= port <= 65535:
        raise ValueError("COURSE_PORT must be in 1..65535")
    with path.open("x", encoding="ascii") as env:
        for name in ("PLATFORM_SECRET_KEY", "DB_PASSWORD", "S3_SECRET"):
            env.write(f"{name}={secrets.token_hex(24)}\n")
        env.write(f"COURSE_PORT={port}\n")
