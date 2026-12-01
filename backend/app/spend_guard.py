"""Cumulative spend guard across run-scoped/test ledgers.

The production budget protects the production database. Live acceptance runs
use separate databases (the live data directory is not writable from every
environment), so without a second guard their total real spend could grow
unbounded while each individual run looks compliant.

`SpendRegistry` records every test database that has been used and sums their
cost ledgers. `LLMService` refuses a paid call when the worst-case reservation
would exceed the cumulative testing cap from `config/budget.yaml`. The guard is
only active in test mode (``NEXUS_HARD_CAP_BND`` set); production runs are
governed by the monthly budget itself.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterable


class SpendRegistry:
    def __init__(self, registry_path: Path | str) -> None:
        self.registry_path = Path(registry_path)
        self._databases: list[str] = self._load()

    # ------------------------------------------------------------------ #
    # registry file
    # ------------------------------------------------------------------ #
    def _load(self) -> list[str]:
        if not self.registry_path.exists():
            return []
        try:
            payload = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        items = payload.get("databases") if isinstance(payload, dict) else None
        return [str(item) for item in items or []]

    def _save(self) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        self.registry_path.write_text(
            json.dumps({"databases": self._databases}, indent=2) + "\n",
            encoding="utf-8",
        )

    def register(self, db_path: Path | str) -> None:
        resolved = str(Path(db_path).resolve())
        if resolved not in self._databases:
            self._databases.append(resolved)
            self._save()

    def discover(self, root: Path | str, pattern: str = "*/nexus.db") -> None:
        """Register every existing run database under *root* (e.g. data/live-*)."""
        for db_path in sorted(Path(root).glob(pattern)):
            self.register(db_path)

    def databases(self) -> Iterable[Path]:
        for item in self._databases:
            yield Path(item)

    # ------------------------------------------------------------------ #
    # totals
    # ------------------------------------------------------------------ #
    def cumulative_bnd(self) -> float:
        total = 0.0
        for db_path in self.databases():
            if not db_path.exists():
                continue
            try:
                connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
                try:
                    row = connection.execute(
                        "SELECT COALESCE(SUM(cost_bnd), 0) FROM cost_ledger"
                    ).fetchone()
                finally:
                    connection.close()
            except sqlite3.Error:
                row = self._read_with_fallbacks(db_path)
                if row is None:
                    continue
            total += float(row[0] or 0.0)
        return round(total, 10)

    @staticmethod
    def _read_with_fallbacks(db_path: Path):  # type: ignore[no-untyped-def]
        attempts = (
            f"file:{db_path.as_posix()}?mode=ro",
            str(db_path),
            f"file:{db_path.as_posix()}?mode=ro&immutable=1",
        )
        for target in attempts:
            try:
                connection = sqlite3.connect(target, uri=target.startswith("file:"), timeout=2.0)
                try:
                    return connection.execute(
                        "SELECT COALESCE(SUM(cost_bnd), 0) FROM cost_ledger"
                    ).fetchone()
                finally:
                    connection.close()
            except sqlite3.Error:
                continue
        return None

    def remaining_bnd(self, cap_bnd: float) -> float:
        return round(float(cap_bnd) - self.cumulative_bnd(), 10)
