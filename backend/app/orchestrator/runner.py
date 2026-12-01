"""Task executors: how a queued task turns into a paid agent call.

The executor is deliberately thin. Money, routing and the control plane stay
where Phase 1 put them: `LLMService` reserves budget and enforces the stop,
`ModelRouter` decides model and effort with a recorded reason. The executor
only turns a task row into a prompt and reports what came back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

from app.agents.profile import AgentProfile
from app.llm.client import LLMService
from app.llm.router import ModelRouter


@dataclass(frozen=True)
class TaskOutcome:
    output: str
    cost_bnd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    model: str = ""
    routing_reason: str = ""


@runtime_checkable
class TaskRunner(Protocol):
    agent: str

    async def run(self, task: Mapping[str, Any]) -> TaskOutcome:  # pragma: no cover
        ...


class AgentTaskRunner:
    """Runs one task as one completion by one agent profile."""

    def __init__(
        self,
        *,
        profile: AgentProfile,
        llm: LLMService,
        router: ModelRouter,
    ) -> None:
        self.profile = profile
        self.llm = llm
        self.router = router
        self.agent = profile.name

    async def run(self, task: Mapping[str, Any]) -> TaskOutcome:
        decision = self.router.route(
            complexity=str(task.get("complexity") or "standard"),
            task_kind=str(task.get("kind") or "task"),
            critical=bool(task.get("critical")),
        )
        messages = [
            {"role": "system", "content": self.profile.build_system_prompt()},
            {"role": "user", "content": self._prompt(task)},
        ]
        response = await self.llm.complete(
            agent=self.profile.name,
            messages=messages,
            max_tokens=self.profile.max_tokens,
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            critical=bool(task.get("critical")),
            routing_reason=decision.reason,
            task_id=str(task["id"]),
        )
        return TaskOutcome(
            output=response.content,
            cost_bnd=response.cost_bnd,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            reasoning_tokens=response.usage.reasoning_tokens,
            model=response.model,
            routing_reason=decision.reason,
        )

    @staticmethod
    def _prompt(task: Mapping[str, Any]) -> str:
        description = str(task.get("description") or "").strip()
        parts = [
            f"Delegated task: {task['subject']}",
            f"Priority: {task.get('priority', 'normal')} · complexity: {task.get('complexity', 'standard')}",
        ]
        if description:
            parts.extend(["", "Details:", description])
        parts.extend(
            [
                "",
                "Return the finished work product itself, not a plan for it.",
                "If the task cannot be done within your authority, say so plainly and name what is missing.",
            ]
        )
        return "\n".join(parts)
