"""Retention health is local to this dedicated container, never derived from HTTP."""
from pathlib import Path
import sys
import time


def fresh(marker, now):
    try:
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 32:
            return False
        timestamp = int(marker.read_text(encoding="ascii"))
        return 0 <= now - timestamp <= 7200
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    sys.exit(0 if fresh(Path("/tmp/allmanager-retention-ok"), time.time()) else 1)
