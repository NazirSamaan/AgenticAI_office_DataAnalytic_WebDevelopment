"""Agent registry: which agent directories exist and which may take tasks.

Adding a specialist later is a directory under agents/ plus `enabled: true` in
its config.yaml — no code change and no second registry. Agents that are not
enabled are visible to the control plane (they can be paused) but are never
dispatched work.
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.agents.profile import AgentProfile
from app.config import REPO_ROOT
from app.errors import ConfigError
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.orchestrator.runner import AgentTaskRunner
from app.orchestrator.tasks import TaskStore
from app.projects import ProjectStore

logger = logging.getLogger("nexus.registry")

_REQUIRED = ("config.yaml", "output_schema.json")


class AgentRegistry:
    def __init__(self, agents_dir: Path | None = None) -> None:
        self.agents_dir = Path(agents_dir) if agents_dir else (REPO_ROOT / "agents")
        self._profiles: dict[str, AgentProfile] = {}

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    def names(self) -> list[str]:
        """Every well-formed agent directory, enabled or not."""
        if not self.agents_dir.is_dir():
            return []
        out: list[str] = []
        for entry in sorted(self.agents_dir.iterdir()):
            if not entry.is_dir():
                continue
            if all((entry / required).exists() for required in _REQUIRED) and any(
                (entry / candidate).exists() for candidate in ("prompt.md", "charter.md")
            ):
                out.append(entry.name)
        return out

    def load(self, name: str) -> AgentProfile:
        if name in self._profiles:
            return self._profiles[name]
        if name not in self.names():
            raise ConfigError(f"Unknown agent: {name}")
        profile = AgentProfile.load(name, self.agents_dir)
        self._profiles[name] = profile
        return profile

    def enabled(self) -> list[str]:
        out: list[str] = []
        for name in self.names():
            try:
                profile = self.load(name)
            except (ConfigError, ValueError) as exc:
                logger.warning("Skipping agent %s: %s", name, exc)
                continue
            if profile.config.get("enabled", True) is False:
                continue
            out.append(name)
        return out

    # ------------------------------------------------------------------ #
    # executors
    # ------------------------------------------------------------------ #
    def build_runners(
        self,
        *,
        llm: LLMService,
        router: ModelRouter,
        projects: ProjectStore | None = None,
        tasks: TaskStore | None = None,
        memory_chars: int = 1500,
    ) -> dict[str, AgentTaskRunner]:
        runners: dict[str, AgentTaskRunner] = {}
        for name in self.enabled():
            profile = self.load(name)
            runners[name] = AgentTaskRunner(
                profile=profile,
                llm=llm,
                router=router,
                projects=projects,
                tasks=tasks,
                memory_chars=memory_chars,
            )
        return runners
