"""Consistent backup of the live Nexus SQLite database.

Why not `Copy-Item`? The live database runs in WAL mode, so recent commits live
in `nexus.db-wal` and a plain file copy can capture a torn or stale state.
SQLite's online backup API takes a consistent snapshot while the app is running.

Usage (from the project root):

    .\\.venv\\Scripts\\python.exe scripts\\backup_db.py
    .\\.venv\\Scripts\\python.exe scripts\\backup_db.py --data-dir D:\\somewhere

The snapshot goes to <data-dir>\\backups\\nexus-YYYYMMDD-HHMMSS.db, next to the
live file and therefore outside OneDrive. It is verified with
`PRAGMA integrity_check` before the command reports success.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def default_data_dir() -> Path:
    override = os.environ.get("NEXUS_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "NexusAI"
    return Path.home() / ".local" / "share" / "nexusai"


def backup(data_dir: Path) -> Path:
    source = data_dir / "nexus.db"
    if not source.exists():
        raise SystemExit(f"No database at {source} — nothing to back up.")

    folder = data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = folder / f"nexus-{stamp}.db"

    # Online backup: consistent even with the app running, and it checkpoints
    # the WAL into the copy so the snapshot is self-contained.
    with sqlite3.connect(str(source)) as src, sqlite3.connect(str(target)) as dst:
        src.backup(dst)

    with sqlite3.connect(str(target)) as check:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise SystemExit(f"Backup failed integrity_check: {integrity}")
        tables = [
            row[0]
            for row in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        counts = {}
        for table in tables:
            if table.startswith("sqlite_"):
                continue
            counts[table] = check.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    size_kb = target.stat().st_size / 1024
    print(f"source:     {source}")
    print(f"backup:     {target}")
    print(f"size:       {size_kb:.1f} KiB")
    print(f"integrity:  {integrity}")
    for table, count in counts.items():
        print(f"  {table:24s} {count} rows")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up the Nexus SQLite database.")
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args()
    backup(args.data_dir or default_data_dir())


if __name__ == "__main__":
    main()
