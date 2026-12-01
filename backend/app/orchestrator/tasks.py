"""Durable task queue: the orchestration engine's memory.

Design rules:

* A task is a row, not an in-memory future. A crash mid-task leaves it
  `running`; it is never silently lost and is never double-charged, because the
  paid-call reservation lives in the same database.
* A task is claimable only when it is `queued` **and** every dependency is
  `completed`. Both conditions are checked inside one BEGIN IMMEDIATE
  transaction, so two concurrent drains cannot claim the same task.
* Status is a small explicit state machine, enforced by CHECK constraints plus
  the guards in this module: queued -> running -> completed | failed, and
  queued -> cancelled.
* Retries are bounded by `max_attempts`; the attempt counter increments at
  claim time, so a task cannot loop forever even if the executor fails early.
"""

from __future__ import annotations

import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.db.connection import connect, write_tx
from app.errors import TaskNotFound, TaskStateError, TaskValidationError

STATUSES = ("queued", "running", "completed", "failed", "cancelled")
PRIORITIES = ("low", "normal", "high")
COMPLEXITIES = ("routine", "standard", "hard")
ARTIFACTS = ("requirements", "checklist", "matrix", "other")

# SQL fragment: higher priority first, then oldest first, then id for stability.
_ORDER = (
    "CASE t.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,"
    " t.created_at, t.id"
)

# A task is runnable when it is queued, its earliest start has arrived, and no
# dependency is unfinished. `:now` is an ISO-8601 UTC string.
_READY = (
    "t.status = 'queued'"
    " AND (t.scheduled_for IS NULL OR t.scheduled_for <= :now)"
    " AND NOT EXISTS ("
    " SELECT 1 FROM task_dependencies d"
    " JOIN tasks p ON p.id = d.depends_on"
    " WHERE d.task_id = t.id AND p.status <> 'completed')"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp(value: datetime | str | None) -> str | None:
    """Normalise a timestamp to an ISO-8601 UTC string for storage."""
    if value is None:
        return None
    if isinstance(value, datetime):
        instant = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return instant.astimezone(timezone.utc).isoformat(timespec="seconds")
    return str(value)


def _clamp_attempts(value: int) -> int:
    if not 1 <= value <= 10:
        raise TaskValidationError("max_attempts must be between 1 and 10")
    return value


class TaskStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self):
        return connect(self.db_path)

    # ------------------------------------------------------------------ #
    # create / read
    # ------------------------------------------------------------------ #
    def create(
        self,
        *,
        subject: str,
        assignee: str,
        description: str = "",
        dependencies: Iterable[str] = (),
        priority: str = "normal",
        complexity: str = "standard",
        kind: str = "work",
        critical: bool = False,
        max_attempts: int = 2,
        parent_id: str | None = None,
        project_id: str | None = None,
        scheduled_for: datetime | str | None = None,
        deadline_at: datetime | str | None = None,
        review_round: int = 0,
        max_output_tokens: int | None = None,
        artifact: str | None = None,
        created_by: str = "founder",
    ) -> dict[str, Any]:
        subject = (subject or "").strip()
        if not subject:
            raise TaskValidationError("subject must not be empty")
        assignee = (assignee or "").strip()
        if not assignee:
            raise TaskValidationError("assignee must not be empty")
        if priority not in PRIORITIES:
            raise TaskValidationError(f"priority must be one of {PRIORITIES}")
        if complexity not in COMPLEXITIES:
            raise TaskValidationError(f"complexity must be one of {COMPLEXITIES}")
        max_attempts = _clamp_attempts(max_attempts)
        if review_round < 0:
            raise TaskValidationError("review_round must not be negative")
        if max_output_tokens is not None and not 1 <= int(max_output_tokens) <= 100_000:
            raise TaskValidationError("max_output_tokens must be between 1 and 100000")
        if artifact is not None and artifact not in ARTIFACTS:
            raise TaskValidationError(f"artifact must be one of {ARTIFACTS}")

        deps = list(dict.fromkeys(dependencies))
        task_id = str(uuid.uuid4())
        now = _now()
        scheduled = _stamp(scheduled_for)
        deadline = _stamp(deadline_at)
        if deadline is not None and deadline <= now:
            raise TaskValidationError("deadline_at must be in the future")

        with closing(self._connect()) as conn, write_tx(conn):
            if project_id is not None:
                project = conn.execute(
                    "SELECT 1 FROM projects WHERE id = ?", (project_id,)
                ).fetchone()
                if project is None:
                    raise TaskValidationError(f"unknown project: {project_id}")
            if deps:
                placeholders = ",".join("?" for _ in deps)
                found = {
                    row["id"]
                    for row in conn.execute(
                        f"SELECT id FROM tasks WHERE id IN ({placeholders})", deps
                    )
                }
                missing = [dep for dep in deps if dep not in found]
                if missing:
                    raise TaskValidationError(
                        "unknown dependency task(s): " + ", ".join(missing)
                    )
            if parent_id is not None:
                parent = conn.execute(
                    "SELECT 1 FROM tasks WHERE id = ?", (parent_id,)
                ).fetchone()
                if parent is None:
                    raise TaskValidationError(f"unknown parent task: {parent_id}")

            conn.execute(
                "INSERT INTO tasks (id, parent_id, project_id, created_at, updated_at,"
                " subject, description, assignee, status, priority, complexity, kind,"
                " critical, attempts, max_attempts, created_by, scheduled_for,"
                " deadline_at, review_round, max_output_tokens, artifact)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    parent_id,
                    project_id,
                    now,
                    now,
                    subject,
                    description or "",
                    assignee,
                    priority,
                    complexity,
                    kind,
                    int(critical),
                    max_attempts,
                    created_by,
                    scheduled,
                    deadline,
                    review_round,
                    int(max_output_tokens) if max_output_tokens is not None else None,
                    artifact,
                ),
            )
            conn.executemany(
                "INSERT INTO task_dependencies (task_id, depends_on) VALUES (?, ?)",
                [(task_id, dep) for dep in deps],
            )
        return self.get(task_id)  # type: ignore[return-value]

    def get(self, task_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._decorate(conn, row) if row else None

    def list(
        self,
        *,
        status: str | None = None,
        assignee: str | None = None,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT t.* FROM tasks t"
        params: list[Any] = []
        clauses: list[str] = []
        if status:
            clauses.append("t.status = ?")
            params.append(status)
        if assignee:
            clauses.append("t.assignee = ?")
            params.append(assignee)
        if project_id:
            clauses.append("t.project_id = ?")
            params.append(project_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY t.created_at DESC, t.id DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))

        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            return self._decorate_many(conn, rows)

    def counts(self) -> dict[str, int]:
        with closing(self._connect()) as conn:
            by_status = {
                row["status"]: int(row["n"])
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
                )
            }
            ready = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM tasks t WHERE {_READY}",
                    {"now": _now()},
                ).fetchone()[0]
            )
            total = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
        counts = {status: by_status.get(status, 0) for status in STATUSES}
        counts["ready"] = ready
        counts["total"] = total
        return counts

    # ------------------------------------------------------------------ #
    # state transitions
    # ------------------------------------------------------------------ #
    def claim(self, *, exclude_agents: Iterable[str] = ()) -> dict[str, Any] | None:
        """Atomically take the highest-priority ready task, if any."""
        excluded = [agent for agent in exclude_agents if agent]
        sql = f"SELECT t.id FROM tasks t WHERE {_READY}"
        params: dict[str, Any] = {"now": _now()}
        if excluded:
            names = []
            for index, agent in enumerate(excluded):
                key = f"agent{index}"
                names.append(f":{key}")
                params[key] = agent
            sql += " AND t.assignee NOT IN (" + ",".join(names) + ")"
        sql += f" ORDER BY {_ORDER} LIMIT 1"

        with closing(self._connect()) as conn, write_tx(conn):
            row = conn.execute(sql, params).fetchone()
            if row is None:
                return None
            task_id = row["id"]
            now = _now()
            cursor = conn.execute(
                "UPDATE tasks SET status = 'running', attempts = attempts + 1,"
                " started_at = ?, updated_at = ?, error = NULL"
                " WHERE id = ? AND status = 'queued'",
                (now, now, task_id),
            )
            if cursor.rowcount != 1:  # pragma: no cover - guarded by BEGIN IMMEDIATE
                return None
            fresh = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._decorate(conn, fresh)  # type: ignore[arg-type]

    def complete(
        self,
        task_id: str,
        *,
        output: str,
        cost_bnd: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        reasoning_tokens: int = 0,
        model: str | None = None,
        routing_reason: str | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with closing(self._connect()) as conn, write_tx(conn):
            row = self._require(conn, task_id)
            if row["status"] != "running":
                raise TaskStateError(
                    f"task {task_id} is {row['status']}, only a running task can complete"
                )
            conn.execute(
                "UPDATE tasks SET status = 'completed', output = ?, finished_at = ?,"
                " updated_at = ?, cost_bnd = cost_bnd + ?, prompt_tokens = prompt_tokens + ?,"
                " completion_tokens = completion_tokens + ?, reasoning_tokens = reasoning_tokens + ?,"
                " model = ?, routing_reason = ?, error = NULL"
                " WHERE id = ?",
                (
                    output,
                    now,
                    now,
                    float(cost_bnd),
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(reasoning_tokens),
                    model,
                    routing_reason,
                    task_id,
                ),
            )
            return self._decorate(conn, self._require(conn, task_id))

    def fail(
        self,
        task_id: str,
        *,
        error: str,
        cost_bnd: float = 0.0,
        terminal: bool = False,
    ) -> dict[str, Any]:
        """Record a failed attempt. Returns the task plus `retry` (bool).

        The attempt counter was already incremented at claim time. If attempts
        remain the task goes back to `queued`; otherwise it is terminal.
        `terminal=True` fails it immediately — for a fault that retrying cannot
        fix, such as a task assigned to an agent that does not exist.
        """
        now = _now()
        with closing(self._connect()) as conn, write_tx(conn):
            row = self._require(conn, task_id)
            if row["status"] != "running":
                raise TaskStateError(
                    f"task {task_id} is {row['status']}, only a running task can fail"
                )
            retry = not terminal and int(row["attempts"]) < int(row["max_attempts"])
            status = "queued" if retry else "failed"
            conn.execute(
                "UPDATE tasks SET status = ?, error = ?, updated_at = ?,"
                " finished_at = ?, cost_bnd = cost_bnd + ?"
                " WHERE id = ?",
                (status, error[:2000], now, None if retry else now, float(cost_bnd), task_id),
            )
            task = self._decorate(conn, self._require(conn, task_id))
        task["retry"] = retry
        return task

    def requeue(self, task_id: str, *, note: str) -> dict[str, Any]:
        """Return a refused-but-not-failed task to the queue.

        Used when a control or budget refusal stopped dispatch: the task did no
        work, so its attempt is refunded and it must not drift into `failed`
        just because the operator pressed stop.
        """
        now = _now()
        with closing(self._connect()) as conn, write_tx(conn):
            row = self._require(conn, task_id)
            if row["status"] != "running":
                raise TaskStateError(f"task {task_id} is {row['status']}, cannot requeue")
            conn.execute(
                "UPDATE tasks SET status = 'queued', attempts = MAX(attempts - 1, 0),"
                " started_at = NULL, updated_at = ?, error = ? WHERE id = ?",
                (now, note[:2000], task_id),
            )
            return self._decorate(conn, self._require(conn, task_id))

    def cancel(self, task_id: str, *, reason: str) -> list[str]:
        """Cancel one queued task and every queued task that depends on it.

        A dependent of a cancelled task can never become ready, so leaving it
        queued would be a promise the graph cannot keep.
        """
        with closing(self._connect()) as conn, write_tx(conn):
            row = self._require(conn, task_id)
            if row["status"] != "queued":
                raise TaskStateError(
                    f"task {task_id} is {row['status']}; only queued tasks can be cancelled"
                )
            return self._cancel_tree(conn, [task_id], reason=reason)

    def cancel_dependents(self, task_id: str, *, reason: str) -> list[str]:
        """Cancel queued tasks downstream of a terminal failure. Not the root."""
        with closing(self._connect()) as conn, write_tx(conn):
            self._require(conn, task_id)
            children = [
                row["task_id"]
                for row in conn.execute(
                    "SELECT task_id FROM task_dependencies WHERE depends_on = ?", (task_id,)
                )
            ]
            return self._cancel_tree(conn, children, reason=reason)

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _cancel_tree(self, conn, roots: list[str], *, reason: str) -> list[str]:  # type: ignore[no-untyped-def]
        now = _now()
        cancelled: list[str] = []
        queue = list(roots)
        seen: set[str] = set()
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            cursor = conn.execute(
                "UPDATE tasks SET status = 'cancelled', error = ?, finished_at = ?,"
                " updated_at = ? WHERE id = ? AND status = 'queued'",
                (reason[:2000], now, now, current),
            )
            if cursor.rowcount == 1:
                cancelled.append(current)
            queue.extend(
                row["task_id"]
                for row in conn.execute(
                    "SELECT task_id FROM task_dependencies WHERE depends_on = ?", (current,)
                )
            )
        return cancelled

    # ------------------------------------------------------------------ #
    # scheduling, dependencies and restart recovery
    # ------------------------------------------------------------------ #
    def add_dependency(self, task_id: str, depends_on: str) -> dict[str, Any]:
        """Add one prerequisite edge, refusing anything that closes a cycle."""
        if task_id == depends_on:
            raise TaskValidationError("a task cannot depend on itself")

        with closing(self._connect()) as conn, write_tx(conn):
            task = self._require(conn, task_id)
            dependency = self._require(conn, depends_on)
            if task["status"] != "queued":
                raise TaskStateError(
                    f"task {task_id} is {task['status']}; dependencies can only "
                    "change while it is queued"
                )
            if dependency["status"] in ("failed", "cancelled"):
                raise TaskStateError(
                    f"cannot depend on {depends_on}: it is {dependency['status']} "
                    "and can never complete"
                )
            if dependency["status"] == "completed":
                pass  # harmless: the edge never blocks

            # Adding task -> depends_on closes a cycle exactly when task_id is
            # already reachable by walking depends_on's own prerequisites.
            stack = [depends_on]
            seen: set[str] = set()
            while stack:
                current = stack.pop()
                if current == task_id:
                    raise TaskValidationError(
                        f"dependency cycle: {task_id} would depend on itself "
                        f"through {depends_on}"
                    )
                if current in seen:
                    continue
                seen.add(current)
                stack.extend(
                    row["depends_on"]
                    for row in conn.execute(
                        "SELECT depends_on FROM task_dependencies WHERE task_id = ?",
                        (current,),
                    )
                )

            conn.execute(
                "INSERT OR IGNORE INTO task_dependencies (task_id, depends_on)"
                " VALUES (?, ?)",
                (task_id, depends_on),
            )
            conn.execute(
                "UPDATE tasks SET updated_at = ? WHERE id = ?", (_now(), task_id)
            )
            return self._decorate(conn, self._require(conn, task_id))

    def reschedule(
        self,
        task_id: str,
        *,
        scheduled_for: datetime | str | None = None,
        deadline_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Replace the scheduled start and deadline (None clears either)."""
        scheduled = _stamp(scheduled_for)
        deadline = _stamp(deadline_at)
        if deadline is not None and deadline <= _now():
            raise TaskValidationError("deadline_at must be in the future")
        with closing(self._connect()) as conn, write_tx(conn):
            task = self._require(conn, task_id)
            if task["status"] != "queued":
                raise TaskStateError(
                    f"task {task_id} is {task['status']}; only queued tasks can be rescheduled"
                )
            conn.execute(
                "UPDATE tasks SET scheduled_for = ?, deadline_at = ?, updated_at = ?"
                " WHERE id = ?",
                (scheduled, deadline, _now(), task_id),
            )
            return self._decorate(conn, self._require(conn, task_id))

    def expire_overdue(self, *, now: datetime | None = None) -> list[str]:
        """Fail queued tasks whose deadline has passed. Returns their ids."""
        moment = _stamp(now) or _now()
        with closing(self._connect()) as conn, write_tx(conn):
            overdue = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM tasks WHERE status = 'queued'"
                    " AND deadline_at IS NOT NULL AND deadline_at < ?",
                    (moment,),
                )
            ]
            for task_id in overdue:
                conn.execute(
                    "UPDATE tasks SET status = 'failed', error = ?, finished_at = ?,"
                    " updated_at = ? WHERE id = ? AND status = 'queued'",
                    (
                        f"Deadline passed at {moment} before the task could run.",
                        moment,
                        moment,
                        task_id,
                    ),
                )
        return overdue

    def recover_interrupted(self, *, now: datetime | None = None) -> list[str]:
        """Return tasks left `running` by a previous process to the queue.

        The attempt is refunded because no verdict was ever reached; the retry
        limit still bounds how many times a task can be recovered and re-run.
        """
        moment = _stamp(now) or _now()
        with closing(self._connect()) as conn, write_tx(conn):
            interrupted = [
                row["id"]
                for row in conn.execute("SELECT id FROM tasks WHERE status = 'running'")
            ]
            for task_id in interrupted:
                conn.execute(
                    "UPDATE tasks SET status = 'queued', attempts = MAX(attempts - 1, 0),"
                    " started_at = NULL, updated_at = ?, error = ?"
                    " WHERE id = ? AND status = 'running'",
                    (
                        moment,
                        "Recovered after a restart; the attempt was refunded.",
                        task_id,
                    ),
                )
        return interrupted

    @staticmethod
    def _require(conn, task_id: str):  # type: ignore[no-untyped-def]
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFound(f"Unknown task: {task_id}")
        return row

    @staticmethod
    def _decorate(conn, row) -> dict[str, Any]:  # type: ignore[no-untyped-def]
        task = dict(row)
        task["critical"] = bool(task["critical"])
        deps = [
            item["depends_on"]
            for item in conn.execute(
                "SELECT depends_on FROM task_dependencies WHERE task_id = ?"
                " ORDER BY depends_on",
                (task["id"],),
            )
        ]
        blocking = [
            item["depends_on"]
            for item in conn.execute(
                "SELECT d.depends_on FROM task_dependencies d"
                " JOIN tasks p ON p.id = d.depends_on"
                " WHERE d.task_id = ? AND p.status <> 'completed'"
                " ORDER BY d.depends_on",
                (task["id"],),
            )
        ]
        task["dependencies"] = deps
        task["blocked_by"] = blocking
        scheduled = task.get("scheduled_for")
        task["ready"] = (
            task["status"] == "queued"
            and not blocking
            and (scheduled is None or scheduled <= _now())
        )
        return task

    def _decorate_many(self, conn, rows) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
        if not rows:
            return []
        ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in ids)
        deps: dict[str, list[str]] = {task_id: [] for task_id in ids}
        blocking: dict[str, list[str]] = {task_id: [] for task_id in ids}
        for item in conn.execute(
            "SELECT task_id, depends_on FROM task_dependencies"
            f" WHERE task_id IN ({placeholders}) ORDER BY depends_on",
            ids,
        ):
            deps[item["task_id"]].append(item["depends_on"])
        for item in conn.execute(
            "SELECT d.task_id, d.depends_on FROM task_dependencies d"
            " JOIN tasks p ON p.id = d.depends_on"
            f" WHERE d.task_id IN ({placeholders}) AND p.status <> 'completed'"
            " ORDER BY d.depends_on",
            ids,
        ):
            blocking[item["task_id"]].append(item["depends_on"])

        out: list[dict[str, Any]] = []
        now = _now()
        for row in rows:
            task = dict(row)
            task["critical"] = bool(task["critical"])
            task["dependencies"] = deps.get(task["id"], [])
            task["blocked_by"] = blocking.get(task["id"], [])
            scheduled = task.get("scheduled_for")
            task["ready"] = (
                task["status"] == "queued"
                and not task["blocked_by"]
                and (scheduled is None or scheduled <= now)
            )
            out.append(task)
        return out
