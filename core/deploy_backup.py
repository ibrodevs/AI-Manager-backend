"""Consistent SQLite snapshot for the free PythonAnywhere deployment."""

import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


def snapshot_sqlite(database: Path, directory: Path) -> Path:
    database = Path(database)
    directory = Path(directory)
    if not database.is_file() or database.is_symlink():
        raise ValueError("SQLite database is missing or is a symlink")
    if directory.is_symlink():
        raise ValueError("Backup directory must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    name = f"db-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.sqlite3"
    destination = directory / name
    temporary = directory / f".{name}.tmp"
    try:
        # SQLite's backup API copies one consistent transaction, including WAL
        # changes. A plain copy of a live db.sqlite3 cannot guarantee that.
        with sqlite3.connect(f"file:{quote(str(database))}?mode=ro", uri=True) as source:
            with sqlite3.connect(temporary) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup failed integrity_check")
        temporary.chmod(0o600)
        os.replace(temporary, destination)
        return destination
    finally:
        temporary.unlink(missing_ok=True)
