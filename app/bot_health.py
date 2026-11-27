"""Container readiness based on the last successful Telegram long poll."""

import os
import time
from pathlib import Path


def readiness_file() -> Path | None:
    path = os.environ.get("BOT_READY_FILE")
    return Path(path) if path else None


def is_ready() -> bool:
    path = readiness_file()
    if path is None:
        return False
    try:
        return time.time() - path.stat().st_mtime < 60
    except FileNotFoundError:
        return False


if __name__ == "__main__":
    raise SystemExit(0 if is_ready() else 1)
