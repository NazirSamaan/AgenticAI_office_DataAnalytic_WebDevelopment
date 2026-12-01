"""Append-only audit log with a tamper-evident hash chain.

Two independent guarantees:

1. **Storage layer.** SQLite triggers abort any UPDATE or DELETE on
   `audit_log`, so normal code paths cannot rewrite history.
2. **Verification.** Each row stores `prev_hash` and `row_hash`, where
   `row_hash = sha256(prev_hash || canonical fields)`. `verify()` recomputes
   the chain from the first row, so a deleted row or a naive edit shows up as
   a break.

What this does **not** do: stop someone who can drop the triggers, edit rows
*and* recompute every hash. That leaves a self-consistent chain. Catching it
needs an outside anchor — a published head hash or an off-box copy — which
Phase 1 does not have yet. The claim here is "silent edits are detectable",
not "the file is tamper-proof".
"""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.connection import connect, write_tx

GENESIS = "0" * 64


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical(
    *,
    at: str,
    actor: str,
    action: str,
    target: str | None,
    outcome: str,
    detail: str | None,
    metadata: str | None,
    prev_hash: str,
) -> str:
    """Stable string that the row hash is computed over."""
    payload = {
        "at": at,
        "actor": actor,
        "action": action,
        "target": target,
        "outcome": outcome,
        "detail": detail,
        "metadata": metadata,
        "prev_hash": prev_hash,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def row_hash(prev_hash: str, body: str) -> str:
    return hashlib.sha256(f"{prev_hash}\n{body}".encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    # ------------------------------------------------------------------ #
    # write
    # ------------------------------------------------------------------ #
    def record(
        self,
        *,
        actor: str,
        action: str,
        target: str | None = None,
        outcome: str = "ok",
        detail: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        if outcome not in {"ok", "refused", "error"}:
            raise ValueError(f"invalid audit outcome: {outcome}")

        metadata_text = (
            json.dumps(metadata, sort_keys=True, ensure_ascii=False)
            if metadata is not None
            else None
        )
        at = _now()

        with closing(connect(self.db_path)) as conn, write_tx(conn):
            last = conn.execute(
                "SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = last["row_hash"] if last else GENESIS
            body = canonical(
                at=at,
                actor=actor,
                action=action,
                target=target,
                outcome=outcome,
                detail=detail,
                metadata=metadata_text,
                prev_hash=prev_hash,
            )
            digest = row_hash(prev_hash, body)
            cursor = conn.execute(
                "INSERT INTO audit_log"
                " (at, actor, action, target, outcome, detail, metadata, prev_hash, row_hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    at,
                    actor,
                    action,
                    target,
                    outcome,
                    detail,
                    metadata_text,
                    prev_hash,
                    digest,
                ),
            )
            return int(cursor.lastrowid)

    # ------------------------------------------------------------------ #
    # read
    # ------------------------------------------------------------------ #
    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(connect(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT id, at, actor, action, target, outcome, detail, metadata,"
                " prev_hash, row_hash FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            if item.get("metadata"):
                try:
                    item["metadata"] = json.loads(item["metadata"])
                except json.JSONDecodeError:
                    pass
            out.append(item)
        return out

    def count(self) -> int:
        with closing(connect(self.db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])

    # ------------------------------------------------------------------ #
    # verification
    # ------------------------------------------------------------------ #
    def verify(self) -> dict[str, Any]:
        """Recompute the chain. Returns the first broken id, if any."""
        with closing(connect(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT id, at, actor, action, target, outcome, detail, metadata,"
                " prev_hash, row_hash FROM audit_log ORDER BY id ASC"
            ).fetchall()

        expected_prev = GENESIS
        for row in rows:
            if row["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "broken_at": row["id"],
                    "reason": "prev_hash does not match the previous row",
                    "checked": len(rows),
                }
            body = canonical(
                at=row["at"],
                actor=row["actor"],
                action=row["action"],
                target=row["target"],
                outcome=row["outcome"],
                detail=row["detail"],
                metadata=row["metadata"],
                prev_hash=row["prev_hash"],
            )
            if row_hash(row["prev_hash"], body) != row["row_hash"]:
                return {
                    "valid": False,
                    "broken_at": row["id"],
                    "reason": "row_hash does not match the row contents",
                    "checked": len(rows),
                }
            expected_prev = row["row_hash"]

        return {"valid": True, "broken_at": None, "checked": len(rows), "head": expected_prev}
