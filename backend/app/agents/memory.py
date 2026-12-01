"""Per-agent private memory.

File-backed JSON so it is inspectable and versionable, but bounded: only a short
summary is ever injected into a prompt, because tokens cost money.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class AgentMemory:
    def __init__(self, directory: Path, max_chars: int = 1200) -> None:
        self.directory = Path(directory)
        self.max_chars = max_chars

    # ------------------------------------------------------------------ #
    # storage
    # ------------------------------------------------------------------ #
    def _path(self, name: str) -> Path:
        return self.directory / f"{name}.json"

    def _read(self, name: str, default: Any) -> Any:
        path = self._path(name)
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return default

    def _write(self, name: str, data: Any) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._path(name).write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    # ------------------------------------------------------------------ #
    # content
    # ------------------------------------------------------------------ #
    def preferences(self) -> dict[str, Any]:
        return self._read("preferences", {})

    def decisions(self) -> list[dict[str, str]]:
        return self._read("decisions", [])

    def lessons(self) -> list[dict[str, str]]:
        return self._read("lessons", [])

    def add_decision(self, text: str) -> None:
        items = self.decisions()
        items.append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "text": text})
        self._write("decisions", items[-50:])

    def add_lesson(self, text: str) -> None:
        items = self.lessons()
        items.append({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "text": text})
        self._write("lessons", items[-50:])

    def summary(self) -> str:
        """Compact, stable text for the START of the prompt (cache-friendly)."""
        parts: list[str] = []

        prefs = self.preferences()
        if prefs:
            flat = "; ".join(f"{key}={value}" for key, value in prefs.items())
            parts.append(f"Preferences: {flat}")

        decisions = self.decisions()
        if decisions:
            recent = " | ".join(item.get("text", "") for item in decisions[-5:])
            parts.append(f"Recent decisions: {recent}")

        lessons = self.lessons()
        if lessons:
            recent = " | ".join(item.get("text", "") for item in lessons[-3:])
            parts.append(f"Lessons: {recent}")

        text = "\n".join(parts)
        if len(text) > self.max_chars:
            text = text[: self.max_chars].rsplit(" ", 1)[0] + " …"
        return text
