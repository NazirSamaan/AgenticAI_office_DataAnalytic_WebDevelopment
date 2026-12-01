"""Phase 2 acceptance tests: scheduling, recovery, memory, messaging, Atlas.

All model traffic is mocked, so this module costs BND 0.00. The two stub agents
live under tests/fixtures/agents and are never part of the production agents
directory.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.planner import AtlasPlanner
from app.agents.profile import AgentProfile
from app.budget.ledger import BudgetEngine
from app.config import (
    BudgetConfig,
    MessagingSettings,
    ModelsConfig,
    OrchestratorSettings,
    ScheduleConfig,
    CumulativeBudget,
    load_budget,
    load_models,
    load_schedule,
)
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.db.migrate import apply_migrations
from app.errors import (
    BudgetExceededError,
    ConfigError,
    EmergencyStopActive,
    MessagingError,
    PlanValidationError,
    SchemaValidationError,
    TaskNotFound,
    TaskStateError,
    TaskValidationError,
)
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.messaging import MessageStore
from app.orchestrator.engine import Orchestrator
from app.orchestrator.objectives import ObjectiveService
from app.orchestrator.registry import AgentRegistry
from app.orchestrator.reviewer import DeliverableReviewer
from app.structured import (
    StructuredError,
    parse_checklist_cases,
    parse_requirement_statements,
    render_checklist,
    render_matrix,
    render_requirements,
    repair_legacy_checklist,
    validate_checklist,
    validate_requirements,
)
from app.orchestrator.runner import AgentTaskRunner, TaskOutcome
from app.orchestrator.tasks import TaskStore
from app.orchestrator.worker import OrchestrationWorker
from app.projects import ProjectStore
from app.runtime_lock import ProcessLock
from app.scheduling import Scheduler
from app.settings import Settings
from app.spend_guard import SpendRegistry

FIXTURE_AGENTS = Path(__file__).parent / "fixtures" / "agents"
FAKE_KEY = "FAKE_TEST_KEY_NOT_REAL"

USAGE = {
    "prompt_tokens": 200,
    "completion_tokens": 40,
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 200,
    "total_tokens": 240,
}

PLAN: dict[str, Any] = {
    "objective": "Create a requirements document and a QA checklist",
    "summary": "Two small deliverables, one dependent on the other.",
    "tasks": [
        {
            "id": "T1",
            "title": "Draft the requirements document",
            "owner": "stub_a",
            "rationale": "Requirements are the input to the checklist.",
            "depends_on": [],
            "acceptance_criteria": ["lists the dashboard requirements"],
            "priority": "normal",
        },
        {
            "id": "T2",
            "title": "Write the QA checklist",
            "owner": "stub_b",
            "rationale": "Checks the requirements are testable.",
            "depends_on": ["T1"],
            "acceptance_criteria": ["one check per requirement"],
            "priority": "normal",
        },
    ],
    "confidence": 0.9,
    "assumptions": [],
    "open_questions": [],
    "estimated_cost_bnd": 0.01,
}

REVIEW_PASS: dict[str, Any] = {
    "verdict": "pass",
    "summary": "Both deliverables cover the objective.",
    "findings": [],
}

REVIEW_REVISE: dict[str, Any] = {
    "verdict": "needs_revision",
    "summary": "The checklist misses a test for the total kWh figure.",
    "findings": [
        {
            "task_index": 1,
            "issue": "No check covers the kWh total",
            "required_fix": "Add a verification step for the monthly kWh total",
        }
    ],
}


# --------------------------------------------------------------------------- #
# fixture builders
# --------------------------------------------------------------------------- #
def completion(
    content: str,
    *,
    finish_reason: str = "stop",
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage or USAGE,
    }


class ScriptedLLM:
    """Mock DeepSeek: plan JSON, review JSON, or a plain stub answer."""

    def __init__(
        self,
        *,
        plan: dict[str, Any] | None = PLAN,
        reviews: list[dict[str, Any]] | None = None,
        answer: str = "STUB RESULT",
        broken_reviews: int = 0,
    ) -> None:
        self.plan = plan
        self.reviews = list(reviews if reviews is not None else [REVIEW_PASS])
        self.answer = answer
        # Emit invalid JSON this many times before a valid review, to exercise
        # the structured-output repair path (and its cost).
        self.broken_reviews = broken_reviews
        self.calls: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.calls.append(payload)
        text = "\n".join(
            str(message.get("content") or "")
            for message in payload.get("messages") or []
            if message.get("role") == "user"
        )
        if "Return json only, matching this schema" in text:
            content = json.dumps(self.plan if self.plan is not None else {})
        elif "Review the delivered work" in text or "You are reviewing files" in text:
            if self.broken_reviews > 0:
                self.broken_reviews -= 1
                content = '{"verdict": "pa'  # truncated JSON, forces one repair
            else:
                review = self.reviews.pop(0) if len(self.reviews) > 1 else self.reviews[0]
                content = json.dumps(review)
        else:
            content = self.answer
        return httpx.Response(200, json=completion(content))


@dataclass
class Stack:
    budget: BudgetEngine
    audit: AuditLog
    controls: ControlPlane
    projects: ProjectStore
    tasks: TaskStore
    llm: LLMService
    engine: Orchestrator
    planner: AtlasPlanner
    objectives: ObjectiveService
    scheduler: Scheduler
    registry: AgentRegistry

    async def aclose(self) -> None:
        await self.llm.aclose()


def orchestrator_settings(**overrides) -> OrchestratorSettings:
    base = dict(
        max_concurrent_tasks=2,
        default_max_attempts=2,
        max_attempts_cap=5,
        task_timeout_seconds=5,
        max_tasks_per_run=20,
        default_assignee="atlas",
        worker_enabled=False,
        worker_tick_seconds=1,
        max_plan_tasks=8,
        max_review_rounds=1,
        max_objective_cost_bnd=1.0,
    )
    base.update(overrides)
    return OrchestratorSettings(**base)


def build_stack(
    db_path: Path,
    *,
    handler: Callable,
    agents_dir: Path = FIXTURE_AGENTS,
    settings: OrchestratorSettings | None = None,
    max_review_rounds: int = 1,
) -> Stack:
    models_cfg: ModelsConfig = load_models()
    budget_cfg: BudgetConfig = load_budget()
    schedule_cfg: ScheduleConfig = load_schedule()
    cfg = settings or orchestrator_settings()

    budget = BudgetEngine(db_path, budget_cfg, schedule_cfg.utc_offset_hours)
    audit = AuditLog(db_path)
    controls = ControlPlane(db_path, audit)
    projects = ProjectStore(db_path)
    tasks = TaskStore(db_path)
    llm = LLMService(
        api_key=FAKE_KEY,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=budget,
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(handler),
        controls=controls,
    )
    router = ModelRouter(models_cfg, budget_cfg, budget)
    registry = AgentRegistry(agents_dir)
    runners = registry.build_runners(llm=llm, router=router, projects=projects, tasks=tasks)
    engine = Orchestrator(
        store=tasks,
        runners=runners,
        controls=controls,
        cfg=cfg,
        audit=audit,
        projects=projects,
    )
    planner = AtlasPlanner(
        llm=llm,
        profile=AgentProfile.load("atlas"),
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=budget,
        router=router,
        max_tasks=cfg.max_plan_tasks,
        max_output_tokens=2600,
    )
    objectives = ObjectiveService(
        planner=planner,
        tasks=tasks,
        projects=projects,
        orchestrator=engine,
        budget=budget,
        scheduler=Scheduler(schedule_cfg),
        audit=audit,
        deliverables_dir=db_path.parent / "deliverables",
        allowed_agents=engine.agents,
        max_cost_bnd_cap=cfg.max_objective_cost_bnd,
        max_review_rounds=max_review_rounds,
        llm=llm,
    )
    return Stack(
        budget=budget,
        audit=audit,
        controls=controls,
        projects=projects,
        tasks=tasks,
        llm=llm,
        engine=engine,
        planner=planner,
        objectives=objectives,
        scheduler=Scheduler(schedule_cfg),
        registry=registry,
    )


# --------------------------------------------------------------------------- #
# scheduling and deadlines
# --------------------------------------------------------------------------- #
def test_non_urgent_work_is_deferred_out_of_the_peak_window() -> None:
    scheduler = Scheduler(load_schedule())
    peak = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)  # Tue 10:00 Brunei

    assert scheduler.is_peak(peak) is True
    assert scheduler.next_off_peak(peak) == datetime(
        2026, 12, 1, 4, 0, tzinfo=timezone.utc
    )
    assert scheduler.schedule_for(urgent=False, now=peak) == datetime(
        2026, 12, 1, 4, 0, tzinfo=timezone.utc
    )
    # An urgent Founder request is not deferred.
    assert scheduler.schedule_for(urgent=True, now=peak) == peak

    off_peak = datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc)
    assert scheduler.schedule_for(urgent=False, now=off_peak) == off_peak


def test_schedule_is_described_in_brunei_time() -> None:
    scheduler = Scheduler(load_schedule())
    described = scheduler.describe(datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc))
    assert described["timezone"] == "Asia/Brunei"
    assert described["now_local"].startswith("2026-12-01T13:00:00")


def test_a_task_scheduled_for_the_future_cannot_be_claimed(db_path: Path) -> None:
    store = TaskStore(db_path)
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    task = store.create(subject="later", assignee="atlas", scheduled_for=future)

    assert task["ready"] is False
    assert store.counts()["ready"] == 0
    assert store.claim() is None

    store.reschedule(task["id"], scheduled_for=datetime.now(timezone.utc))
    assert store.counts()["ready"] == 1
    assert store.claim()["id"] == task["id"]


def test_deadlines_are_future_dated_and_expire_queued_work(db_path: Path) -> None:
    store = TaskStore(db_path)
    with pytest.raises(TaskValidationError):
        store.create(
            subject="late",
            assignee="atlas",
            deadline_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )

    task = store.create(
        subject="deadline",
        assignee="atlas",
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    dependent = store.create(
        subject="downstream", assignee="atlas", dependencies=[task["id"]]
    )

    expired = store.expire_overdue(
        now=datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    assert expired == [task["id"]]
    assert store.get(task["id"])["status"] == "failed"
    assert "Deadline" in store.get(task["id"])["error"]

    cancelled = store.cancel_dependents(task["id"], reason="dependency missed deadline")
    assert cancelled == [dependent["id"]]


def test_dependency_edges_reject_cycles_and_failed_prerequisites(db_path: Path) -> None:
    store = TaskStore(db_path)
    first = store.create(subject="first", assignee="atlas")
    second = store.create(subject="second", assignee="atlas")

    store.add_dependency(second["id"], first["id"])
    with pytest.raises(TaskValidationError):
        store.add_dependency(first["id"], second["id"])
    with pytest.raises(TaskValidationError):
        store.add_dependency(first["id"], first["id"])

    claimed = store.claim()
    assert claimed["id"] == first["id"]
    store.fail(first["id"], error="boom", terminal=True)
    third = store.create(subject="third", assignee="atlas")
    with pytest.raises(TaskStateError):
        store.add_dependency(third["id"], first["id"])


# --------------------------------------------------------------------------- #
# restart recovery and budget reconciliation
# --------------------------------------------------------------------------- #
def test_a_running_task_is_recovered_after_a_restart(db_path: Path) -> None:
    store = TaskStore(db_path)
    task = store.create(subject="interrupted", assignee="atlas")
    store.claim()
    assert store.get(task["id"])["status"] == "running"

    recovered = store.recover_interrupted()
    assert recovered == [task["id"]]
    fresh = store.get(task["id"])
    assert fresh["status"] == "queued"
    assert fresh["attempts"] == 0  # the attempt was refunded
    assert "restart" in fresh["error"]
    assert store.claim()["id"] == task["id"]


def test_an_open_reservation_is_settled_at_its_estimate(db_path: Path) -> None:
    budget = BudgetEngine(db_path, load_budget(), utc_offset_hours=8.0)
    reservation = budget.reserve(
        agent="atlas", model="deepseek-flash", estimated_usd=0.01, task_id="t1"
    )
    assert budget.snapshot().reserved_bnd > 0

    recovered = budget.recover_open_reservations()
    assert [item["id"] for item in recovered] == [reservation.id]
    snapshot = budget.snapshot()
    assert snapshot.reserved_bnd == 0
    assert snapshot.month_spend_bnd > 0

    rows = budget.recent_requests(limit=5)
    assert rows[0]["status"] == "recovered_estimate"
    assert rows[0]["task_id"] == "t1"


# --------------------------------------------------------------------------- #
# shared project memory
# --------------------------------------------------------------------------- #
def test_project_memory_is_ranked_bounded_and_scoped(db_path: Path) -> None:
    projects = ProjectStore(db_path)
    first = projects.create(objective="Electricity dashboard")
    second = projects.create(objective="Something else")

    projects.add_memory(first["id"], kind="requirement", content="Show monthly kWh totals")
    projects.add_memory(first["id"], kind="decision", content="Use a simple bar chart")
    projects.add_memory(first["id"], kind="fact", content="The brand colour is green")
    projects.add_memory(second["id"], kind="requirement", content="Unrelated project")

    ranked = projects.relevant(first["id"], "monthly kWh totals chart", limit=2)
    assert ranked
    assert all(entry["project_id"] == first["id"] for entry in ranked)
    assert ranked[0]["content"] == "Show monthly kWh totals"

    context = projects.context(first["id"], "kWh", max_chars=200)
    assert "Electricity dashboard" in context
    assert "Unrelated project" not in context
    assert len(context) <= 200

    with pytest.raises(Exception):
        projects.memory("does-not-exist")


async def test_the_runner_injects_relevant_memory_into_the_prompt(db_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        captured.append(payload)
        return httpx.Response(200, json=completion("requirements drafted"))

    stack = build_stack(db_path, handler=handler)
    project = stack.projects.create(objective="Electricity dashboard")
    stack.projects.add_memory(
        project["id"],
        kind="requirement",
        content="The dashboard must show monthly kWh totals",
        importance=5,
    )
    stack.tasks.create(
        subject="Draft requirements",
        assignee="stub_a",
        project_id=project["id"],
    )
    claimed = stack.tasks.claim()
    assert claimed is not None
    runner = stack.registry.build_runners(
        llm=stack.llm,
        router=ModelRouter(load_models(), load_budget(), stack.budget),
        projects=stack.projects,
    )["stub_a"]
    outcome = await runner.run(claimed)
    await stack.aclose()

    assert outcome.output
    system_prompt = captured[0]["messages"][0]["content"]
    assert "monthly kWh totals" in system_prompt
    assert len(system_prompt) < 4000


# --------------------------------------------------------------------------- #
# structured agent messaging
# --------------------------------------------------------------------------- #
def messaging_stack(db_path: Path, **overrides) -> tuple[MessageStore, ProjectStore]:
    projects = ProjectStore(db_path)
    project = projects.create(objective="messaging test")
    settings = MessagingSettings(**overrides) if overrides else MessagingSettings()
    store = MessageStore(
        db_path,
        agents=lambda: ["agent1", "agent2", "agent3", "agent4", "agent5"],
        cfg=settings,
        audit=AuditLog(db_path),
        projects=projects,
    )
    store.project_id = project["id"]  # type: ignore[attr-defined]
    return store, projects


def send(store: MessageStore, **overrides) -> dict[str, Any]:
    payload = dict(
        project_id=store.project_id,  # type: ignore[attr-defined]
        sender="agent1",
        recipient="agent2",
        purpose="delegate",
        required_action="draft the section",
        expected_output="markdown",
        task_id=None,
        parent_id=None,
    )
    payload.update(overrides)
    return store.send(**payload)


def test_a_message_is_stored_with_its_envelope_and_audited(db_path: Path) -> None:
    store, _ = messaging_stack(db_path)
    message = send(store, payload="please write 200 words")

    assert message["sender"] == "agent1"
    assert message["recipient"] == "agent2"
    assert message["hop_count"] == 0
    assert message["token_estimate"] > 0
    assert message["status"] == "sent"

    audit = AuditLog(db_path)
    assert audit.recent(limit=5)[0]["action"] == "message.send"
    assert audit.verify()["valid"] is True


def test_messages_refuse_unknown_agents_and_wrong_projects(db_path: Path) -> None:
    store, projects = messaging_stack(db_path)
    with pytest.raises(MessagingError):
        send(store, sender="nobody")
    with pytest.raises(MessagingError):
        send(store, recipient="founder@example.com")
    with pytest.raises(MessagingError):
        send(store, recipient="agent1")

    other = projects.create(objective="other project")
    other_task = TaskStore(db_path).create(
        subject="other task", assignee="atlas", project_id=other["id"]
    )
    with pytest.raises(MessagingError):
        send(store, task_id=other_task["id"])
    with pytest.raises(TaskNotFound):
        send(store, task_id="not-a-task")


def test_message_hops_are_bounded(db_path: Path) -> None:
    store, _ = messaging_stack(db_path, max_hops=2)

    first = send(store, sender="agent1", recipient="agent2")
    second = send(store, sender="agent2", recipient="agent3", parent_id=first["id"])
    assert second["hop_count"] == 1
    third = send(store, sender="agent3", recipient="agent4", parent_id=second["id"])
    assert third["hop_count"] == 2
    with pytest.raises(MessagingError) as hop_error:
        send(store, sender="agent4", recipient="agent5", parent_id=third["id"])
    assert "hop limit" in str(hop_error.value)


def test_circular_delegation_is_refused(db_path: Path) -> None:
    store, _ = messaging_stack(db_path, max_hops=5)

    first = send(store, sender="agent1", recipient="agent2")
    second = send(store, sender="agent2", recipient="agent3", parent_id=first["id"])
    # A reply to the parent's sender is normal.
    reply = send(store, sender="agent3", recipient="agent2", parent_id=second["id"])
    assert reply["hop_count"] == 2
    # agent1 already appears earlier in the chain: that is a loop.
    with pytest.raises(MessagingError) as circular:
        send(store, sender="agent2", recipient="agent1", parent_id=reply["id"])
    assert "circular" in str(circular.value)


def test_message_token_and_per_task_budgets_are_enforced(db_path: Path) -> None:
    store, _ = messaging_stack(db_path, max_message_tokens=20, max_messages_per_task=2)
    with pytest.raises(MessagingError):
        send(store, payload="this payload is far too long to fit in a twenty token budget")

    store2, _ = messaging_stack(db_path, max_messages_per_task=2)
    project_id = store2.project_id  # type: ignore[attr-defined]
    task = TaskStore(db_path).create(
        subject="messaging task", assignee="atlas", project_id=project_id
    )
    send(store2, task_id=task["id"])
    send(store2, task_id=task["id"])
    with pytest.raises(MessagingError):
        send(store2, task_id=task["id"])


# --------------------------------------------------------------------------- #
# two stub agents through the real engine
# --------------------------------------------------------------------------- #
def test_the_registry_discovers_the_two_test_stub_agents(db_path: Path) -> None:
    registry = AgentRegistry(FIXTURE_AGENTS)
    assert registry.names() == ["stub_a", "stub_b"]
    assert registry.enabled() == ["stub_a", "stub_b"]
    # The production directory is untouched.
    assert "stub_a" not in AgentRegistry().names()


async def test_dependent_stub_tasks_run_in_order(db_path: Path) -> None:
    order: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = payload["messages"][-1]["content"]
        title = text.split("Delegated task: ", 1)[1].split("\n", 1)[0]
        order.append(title)
        return httpx.Response(200, json=completion(f"done: {title}"))

    stack = build_stack(db_path, handler=handler)
    first = stack.tasks.create(subject="T1 requirements", assignee="stub_a")
    second = stack.tasks.create(
        subject="T2 checklist", assignee="stub_b", dependencies=[first["id"]]
    )
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 2
    assert order == ["T1 requirements", "T2 checklist"]
    assert stack.tasks.get(second["id"])["status"] == "completed"


async def test_a_dependent_task_receives_the_upstream_output(db_path: Path) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        prompts.append(payload["messages"][-1]["content"])
        if "Delegated task: T1 requirements" in payload["messages"][-1]["content"]:
            return httpx.Response(200, json=completion("REQUIREMENTS BODY"))
        return httpx.Response(200, json=completion("CHECKLIST BODY"))

    stack = build_stack(db_path, handler=handler)
    first = stack.tasks.create(subject="T1 requirements", assignee="stub_a")
    stack.tasks.create(
        subject="T2 checklist", assignee="stub_b", dependencies=[first["id"]]
    )
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 2
    assert "Upstream work you depend on" in prompts[1]
    assert "REQUIREMENTS BODY" in prompts[1]


async def test_a_third_stage_task_receives_transitive_upstream_outputs(
    db_path: Path,
) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = payload["messages"][-1]["content"]
        prompts.append(text)
        if "Delegated task: T1" in text:
            return httpx.Response(200, json=completion("T1 REQUIREMENTS FR-01 FR-02"))
        if "Delegated task: T2" in text:
            return httpx.Response(200, json=completion("T2 DATA DR-01"))
        return httpx.Response(200, json=completion("T3 CHECKLIST QC-01"))

    stack = build_stack(db_path, handler=handler)
    first = stack.tasks.create(subject="T1 requirements", assignee="stub_a")
    second = stack.tasks.create(
        subject="T2 data", assignee="stub_b", dependencies=[first["id"]]
    )
    stack.tasks.create(
        subject="T3 checklist", assignee="stub_a", dependencies=[second["id"]]
    )
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 3
    third_prompt = prompts[2]
    # The third task depends only on T2, but must see T1 as well.
    assert "T1 REQUIREMENTS FR-01 FR-02" in third_prompt
    assert "T2 DATA DR-01" in third_prompt
    assert "Reuse any identifier codes" in third_prompt


def test_the_review_prompt_contains_the_full_deliverable() -> None:
    output = "A" * 1400 + "TAIL-MARKER after the old 1200-character cut"
    prompt = AtlasPlanner._review_prompt(  # type: ignore[arg-type]
        None,
        "objective",
        [
            {
                "subject": "T1",
                "assignee": "stub_a",
                "status": "completed",
                "description": "Acceptance criteria:\n- be complete",
                "output": output,
            }
        ],
    )
    assert "TAIL-MARKER" in prompt, "the reviewer must see beyond the first 1 200 chars"


def test_the_review_prompt_checks_acceptance_and_identifiers() -> None:
    prompt = AtlasPlanner._review_prompt(  # type: ignore[arg-type]
        None,
        "objective",
        [
            {
                "subject": "T1",
                "assignee": "stub_a",
                "status": "completed",
                "description": "Acceptance criteria:\n- show kWh",
                "output": "FR-01 shows kWh",
            }
        ],
    )
    assert "acceptance/context" in prompt
    assert "acceptance criteria" in prompt
    assert "invents" in prompt and "identifiers" in prompt


async def test_paid_request_concurrency_never_exceeds_two(db_path: Path) -> None:
    active = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        return httpx.Response(200, json=completion("done"))

    stack = build_stack(db_path, handler=handler)
    for index in range(5):
        stack.tasks.create(subject=f"task {index}", assignee="stub_a")
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 5
    assert peak == 2, f"peak concurrent paid requests was {peak}"


# --------------------------------------------------------------------------- #
# Atlas planning, review and the objective workflow
# --------------------------------------------------------------------------- #
async def test_atlas_rejects_unauthorised_owners_and_cyclic_plans(db_path: Path) -> None:
    scripted = ScriptedLLM(plan={**PLAN})
    scripted.plan = json.loads(json.dumps(PLAN))
    scripted.plan["tasks"][0]["owner"] = "ghost_agent"
    stack = build_stack(db_path, handler=scripted.handler)

    with pytest.raises(PlanValidationError) as error:
        await stack.planner.plan(
            "objective", allowed_agents=["stub_a", "stub_b"]
        )
    await stack.aclose()
    assert "ghost_agent" in str(error.value)


async def test_atlas_rejects_a_cyclic_plan(db_path: Path) -> None:
    scripted = ScriptedLLM(plan=json.loads(json.dumps(PLAN)))
    scripted.plan["tasks"][0]["depends_on"] = ["T2"]
    stack = build_stack(db_path, handler=scripted.handler)

    with pytest.raises(PlanValidationError):
        await stack.planner.plan("objective", allowed_agents=["stub_a", "stub_b"])
    await stack.aclose()


async def test_atlas_rejects_a_task_carrying_unauthorised_tools(db_path: Path) -> None:
    scripted = ScriptedLLM(plan=json.loads(json.dumps(PLAN)))
    scripted.plan["tasks"][0]["tools"] = ["send_email"]
    stack = build_stack(db_path, handler=scripted.handler)

    with pytest.raises(SchemaValidationError):
        await stack.planner.plan("objective", allowed_agents=["stub_a", "stub_b"])
    await stack.aclose()


async def test_objective_end_to_end_with_two_stub_agents(db_path: Path) -> None:
    scripted = ScriptedLLM(reviews=[REVIEW_PASS])
    stack = build_stack(db_path, handler=scripted.handler)

    result = await stack.objectives.submit(
        "Create a simple project requirements document and a quality assurance "
        "checklist for a basic household electricity monitoring dashboard.",
        max_cost_bnd=0.05,
        urgent=True,
    )
    await stack.aclose()

    assert result["status"] == "completed"
    assert result["review"]["verdict"] == "pass"
    assert len(result["tasks"]) == 2
    assert all(task["status"] == "completed" for task in result["tasks"])
    assert all(task["max_output_tokens"] == 2800 for task in result["tasks"])
    task_calls = [
        call
        for call in scripted.calls
        if any(
            "Delegated task:" in str(message.get("content") or "")
            for message in call.get("messages") or []
        )
    ]
    assert task_calls and all(call["max_tokens"] == 2800 for call in task_calls)
    assert all(call["thinking"] == {"type": "disabled"} for call in task_calls)
    assert result["plan"]["tasks"][1]["depends_on"] == ["T1"]
    assert result["spent_bnd"] > 0
    assert result["estimate"]["total_bnd"] > 0
    assert result["reviewer"]["prompt_tokens"] > 0
    assert result["reviewer"]["cost_bnd"] > 0
    ledger_total = round(
        sum(row["cost_bnd"] for row in stack.budget.recent_requests(limit=100)), 10
    )
    assert result["spent_bnd"] == pytest.approx(ledger_total, abs=1e-7)

    deliverables = result["deliverables"]
    assert len(deliverables) == 2
    for path in deliverables:
        assert Path(path).is_file()
        assert "STUB RESULT" in Path(path).read_text(encoding="utf-8")

    # Shared memory holds the objective, the plan, outcomes and deliverables.
    kinds = {
        entry["kind"]: entry
        for entry in stack.projects.memory(result["project"]["id"], limit=100)
    }
    assert {"requirement", "decision", "outcome", "deliverable"} <= set(kinds)
    assert stack.projects.get(result["project"]["id"])["status"] == "completed"
    assert stack.audit.verify()["valid"] is True

    actions = [entry["action"] for entry in stack.audit.recent(limit=100)]
    assert "objective.accepted" in actions
    assert "objective.finished" in actions


async def test_objective_accounting_includes_structured_output_repairs(
    db_path: Path,
) -> None:
    scripted = ScriptedLLM(broken_reviews=1)
    stack = build_stack(db_path, handler=scripted.handler)

    result = await stack.objectives.submit(
        "Create a requirements document and QA checklist.", max_cost_bnd=0.05, urgent=True
    )
    ledger = stack.budget.recent_requests(limit=100)
    ledger_total = round(sum(row["cost_bnd"] for row in ledger), 10)
    await stack.aclose()

    # plan (1) + two tasks (2) + review with one repair (2)
    assert len(ledger) == 5
    assert result["spent_bnd"] == pytest.approx(ledger_total, abs=1e-7)
    per_review = ledger[0]["cost_bnd"]  # last row is the repaired review
    assert result["reviewer"]["cost_bnd"] > per_review, (
        "reviewer cost must include the truncated attempt, not just the repair"
    )


async def test_objective_repairs_after_a_needs_revision_review(db_path: Path) -> None:
    scripted = ScriptedLLM(reviews=[REVIEW_REVISE, REVIEW_PASS])
    stack = build_stack(db_path, handler=scripted.handler)

    result = await stack.objectives.submit(
        "Create a requirements document and QA checklist.", max_cost_bnd=0.05, urgent=True
    )
    await stack.aclose()

    assert result["repair_rounds"] == 1
    assert len(result["tasks"]) == 3
    repair = [task for task in result["tasks"] if task["kind"] == "repair"]
    assert len(repair) == 1
    assert repair[0]["status"] == "completed"
    assert result["status"] == "completed"


async def test_objective_fail_verdict_is_reported_without_crashing(db_path: Path) -> None:
    scripted = ScriptedLLM(
        reviews=[
            {
                "verdict": "fail",
                "summary": "The work cannot meet the objective in this budget.",
                "findings": [],
            }
        ]
    )
    stack = build_stack(db_path, handler=scripted.handler)

    result = await stack.objectives.submit(
        "Create a requirements document and QA checklist.", max_cost_bnd=0.05, urgent=True
    )
    await stack.aclose()

    assert result["review"]["verdict"] == "fail"
    assert result["status"] == "needs_attention"
    # Deliverables are still written and reported, even on a failed review.
    assert len(result["deliverables"]) == 2
    assert all(Path(path).is_file() for path in result["deliverables"])


async def test_objective_refuses_immediately_when_stopped(db_path: Path) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    stack.controls.engage_emergency_stop(actor="founder", reason="acceptance test")

    with pytest.raises(EmergencyStopActive):
        await stack.objectives.submit("anything", max_cost_bnd=0.01)
    await stack.aclose()

    assert stack.projects.list() == []
    assert scripted.calls == []


async def test_objective_cost_cap_rejects_an_over_budget_plan(db_path: Path) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)

    with pytest.raises(PlanValidationError) as error:
        await stack.objectives.submit("expensive", max_cost_bnd=0.0000001)
    await stack.aclose()
    assert "exceeds the allowed cap" in str(error.value)


class EmptyThenUseful:
    """Mock executor: first attempt emits only reasoning, second emits content."""

    def __init__(self) -> None:
        self.agent = "atlas"
        self.calls = 0

    async def run(self, task):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.calls == 1:
            return TaskOutcome(
                output="   ",
                cost_bnd=0.0002,
                completion_tokens=800,
                reasoning_tokens=750,
                model="deepseek-flash",
            )
        return TaskOutcome(output="real answer", cost_bnd=0.0002, model="deepseek-flash")


async def test_an_empty_model_output_is_retried_not_completed(db_path: Path) -> None:
    store = TaskStore(db_path)
    runner = EmptyThenUseful()
    engine = Orchestrator(
        store=store,
        runners={"atlas": runner},
        controls=ControlPlane(db_path),
        cfg=orchestrator_settings(),
        audit=AuditLog(db_path),
    )
    task = store.create(subject="empty output", assignee="atlas")

    summary = await engine.drain()

    assert summary["retried"] == 1
    assert summary["completed"] == 1
    final = store.get(task["id"])
    assert final["status"] == "completed"
    assert final["output"] == "real answer"
    assert final["attempts"] == 2
    assert final["cost_bnd"] == pytest.approx(0.0004)


# --------------------------------------------------------------------------- #
# background worker
# --------------------------------------------------------------------------- #
class WorkerRunner:
    def __init__(self) -> None:
        self.agent = "atlas"
        self.calls: list[str] = []

    async def run(self, task):  # type: ignore[no-untyped-def]
        self.calls.append(str(task["id"]))
        return TaskOutcome(output="worker result", cost_bnd=0.0, model="deepseek-flash")


async def test_the_worker_idles_for_free_and_picks_up_new_work(db_path: Path) -> None:
    store = TaskStore(db_path)
    runner = WorkerRunner()
    engine = Orchestrator(
        store=store,
        runners={"atlas": runner},
        controls=ControlPlane(db_path),
        cfg=orchestrator_settings(),
        audit=AuditLog(db_path),
    )
    worker = OrchestrationWorker(orchestrator=engine, store=store, tick_seconds=0.05)
    worker.start()
    try:
        await asyncio.sleep(0.15)
        assert runner.calls == [], "an idle worker must not run an agent"
        assert worker.ticks >= 1

        task = store.create(subject="wake up", assignee="atlas")
        worker.wake()
        for _ in range(100):
            if store.get(task["id"])["status"] == "completed":
                break
            await asyncio.sleep(0.02)
        assert store.get(task["id"])["status"] == "completed"
        assert runner.calls == [task["id"]]
    finally:
        await worker.stop()
    assert worker.running is False


# --------------------------------------------------------------------------- #
# API surface
# --------------------------------------------------------------------------- #
def make_api_client(tmp_path: Path, *, handler: Callable) -> TestClient:
    from app.main import create_app

    settings = Settings(
        deepseek_api_key=FAKE_KEY,
        nexus_data_dir=tmp_path,
        nexus_allow_no_key=True,
        nexus_worker_enabled=False,
        nexus_agents_dir=FIXTURE_AGENTS,
        nexus_deliverables_dir=tmp_path / "deliverables",
    )
    return TestClient(create_app(settings, transport=httpx.MockTransport(handler)))


def test_project_memory_and_message_api(tmp_path: Path) -> None:
    scripted = ScriptedLLM()
    with make_api_client(tmp_path, handler=scripted.handler) as client:
        project = client.post(
            "/api/projects", json={"objective": "Household dashboard"}
        ).json()
        memory = client.post(
            f"/api/projects/{project['id']}/memory",
            json={"kind": "requirement", "content": "Show kWh per month", "importance": 5},
        )
        assert memory.status_code == 200

        message = client.post(
            f"/api/projects/{project['id']}/messages",
            json={
                "sender": "stub_a",
                "recipient": "stub_b",
                "purpose": "delegate",
                "required_action": "review the draft",
                "expected_output": "verdict",
            },
        )
        assert message.status_code == 200, message.text
        assert message.json()["hop_count"] == 0

        detail = client.get(f"/api/projects/{project['id']}").json()
        assert detail["project"]["id"] == project["id"]
        assert len(detail["memory"]) == 1
        assert len(detail["messages"]) == 1

        audit = client.get("/api/audit").json()
        assert audit["chain"]["valid"] is True
        assert "message.send" in [entry["action"] for entry in audit["entries"]]


def test_objective_api_runs_the_whole_workflow(tmp_path: Path) -> None:
    scripted = ScriptedLLM()
    with make_api_client(tmp_path, handler=scripted.handler) as client:
        response = client.post(
            "/api/objectives",
            json={
                "objective": "Create a requirements document and QA checklist.",
                "max_cost_bnd": 0.05,
                "urgent": True,
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "completed"
        assert data["review"]["verdict"] == "pass"
        assert data["spent_bnd"] > 0

        # Test runs must not pollute the real data/projects directory.
        assert all(
            str(path).startswith(str(tmp_path)) for path in data["deliverables"]
        )

        status = client.get("/api/orchestrator/status").json()
        assert status["worker"]["running"] is False
        assert status["schedule"]["timezone"] == "Asia/Brunei"
        assert status["known_agents"] == [
            {"name": "stub_a", "enabled": True},
            {"name": "stub_b", "enabled": True},
        ]

        ledger = client.get("/api/budget/requests").json()["requests"]
        assert ledger and all(row["status"] == "ok" for row in ledger)


# --------------------------------------------------------------------------- #
# Step 11: output limits, truncation, single process, cumulative spend
# --------------------------------------------------------------------------- #
async def test_task_output_limit_is_passed_to_the_api(db_path: Path) -> None:
    payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json=completion("done"))

    stack = build_stack(db_path, handler=handler)
    task = stack.tasks.create(
        subject="long deliverable", assignee="stub_a", max_output_tokens=1234
    )
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 1
    assert task["max_output_tokens"] == 1234
    assert payloads[0]["max_tokens"] == 1234
    assert payloads[0]["thinking"] == {"type": "enabled"}


async def test_a_truncated_response_is_never_a_completed_deliverable(
    db_path: Path,
) -> None:
    truncated_usage = {
        "prompt_tokens": 500,
        "completion_tokens": 2800,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 500,
        "completion_tokens_details": {"reasoning_tokens": 1200},
        "total_tokens": 3300,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=completion(
                "partial deliverable", finish_reason="length", usage=truncated_usage
            ),
        )

    stack = build_stack(db_path, handler=handler)
    first = stack.tasks.create(
        subject="T1 requirements", assignee="stub_a", max_attempts=1
    )
    dependent = stack.tasks.create(
        subject="T2 checklist", assignee="stub_b", dependencies=[first["id"]]
    )
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["completed"] == 0
    assert summary["failed"] == 1
    stored = stack.tasks.get(first["id"])
    assert stored["status"] == "failed"
    assert "truncated" in stored["error"]
    assert "max_tokens=agent default" in stored["error"]
    # A downstream task must not run on an incomplete prerequisite.
    assert stack.tasks.get(dependent["id"])["status"] == "cancelled"


async def test_a_truncated_attempt_is_retried_when_attempts_remain(
    db_path: Path,
) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                200,
                json=completion("cut off", finish_reason="length"),
            )
        return httpx.Response(200, json=completion("complete answer"))

    stack = build_stack(db_path, handler=handler)
    task = stack.tasks.create(subject="retry me", assignee="stub_a")
    summary = await stack.engine.drain()
    await stack.aclose()

    assert summary["retried"] == 1
    assert summary["completed"] == 1
    final = stack.tasks.get(task["id"])
    assert final["status"] == "completed"
    assert final["output"] == "complete answer"
    assert final["attempts"] == 2


async def test_incomplete_structured_json_is_rejected_after_one_repair(
    db_path: Path,
) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=completion('{"objective": "cut'))

    stack = build_stack(db_path, handler=handler)
    with pytest.raises(SchemaValidationError):
        await stack.llm.complete_json(
            schema={
                "type": "object",
                "required": ["objective", "tasks"],
                "properties": {"objective": {"type": "string"}},
            },
            agent="atlas",
            messages=[{"role": "user", "content": "return json"}],
            max_tokens=200,
        )
    await stack.aclose()
    assert calls["count"] == 2, "one repair attempt, then a typed failure"


async def test_objective_with_only_truncated_tasks_writes_no_deliverables(
    db_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = "\n".join(
            str(message.get("content") or "")
            for message in payload.get("messages") or []
            if message.get("role") == "user"
        )
        if "Return json only, matching this schema" in text:
            return httpx.Response(200, json=completion(json.dumps(PLAN)))
        if "Review the delivered work" in text:
            return httpx.Response(200, json=completion(json.dumps(REVIEW_PASS)))
        return httpx.Response(
            200, json=completion("truncated", finish_reason="length")
        )

    stack = build_stack(db_path, handler=handler)
    result = await stack.objectives.submit(
        "Create a requirements document and QA checklist.", max_cost_bnd=0.05, urgent=True
    )
    await stack.aclose()

    assert result["status"] == "needs_attention"
    assert result["deliverables"] == []
    assert all(task["status"] in ("failed", "cancelled") for task in result["tasks"])


def test_the_single_process_lock_refuses_a_second_server(tmp_path: Path) -> None:
    path = tmp_path / "nexus.lock"
    first = ProcessLock(path)
    first.acquire()
    try:
        with pytest.raises(ConfigError) as error:
            ProcessLock(path).acquire()
        assert "single" in str(error.value).lower() or "only one" in str(error.value).lower()
    finally:
        first.release()

    second = ProcessLock(path)
    second.acquire()
    second.release()


async def test_cumulative_test_spend_guard_blocks_before_the_network(
    db_path: Path,
) -> None:
    other = db_path.parent / "other-run.db"
    apply_migrations(other)
    with sqlite3.connect(other) as conn:
        conn.execute(
            "INSERT INTO cost_ledger (created_at, month, day, agent, model, peak,"
            " cost_usd, cost_bnd, status) VALUES (?, ?, ?, ?, ?, 0, 0.04, 0.05, 'ok')",
            ("2026-12-01T00:00:00+00:00", "2026-12", "2026-12-01", "atlas", "deepseek-flash"),
        )

    registry = SpendRegistry(db_path.parent / "spend-registry.json")
    registry.register(other)
    assert registry.cumulative_bnd() == pytest.approx(0.05, abs=1e-9)
    assert registry.remaining_bnd(0.0501) == pytest.approx(0.0001, abs=1e-9)

    budget_cfg = load_budget().model_copy(
        update={"testing": CumulativeBudget(cumulative_cap_bnd=0.0501)}
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completion("should not happen"))

    service = LLMService(
        api_key=FAKE_KEY,
        models_cfg=load_models(),
        budget_cfg=budget_cfg,
        budget=BudgetEngine(db_path, budget_cfg, utc_offset_hours=8.0),
        schedule_cfg=load_schedule(),
        transport=httpx.MockTransport(handler),
        spend_guard=lambda: registry.remaining_bnd(0.0501),
    )
    with pytest.raises(BudgetExceededError) as error:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=900
        )
    await service.aclose()

    assert error.value.reason == "test_cumulative_cap"
    assert calls == []


# --------------------------------------------------------------------------- #
# Step 12: evidence-based reviewer of real files
# --------------------------------------------------------------------------- #
def add_completed_deliverable(
    stack: Stack,
    tmp_path: Path,
    project_id: str,
    subject: str,
    body: str,
    *,
    description: str = "",
    filename: str | None = None,
) -> tuple[dict[str, Any], Path]:
    task = stack.tasks.create(
        subject=subject, description=description, assignee="stub_a", project_id=project_id
    )
    claimed = stack.tasks.claim()
    assert claimed is not None and claimed["id"] == task["id"]
    stack.tasks.complete(task["id"], output=body)
    folder = tmp_path / "deliverables" / project_id
    folder.mkdir(parents=True, exist_ok=True)
    name = filename or f"{subject.lower().replace(' ', '-')}.md"
    path = folder / name
    path.write_text(
        f"# {subject}\n\n- task id: {task['id']}\n- owner: stub_a\n\n{body}\n",
        encoding="utf-8",
    )
    return task, path


def make_reviewer(stack: Stack, tmp_path: Path) -> DeliverableReviewer:
    return DeliverableReviewer(
        planner=stack.planner,
        projects=stack.projects,
        tasks=stack.tasks,
        deliveries_dir=tmp_path / "deliverables",
        audit=stack.audit,
    )


async def test_reviewer_reads_the_complete_file_and_acceptance_criteria(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="requirements + checklist")
    body = "A" * 1500 + " TAIL-MARKER-AT-END"
    add_completed_deliverable(
        stack,
        tmp_path,
        project["id"],
        "Requirements",
        body,
        description="Acceptance criteria:\n- Show monthly kWh totals",
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["verdict"] == "pass"
    assert result["evidence"]["complete"] is True
    assert len(result["evidence"]["files"]) == 1
    assert len(result["evidence"]["files"][0]["sha256"]) == 64
    raw = sorted((tmp_path / "deliverables" / project["id"]).glob("*.md"))[0].read_bytes()
    assert result["evidence"]["files"][0]["sha256"] == hashlib.sha256(raw).hexdigest()
    prompts = [
        "\n".join(str(m.get("content") or "") for m in call["messages"])
        for call in scripted.calls
    ]
    assert any("TAIL-MARKER-AT-END" in prompt for prompt in prompts)
    assert any("Show monthly kWh totals" in prompt for prompt in prompts)
    review_calls = [
        call for call in scripted.calls
        if any("You are reviewing files" in str(m.get("content") or "") for m in call["messages"])
    ]
    assert review_calls and all(call["thinking"] == {"type": "disabled"} for call in review_calls)
    assert result["reviewer"]["cost_bnd"] > 0


async def test_reviewer_handles_oversized_deliverables_block_by_block(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="large deliverables")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc A", "A" * 15000, filename="a.md"
    )
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc B", "B" * 15000, filename="b.md"
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["evidence"]["blocks"] == 2
    assert result["evidence"]["blocks_reviewed"] == 2
    assert result["evidence"]["complete"] is True
    assert result["evidence"]["reviewed_chars"] == result["evidence"]["total_chars"]
    assert len(scripted.calls) == 2
    assert result["verdict"] == "pass"


async def test_missing_file_prevents_approval_and_spend(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="missing file")
    task = stack.tasks.create(subject="Requirements", assignee="stub_a", project_id=project["id"])
    assert stack.tasks.claim()["id"] == task["id"]
    stack.tasks.complete(task["id"], output="some output")
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["forced"] is True
    assert result["evidence"]["complete"] is False
    assert result["evidence"]["limitations"]
    assert scripted.calls == [], "no paid review on incomplete evidence"


async def test_hash_mismatch_is_rejected(tmp_path: Path, db_path: Path) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="hash check")
    _, path = add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc", "complete body " * 20
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(
        project["id"], expected_hashes={path.name: "0" * 64}
    )
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["forced"] is True
    assert any("hash mismatch" in finding["issue"] for finding in result["findings"])
    assert scripted.calls == []


async def test_identifier_inconsistency_is_rejected(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="id check")
    add_completed_deliverable(
        stack,
        tmp_path,
        project["id"],
        "Requirements",
        "## Functional\n\n| ID | Requirement |\n|---|---|\n| FR-01 | Show kWh |",
        filename="requirements.md",
    )
    add_completed_deliverable(
        stack,
        tmp_path,
        project["id"],
        "Checklist",
        "## QA\n\n| ID | Req | Check |\n|---|---|---|\n| QA-01 | FR-99 | Missing requirement |",
        filename="checklist.md",
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["forced"] is True
    assert any("FR-99" in finding["issue"] for finding in result["findings"])
    assert scripted.calls == []


async def test_review_cannot_pass_when_one_block_fails(
    tmp_path: Path, db_path: Path
) -> None:
    calls = {"review": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = "\n".join(
            str(m.get("content") or "") for m in payload.get("messages") or []
        )
        if "You are reviewing files" in text:
            calls["review"] += 1
            if calls["review"] == 1:
                return httpx.Response(200, json=completion(json.dumps(REVIEW_PASS)))
            return httpx.Response(200, json=completion('{"verdict": "pa'))
        return httpx.Response(200, json=completion("unexpected"))

    stack = build_stack(db_path, handler=handler)
    project = stack.projects.create(objective="partial review")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc A", "A" * 15000, filename="a.md"
    )
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc B", "B" * 15000, filename="b.md"
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["evidence"]["complete"] is False
    assert result["evidence"]["limitations"]
    assert "Incomplete review" in result["summary"]
    assert result["findings"][0]["issue"].startswith("Review did not cover")
    assert result["reviewer"]["cost_bnd"] > 0, "failed review calls still cost money"
    assert any("could not be reviewed" in item for item in result["evidence"]["limitations"])


async def test_review_cost_cap_stops_further_blocks(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="cost capped review")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc A", "A" * 15000, filename="a.md"
    )
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc B", "B" * 15000, filename="b.md"
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"], max_cost_bnd=1e-9)
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["evidence"]["complete"] is False
    assert any("cost cap" in item for item in result["evidence"]["limitations"])
    assert len(scripted.calls) == 1


async def test_reviewer_request_is_thinking_off_and_contains_every_file(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="payload check")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc A", "A" * 2000, filename="a.md"
    )
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc B", "B" * 2000, filename="b.md"
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    payload = scripted.calls[-1]
    user = "\n".join(
        str(message.get("content") or "")
        for message in payload["messages"]
        if message.get("role") == "user"
    )
    assert payload["model"] == "deepseek-flash"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["max_tokens"] == 2600
    assert payload.get("response_format") == {"type": "json_object"}
    assert "a.md" in user and "b.md" in user
    assert user.count("--- BEGIN EVIDENCE ---") == 1
    assert result["evidence"]["complete"] is True
    assert result["verdict"] == "pass"


async def test_zero_reviewed_blocks_can_never_produce_an_accepted_result(
    tmp_path: Path, db_path: Path
) -> None:
    class FailingPlanner:
        def __init__(self, budget):  # type: ignore[no-untyped-def]
            self.budget = budget

        async def review_evidence(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise SchemaValidationError("truncated review json")

    stack = build_stack(db_path, handler=ScriptedLLM().handler)
    project = stack.projects.create(objective="zero blocks")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc", "C" * 2000, filename="doc.md"
    )
    reviewer = DeliverableReviewer(
        planner=FailingPlanner(stack.budget),  # type: ignore[arg-type]
        projects=stack.projects,
        tasks=stack.tasks,
        deliveries_dir=tmp_path / "deliverables",
        audit=None,
    )

    result = await reviewer.review_project(project["id"])
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["evidence"]["blocks_reviewed"] == 0
    assert result["evidence"]["complete"] is False
    assert result["summary"].startswith("Incomplete review")
    assert result["findings"][0]["issue"].startswith("Review did not cover")


async def test_reviewer_budget_reservation_blocks_over_cap(
    tmp_path: Path, db_path: Path
) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    project = stack.projects.create(objective="budget")
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc A", "D" * 15000, filename="a.md"
    )
    add_completed_deliverable(
        stack, tmp_path, project["id"], "Doc B", "E" * 15000, filename="b.md"
    )
    reviewer = make_reviewer(stack, tmp_path)

    result = await reviewer.review_project(project["id"], max_cost_bnd=1e-12)
    await stack.aclose()

    assert result["verdict"] == "needs_revision"
    assert result["evidence"]["complete"] is False


# --------------------------------------------------------------------------- #
# Step 14: single source of truth and deterministic consistency
# --------------------------------------------------------------------------- #
REQUIREMENTS_DOC = """## Requirements

| ID | Requirement |
|---|---|
| FR-01 | Show current and historical kWh |
| FR-02 | Show cost for the selected period |

## Out of scope
- billing
"""

CHECKLIST_DOC = """## QA checklist

| ID | Req | Check |
|---|---|---|
| QA-01 | FR-01 | Compare displayed kWh with the meter |
| QA-02 | FR-02 | Verify cost equals kWh times the tariff |
"""

MATRIX_DOC = """## Traceability

| Req | Requirement | Test |
|---|---|---|
| FR-01 | Show current and historical kWh | QA-01 |
| FR-02 | Show cost for the selected period | QA-02 |
"""

REQUIREMENTS_JSON: dict[str, Any] = {
    "title": "Household Electricity Dashboard Requirements",
    "requirements": [
        {
            "id": "FR-01",
            "title": "Current and historical kWh",
            "statement": "The dashboard shall show current and historical kWh.",
            "category": "functional",
        },
        {
            "id": "FR-02",
            "title": "Cost for selected period",
            "statement": "The dashboard shall show the cost for the selected period.",
            "category": "functional",
        },
    ],
    "assumptions": ["Readings are supplied by a local gateway."],
    "out_of_scope": ["Billing and payments."],
}

CHECKLIST_JSON: dict[str, Any] = {
    "title": "QA Checklist - Household Electricity Dashboard",
    "test_cases": [
        {
            "id": "TC-01",
            "requirement_ids": ["FR-01"],
            "title": "Verify displayed kWh",
            "preconditions": "Dashboard loaded with readings",
            "steps": ["Compare the displayed kWh with the meter"],
            "expected_result": "Values match the meter reading",
        },
        {
            "id": "TC-02",
            "requirement_ids": ["FR-02"],
            "title": "Verify cost calculation",
            "preconditions": "Tariff configured",
            "steps": ["Select a period", "Check the displayed cost"],
            "expected_result": "Cost equals kWh times the tariff",
        },
    ],
}

PLAN_ARTIFACTS: dict[str, Any] = {
    "objective": "requirements + checklist + matrix",
    "summary": "Three consistent documents from one canonical requirements set.",
    "tasks": [
        {
            "id": "T1",
            "title": "Requirements",
            "owner": "stub_a",
            "rationale": "Single source of truth.",
            "depends_on": [],
            "acceptance_criteria": ["defines stable requirement IDs"],
            "priority": "normal",
            "artifact": "requirements",
        },
        {
            "id": "T2",
            "title": "Checklist",
            "owner": "stub_b",
            "rationale": "Tests the requirement IDs.",
            "depends_on": [],
            "acceptance_criteria": ["every row cites a delivered requirement ID"],
            "priority": "normal",
            "artifact": "checklist",
        },
        {
            "id": "T3",
            "title": "Matrix",
            "owner": "stub_b",
            "rationale": "Traces requirements to real test cases.",
            "depends_on": [],
            "acceptance_criteria": ["cites only real requirement and test IDs"],
            "priority": "normal",
            "artifact": "matrix",
        },
    ],
    "confidence": 0.9,
    "assumptions": [],
    "open_questions": [],
    "estimated_cost_bnd": 0.01,
}


def artifact_set(requirements: str, checklist: str, matrix: str):
    from app.consistency import validate_artifacts

    return validate_artifacts(
        {"requirements": requirements, "checklist": checklist, "matrix": matrix}
    )


def test_consistency_accepts_a_consistent_artifact_set() -> None:
    report = artifact_set(REQUIREMENTS_DOC, CHECKLIST_DOC, MATRIX_DOC)
    assert report.valid is True, report.issues
    assert report.requirements == ["FR-01", "FR-02"]
    assert report.test_cases == ["QA-01", "QA-02"]
    assert report.covered == ["FR-01", "FR-02"]
    assert report.as_dict()["coverage"] == "2/2"


def test_consistency_rejects_invented_and_duplicate_ids() -> None:
    invented = artifact_set(
        REQUIREMENTS_DOC,
        CHECKLIST_DOC.replace("FR-02", "FR-99"),
        MATRIX_DOC,
    )
    assert invented.valid is False
    assert any("FR-99" in issue for issue in invented.issues)

    duplicate = REQUIREMENTS_DOC.replace(
        "| FR-02 | Show cost for the selected period |",
        "| FR-01 | Show cost for the selected period |",
    )
    duplicated = artifact_set(duplicate, CHECKLIST_DOC, MATRIX_DOC)
    assert duplicated.valid is False
    assert any("duplicate requirement" in issue for issue in duplicated.issues)


def test_consistency_detects_missing_coverage_and_truncation() -> None:
    partial = artifact_set(
        REQUIREMENTS_DOC,
        CHECKLIST_DOC.replace(
            "| QA-02 | FR-02 | Verify cost equals kWh times the tariff |\n", ""
        ),
        MATRIX_DOC,
    )
    assert partial.valid is False
    assert any("no test case" in issue for issue in partial.issues)

    truncated = artifact_set(REQUIREMENTS_DOC, CHECKLIST_DOC, MATRIX_DOC + "\n| FR-01 | cut")
    assert truncated.valid is False
    assert any("truncated" in issue for issue in truncated.issues)
    assert any("matrix row" in issue for issue in truncated.issues)


def test_matrix_must_cite_delivered_test_ids() -> None:
    report = artifact_set(
        REQUIREMENTS_DOC,
        CHECKLIST_DOC,
        MATRIX_DOC.replace("QA-02", "QA-99"),
    )
    assert report.valid is False
    assert any("QA-99" in issue for issue in report.issues)


async def test_plan_rejects_duplicate_artifact_roles(db_path: Path) -> None:
    scripted = ScriptedLLM()
    stack = build_stack(db_path, handler=scripted.handler)
    plan = json.loads(json.dumps(PLAN_ARTIFACTS))
    plan["tasks"][1] = json.loads(json.dumps(plan["tasks"][0]))
    plan["tasks"][1]["id"] = "T9"
    with pytest.raises(PlanValidationError):
        stack.planner.validate_plan(plan, allowed_agents=["stub_a", "stub_b"])
    await stack.aclose()


async def test_objective_enforces_artifact_order_and_canonical_ids(
    db_path: Path,
) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = "\n".join(
            str(message.get("content") or "")
            for message in payload.get("messages") or []
            if message.get("role") == "user"
        )
        if "Return json only, matching this schema" in text:
            return httpx.Response(200, json=completion(json.dumps(PLAN_ARTIFACTS)))
        if "Review the delivered work" in text or "You are reviewing files" in text:
            return httpx.Response(200, json=completion(json.dumps(REVIEW_PASS)))
        if "Delegated task: Requirements" in text:
            prompts.append(text)
            return httpx.Response(200, json=completion(json.dumps(REQUIREMENTS_JSON)))
        if "Delegated task: Checklist" in text:
            prompts.append(text)
            return httpx.Response(200, json=completion(json.dumps(CHECKLIST_JSON)))
        return httpx.Response(200, json=completion("unexpected"))

    stack = build_stack(db_path, handler=handler)
    result = await stack.objectives.submit(
        "requirements checklist matrix", max_cost_bnd=0.05, urgent=True
    )
    await stack.aclose()

    assert result["status"] == "completed"
    assert result["validation"]["valid"] is True
    assert result["validation"]["coverage"] == "2/2"
    assert result["review"]["verdict"] == "pass"

    by_kind = {
        task["artifact"]: task
        for task in result["tasks"]
        if task["artifact"] in ("requirements", "checklist", "matrix")
    }
    assert by_kind["requirements"]["id"] in by_kind["checklist"]["dependencies"]
    assert by_kind["requirements"]["id"] in by_kind["matrix"]["dependencies"]
    assert by_kind["checklist"]["id"] in by_kind["matrix"]["dependencies"]

    checklist_prompt = next(p for p in prompts if "Delegated task: Checklist" in p)
    assert "CANONICAL REQUIREMENT IDs" in checklist_prompt
    assert "FR-01" in checklist_prompt and "FR-02" in checklist_prompt
    matrix_task = by_kind["matrix"]
    assert "FR-01" in matrix_task["output"] and "TC-01" in matrix_task["output"]
    assert matrix_task["model"] == "deterministic"


async def test_inconsistent_artifacts_skip_the_paid_review(db_path: Path) -> None:
    review_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = "\n".join(
            str(message.get("content") or "")
            for message in payload.get("messages") or []
            if message.get("role") == "user"
        )
        if "Return json only, matching this schema" in text:
            return httpx.Response(200, json=completion(json.dumps(PLAN_ARTIFACTS)))
        if "Review the delivered work" in text or "You are reviewing files" in text:
            review_calls["count"] += 1
            return httpx.Response(200, json=completion(json.dumps(REVIEW_PASS)))
        if "Delegated task: Requirements" in text:
            return httpx.Response(200, json=completion(json.dumps(REQUIREMENTS_JSON)))
        if "Delegated task: Checklist" in text:
            bad = json.loads(json.dumps(CHECKLIST_JSON))
            bad["test_cases"][1]["requirement_ids"] = ["FR-99"]
            return httpx.Response(200, json=completion(json.dumps(bad)))
        return httpx.Response(200, json=completion("unexpected"))

    stack = build_stack(db_path, handler=handler)
    result = await stack.objectives.submit(
        "requirements checklist matrix", max_cost_bnd=0.05, urgent=True
    )
    await stack.aclose()

    assert result["status"] == "needs_attention"
    assert result["validation"]["valid"] is False
    assert result["validation"]["issues"], "an empty/failed checklist is reported"
    assert result["review"] is None
    assert review_calls["count"] == 0, "no paid review on inconsistent artifacts"


def test_runner_prompt_requires_test_case_table_rows() -> None:
    prompt = AgentTaskRunner._prompt({"subject": "checklist", "description": ""})
    assert "own table row" in prompt
    assert "never define an ID only in prose" in prompt


# --------------------------------------------------------------------------- #
# Step 15: structured JSON -> deterministic Markdown
# --------------------------------------------------------------------------- #
def test_structured_requirements_validation_and_rendering() -> None:
    title, requirements, assumptions, out_of_scope = validate_requirements(REQUIREMENTS_JSON)
    assert [item.id for item in requirements] == ["FR-01", "FR-02"]
    markdown = render_requirements(title, requirements, assumptions, out_of_scope)
    parsed = parse_requirement_statements(markdown)
    assert [item[0] for item in parsed] == ["FR-01", "FR-02"]
    assert "## Assumptions" in markdown and "## Out of scope" in markdown

    missing = json.loads(json.dumps(REQUIREMENTS_JSON))
    del missing["requirements"][0]["statement"]
    with pytest.raises(StructuredError):
        validate_requirements(missing)

    duplicate = json.loads(json.dumps(REQUIREMENTS_JSON))
    duplicate["requirements"][1]["id"] = "FR-01"
    with pytest.raises(StructuredError):
        validate_requirements(duplicate)


def test_structured_checklist_validation_and_one_row_per_case() -> None:
    known = ["FR-01", "FR-02"]
    title, cases = validate_checklist(CHECKLIST_JSON, known)
    assert [case.id for case in cases] == ["TC-01", "TC-02"]
    markdown = render_checklist(title, cases)
    parsed = parse_checklist_cases(markdown)
    assert [case.id for case in parsed] == ["TC-01", "TC-02"]
    data_rows = [line for line in markdown.splitlines() if line.startswith("| TC-")]
    assert len(data_rows) == len(cases), "exactly one row per valid test case"

    invalid = json.loads(json.dumps(CHECKLIST_JSON))
    invalid["test_cases"][1]["requirement_ids"] = ["FR-99"]
    with pytest.raises(StructuredError):
        validate_checklist(invalid, known)

    duplicate = json.loads(json.dumps(CHECKLIST_JSON))
    duplicate["test_cases"][1]["id"] = "TC-01"
    with pytest.raises(StructuredError):
        validate_checklist(duplicate, known)

    missing = json.loads(json.dumps(CHECKLIST_JSON))
    del missing["test_cases"][0]["expected_result"]
    with pytest.raises(StructuredError):
        validate_checklist(missing, known)


def test_markdown_special_characters_do_not_break_tables() -> None:
    title, cases = validate_checklist(CHECKLIST_JSON, ["FR-01", "FR-02"])
    cases[0].title = "pipe | and\nnewline"
    cases[0].steps = ["first | step", "second\nline"]
    markdown = render_checklist(title, cases)
    rows = [line for line in markdown.splitlines() if line.startswith("| TC-")]
    assert len(rows) == 2
    assert "\\|" in markdown
    assert parse_checklist_cases(markdown)[0].requirement_ids == ["FR-01"]


def test_deterministic_matrix_from_delivered_ids() -> None:
    req_title, reqs, assumptions, out = validate_requirements(REQUIREMENTS_JSON)
    req_text = render_requirements(req_title, reqs, assumptions, out)
    check_title, cases = validate_checklist(CHECKLIST_JSON, ["FR-01", "FR-02"])
    check_text = render_checklist(check_title, cases)
    matrix = render_matrix(parse_requirement_statements(req_text), parse_checklist_cases(check_text))
    assert "| FR-01 |" in matrix and "TC-01" in matrix
    assert "| FR-02 |" in matrix and "TC-02" in matrix
    assert "Coverage: 2/2 requirements" in matrix
    assert matrix.count("| FR-") == 2
    assert "Verification method" in matrix and "Status" in matrix
    assert "## Gaps" in matrix and "None." in matrix


def test_repair_recovers_a_prose_only_boundary_case() -> None:
    text = """# QA Checklist

| TC ID | Req | Precondition | Steps | Expected result | Pass/Fail | Notes |
|---|---|---|---|---|---|---|
| TC-01 | FR-01 | Logged in | Open dashboard | Value shown | ☐ | |

**Boundary:** plus **TC-02 (FR-02, meter offline)** -> dashboard shows offline state, no stale value: ☐
"""
    repaired, added = repair_legacy_checklist(text, ["FR-01", "FR-02"])
    assert added == ["TC-02"]
    cases = parse_checklist_cases(repaired)
    assert [case.id for case in cases] == ["TC-01", "TC-02"]
    assert cases[1].requirement_ids == ["FR-02"]
    assert "offline state" in cases[1].expected_result
    rows = [line for line in repaired.splitlines() if line.startswith("| TC-")]
    assert len(rows) == 2
    assert "| Pass/Fail | Notes |" in repaired
    assert "## How to run these checks" in repaired

    matrix = render_matrix(
        [("FR-01", "Value shown"), ("FR-02", "Offline state")], cases
    )
    assert "TC-02" in matrix
