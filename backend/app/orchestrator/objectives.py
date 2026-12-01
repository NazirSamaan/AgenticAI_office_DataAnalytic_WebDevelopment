"""The Atlas CEO workflow against the orchestration engine.

  objective -> project -> validated plan -> task rows -> bounded drains ->
  Atlas review -> (at most one) correction round -> deliverables -> report

Every paid call goes through `LLMService`, so the budget reservation, the
control plane and the ledger behave exactly as they do for chat. The objective
has its own BND cap, checked before a plan is accepted and again before every
drain batch; the global monthly hard cap remains the backstop.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from app.agents.planner import AtlasPlanner
from app.budget.ledger import BudgetEngine
from app.consistency import validate_task_outputs
from app.db.audit import AuditLog
from app.errors import PlanValidationError
from app.orchestrator.engine import Orchestrator
from app.orchestrator.tasks import TaskStore
from app.projects import ProjectStore
from app.scheduling import Scheduler

logger = logging.getLogger("nexus.objectives")

MAX_DRAIN_ROUNDS = 6


def _slug(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (cleaned or "task")[:limit].strip("-")


class ObjectiveService:
    def __init__(
        self,
        *,
        planner: AtlasPlanner,
        tasks: TaskStore,
        projects: ProjectStore,
        orchestrator: Orchestrator,
        budget: BudgetEngine,
        scheduler: Scheduler,
        audit: AuditLog | None = None,
        deliverables_dir: Path,
        allowed_agents: list[str],
        max_cost_bnd_cap: float = 1.0,
        max_review_rounds: int = 1,
        memory_max_chars: int = 1500,
        plan_task_max_tokens: int = 2800,
        llm: Any = None,
    ) -> None:
        self.planner = planner
        self.tasks = tasks
        self.projects = projects
        self.orchestrator = orchestrator
        self.budget = budget
        self.scheduler = scheduler
        self.audit = audit
        self.deliverables_dir = Path(deliverables_dir)
        self.allowed_agents = list(allowed_agents)
        self.max_cost_bnd_cap = max_cost_bnd_cap
        self.max_review_rounds = max_review_rounds
        self.memory_max_chars = memory_max_chars
        self.plan_task_max_tokens = plan_task_max_tokens
        self.llm = llm

    # ------------------------------------------------------------------ #
    # public
    # ------------------------------------------------------------------ #
    async def submit(
        self,
        objective: str,
        *,
        max_cost_bnd: float | None = None,
        name: str | None = None,
        created_by: str = "founder",
        urgent: bool = False,
    ) -> dict[str, Any]:
        objective = (objective or "").strip()
        if not objective:
            raise PlanValidationError("an objective is required")
        # Pre-flight before a project row exists: a stopped or unfunded system
        # must not leave a half-created objective behind.
        if self.llm is not None:
            self.llm.check_can_pay("atlas")
        cap = self.max_cost_bnd_cap
        if max_cost_bnd is not None:
            if max_cost_bnd <= 0:
                raise PlanValidationError("max_cost_bnd must be positive")
            cap = min(float(max_cost_bnd), self.max_cost_bnd_cap)

        project = self.projects.create(objective=objective, name=name, created_by=created_by)
        project_id = project["id"]
        self._audit(
            "objective.accepted",
            project_id,
            outcome="ok",
            detail=objective[:300],
            metadata={"max_cost_bnd": cap, "urgent": urgent},
        )
        self.projects.add_memory(
            project_id,
            kind="requirement",
            content=f"Founder objective: {objective}",
            created_by=created_by,
            importance=5,
        )

        context = self.projects.context(
            project_id, objective, max_chars=self.memory_max_chars
        )
        # Authoritative spend accounting: the budget ledger delta covers the
        # planner (including a structured-output repair call), every task, and
        # both review calls. Per-response cost is an undercount.
        spend_at_start = self.budget.snapshot().month_spend_bnd
        plan_result = await self.planner.plan(
            objective,
            allowed_agents=self.allowed_agents,
            project_context=context,
            max_cost_bnd=cap,
        )
        plan = plan_result["plan"]
        plan_id_map = self._create_tasks(
            project_id, plan, urgent=urgent, created_by=created_by
        )
        self.projects.add_memory(
            project_id,
            kind="decision",
            content=f"Atlas plan: {plan.get('summary', '')} "
            f"(tasks: {', '.join(t['id'] + '->' + t['owner'] for t in plan['tasks'])})",
            created_by="atlas",
            importance=4,
        )

        spent = self._spent_since(spend_at_start)
        all_task_ids = list(plan_id_map.values())
        rounds = 0
        batch_summaries: list[dict[str, Any]] = []
        review: dict[str, Any] | None = None
        reviewer: dict[str, Any] | None = None
        repair_rounds = 0
        review_performed = False
        review_failed = False
        validation = None
        validation_failed = False

        while True:
            remaining = round(cap - spent, 10)
            if remaining <= 0:
                break
            summary = await self.orchestrator.drain(max_cost_bnd=remaining)
            batch_summaries.append(summary)
            spent = self._spent_since(spend_at_start)
            rounds += 1
            if summary.get("dispatched", 0) == 0 or summary.get("refused"):
                break
            if summary.get("cost_cap_reached"):
                break
            if rounds >= MAX_DRAIN_ROUNDS:
                break

            statuses = self._statuses(all_task_ids)
            if not all(
                status in ("completed", "failed", "cancelled")
                for status in statuses.values()
            ):
                continue

            # Everything that can run has run. Deterministic consistency is
            # checked BEFORE any paid review: inconsistent artifacts are
            # reported to the Founder, not sent to a model for approval.
            rows = [self.tasks.get(task_id) for task_id in all_task_ids]
            validation = validate_task_outputs(
                [row for row in rows if row is not None]
            )
            if validation is not None and not validation.valid:
                validation_failed = True
                self._audit(
                    "objective.validation_failed",
                    project_id,
                    outcome="error",
                    detail="; ".join(validation.issues)[:500],
                    metadata=validation.as_dict(),
                )
                self.projects.add_memory(
                    project_id,
                    kind="issue",
                    content="Local consistency validation failed: "
                    + "; ".join(validation.issues)[:600],
                    created_by="orchestrator",
                    importance=5,
                )
                break

            # Review once, then at most the configured number of corrections.
            try:
                review_result = await self._review(
                    project_id, objective, all_task_ids, cap, spent
                )
            except Exception as exc:  # noqa: BLE001 - still deliver and report
                logger.exception("Atlas review failed for project %s", project_id)
                self._audit(
                    "objective.review_failed",
                    project_id,
                    outcome="error",
                    detail=f"{type(exc).__name__}: {str(exc)[:300]}",
                )
                review_failed = True
                break
            if review_result is None:
                break
            review = review_result["review"]
            reviewer = review_result["reviewer"]
            review_performed = True
            spent = self._spent_since(spend_at_start)
            if review["verdict"] == "pass" or repair_rounds >= self.max_review_rounds:
                break
            repairs = await self._create_repairs(
                project_id, plan, plan_id_map, review, created_by=created_by
            )
            if not repairs:
                break
            repair_rounds += 1
            all_task_ids = list(plan_id_map.values()) + repairs
            continue

        final_statuses = self._statuses(all_task_ids)
        spent = self._spent_since(spend_at_start)
        completed = bool(final_statuses) and all(
            status == "completed" for status in final_statuses.values()
        )
        deliverables = self._write_deliverables(project_id, all_task_ids)
        for path in deliverables:
            self.projects.add_memory(
                project_id,
                kind="deliverable",
                content=path,
                created_by="atlas",
                importance=4,
            )

        report = self._report(
            objective, final_statuses, review, deliverables, spent, validation
        )
        approved = (
            completed
            and not review_failed
            and not validation_failed
            and (validation is None or validation.valid)
            and (review is None or review.get("verdict") == "pass")
        )
        if approved:
            self.projects.set_status(project_id, "completed")
            status = "completed"
        else:
            status = "needs_attention"
        self.projects.add_memory(
            project_id,
            kind="outcome",
            content=f"Objective run finished with status {status}. {report[:600]}",
            created_by="atlas",
            importance=4,
        )
        self._audit(
            "objective.finished",
            project_id,
            outcome="ok" if status == "completed" else "error",
            detail=report[:500],
            metadata={
                "status": status,
                "spent_bnd": round(spent, 8),
                "tasks": final_statuses,
                "deliverables": deliverables,
                "review_verdict": (review or {}).get("verdict"),
                "review_performed": review_performed,
            },
        )
        return {
            "project": self.projects.get(project_id),
            "plan": plan,
            "estimate": plan_result["estimate"],
            "planner": plan_result["planner"],
            "tasks": [self.tasks.get(task_id) for task_id in all_task_ids],
            "review": review,
            "reviewer": reviewer,
            "validation": validation.as_dict() if validation is not None else None,
            "report": report,
            "status": status,
            "spent_bnd": round(spent, 8),
            "max_cost_bnd": cap,
            "deliverables": deliverables,
            "drain_rounds": rounds,
            "repair_rounds": repair_rounds,
        }

    # ------------------------------------------------------------------ #
    # task creation
    # ------------------------------------------------------------------ #
    def _create_tasks(
        self, project_id: str, plan: dict[str, Any], *, urgent: bool, created_by: str
    ) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for task in self._ordered(plan):
            dependencies = [
                mapping[dependency] for dependency in task.get("depends_on") or []
            ]
            priority = str(task.get("priority") or "normal")
            scheduled = self.scheduler.schedule_for(
                urgent=urgent or priority == "critical"
            )
            created = self.tasks.create(
                subject=str(task["title"])[:300],
                description=(
                    f"Plan task {task['id']}. Rationale: {task.get('rationale', '')}\n"
                    f"Acceptance criteria:\n- "
                    + "\n- ".join(str(item) for item in task["acceptance_criteria"])
                ),
                assignee=str(task["owner"]),
                dependencies=dependencies,
                priority="high" if priority == "critical" else priority,
                # Deliverable execution is prose production, not open-ended
                # reasoning. Thinking tokens are billed inside max_tokens and a
                # reasoning loop can consume the entire output budget (observed
                # live: 2 800 reasoning tokens, empty deliverable), so planning
                # tasks and repairs run with thinking off.
                complexity="routine",
                kind="plan_task",
                critical=priority == "critical",
                max_attempts=2,
                project_id=project_id,
                scheduled_for=scheduled,
                max_output_tokens=self.plan_task_max_tokens,
                artifact=task.get("artifact") or None,
                created_by=created_by,
            )
            mapping[str(task["id"])] = created["id"]
            self.projects.add_memory(
                project_id,
                kind="dependency",
                content=f"Task {task['id']} ({task['title']}) -> owner {task['owner']}"
                + (f", after {', '.join(task.get('depends_on') or [])}" if task.get("depends_on") else ""),
                source_task_id=created["id"],
                created_by="atlas",
                importance=2,
            )
        self._enforce_artifact_order(project_id, plan, mapping)
        return mapping

    def _enforce_artifact_order(
        self, project_id: str, plan: dict[str, Any], mapping: dict[str, str]
    ) -> None:
        """Force requirements -> checklist -> matrix regardless of the plan.

        A model can forget a dependency edge; the orchestrator cannot rely on
        that. The edges are added to the durable queue, so execution order is
        enforced by the store, not by prompt wording.
        """
        by_kind = {
            str(task.get("artifact")): mapping[str(task["id"])]
            for task in plan["tasks"]
            if task.get("artifact") in ("requirements", "checklist", "matrix")
        }
        requirements = by_kind.get("requirements")
        checklist = by_kind.get("checklist")
        matrix = by_kind.get("matrix")
        if requirements and checklist:
            self.tasks.add_dependency(checklist, requirements)
        if requirements and matrix:
            self.tasks.add_dependency(matrix, requirements)
        if checklist and matrix:
            self.tasks.add_dependency(matrix, checklist)
        if by_kind:
            self.projects.add_memory(
                project_id,
                kind="decision",
                content=(
                    "Artifact order enforced: "
                    f"requirements={requirements is not None}, "
                    f"checklist={checklist is not None}, "
                    f"matrix={matrix is not None}"
                ),
                created_by="orchestrator",
                importance=3,
            )

    @staticmethod
    def _ordered(plan: dict[str, Any]) -> list[dict[str, Any]]:
        """Emit plan tasks in dependency order so ids exist before they are used."""
        tasks = {str(task["id"]): task for task in plan["tasks"]}
        indegree = {task_id: 0 for task_id in tasks}
        edges: dict[str, list[str]] = {task_id: [] for task_id in tasks}
        for task in tasks.values():
            for dependency in task.get("depends_on") or []:
                if dependency not in tasks:
                    raise PlanValidationError(
                        f"task {task['id']} depends on unknown task {dependency}"
                    )
                edges[dependency].append(str(task["id"]))
                indegree[str(task["id"])] += 1
        ready = [task_id for task_id, degree in indegree.items() if degree == 0]
        ordered: list[dict[str, Any]] = []
        while ready:
            current = ready.pop(0)
            ordered.append(tasks[current])
            for nxt in edges[current]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
        if len(ordered) != len(tasks):
            raise PlanValidationError("plan dependency cycle")
        return ordered

    async def _create_repairs(
        self,
        project_id: str,
        plan: dict[str, Any],
        mapping: dict[str, str],
        review: dict[str, Any],
        *,
        created_by: str,
    ) -> list[str]:
        plan_tasks = list(plan["tasks"])
        repair_ids: list[str] = []
        for finding in review.get("findings", []):
            index = int(finding.get("task_index", -1))
            if not 0 <= index < len(plan_tasks):
                continue
            source = plan_tasks[index]
            original_id = mapping.get(str(source["id"]))
            created = self.tasks.create(
                subject=f"Correction for {source['id']}: {source['title']}"[:300],
                description=(
                    f"Atlas review found: {finding.get('issue', '')}\n"
                    f"Required fix: {finding.get('required_fix', '')}\n"
                    f"Original task: {source['title']}"
                ),
                assignee=str(source["owner"]),
                dependencies=[original_id] if original_id else [],
                priority="high",
                complexity="routine",
                kind="repair",
                max_attempts=1,
                project_id=project_id,
                scheduled_for=self.scheduler.schedule_for(urgent=True),
                review_round=1,
                max_output_tokens=self.plan_task_max_tokens,
                created_by=created_by,
            )
            repair_ids.append(created["id"])
            self.projects.add_memory(
                project_id,
                kind="issue",
                content=f"Review correction for {source['id']}: {finding.get('issue', '')}",
                source_task_id=created["id"],
                created_by="atlas",
                importance=3,
            )
        return repair_ids

    # ------------------------------------------------------------------ #
    # review / reporting
    # ------------------------------------------------------------------ #
    async def _review(
        self,
        project_id: str,
        objective: str,
        task_ids: list[str],
        cap: float,
        spent: float,
    ) -> dict[str, Any] | None:
        if cap - spent <= 0:
            return None
        results = [self.tasks.get(task_id) for task_id in task_ids]
        results = [item for item in results if item is not None]
        payload = await self.planner.review(objective, results)
        review = payload["review"]
        reviewer = payload["reviewer"]
        self.projects.add_memory(
            project_id,
            kind="decision",
            content=f"Atlas review verdict: {review['verdict']}. {review.get('summary', '')}",
            created_by="atlas",
            importance=5,
        )
        return {"review": review, "reviewer": reviewer, "cost_bnd": reviewer["cost_bnd"]}

    def _report(
        self,
        objective: str,
        statuses: dict[str, str],
        review: dict[str, Any] | None,
        deliverables: list[str],
        spent: float,
        validation: Any = None,
    ) -> str:
        counts: dict[str, int] = {}
        for status in statuses.values():
            counts[status] = counts.get(status, 0) + 1
        parts = [
            f"Objective: {objective}",
            "Task outcome: "
            + ", ".join(f"{key}={value}" for key, value in sorted(counts.items())),
            f"Spent: BND {spent:.8f}",
        ]
        if validation is not None:
            state = "pass" if validation.valid else "FAIL"
            parts.append(
                f"Local consistency: {state} — {validation.as_dict().get('coverage')} "
                "requirements covered"
            )
            if validation.issues:
                parts.append("Consistency issues: " + "; ".join(validation.issues))
        if review is not None:
            parts.append(f"Atlas review: {review.get('verdict')} — {review.get('summary', '')}")
        elif validation is not None and not validation.valid:
            parts.append("Atlas review: not performed (local consistency failed)")
        else:
            parts.append("Atlas review: not performed (budget or queue stopped first)")
        if deliverables:
            parts.append("Deliverables: " + ", ".join(deliverables))
        return "\n".join(parts)

    def _write_deliverables(self, project_id: str, task_ids: list[str]) -> list[str]:
        """Persist completed task output as markdown files inside data/projects."""
        written: list[str] = []
        root = self.deliverables_dir / project_id
        for index, task_id in enumerate(task_ids, start=1):
            task = self.tasks.get(task_id)
            if not task or task["status"] != "completed" or not task.get("output"):
                continue
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"{index:02d}-{_slug(task['subject'])}.md"
            body = (
                f"# {task['subject']}\n\n"
                f"- task id: {task_id}\n"
                f"- owner: {task['assignee']}\n"
                f"- model: {task.get('model') or 'n/a'}\n\n"
                f"{task['output']}\n"
            )
            path.write_text(body, encoding="utf-8")
            written.append(str(path))
        return written

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _statuses(self, task_ids: list[str]) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for task_id in task_ids:
            task = self.tasks.get(task_id)
            if task is not None:
                statuses[task_id] = str(task["status"])
        return statuses

    def _spent_since(self, start_bnd: float) -> float:
        """Ledger delta since the objective began (authoritative spend)."""
        return round(
            max(0.0, self.budget.snapshot().month_spend_bnd - start_bnd), 10
        )

    def _audit(
        self,
        action: str,
        target: str | None,
        *,
        outcome: str,
        detail: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                actor="atlas",
                action=action,
                target=target,
                outcome=outcome,
                detail=detail,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - auditing must not abort an objective
            logger.exception("audit write failed for %s", action)
