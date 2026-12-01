"""One-off check: apply 004 to a copy of the populated live database.

Not part of the app; run by hand from the project root:
    .\\.venv\\Scripts\\python.exe scripts\\check_upgrade.py <live-db> <copy-db>
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.db.migrate import apply_migrations  # noqa: E402


def main(source: str, target: str) -> None:
    # Read-only + immutable: the live file may be outside this process's write
    # scope, and opening a WAL database read-write would try to create -wal/-shm
    # beside it. immutable=1 is safe here because the database is checkpointed
    # (no side files) and nothing is running against it during the check.
    src = sqlite3.connect(f"file:{Path(source).as_posix()}?mode=ro&immutable=1", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    print("backup ok")

    before = counts(target)
    print("before:", before)
    applied = apply_migrations(target)
    print("applied:", applied)
    after = counts(target)
    print("after:", after)
    for table in ("cost_ledger", "messages", "audit_log"):
        assert before[table] == after[table], f"{table} changed"
    conn = sqlite3.connect(target)
    try:
        print("integrity:", conn.execute("PRAGMA integrity_check").fetchone()[0])
        print("task_columns:", len(conn.execute("PRAGMA table_info(tasks)").fetchall()))
    finally:
        conn.close()


def counts(path: str) -> dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        present = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        known = ("cost_ledger", "messages", "audit_log", "tasks", "task_dependencies")
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in known
            if table in present
        }
    finally:
        conn.close()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
