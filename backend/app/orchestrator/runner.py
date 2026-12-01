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
from app.consistency import requirement_definitions
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.orchestrator.tasks import TaskStore
from app.projects import ProjectStore
from app.structured import (
    CHECKLIST_SCHEMA,
    REQUIREMENTS_SCHEMA,
    StructuredError,
    parse_checklist_cases,
    parse_requirement_statements,
    render_checklist,
    render_matrix,
    render_requirements,
    validate_checklist,
    validate_requirements,
)


@dataclass(frozen=True)
class TaskOutcome:
    output: str
    cost_bnd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    model: str = ""
    routing_reason: str = ""
    finish_reason: str = ""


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
        projects: ProjectStore | None = None,
        tasks: TaskStore | None = None,
        memory_chars: int = 1500,
    ) -> None:
        self.profile = profile
        self.llm = llm
        self.router = router
        self.projects = projects
        self.tasks = tasks
        self.memory_chars = memory_chars
        self.agent = profile.name

    async def run(self, task: Mapping[str, Any]) -> TaskOutcome:
        messages = [
            {"role": "system", "content": self._system_prompt(task)},
            {"role": "user", "content": self._prompt(task)},
        ]
        upstream = self._upstream(task)
        if upstream:
            messages[1]["content"] = f"{messages[1]['content']}\n\n{upstream}"

        artifact = task.get("artifact")
        if artifact == "requirements":
            return await self._requirements(task, messages)
        if artifact == "checklist":
            return await self._checklist(task, messages)
        if artifact == "matrix":
            return self._matrix(task)

        decision = self.router.route(
            complexity=str(task.get("complexity") or "standard"),
            task_kind=str(task.get("kind") or "task"),
            critical=bool(task.get("critical")),
        )
        max_tokens = int(task.get("max_output_tokens") or self.profile.max_tokens)
        response = await self.llm.complete(
            agent=self.profile.name,
            messages=messages,
            max_tokens=max_tokens,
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
            finish_reason=response.finish_reason or "",
        )

    # ------------------------------------------------------------------ #
    # structured artifacts: JSON in, deterministic Markdown out
    # ------------------------------------------------------------------ #
    async def _requirements(
        self, task: Mapping[str, Any], messages: list[dict[str, Any]]
    ) -> TaskOutcome:
        decision = self.router.route(
            complexity=str(task.get("complexity") or "routine"),
            task_kind="requirements",
            critical=bool(task.get("critical")),
        )
        data, response = await self.llm.complete_json(
            schema=REQUIREMENTS_SCHEMA,
            agent=self.profile.name,
            messages=messages,
            max_tokens=int(task.get("max_output_tokens") or self.profile.max_tokens),
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            critical=bool(task.get("critical")),
            routing_reason=decision.reason,
            task_id=str(task["id"]),
        )
        title, requirements, assumptions, out_of_scope = validate_requirements(data)
        return TaskOutcome(
            output=render_requirements(title, requirements, assumptions, out_of_scope),
            cost_bnd=response.cost_bnd,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            reasoning_tokens=response.usage.reasoning_tokens,
            model=response.model,
            routing_reason=decision.reason,
            finish_reason=response.finish_reason or "",
        )

    async def _checklist(
        self, task: Mapping[str, Any], messages: list[dict[str, Any]]
    ) -> TaskOutcome:
        known = self._canonical_requirement_ids(task)
        if not known:
            raise StructuredError(
                "checklist task has no delivered requirement IDs to reference"
            )
        messages = list(messages)
        messages[1]["content"] = (
            f"{messages[1]['content']}\n\nOnly these requirement IDs exist: "
            + ", ".join(known)
        )
        decision = self.router.route(
            complexity=str(task.get("complexity") or "routine"),
            task_kind="checklist",
            critical=bool(task.get("critical")),
        )
        data, response = await self.llm.complete_json(
            schema=CHECKLIST_SCHEMA,
            agent=self.profile.name,
            messages=messages,
            max_tokens=int(task.get("max_output_tokens") or self.profile.max_tokens),
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            critical=bool(task.get("critical")),
            routing_reason=decision.reason,
            task_id=str(task["id"]),
        )
        title, cases = validate_checklist(data, known)
        return TaskOutcome(
            output=render_checklist(title, cases),
            cost_bnd=response.cost_bnd,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            reasoning_tokens=response.usage.reasoning_tokens,
            model=response.model,
            routing_reason=decision.reason,
            finish_reason=response.finish_reason or "",
        )

    def _matrix(self, task: Mapping[str, Any]) -> TaskOutcome:
        requirement_text = self._upstream_artifact_text(task, "requirements")
        checklist_text = self._upstream_artifact_text(task, "checklist")
        if not requirement_text:
            raise StructuredError("matrix task has no delivered requirements document")
        if not checklist_text:
            raise StructuredError("matrix task has no delivered checklist")
        requirements = parse_requirement_statements(requirement_text)
        cases = parse_checklist_cases(checklist_text)
        if not requirements or not cases:
            raise StructuredError("matrix task could not parse delivered tables")
        return TaskOutcome(
            output=render_matrix(requirements, cases),
            model="deterministic",
            routing_reason="traceability matrix generated from delivered IDs",
            finish_reason="stop",
        )

    def _upstream_artifact_text(self, task: Mapping[str, Any], artifact: str) -> str:
        if self.tasks is None:
            return ""
        queue = [str(item) for item in task.get("dependencies") or []]
        seen: set[str] = set()
        while queue:
            task_id = queue.pop(0)
            if task_id in seen:
                continue
            seen.add(task_id)
            node = self.tasks.get(task_id)
            if node is None:
                continue
            if node.get("artifact") == artifact and node.get("output"):
                return str(node["output"])
            queue.extend(str(item) for item in node.get("dependencies") or [])
        return ""

    def _canonical_requirement_ids(self, task: Mapping[str, Any]) -> list[str]:
        text = self._upstream_artifact_text(task, "requirements")
        if not text:
            return []
        return [req_id for req_id, _ in parse_requirement_statements(text)]

    def _upstream(self, task: Mapping[str, Any]) -> str:
        """Outputs of this task's *transitive* prerequisites, bounded.

        Direct dependencies alone are not enough: a checklist that depends on
        the second half of a requirements document must still see the first
        half, or it invents its own identifiers. Nearest prerequisites first,
        then their prerequisites, with a hard character budget so this cannot
        become an unbounded token sink.
        """
        if self.tasks is None:
            return ""
        queue = [str(item) for item in task.get("dependencies") or []]
        if not queue:
            return ""

        ordered = []
        seen: set[str] = set()
        while queue:
            task_id = queue.pop(0)
            if task_id in seen:
                continue
            seen.add(task_id)
            node = self.tasks.get(task_id)
            if node is None:
                continue
            ordered.append(node)
            queue.extend(
                str(item) for item in node.get("dependencies") or [] if item not in seen
            )

        blocks: list[str] = []
        used = 0
        canonical_ids: list[str] = []
        for upstream in ordered:
            if not upstream.get("output"):
                continue
            text = " ".join(str(upstream["output"]).split())
            snippet = text[:8000]
            artifact = upstream.get("artifact") or "other"
            if artifact == "requirements":
                canonical_ids = requirement_definitions(str(upstream["output"]))
            header = (
                f"### Upstream task: {upstream['subject']} "
                f"(artifact={artifact}, status={upstream['status']})"
            )
            block = f"{header}\n{snippet}"
            if used + len(block) > 16000:
                break
            blocks.append(block)
            used += len(block)
        if not blocks:
            return ""
        prefix = (
            "## Upstream work you depend on (bounded)\n"
            "Reuse any identifier codes (for example FR-01, NFR-02) from these "
            "deliverables exactly; never invent a replacement set.\n"
        )
        if canonical_ids:
            prefix += (
                "CANONICAL REQUIREMENT IDs from the delivered requirements document "
                "(use only these): " + ", ".join(canonical_ids) + "\n"
            )
        return prefix + "\n\n" + "\n\n".join(blocks)

    def _system_prompt(self, task: Mapping[str, Any]) -> str:
        base = self.profile.build_system_prompt()
        project_id = task.get("project_id")
        if not project_id or self.projects is None:
            return base
        # Only relevant, bounded memory is injected; the task text is the query.
        context = self.projects.context(
            str(project_id),
            f"{task.get('subject', '')} {task.get('description', '')}",
            max_chars=self.memory_chars,
        )
        if not context:
            return base
        return f"{base}\n\n## Shared project memory (bounded)\n{context}"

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
                "If the task refers to identifiers from an upstream deliverable, use them verbatim.",
                "If you define test cases or requirements, give every one its own unique ID.",
                "Every test case must be its own table row; never define an ID only in prose.",
                "If the task cannot be done within your authority, say so plainly and name what is missing.",
            ]
        )
        return "\n".join(parts)
