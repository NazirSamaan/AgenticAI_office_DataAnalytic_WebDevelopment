"""Loads an agent's specification from agents/<name>/ and builds its prompt.

The system prompt is deliberately stable per conversation (prompt.md + memory
summary) so DeepSeek's prefix cache can hit; the changing user turn goes last.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.agents.memory import AgentMemory
from app.config import REPO_ROOT
from app.errors import ConfigError


@dataclass
class AgentProfile:
    name: str
    role: str
    directory: Path
    config: dict[str, Any]
    prompt: str
    output_schema: dict[str, Any]
    memory: AgentMemory

    @classmethod
    def load(cls, name: str = "atlas", agents_dir: Path | None = None) -> "AgentProfile":
        root = Path(agents_dir) if agents_dir else (REPO_ROOT / "agents")
        directory = root / name
        if not directory.exists():
            raise ConfigError(f"Agent directory not found: {directory}")

        prompt_path = directory / "prompt.md"
        if not prompt_path.exists():
            prompt_path = directory / "charter.md"
        if not prompt_path.exists():
            raise ConfigError(f"{directory} needs prompt.md or charter.md")

        config_path = directory / "config.yaml"
        if not config_path.exists():
            raise ConfigError(f"Missing agent config: {config_path}")
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}

        schema_path = directory / "output_schema.json"
        if not schema_path.exists():
            raise ConfigError(f"Missing agent output schema: {schema_path}")
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        return cls(
            name=name,
            role=str(config.get("role", name)),
            directory=directory,
            config=config,
            prompt=prompt_path.read_text(encoding="utf-8").strip(),
            output_schema=schema,
            memory=AgentMemory(directory / "memory"),
        )

    # ------------------------------------------------------------------ #
    # prompt assembly
    # ------------------------------------------------------------------ #
    @property
    def max_tokens(self) -> int:
        return int(self.config.get("max_tokens", 900))

    @property
    def history_limit(self) -> int:
        return int(self.config.get("history_limit", 20))

    @property
    def token_budget_per_task(self) -> int:
        return int(self.config.get("token_budget_per_task", 12000))

    def build_system_prompt(self) -> str:
        memory = self.memory.summary()
        if not memory:
            return self.prompt
        return f"{self.prompt}\n\n## Stable context (agent memory)\n{memory}"
