"""Create per-installation credentials once, never replace an existing .env."""
from pathlib import Path
import secrets

path = Path(__file__).resolve().parents[1] / ".env"
if not path.exists():
    with path.open("x", encoding="ascii") as env:
        for name in ("PLATFORM_SECRET_KEY", "DB_PASSWORD", "S3_SECRET"):
            env.write(f"{name}={secrets.token_hex(24)}\n")
        env.write("COURSE_PORT=8080\n")
