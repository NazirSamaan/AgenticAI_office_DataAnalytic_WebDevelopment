"""Atlas planning and review: structured JSON the engine can actually execute.

Two rules shape this module:

1. Atlas proposes, code disposes. A plan is validated against the registry and
   the budget before a single task row is written.
2. Estimates come from configured prices and the configured model, never from
   a number invented in a prompt.

Only Atlas's own outputs (plan, review) are paid calls here; task execution is
paid by the executors and tracked on the task rows.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from app.agents.profile import AgentProfile
from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig
from app.errors import PlanValidationError
from app.llm.client import LLMService
from app.llm.pricing import is_peak, worst_case_cost_usd
from app.llm.tokens import estimate_tokens
from app.llm.router import ModelRouter


REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "summary", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "needs_revision", "fail"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["task_index", "issue", "required_fix"],
                "properties": {
                    "task_index": {"type": "integer", "minimum": 0},
                    "issue": {"type": "string"},
                    "required_fix": {"type": "string"},
                },
            },
        },
    },
}

MAX_REVIEW_FINDINGS = 3
# The reviewer must see the actual work product, not a teaser. 1 200 chars was
# short enough that a complete document was judged "truncated" because its
# later sections were cut off in the prompt.
MAX_REVIEW_OUTPUT_CHARS = 6000


class AtlasPlanner:
    def __init__(
        self,
        *,
        llm: LLMService,
        profile: AgentProfile,
        models_cfg: ModelsConfig,
        budget_cfg: BudgetConfig,
        budget: BudgetEngine,
        router: ModelRouter,
        max_tasks: int = 8,
        max_output_tokens: int = 1600,
    ) -> None:
        self.llm = llm
        self.profile = profile
        self.models = models_cfg
        self.budget_cfg = budget_cfg
        self.budget = budget
        self.router = router
        self.max_tasks = max_tasks
        self.max_output_tokens = max_output_tokens

    # ------------------------------------------------------------------ #
    # planning
    # ------------------------------------------------------------------ #
    async def plan(
        self,
        objective: str,
        *,
        allowed_agents: Iterable[str],
        project_context: str = "",
        max_cost_bnd: float | None = None,
    ) -> dict[str, Any]:
        agents = sorted(set(allowed_agents))
        if not agents:
            raise PlanValidationError("no agent is enabled, so no plan can be executed")

        decision = self.router.route(complexity="standard", task_kind="planning")
        prompt = self._plan_prompt(objective, agents, project_context)
        previously = self.budget.snapshot().month_spend_bnd
        data, response = await self.llm.complete_json(
            schema=self.profile.output_schema,
            agent=self.profile.name,
            messages=[
                {"role": "system", "content": self.profile.build_system_prompt()},
                {"role": "user", "content": prompt},
            ],
            max_tokens=self.max_output_tokens,
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            routing_reason=decision.reason,
        )

        self.validate_plan(data, allowed_agents=agents)
        estimate = self.estimate_plan_cost(data)

        spent_now = max(0.0, self.budget.snapshot().month_spend_bnd - previously)
        if max_cost_bnd is not None and estimate["total_bnd"] > max_cost_bnd:
            raise PlanValidationError(
                f"estimated plan cost {estimate['total_bnd']:.6f} BND exceeds the "
                f"allowed cap of {max_cost_bnd:.2f} BND"
            )
        remaining = self.budget.snapshot().remaining_preferred_bnd
        if estimate["total_bnd"] > remaining:
            raise PlanValidationError(
                f"estimated plan cost {estimate['total_bnd']:.6f} BND exceeds the "
                f"remaining preferred budget of {remaining:.6f} BND"
            )

        estimate["planner_cost_bnd"] = round(spent_now, 8)
        return {
            "plan": data,
            "estimate": estimate,
            "planner": {
                "model": response.model,
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "cost_bnd": round(spent_now, 8),
                "routing_reason": decision.reason,
            },
        }

    def validate_plan(self, plan: Mapping[str, Any], *, allowed_agents: Iterable[str]) -> None:
        tasks = list(plan.get("tasks") or [])
        if not tasks:
            raise PlanValidationError("the plan contains no tasks")
        if len(tasks) > self.max_tasks:
            raise PlanValidationError(
                f"the plan contains {len(tasks)} tasks; the limit is {self.max_tasks}"
            )
        allowed = set(allowed_agents)
        ids = [str(task.get("id")) for task in tasks]
        if len(set(ids)) != len(ids):
            raise PlanValidationError("the plan reuses a task id")
        known = set(ids)
        artifact_counts: dict[str, int] = {}
        for task in tasks:
            artifact = task.get("artifact")
            if artifact is not None:
                if artifact not in ("requirements", "checklist", "matrix", "other"):
                    raise PlanValidationError(
                        f"task {task.get('id')} has an unknown artifact: {artifact}"
                    )
                artifact_counts[artifact] = artifact_counts.get(artifact, 0) + 1
        for kind in ("requirements", "checklist", "matrix"):
            if artifact_counts.get(kind, 0) > 1:
                raise PlanValidationError(
                    f"the plan declares more than one '{kind}' task; there must be "
                    "exactly one canonical document of each kind"
                )
        if artifact_counts.get("checklist") and not artifact_counts.get("requirements"):
            raise PlanValidationError("a checklist plan needs a requirements task")
        if artifact_counts.get("matrix") and not (
            artifact_counts.get("requirements") and artifact_counts.get("checklist")
        ):
            raise PlanValidationError(
                "a matrix plan needs both a requirements task and a checklist task"
            )
        for task in tasks:
            owner = str(task.get("owner") or "")
            if owner not in allowed:
                raise PlanValidationError(
                    f"task {task.get('id')} is assigned to '{owner}', which is not an "
                    f"enabled agent ({', '.join(sorted(allowed))})"
                )
            for dependency in task.get("depends_on") or []:
                if dependency not in known:
                    raise PlanValidationError(
                        f"task {task.get('id')} depends on unknown task {dependency}"
                    )
                if dependency == task.get("id"):
                    raise PlanValidationError(f"task {task.get('id')} depends on itself")

        # Kahn's algorithm: a cycle is a plan the queue can never start.
        indegree = {task_id: 0 for task_id in ids}
        edges: dict[str, list[str]] = {task_id: [] for task_id in ids}
        for task in tasks:
            for dependency in task.get("depends_on") or []:
                edges[dependency].append(str(task["id"]))
                indegree[str(task["id"])] += 1
        ready = [task_id for task_id, degree in indegree.items() if degree == 0]
        visited = 0
        while ready:
            current = ready.pop()
            visited += 1
            for nxt in edges[current]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
        if visited != len(ids):
            raise PlanValidationError("the plan's task dependencies contain a cycle")

    # ------------------------------------------------------------------ #
    # cost estimation
    # ------------------------------------------------------------------ #
    def estimate_plan_cost(self, plan: Mapping[str, Any]) -> dict[str, Any]:
        """Worst-case BND for the whole plan at the current pricing window."""
        spec = self.models.spec(self.models.defaults.model)
        peak = is_peak(datetime.now(timezone.utc), self._schedule())
        system_tokens = estimate_tokens(self.profile.build_system_prompt())
        max_output = self.max_output_tokens

        task_cost = 0.0
        task_tokens = 0
        for task in plan.get("tasks") or []:
            prompt_tokens = system_tokens + estimate_tokens(
                f"{task.get('title', '')} {task.get('rationale', '')}"
            ) + 200
            task_tokens += prompt_tokens
            task_cost += worst_case_cost_usd(
                estimated_input_tokens=prompt_tokens,
                max_output_tokens=max_output,
                spec=spec,
                peak=peak,
            )

        planner_tokens = system_tokens + 900
        planner_cost = worst_case_cost_usd(
            estimated_input_tokens=planner_tokens,
            max_output_tokens=max_output,
            spec=spec,
            peak=peak,
        )
        review_tokens = system_tokens + 600 + 300 * max(1, len(plan.get("tasks") or []))
        review_cost = worst_case_cost_usd(
            estimated_input_tokens=review_tokens,
            max_output_tokens=max_output,
            spec=spec,
            peak=peak,
        )
        total_usd = planner_cost + task_cost + review_cost
        return {
            "model": self.models.defaults.model,
            "peak": peak,
            "task_count": len(plan.get("tasks") or []),
            "planner_usd": round(planner_cost, 8),
            "tasks_usd": round(task_cost, 8),
            "review_usd": round(review_cost, 8),
            "total_usd": round(total_usd, 8),
            "total_bnd": round(self.budget_cfg.usd_to_bnd(total_usd), 10),
        }

    def _schedule(self):  # type: ignore[no-untyped-def]
        from app.config import load_schedule

        return load_schedule()

    # ------------------------------------------------------------------ #
    # review
    # ------------------------------------------------------------------ #
    async def review(
        self,
        objective: str,
        results: list[Mapping[str, Any]],
        *,
        max_cost_bnd: float | None = None,
    ) -> dict[str, Any]:
        # Same reasoning-budget constraint as review_evidence: keep the JSON
        # output inside max_tokens by not spending it on thinking.
        decision = self.router.route(complexity="routine", task_kind="review")
        prompt = self._review_prompt(objective, results)
        before = self.budget.snapshot().month_spend_bnd
        data, response = await self.llm.complete_json(
            schema=REVIEW_SCHEMA,
            agent=self.profile.name,
            messages=[
                {"role": "system", "content": self.profile.build_system_prompt()},
                {"role": "user", "content": prompt},
            ],
            max_tokens=self.max_output_tokens,
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            routing_reason=decision.reason,
        )
        # complete_json may make a repair call; the budget delta is the only
        # honest number, the final response alone understates the cost.
        spent = round(
            max(0.0, self.budget.snapshot().month_spend_bnd - before), 10
        )
        data["findings"] = list(data.get("findings") or [])[:MAX_REVIEW_FINDINGS]
        return {
            "review": data,
            "reviewer": {
                "model": response.model,
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "cost_bnd": spent,
                "routing_reason": decision.reason,
            },
        }

    # ------------------------------------------------------------------ #
    # prompts
    # ------------------------------------------------------------------ #
    def _plan_prompt(
        self, objective: str, agents: list[str], project_context: str
    ) -> str:
        schema = json.dumps(self.profile.output_schema, separators=(",", ":"))
        lines = [
            "The Founder has given this objective:",
            objective.strip(),
            "",
            f"Enabled agents you may assign work to: {', '.join(agents)}.",
            f"Produce between 1 and {self.max_tasks} tasks. Each task must have an",
            "owner from that list, acceptance criteria, a priority and its id-based",
            "dependencies. Keep tasks small enough for one model call each.",
            "Do not assign work to 'founder'; anything needing the Founder must be an",
            "open question instead.",
            "",
            "When the objective needs documents, declare exactly one task with",
            "artifact='requirements' (the single canonical requirements document),",
            "exactly one with artifact='checklist', and exactly one with",
            "artifact='matrix'. Do not split the requirements into drafts/finalise",
            "steps and do not create two requirements documents. The checklist must",
            "use the requirement IDs that the requirements task will deliver, and the",
            "matrix must cite those requirement IDs and the checklist's test-case IDs.",
            "Require every test case to be its own table row with a unique ID.",
            "Other tasks may use artifact='other'.",
            "",
            "Return json only, matching this schema exactly:",
            schema,
        ]
        if project_context:
            lines.extend(["", "Shared project memory (may be incomplete):", project_context])
        return "\n".join(lines)

    async def review_evidence(
        self,
        objective: str,
        acceptance: list[str],
        evidence: str,
        *,
        label: str,
        covered_chars: int,
        total_chars: int,
        file_names: list[str],
    ) -> dict[str, Any]:
        """Review one bounded evidence block built from real files on disk."""
        # Structured judgment over supplied evidence does not need a reasoning
        # pass, and reasoning tokens are billed inside max_tokens (observed
        # live: a 2 600-token review produced truncated JSON and a repair call).
        decision = self.router.route(complexity="routine", task_kind="review")
        lines = [
            "You are reviewing files that were actually written to disk for this objective.",
            objective.strip(),
            "",
            f"Evidence block: {label}",
            f"Coverage: {covered_chars} of {total_chars} delivered characters.",
            "Files represented in this block: " + (", ".join(file_names) or "(none)"),
            "",
            "Acceptance criteria:",
        ]
        lines.extend(f"- {item}" for item in acceptance or ["(none supplied)"])
        lines.extend(
            [
                "",
                "Rules:",
                "- Judge only the evidence below. Do not assume content you cannot see.",
                "- If coverage is incomplete, state that limitation in the summary and",
                "  never return verdict 'pass'.",
                "- verdict 'pass' only when the visible work satisfies the acceptance criteria.",
                "- Return json only: {verdict, summary, findings:[{task_index, issue, required_fix}]}.",
                "",
                "--- BEGIN EVIDENCE ---",
                evidence,
                "--- END EVIDENCE ---",
            ]
        )
        before = self.budget.snapshot().month_spend_bnd
        data, response = await self.llm.complete_json(
            schema=REVIEW_SCHEMA,
            agent=self.profile.name,
            messages=[
                {"role": "system", "content": self.profile.build_system_prompt()},
                {"role": "user", "content": "\n".join(lines)},
            ],
            max_tokens=self.max_output_tokens,
            model=decision.model,
            thinking=decision.thinking,
            reasoning_effort=decision.reasoning_effort,
            routing_reason=decision.reason,
        )
        spent = round(max(0.0, self.budget.snapshot().month_spend_bnd - before), 10)
        data["findings"] = list(data.get("findings") or [])[:MAX_REVIEW_FINDINGS]
        return {
            "review": data,
            "reviewer": {
                "model": response.model,
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "cost_bnd": spent,
                "routing_reason": decision.reason,
            },
        }

    def _review_prompt(self, objective: str, results: list[Mapping[str, Any]]) -> str:
        lines = [
            "Review the delivered work for this objective:",
            objective.strip(),
            "",
            "Results, in task order. Each result shows its acceptance criteria and its",
            "actual output; judge the output against the criteria, not against effort:",
        ]
        for index, item in enumerate(results):
            output = " ".join(str(item.get("output") or "").split())
            description = " ".join(str(item.get("description") or "").split())
            lines.append(
                f"[{index}] task={item.get('subject')} owner={item.get('assignee')} "
                f"status={item.get('status')}"
            )
            if description:
                lines.append(f"acceptance/context: {description[:700]}")
            lines.append(output[:MAX_REVIEW_OUTPUT_CHARS] or "(empty output)")
            lines.append("")
        lines.extend(
            [
                "Decide whether the results satisfy the objective.",
                "verdict is 'pass' only when every task genuinely covers its acceptance",
                "criteria and the deliverables are mutually consistent (for example,",
                "identifier codes in a checklist must exist in the requirements).",
                "Use 'needs_revision' when a bounded correction could fix it, and 'fail'",
                "when the work cannot meet the objective at all. List at most three",
                "concrete, minimal corrections, each tied to the index of the result.",
                "Do not pass work that is truncated, missing a deliverable, or invents",
                "identifiers that the upstream documents do not define.",
                "Return json only with: verdict (pass|needs_revision|fail), summary,",
                "findings[{task_index, issue, required_fix}].",
            ]
        )
        return "\n".join(lines)
