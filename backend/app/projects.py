"""Projects and shared project memory.

A project is the boundary for shared knowledge: memory written for project A is
never returned for project B, and every read requires a project id. Only a
bounded, relevance-ranked slice is ever injected into a prompt — memory is not
a way to spend tokens without control.
"""

from __future__ import annotations

import re
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.db.connection import connect, write_tx
from app.errors import ProjectNotFound, TaskValidationError

MEMORY_KINDS = (
    "requirement",
    "fact",
    "decision",
    "deliverable",
    "dependency",
    "issue",
    "outcome",
)
# Kinds that matter most when planning; ties are broken by recency.
_KIND_WEIGHT = {
    "requirement": 4,
    "decision": 3,
    "deliverable": 3,
    "issue": 3,
    "fact": 2,
    "dependency": 2,
    "outcome": 1,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]{4,}", (text or "").lower())}


class ProjectStore:
    def __init__(self, db_path: Path | str, *, max_content_chars: int = 4000) -> None:
        self.db_path = Path(db_path)
        self.max_content_chars = max_content_chars

    def _connect(self):
        return connect(self.db_path)

    # ------------------------------------------------------------------ #
    # projects
    # ------------------------------------------------------------------ #
    def create(
        self,
        *,
        objective: str,
        name: str | None = None,
        created_by: str = "founder",
    ) -> dict[str, Any]:
        objective = (objective or "").strip()
        if not objective:
            raise TaskValidationError("a project needs an objective")
        project_id = str(uuid.uuid4())
        title = (name or objective)[:120].strip()
        now = _now()
        with closing(self._connect()) as conn, write_tx(conn):
            conn.execute(
                "INSERT INTO projects (id, name, objective, status, created_by,"
                " created_at, updated_at) VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (project_id, title, objective, created_by, now, now),
            )
        return self.get(project_id)  # type: ignore[return-value]

    def get(self, project_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None

    def require(self, project_id: str) -> dict[str, Any]:
        project = self.get(project_id)
        if project is None:
            raise ProjectNotFound(f"Unknown project: {project_id}")
        return project

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_status(self, project_id: str, status: str) -> dict[str, Any]:
        if status not in ("active", "completed", "cancelled"):
            raise TaskValidationError(f"invalid project status: {status}")
        with closing(self._connect()) as conn, write_tx(conn):
            self.require(project_id)
            conn.execute(
                "UPDATE projects SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now(), project_id),
            )
        return self.require(project_id)

    # ------------------------------------------------------------------ #
    # shared memory
    # ------------------------------------------------------------------ #
    def add_memory(
        self,
        project_id: str,
        *,
        kind: str,
        content: str,
        source_task_id: str | None = None,
        created_by: str = "founder",
        importance: int = 1,
    ) -> dict[str, Any]:
        if kind not in MEMORY_KINDS:
            raise TaskValidationError(
                f"memory kind must be one of {MEMORY_KINDS}, not {kind!r}"
            )
        text = (content or "").strip()
        if not text:
            raise TaskValidationError("memory content must not be empty")
        if len(text) > self.max_content_chars:
            text = text[: self.max_content_chars]
        if not 1 <= importance <= 5:
            raise TaskValidationError("importance must be between 1 and 5")

        with closing(self._connect()) as conn, write_tx(conn):
            self.require(project_id)
            cursor = conn.execute(
                "INSERT INTO project_memory (project_id, kind, content, importance,"
                " source_task_id, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project_id, kind, text, importance, source_task_id, created_by, _now()),
            )
            memory_id = int(cursor.lastrowid)
        return self.memory_entry(memory_id)

    def memory_entry(self, memory_id: int) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM project_memory WHERE id = ?", (memory_id,)
            ).fetchone()
        if row is None:  # pragma: no cover - internal invariant
            raise ProjectNotFound(f"Unknown memory entry: {memory_id}")
        return dict(row)

    def memory(
        self,
        project_id: str,
        *,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM project_memory WHERE project_id = ?"
        params: list[Any] = [project_id]
        if kind is not None:
            if kind not in MEMORY_KINDS:
                raise TaskValidationError(f"unknown memory kind: {kind}")
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        with closing(self._connect()) as conn:
            self.require(project_id)  # boundary: never read across projects
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def relevant(
        self,
        project_id: str,
        query: str,
        *,
        limit: int = 6,
        kinds: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Ranked memory for a prompt: keyword overlap, importance, recency."""
        allowed = set(kinds) if kinds else set(MEMORY_KINDS)
        query_words = _words(query)
        with closing(self._connect()) as conn:
            self.require(project_id)
            rows = conn.execute(
                "SELECT * FROM project_memory WHERE project_id = ?"
                " ORDER BY id DESC LIMIT 200",
                (project_id,),
            ).fetchall()

        scored = []
        for row in rows:
            if row["kind"] not in allowed:
                continue
            overlap = len(query_words & _words(row["content"]))
            score = overlap * 2 + int(row["importance"]) + _KIND_WEIGHT.get(row["kind"], 0)
            scored.append((score, int(row["id"]), dict(row)))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[: max(1, limit)]]

    def context(
        self,
        project_id: str,
        query: str,
        *,
        max_chars: int,
        limit: int = 6,
    ) -> str:
        """Bounded text block for a prompt. Empty when there is no memory."""
        project = self.require(project_id)
        entries = self.relevant(project_id, query, limit=limit)
        lines = [f"Project: {project['name']}", f"Objective: {project['objective']}"]
        used = sum(len(line) for line in lines)
        for entry in entries:
            snippet = " ".join(entry["content"].split())
            if len(snippet) > 320:
                snippet = snippet[:317].rsplit(" ", 1)[0] + " …"
            line = f"- [{entry['kind']}] {snippet}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    def summary(self, project_id: str) -> dict[str, Any]:
        project = self.require(project_id)
        counts: dict[str, int] = {}
        with closing(self._connect()) as conn:
            for row in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM project_memory"
                " WHERE project_id = ? GROUP BY kind",
                (project_id,),
            ):
                counts[row["kind"]] = int(row["n"])
        project["memory_counts"] = counts
        return project
