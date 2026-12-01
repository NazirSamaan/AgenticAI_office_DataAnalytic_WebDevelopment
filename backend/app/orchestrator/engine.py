"""The orchestration engine: one bounded, auditable drain of the task queue.

What it does, in order, every run:

1. Refuse to start if paid calls are disabled, the emergency stop is engaged,
   or no executor exists. Nothing is claimed in that case.
2. Claim ready tasks (dependencies complete) up to `max_concurrent_tasks`.
3. Run each through its agent, with a timeout.
4. Complete it, retry it, or fail it terminally — and cancel queued
   dependents of a terminal failure, because they can never become ready.
5. Stop after `max_tasks_per_run` dispatches. There is no unbounded loop.

Control and budget refusals do **not** fail a task: the attempt is refunded and
the task returns to `queued`. Otherwise pressing the emergency stop would
quietly burn a task's retry budget.

One drain at a time per process: a second concurrent call raises
OrchestratorBusy instead of silently doubling the task count.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Mapping

from app.config import OrchestratorSettings
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.errors import (
    BudgetExceededError,
    EmergencyStopActive,
    NexusError,
    NoRunnerAvailable,
    OrchestratorBusy,
    PaidCallsDisabled,
)
from app.orchestrator.runner import TaskRunner
from app.orchestrator.tasks import TaskStore
from app.projects import ProjectStore
logger = logging.getLogger("nexus.orchestrator")


@dataclass
class _Attempt:
    task_id: str
    status: str
    attempts: int
    cost_bnd: float
    retry: bool = False
    error: str | None = None
    refusal: str | None = None


class Orchestrator:
    def __init__(
        self,
        *,
        store: TaskStore,
        runners: Mapping[str, TaskRunner],
        controls: ControlPlane,
        cfg: OrchestratorSettings,
        audit: AuditLog | None = None,
        allow_paid_calls: bool = True,
        actor: str = "orchestrator",
        projects: ProjectStore | None = None,
    ) -> None:
        self.store = store
        self.runners = dict(runners)
        self.controls = controls
        self.cfg = cfg
        self.audit = audit
        self.allow_paid_calls = allow_paid_calls
        self.actor = actor
        self.projects = projects
        self._busy = False

    # ------------------------------------------------------------------ #
    # introspection
    # ------------------------------------------------------------------ #
    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def agents(self) -> list[str]:
        return sorted(self.runners)

    def status(self) -> dict[str, Any]:
        return {
            "busy": self._busy,
            "agents": self.agents,
            "queue": self.store.counts(),
            "max_concurrent_tasks": self.cfg.max_concurrent_tasks,
            "max_tasks_per_run": self.cfg.max_tasks_per_run,
            "task_timeout_seconds": self.cfg.task_timeout_seconds,
            "paid_calls_allowed": self.allow_paid_calls,
        }

    # ------------------------------------------------------------------ #
    # one drain
    # ------------------------------------------------------------------ #
    async def drain(
        self,
        *,
        max_tasks: int | None = None,
        max_cost_bnd: float | None = None,
    ) -> dict[str, Any]:
        if self._busy:
            raise OrchestratorBusy("A scheduler run is already draining the queue.")
        self._busy = True
        try:
            return await self._drain(max_tasks, max_cost_bnd)
        finally:
            self._busy = False

    async def _drain(
        self, max_tasks: int | None, max_cost_bnd: float | None
    ) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "dispatched": 0,
            "completed": 0,
            "failed": 0,
            "retried": 0,
            "expired": 0,
            "refused": None,
            "skipped_agents": [],
            "cost_bnd": 0.0,
            "cost_cap_reached": False,
            "tasks": [],
        }

        refusal = self._preflight_refusal()
        if refusal is not None:
            summary["refused"] = refusal
            self._refuse(refusal)
            summary["queue"] = self.store.counts()
            return summary

        # Deadlines are enforced before any claim: a task past its deadline is
        # not worth a paid call, and its dependents can never run.
        for task_id in self.store.expire_overdue():
            summary["expired"] += 1
            self._audit(
                "task.expired",
                task_id,
                outcome="error",
                detail="deadline passed before the task could run",
            )
            cancelled = self.store.cancel_dependents(
                task_id, reason="A dependency missed its deadline; it can never become ready."
            )
            if cancelled:
                self._audit(
                    "task.cancelled",
                    task_id,
                    outcome="ok",
                    detail="queued dependents cancelled after a missed deadline",
                    metadata={"cancelled": cancelled},
                )

        limit = min(
            max_tasks if max_tasks and max_tasks > 0 else self.cfg.max_tasks_per_run,
            self.cfg.max_tasks_per_run,
        )
        blocked_agents: set[str] = set()
        inflight: dict[asyncio.Task[_Attempt], str] = {}

        while True:
            while (
                len(inflight) < self.cfg.max_concurrent_tasks
                and summary["dispatched"] < limit
                and summary["refused"] is None
                and not self._cost_cap_hit(summary, max_cost_bnd)
            ):
                task = self.store.claim(exclude_agents=blocked_agents)
                if task is None:
                    break

                task_id = str(task["id"])
                assignee = str(task["assignee"])

                runner = self.runners.get(assignee)
                if runner is None:
                    updated = self.store.fail(
                        task_id,
                        error=f"No executor is registered for agent '{assignee}'.",
                        terminal=True,
                    )
                    self._record(summary, updated)
                    summary["dispatched"] += 1
                    self._audit(
                        "task.failed",
                        task_id,
                        outcome="error",
                        detail=f"no executor for {assignee}",
                        metadata={"assignee": assignee},
                    )
                    self._cancel_dependents(task_id)
                    continue

                if self.controls.is_paused(assignee):
                    self.store.requeue(
                        task_id,
                        note=f"Agent '{assignee}' is paused; the task was returned to the queue.",
                    )
                    blocked_agents.add(assignee)
                    # One paused agent must not stop the whole queue: skip it
                    # for this run and keep dispatching the others.
                    if assignee not in summary["skipped_agents"]:
                        summary["skipped_agents"].append(assignee)
                    self._audit(
                        "task.refused",
                        task_id,
                        outcome="refused",
                        detail=(
                            f"Agent '{assignee}' is paused "
                            f"({self.controls.pause_reason(assignee) or 'no reason on record'})."
                        ),
                        metadata={"agent": assignee},
                    )
                    continue

                inflight[asyncio.create_task(self._attempt(task, runner))] = task_id
                summary["dispatched"] += 1

            if not inflight:
                break

            # Wait for the first attempt to settle, then refill the slot.
            done, _ = await asyncio.wait(
                set(inflight), return_when=asyncio.FIRST_COMPLETED
            )
            for finished in done:
                inflight.pop(finished, None)
                attempt = finished.result()
                summary["cost_bnd"] = round(
                    summary["cost_bnd"] + attempt.cost_bnd, 10
                )
                summary["tasks"].append(
                    {
                        "id": attempt.task_id,
                        "status": attempt.status,
                        "attempts": attempt.attempts,
                        "retry": attempt.retry,
                        "error": attempt.error,
                    }
                )
                if attempt.refusal:
                    summary["refused"] = attempt.refusal
                elif attempt.status == "completed":
                    summary["completed"] += 1
                elif attempt.retry:
                    summary["retried"] += 1
                else:
                    summary["failed"] += 1

        summary["cost_cap_reached"] = self._cost_cap_hit(summary, max_cost_bnd)
        summary["queue"] = self.store.counts()
        if summary["dispatched"] or summary["expired"]:
            self._audit(
                "orchestrator.run",
                target=None,
                outcome="ok" if summary["refused"] is None else "refused",
                detail=summary["refused"],
                metadata={
                    "dispatched": summary["dispatched"],
                    "completed": summary["completed"],
                    "failed": summary["failed"],
                    "retried": summary["retried"],
                    "expired": summary["expired"],
                    "cost_cap_reached": summary["cost_cap_reached"],
                    "skipped_agents": summary["skipped_agents"],
                    "cost_bnd": summary["cost_bnd"],
                },
            )
        return summary

    # ------------------------------------------------------------------ #
    # one attempt
    # ------------------------------------------------------------------ #
    async def _attempt(self, task: Mapping[str, Any], runner: TaskRunner) -> _Attempt:
        task_id = str(task["id"])
        try:
            outcome = await asyncio.wait_for(
                runner.run(task), timeout=self.cfg.task_timeout_seconds
            )
        except asyncio.TimeoutError:
            updated = self.store.fail(
                task_id,
                error=f"Timed out after {self.cfg.task_timeout_seconds:g}s.",
            )
            self._after_failure(task, updated)
            return self._from(updated)
        except (EmergencyStopActive, PaidCallsDisabled, BudgetExceededError) as exc:
            # A refusal is not the task's fault: refund the attempt.
            updated = self.store.requeue(task_id, note=str(exc)[:2000])
            self._audit(
                "task.refused",
                task_id,
                outcome="refused",
                detail=str(exc)[:500],
                metadata={"agent": task["assignee"]},
            )
            return _Attempt(
                task_id=task_id,
                status=updated["status"],
                attempts=updated["attempts"],
                cost_bnd=0.0,
                refusal=str(exc),
            )
        except NexusError as exc:
            updated = self.store.fail(task_id, error=str(exc))
            self._after_failure(task, updated)
            return self._from(updated)
        except Exception as exc:  # noqa: BLE001 - one task must not kill the drain
            logger.exception("Task %s raised unexpectedly", task_id)
            updated = self.store.fail(
                task_id, error=f"{type(exc).__name__}: {str(exc)[:400]}"
            )
            self._after_failure(task, updated)
            return self._from(updated)

        if not str(outcome.output or "").strip():
            # A model can spend its whole output budget on reasoning and emit no
            # content. That is not a completed deliverable: retry it.
            updated = self.store.fail(
                task_id,
                error=(
                    "Executor returned an empty output "
                    f"({outcome.completion_tokens} completion tokens, "
                    f"{outcome.reasoning_tokens} reasoning)."
                ),
                cost_bnd=outcome.cost_bnd,
            )
            self._after_failure(task, updated)
            return self._from(updated)

        finish = str(outcome.finish_reason or "").lower()
        if finish not in ("", "stop"):
            # DeepSeek reports "length" when max_tokens (reasoning + content)
            # ran out. An incomplete deliverable must never be marked completed.
            detail = (
                "truncated at the output limit"
                if finish == "length"
                else f"stopped early with finish_reason={finish!r}"
            )
            updated = self.store.fail(
                task_id,
                error=(
                    f"Model output {detail}; "
                    f"max_tokens={task.get('max_output_tokens') or 'agent default'}, "
                    f"completion={outcome.completion_tokens}, "
                    f"reasoning={outcome.reasoning_tokens}."
                ),
                cost_bnd=outcome.cost_bnd,
            )
            self._after_failure(task, updated)
            return self._from(updated)

        updated = self.store.complete(
            task_id,
            output=outcome.output,
            cost_bnd=outcome.cost_bnd,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
            reasoning_tokens=outcome.reasoning_tokens,
            model=outcome.model or None,
            routing_reason=outcome.routing_reason or None,
        )
        self._audit(
            "task.completed",
            task_id,
            outcome="ok",
            detail=f"{outcome.model}: {outcome.routing_reason}"[:500]
            if outcome.model
            else None,
            metadata={
                "agent": task["assignee"],
                "attempts": updated["attempts"],
                "model": outcome.model,
                "prompt_tokens": outcome.prompt_tokens,
                "completion_tokens": outcome.completion_tokens,
                "reasoning_tokens": outcome.reasoning_tokens,
                "cost_bnd": outcome.cost_bnd,
            },
        )
        self._remember_outcome(task, updated)
        return self._from(updated)

    def _remember_outcome(
        self, task: Mapping[str, Any], updated: Mapping[str, Any]
    ) -> None:
        """Write the task result into shared project memory (bounded)."""
        project_id = task.get("project_id")
        if self.projects is None or not project_id:
            return
        output = " ".join(str(updated.get("output") or "").split())
        try:
            self.projects.add_memory(
                str(project_id),
                kind="outcome",
                content=f"{task.get('subject', 'task')}: {output[:400]}",
                source_task_id=str(task["id"]),
                created_by=str(task.get("assignee") or "orchestrator"),
                importance=1,
            )
        except Exception:  # noqa: BLE001 - memory must not break the queue
            logger.exception("could not record outcome memory for %s", task["id"])

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def _cost_cap_hit(summary: Mapping[str, Any], cap: float | None) -> bool:
        if cap is None or cap <= 0:
            return False
        return float(summary.get("cost_bnd") or 0.0) >= cap

    def _preflight_refusal(self) -> str | None:
        if not self.allow_paid_calls:
            return (
                "Paid calls are disabled (NEXUS_DISABLE_PAID_CALLS=1); "
                "no task was dispatched."
            )
        if not self.runners:
            return str(NoRunnerAvailable("No agent executor is configured."))
        if self.controls.is_stopped():
            reason = self.controls.stop_reason() or "no reason on record"
            return (
                "The global emergency stop is engaged "
                f"({reason}); no task was dispatched."
            )
        return None

    def _refuse(self, detail: str) -> None:
        self._audit(
            "orchestrator.refused",
            target=None,
            outcome="refused",
            detail=detail[:500],
        )

    def _after_failure(self, task: Mapping[str, Any], updated: Mapping[str, Any]) -> None:
        retried = bool(updated.get("retry"))
        self._audit(
            "task.retried" if retried else "task.failed",
            str(task["id"]),
            outcome="error",
            detail=str(updated.get("error") or "")[:500],
            metadata={
                "agent": task["assignee"],
                "attempts": updated.get("attempts"),
                "max_attempts": updated.get("max_attempts"),
            },
        )
        if not retried:
            self._cancel_dependents(str(task["id"]))

    def _cancel_dependents(self, task_id: str) -> None:
        cancelled = self.store.cancel_dependents(
            task_id, reason=f"Dependency {task_id} did not succeed; it can never become ready."
        )
        if cancelled:
            self._audit(
                "task.cancelled",
                task_id,
                outcome="ok",
                detail="queued dependents cancelled after a terminal failure",
                metadata={"cancelled": cancelled},
            )

    @staticmethod
    def _from(updated: Mapping[str, Any]) -> _Attempt:
        return _Attempt(
            task_id=str(updated["id"]),
            status=str(updated["status"]),
            attempts=int(updated["attempts"]),
            cost_bnd=float(updated.get("cost_bnd") or 0.0),
            retry=bool(updated.get("retry")),
            error=str(updated["error"]) if updated.get("error") else None,
        )

    @staticmethod
    def _record(summary: dict[str, Any], updated: Mapping[str, Any]) -> None:
        summary["failed"] += 1
        summary["tasks"].append(
            {
                "id": str(updated["id"]),
                "status": str(updated["status"]),
                "attempts": int(updated["attempts"]),
                "retry": bool(updated.get("retry")),
                "error": updated.get("error"),
            }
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
                actor=self.actor,
                action=action,
                target=target,
                outcome=outcome,
                detail=detail,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - auditing must not break the queue
            logger.exception("audit write failed for %s", action)
