"""Versioned, file-based SQL migrations.

Each file in migrations/ is applied once, inside a single transaction, and
recorded in schema_migrations. No ORM, no magic: the schema is readable SQL.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.db.connection import connect

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def apply_migrations(db_path: Path | str) -> list[str]:
    """Apply pending migrations. Returns the versions applied this run."""
    applied: list[str] = []
    with closing(connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version TEXT PRIMARY KEY,"
            " applied_at TEXT NOT NULL)"
        )
        done = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}

        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = path.stem
            if version in done:
                continue
            sql = path.read_text(encoding="utf-8")
            script = (
                "BEGIN IMMEDIATE;\n"
                f"{sql}\n"
                "INSERT INTO schema_migrations(version, applied_at) VALUES "
                f"('{version}', '{_now()}');\n"
                "COMMIT;\n"
            )
            try:
                conn.executescript(script)
            except sqlite3.Error as exc:
                raise RuntimeError(f"Migration {version} failed: {exc}") from exc
            applied.append(version)
    return applied
