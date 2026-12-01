"""Control plane: global emergency stop and per-agent pause.

State lives in the database, so a stop survives a restart — that is the point
of an emergency stop. Every state change is written to the append-only audit
log with the actor and the stated reason.

Enforcement happens in `LLMService._reserve`, before budget is reserved and
before any HTTP request, so a stopped system cannot spend money.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.audit import AuditLog
from app.db.connection import connect
from app.errors import AgentPaused, EmergencyStopActive

GLOBAL = "global"
AGENT = "agent"
EMERGENCY_STOP = "emergency_stop"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ControlPlane:
    def __init__(self, db_path: Path | str, audit: AuditLog | None = None) -> None:
        self.db_path = Path(db_path)
        self.audit = audit if audit is not None else AuditLog(self.db_path)

    # ------------------------------------------------------------------ #
    # reads
    # ------------------------------------------------------------------ #
    def _row(self, kind: str, name: str) -> sqlite3.Row | None:
        with closing(connect(self.db_path)) as conn:
            return conn.execute(
                "SELECT kind, name, enabled, reason, changed_by, changed_at"
                " FROM controls WHERE kind = ? AND name = ?",
                (kind, name),
            ).fetchone()

    def is_stopped(self) -> bool:
        row = self._row(GLOBAL, EMERGENCY_STOP)
        return bool(row and row["enabled"])

    def stop_reason(self) -> str | None:
        row = self._row(GLOBAL, EMERGENCY_STOP)
        return row["reason"] if row and row["enabled"] else None

    def is_paused(self, agent: str) -> bool:
        row = self._row(AGENT, agent)
        return bool(row and row["enabled"])

    def pause_reason(self, agent: str) -> str | None:
        row = self._row(AGENT, agent)
        return row["reason"] if row and row["enabled"] else None

    def guard(self, agent: str) -> None:
        """Raise if this agent may not make a paid call right now."""
        if self.is_stopped():
            raise EmergencyStopActive(self.stop_reason())
        if self.is_paused(agent):
            raise AgentPaused(agent, self.pause_reason(agent))

    # ------------------------------------------------------------------ #
    # writes
    # ------------------------------------------------------------------ #
    def _set(
        self,
        *,
        kind: str,
        name: str,
        enabled: bool,
        actor: str,
        reason: str,
        action: str,
    ) -> dict[str, Any]:
        if not actor or not actor.strip():
            raise ValueError("an audit actor is required")
        if not reason or not reason.strip():
            raise ValueError("a reason is required for every control change")

        at = _now()
        with closing(connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO controls (kind, name, enabled, reason, changed_by, changed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(kind, name) DO UPDATE SET"
                "   enabled = excluded.enabled,"
                "   reason = excluded.reason,"
                "   changed_by = excluded.changed_by,"
                "   changed_at = excluded.changed_at",
                (kind, name, 1 if enabled else 0, reason.strip(), actor.strip(), at),
            )

        self.audit.record(
            actor=actor.strip(),
            action=action,
            target=name if kind == AGENT else EMERGENCY_STOP,
            outcome="ok",
            detail=reason.strip(),
            metadata={"kind": kind, "name": name, "enabled": enabled},
        )
        return {
            "kind": kind,
            "name": name,
            "enabled": enabled,
            "reason": reason.strip(),
            "changed_by": actor.strip(),
            "changed_at": at,
        }

    def engage_emergency_stop(self, *, actor: str, reason: str) -> dict[str, Any]:
        return self._set(
            kind=GLOBAL,
            name=EMERGENCY_STOP,
            enabled=True,
            actor=actor,
            reason=reason,
            action="emergency_stop.engage",
        )

    def release_emergency_stop(self, *, actor: str, reason: str) -> dict[str, Any]:
        return self._set(
            kind=GLOBAL,
            name=EMERGENCY_STOP,
            enabled=False,
            actor=actor,
            reason=reason,
            action="emergency_stop.release",
        )

    def pause_agent(self, *, agent: str, actor: str, reason: str) -> dict[str, Any]:
        return self._set(
            kind=AGENT,
            name=agent,
            enabled=True,
            actor=actor,
            reason=reason,
            action="agent.pause",
        )

    def resume_agent(self, *, agent: str, actor: str, reason: str) -> dict[str, Any]:
        return self._set(
            kind=AGENT,
            name=agent,
            enabled=False,
            actor=actor,
            reason=reason,
            action="agent.resume",
        )

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #
    def status(self, agents: list[str] | None = None) -> dict[str, Any]:
        names = list(agents or [])
        with closing(connect(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT kind, name, enabled, reason, changed_by, changed_at"
                " FROM controls ORDER BY kind, name"
            ).fetchall()
        by_key = {(row["kind"], row["name"]): dict(row) for row in rows}

        stop = by_key.get((GLOBAL, EMERGENCY_STOP), {})
        known = {row["name"] for row in rows if row["kind"] == AGENT}
        for name in names:
            known.add(name)

        agent_states = []
        for name in sorted(known):
            row = by_key.get((AGENT, name), {})
            agent_states.append(
                {
                    "name": name,
                    "paused": bool(row.get("enabled")),
                    "reason": row.get("reason"),
                    "changed_by": row.get("changed_by"),
                    "changed_at": row.get("changed_at"),
                }
            )

        return {
            "emergency_stop": {
                "active": bool(stop.get("enabled")),
                "reason": stop.get("reason"),
                "changed_by": stop.get("changed_by"),
                "changed_at": stop.get("changed_at"),
            },
            "agents": agent_states,
            "audit_rows": self.audit.count(),
        }
