"""Conversation and message persistence for Atlas chat."""

from __future__ import annotations

import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.connection import connect


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ConversationStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _connect(self):
        return connect(self.db_path)

    def create(self, title: str | None = None) -> str:
        conversation_id = str(uuid.uuid4())
        title = (title or "New conversation").strip()[:120] or "New conversation"
        now = _now()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (conversation_id, title, now, now),
            )
        return conversation_id

    def exists(self, conversation_id: str) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
        return row is not None

    def touch(self, conversation_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (_now(), conversation_id),
            )

    def append(
        self,
        conversation_id: str,
        *,
        role: str,
        content: str,
        reasoning: str | None = None,
        model: str | None = None,
        routing_reason: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        reasoning_tokens: int = 0,
        cost_bnd: float = 0.0,
    ) -> int:
        now = _now()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, reasoning, model,"
                " routing_reason, prompt_tokens, completion_tokens, cache_hit_tokens,"
                " cache_miss_tokens, reasoning_tokens, cost_bnd, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    conversation_id,
                    role,
                    content,
                    reasoning,
                    model,
                    routing_reason,
                    prompt_tokens,
                    completion_tokens,
                    cache_hit_tokens,
                    cache_miss_tokens,
                    reasoning_tokens,
                    cost_bnd,
                    now,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
            )
            return int(cursor.lastrowid)

    def history(self, conversation_id: str, limit: int = 20) -> list[dict[str, str]]:
        """Most recent messages in chronological order, prompt-ready."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE conversation_id = ?"
                " AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]

    def messages(self, conversation_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, role, content, reasoning, model, routing_reason,"
                " prompt_tokens, completion_tokens, cache_hit_tokens, cache_miss_tokens,"
                " reasoning_tokens, cost_bnd, created_at"
                " FROM messages WHERE conversation_id = ? ORDER BY id ASC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at,"
                " (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count"
                " FROM conversations c WHERE c.id = ?",
                (conversation_id,),
            ).fetchone()
        return dict(row) if row else None

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at,"
                " (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count"
                " FROM conversations c ORDER BY c.updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]
