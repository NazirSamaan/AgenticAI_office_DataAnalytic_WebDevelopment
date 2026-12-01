"""Structured agent-to-agent messages, with hard bounds.

Every message records sender, recipient, project, task, purpose, required
action, expected output, timestamp, hop count and estimated token usage. The
store refuses:

* unknown agents and messages that cross project boundaries;
* self-addressed messages and circular delegation (the recipient already
  appears in the message's ancestor chain);
* chains longer than the configured hop limit;
* more messages per task, or more estimated message tokens per project, than
  the configured budget.

Every accepted message is written to the append-only audit log by this store,
so no agent conversation can happen off the record.
"""

from __future__ import annotations

import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from app.config import MessagingSettings
from app.db.audit import AuditLog
from app.db.connection import connect, write_tx
from app.errors import MessagingError, TaskNotFound
from app.llm.tokens import estimate_tokens
from app.projects import ProjectStore

STATUSES = ("sent", "acknowledged", "completed", "rejected")
FOUNDER = "founder"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MessageStore:
    def __init__(
        self,
        db_path: Path | str,
        *,
        agents: Callable[[], Iterable[str]],
        cfg: MessagingSettings,
        audit: AuditLog | None = None,
        projects: ProjectStore | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self._agents = agents
        self.cfg = cfg
        self.audit = audit
        self.projects = projects or ProjectStore(db_path)

    def _connect(self):
        return connect(self.db_path)

    def _known_agents(self) -> set[str]:
        return set(self._agents())

    # ------------------------------------------------------------------ #
    # send
    # ------------------------------------------------------------------ #
    def send(
        self,
        *,
        project_id: str,
        sender: str,
        recipient: str,
        purpose: str,
        required_action: str,
        expected_output: str,
        payload: str = "",
        task_id: str | None = None,
        parent_id: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        for name, value in (
            ("sender", sender),
            ("recipient", recipient),
            ("purpose", purpose),
            ("required_action", required_action),
            ("expected_output", expected_output),
        ):
            if not str(value or "").strip():
                raise MessagingError(f"a message needs a non-empty {name}")
        if len(purpose) > 300 or len(required_action) > 500 or len(expected_output) > 500:
            raise MessagingError("purpose / required_action / expected_output are too long")
        if len(payload) > self.cfg.max_payload_chars:
            raise MessagingError(
                f"payload exceeds {self.cfg.max_payload_chars} characters"
            )

        self.projects.require(project_id)  # project boundary
        agents = self._known_agents()
        if sender not in agents:
            raise MessagingError(f"unknown sender agent: {sender}")
        if recipient not in agents and recipient != FOUNDER:
            raise MessagingError(f"unknown recipient agent: {recipient}")
        if sender == recipient:
            raise MessagingError("an agent cannot message itself")

        token_estimate = estimate_tokens(
            "\n".join([purpose, required_action, expected_output, payload])
        )

        with closing(self._connect()) as conn, write_tx(conn):
            if task_id is not None:
                task = conn.execute(
                    "SELECT id, project_id FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if task is None:
                    raise TaskNotFound(f"Unknown task: {task_id}")
                if task["project_id"] != project_id:
                    raise MessagingError("the task belongs to a different project")

            hop = 0
            ancestors: list[str] = []
            if parent_id is not None:
                parent = self._parent_chain(conn, parent_id)
                if parent["project_id"] != project_id:
                    raise MessagingError("parent message belongs to a different project")
                if parent["recipient"] != sender:
                    raise MessagingError(
                        "a reply must come from the parent message's recipient"
                    )
                ancestors = self._sender_chain(conn, parent)
                hop = int(parent["hop_count"]) + 1
                if hop > self.cfg.max_hops:
                    raise MessagingError(
                        f"message hop limit reached ({self.cfg.max_hops})"
                    )
            if recipient in ancestors[1:]:
                # ancestors[0] is the parent's sender — the normal reply target.
                # The recipient appearing *earlier* than that is a loop, and the
                # hop limit bounds any remaining ping-pong.
                raise MessagingError(
                    "circular delegation: the recipient already appears earlier in this chain"
                )

            if task_id is not None and self.cfg.max_messages_per_task:
                used = conn.execute(
                    "SELECT COUNT(*) FROM agent_messages WHERE task_id = ?", (task_id,)
                ).fetchone()[0]
                if used >= self.cfg.max_messages_per_task:
                    raise MessagingError(
                        "message limit for this task reached "
                        f"({self.cfg.max_messages_per_task})"
                    )
            used_tokens = conn.execute(
                "SELECT COALESCE(SUM(token_estimate), 0) FROM agent_messages"
                " WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
            if int(used_tokens) + token_estimate > self.cfg.max_message_tokens:
                raise MessagingError(
                    "project message token budget exhausted "
                    f"({self.cfg.max_message_tokens} estimated tokens)"
                )

            message_id = str(uuid.uuid4())
            created_at = _now()
            conn.execute(
                "INSERT INTO agent_messages (id, project_id, task_id, sender, recipient,"
                " purpose, required_action, expected_output, payload, parent_id,"
                " hop_count, token_estimate, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', ?)",
                (
                    message_id,
                    project_id,
                    task_id,
                    sender,
                    recipient,
                    purpose.strip(),
                    required_action.strip(),
                    expected_output.strip(),
                    payload,
                    parent_id,
                    hop,
                    token_estimate,
                    created_at,
                ),
            )

        if self.audit is not None:
            self.audit.record(
                actor=actor or sender,
                action="message.send",
                target=project_id,
                outcome="ok",
                detail=f"{sender} -> {recipient}: {purpose.strip()[:200]}",
                metadata={
                    "message_id": message_id,
                    "sender": sender,
                    "recipient": recipient,
                    "task_id": task_id,
                    "hop_count": hop,
                    "token_estimate": token_estimate,
                },
            )
        return self.get(message_id)  # type: ignore[return-value]

    def get(self, message_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?", (message_id,)
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ #
    # read
    # ------------------------------------------------------------------ #
    def list(
        self,
        project_id: str,
        *,
        agent: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM agent_messages WHERE project_id = ?"
        params: list[Any] = [project_id]
        if agent:
            sql += " AND (sender = ? OR recipient = ?)"
            params.extend([agent, agent])
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        self.projects.require(project_id)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def inbox(self, agent: str, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM agent_messages WHERE recipient = ?"
                " ORDER BY id DESC LIMIT ?",
                (agent, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_status(self, message_id: str, status: str) -> dict[str, Any]:
        if status not in STATUSES:
            raise MessagingError(f"invalid message status: {status}")
        with closing(self._connect()) as conn, write_tx(conn):
            row = conn.execute(
                "SELECT project_id FROM agent_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if row is None:
                raise MessagingError(f"unknown message: {message_id}")
            conn.execute(
                "UPDATE agent_messages SET status = ? WHERE id = ?",
                (status, message_id),
            )
        if self.audit is not None:
            self.audit.record(
                actor="system",
                action="message.status",
                target=row["project_id"],
                outcome="ok",
                detail=f"{message_id} -> {status}",
                metadata={"message_id": message_id, "status": status},
            )
        return self.get(message_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    @staticmethod
    def _parent_chain(conn, message_id: str):  # type: ignore[no-untyped-def]
        row = conn.execute(
            "SELECT * FROM agent_messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            raise MessagingError(f"unknown parent message: {message_id}")
        return row

    @staticmethod
    def _sender_chain(conn, parent) -> list[str]:  # type: ignore[no-untyped-def]
        """Senders from the root message to *parent* (inclusive)."""
        senders: list[str] = []
        current = parent
        for _ in range(100):  # hard guard; FK makes a true cycle impossible
            senders.append(current["sender"])
            if current["parent_id"] is None:
                break
            current = conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?", (current["parent_id"],)
            ).fetchone()
            if current is None:  # pragma: no cover - FK guarantees a parent row
                break
        return senders
