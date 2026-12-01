"""FastAPI entry point.

Run (from backend/, with backend/.env in place):
    ..\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --reload --port 8000

Atlas chat arrives in Step 4. The browser only ever talks to this server; the
DeepSeek key never leaves the backend.
"""

from __future__ import annotations

import json
import logging
import mimetypes
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.agents.atlas import AtlasService
from app.agents.planner import AtlasPlanner
from app.agents.profile import AgentProfile
from app.budget.ledger import BudgetEngine
from app.config import REPO_ROOT, load_budget, load_models, load_orchestration, load_schedule
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.db.conversations import ConversationStore
from app.db.migrate import apply_migrations
from app.errors import ConversationNotFound, NexusError
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.messaging import MessageStore
from app.orchestrator.engine import Orchestrator
from app.orchestrator.objectives import ObjectiveService
from app.orchestrator.registry import AgentRegistry
from app.orchestrator.reviewer import DeliverableReviewer
from app.orchestrator.tasks import STATUSES as TASK_STATUSES
from app.orchestrator.tasks import TaskStore
from app.orchestrator.worker import OrchestrationWorker
from app.projects import ProjectStore
from app.runtime_lock import ProcessLock
from app.scheduling import Scheduler
from app.settings import Settings, get_settings, local_data_dir
from app.spend_guard import SpendRegistry

logger = logging.getLogger("nexus")

# Windows' registry often maps .js to text/plain, and Starlette's StaticFiles
# trusts mimetypes.guess_type. A module script served as text/plain is refused
# by every browser, which shows up as a blank page. Pin the types we ship.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("application/wasm", ".wasm")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    conversation_id: str | None = None
    complexity: Literal["routine", "standard", "hard"] = "routine"
    task_kind: str = Field(default="chat", max_length=64)
    critical: bool = False


class ControlRequest(BaseModel):
    """A control change always needs a stated reason and an actor."""

    reason: str = Field(min_length=3, max_length=500)
    actor: str = Field(default="founder", min_length=1, max_length=64)


class TaskCreateRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=8000)
    assignee: str | None = Field(default=None, max_length=64)
    dependencies: list[str] = Field(default_factory=list, max_length=50)
    priority: Literal["low", "normal", "high"] = "normal"
    complexity: Literal["routine", "standard", "hard"] = "standard"
    kind: str = Field(default="work", max_length=64)
    critical: bool = False
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    max_output_tokens: int | None = Field(default=None, ge=1, le=100_000)
    created_by: str = Field(default="founder", min_length=1, max_length=64)
    project_id: str | None = None
    scheduled_for: datetime | None = None
    deadline_at: datetime | None = None
    urgent: bool = False


class OrchestratorRunRequest(BaseModel):
    max_tasks: int | None = Field(default=None, ge=1, le=200)
    max_cost_bnd: float | None = Field(default=None, gt=0)


class ProjectCreateRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=4000)
    name: str | None = Field(default=None, max_length=120)


class MemoryCreateRequest(BaseModel):
    kind: Literal[
        "requirement", "fact", "decision", "deliverable", "dependency", "issue", "outcome"
    ]
    content: str = Field(min_length=1, max_length=4000)
    source_task_id: str | None = None
    importance: int = Field(default=1, ge=1, le=5)


class MessageCreateRequest(BaseModel):
    sender: str = Field(min_length=1, max_length=64)
    recipient: str = Field(min_length=1, max_length=64)
    purpose: str = Field(min_length=1, max_length=300)
    required_action: str = Field(min_length=1, max_length=500)
    expected_output: str = Field(min_length=1, max_length=500)
    payload: str = Field(default="", max_length=4000)
    task_id: str | None = None
    parent_id: str | None = None


class DependencyRequest(BaseModel):
    depends_on: str


class ObjectiveRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=4000)
    max_cost_bnd: float | None = Field(default=None, gt=0)
    name: str | None = Field(default=None, max_length=120)
    urgent: bool = False


class ProjectReviewRequest(BaseModel):
    max_cost_bnd: float | None = Field(default=None, gt=0, le=2)
    expected_hashes: dict[str, str] | None = None


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.nexus_log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        models_cfg = load_models()
        budget_cfg = load_budget(settings.nexus_hard_cap_bnd)
        schedule_cfg = load_schedule()
        orchestration_cfg = load_orchestration()
        orchestrator_cfg = orchestration_cfg.orchestrator

        # Enforce the single-process assumption the concurrency ceiling, worker
        # and recovery all rely on.
        process_lock = ProcessLock(settings.nexus_data_dir / "nexus.lock")
        process_lock.acquire()

        applied = apply_migrations(settings.db_path)
        if applied:
            logger.info("Applied migrations: %s", ", ".join(applied))

        api_key = settings.require_api_key()  # raises a clear, key-free error
        budget = BudgetEngine(settings.db_path, budget_cfg, schedule_cfg.utc_offset_hours)
        profile = AgentProfile.load("atlas")
        store = ConversationStore(settings.db_path)
        router = ModelRouter(models_cfg, budget_cfg, budget)
        audit = AuditLog(settings.db_path)
        controls = ControlPlane(settings.db_path, audit)
        registry = AgentRegistry(settings.nexus_agents_dir)
        tasks = TaskStore(settings.db_path)
        projects = ProjectStore(
            settings.db_path, max_content_chars=orchestration_cfg.memory.max_content_chars
        )
        scheduler = Scheduler(schedule_cfg)

        # Test mode = a tightened monthly hard cap. In that mode a cumulative
        # guard sums every recorded test ledger, so separate run databases
        # cannot bypass the overall testing budget.
        spend_registry: SpendRegistry | None = None
        spend_guard = None
        if settings.nexus_hard_cap_bnd is not None:
            registry_path = settings.nexus_spend_registry or (
                REPO_ROOT / "data" / "spend-registry.json"
            )
            spend_registry = SpendRegistry(registry_path)
            spend_registry.register(settings.db_path)
            if settings.nexus_spend_registry is None:
                # Include every earlier run-scoped ledger and the production
                # ledger, so the cumulative cap covers all known real spend.
                spend_registry.discover(REPO_ROOT / "data", "live-*/nexus.db")
                production = local_data_dir() / "nexus.db"
                if production.exists():
                    spend_registry.register(production)
            testing_cap = budget_cfg.testing.cumulative_cap_bnd
            spend_guard = lambda: spend_registry.remaining_bnd(testing_cap)  # noqa: E731

        llm = (
            LLMService(
                api_key=api_key,
                models_cfg=models_cfg,
                budget_cfg=budget_cfg,
                budget=budget,
                schedule_cfg=schedule_cfg,
                transport=transport,
                allow_paid_calls=not settings.nexus_disable_paid_calls,
                controls=controls,
                spend_guard=spend_guard,
            )
            if api_key
            else None
        )
        atlas = (
            AtlasService(
                llm=llm,
                profile=profile,
                store=store,
                router=router,
                audit=audit,
            )
            if llm is not None
            else None
        )
        if atlas is None:
            logger.warning(
                "DEEPSEEK_API_KEY is not set; the UI can start but paid calls will fail."
            )

        # Restart recovery runs before anything can dispatch: interrupted tasks
        # go back to the queue, and holds left open by the previous process are
        # settled at their worst-case estimate (never under-counted).
        interrupted = tasks.recover_interrupted()
        recovered_holds = budget.recover_open_reservations()
        for task_id in interrupted:
            audit.record(
                actor="system",
                action="task.recovered",
                target=task_id,
                outcome="ok",
                detail="running task returned to the queue after a restart",
            )
        for hold in recovered_holds:
            audit.record(
                actor="system",
                action="reservation.recovered",
                target=hold["id"],
                outcome="ok",
                detail=(
                    f"open reservation for {hold['agent']} settled at its "
                    f"worst-case estimate of BND {hold['estimated_bnd']:.8f}"
                ),
                metadata=dict(hold),
            )

        # Executors are built once at startup. A newly added agent directory
        # needs a restart; that is deliberate — no hot path re-reads config.
        runners = (
            registry.build_runners(
                llm=llm,
                router=router,
                projects=projects,
                tasks=tasks,
                memory_chars=orchestration_cfg.memory.max_injected_chars,
            )
            if llm is not None
            else {}
        )
        orchestrator = Orchestrator(
            store=tasks,
            runners=runners,
            controls=controls,
            cfg=orchestrator_cfg,
            audit=audit,
            allow_paid_calls=not settings.nexus_disable_paid_calls,
            projects=projects,
        )

        worker = OrchestrationWorker(
            orchestrator=orchestrator,
            store=tasks,
            tick_seconds=orchestrator_cfg.worker_tick_seconds,
        )
        if settings.nexus_worker_enabled and orchestrator_cfg.worker_enabled:
            worker.start()

        messaging = MessageStore(
            settings.db_path,
            agents=lambda: sorted(set(orchestrator.agents) | {profile.name}),
            cfg=orchestration_cfg.messaging,
            audit=audit,
            projects=projects,
        )
        deliverables_dir: Path = settings.nexus_deliverables_dir or (
            REPO_ROOT / "data" / "projects"
        )
        planner = (
            AtlasPlanner(
                llm=llm,
                profile=profile,
                models_cfg=models_cfg,
                budget_cfg=budget_cfg,
                budget=budget,
                router=router,
                max_tasks=orchestrator_cfg.max_plan_tasks,
                max_output_tokens=orchestrator_cfg.planner_max_tokens,
            )
            if llm is not None
            else None
        )
        objectives = (
            ObjectiveService(
                planner=planner,  # type: ignore[arg-type]
                tasks=tasks,
                projects=projects,
                orchestrator=orchestrator,
                budget=budget,
                scheduler=scheduler,
                audit=audit,
                deliverables_dir=deliverables_dir,
                allowed_agents=orchestrator.agents,
                max_cost_bnd_cap=orchestrator_cfg.max_objective_cost_bnd,
                max_review_rounds=orchestrator_cfg.max_review_rounds,
                memory_max_chars=orchestration_cfg.memory.max_injected_chars,
                plan_task_max_tokens=orchestrator_cfg.plan_task_max_tokens,
                llm=llm,
            )
            if planner is not None and orchestrator.agents
            else None
        )
        reviewer = (
            DeliverableReviewer(
                planner=planner,
                projects=projects,
                tasks=tasks,
                deliveries_dir=deliverables_dir,
                audit=audit,
            )
            if planner is not None
            else None
        )

        app.state.settings = settings
        app.state.models = models_cfg
        app.state.budget_cfg = budget_cfg
        app.state.schedule = schedule_cfg
        app.state.budget = budget
        app.state.router = router
        app.state.profile = profile
        app.state.store = store
        app.state.audit = audit
        app.state.controls = controls
        app.state.llm = llm
        app.state.atlas = atlas
        app.state.registry = registry
        app.state.tasks = tasks
        app.state.projects = projects
        app.state.messaging = messaging
        app.state.orchestrator = orchestrator
        app.state.worker = worker
        app.state.objectives = objectives
        app.state.reviewer = reviewer
        app.state.orchestrator_cfg = orchestrator_cfg
        app.state.orchestration_cfg = orchestration_cfg
        app.state.scheduler = scheduler

        logger.info(
            "Nexus AI Office %s ready. Data dir: %s. Task executors: %s. Worker: %s",
            __version__,
            settings.nexus_data_dir,
            ", ".join(orchestrator.agents) or "none",
            "on" if worker.running else "off",
        )
        try:
            yield
        finally:
            await worker.stop()
            if llm is not None:
                await llm.aclose()
            process_lock.release()

    app = FastAPI(title="Nexus AI Office", version=__version__, lifespan=lifespan)

    @app.exception_handler(NexusError)
    async def nexus_error_handler(_: Request, exc: NexusError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"error": type(exc).__name__, "detail": str(exc)},
        )

    def require_atlas(request: Request) -> AtlasService:
        atlas = request.app.state.atlas
        if atlas is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    "DEEPSEEK_API_KEY is not configured. Put it in backend/.env and restart."
                ),
            )
        return atlas

    # ------------------------------------------------------------------ #
    # system
    # ------------------------------------------------------------------ #
    @app.get("/health")
    async def health(request: Request) -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "key_present": request.app.state.llm is not None,
            "paid_calls_allowed": request.app.state.settings.nexus_disable_paid_calls is False,
            "db": str(request.app.state.settings.db_path),
            "docs_retrieved": request.app.state.models.docs.retrieved,
        }

    @app.get("/api/models")
    async def models(request: Request) -> dict:
        cfg = request.app.state.models
        return {
            "default": cfg.defaults.model,
            "advanced": cfg.defaults.advanced_model,
            "models": {
                name: {
                    "tier": spec.tier,
                    "context_window_tokens": cfg.api.context_window_tokens,
                    "capabilities": spec.capabilities,
                    "concurrency_limit": spec.concurrency_limit,
                    "pricing_per_1m_tokens_usd": spec.pricing_per_1m_tokens_usd.model_dump(),
                }
                for name, spec in cfg.models.items()
            },
        }

    @app.get("/api/budget/status")
    async def budget_status(request: Request) -> dict:
        status = request.app.state.budget.snapshot().as_dict()
        # Make a tightened cap visible: nobody should mistake 0.02 for the
        # configured monthly budget.
        status["hard_cap_override_bnd"] = request.app.state.settings.nexus_hard_cap_bnd
        status["configured_hard_cap_bnd"] = load_budget().budgets.monthly_hard_cap_bnd
        return status

    @app.get("/api/budget/requests")
    async def budget_requests(request: Request, limit: int = 25) -> dict:
        return {"requests": request.app.state.budget.recent_requests(limit=min(limit, 200))}

    # ------------------------------------------------------------------ #
    # control plane: emergency stop, agent pause, audit
    # ------------------------------------------------------------------ #
    def known_agents(request: Request) -> list[str]:
        names = [request.app.state.profile.name]
        registry: AgentRegistry = request.app.state.registry
        for name in registry.names():
            if name not in names:
                names.append(name)
        return names

    @app.get("/api/system/status")
    async def system_status(request: Request) -> dict:
        controls: ControlPlane = request.app.state.controls
        status = controls.status(known_agents(request))
        status["paid_calls_allowed"] = (
            request.app.state.settings.nexus_disable_paid_calls is False
        )
        status["key_present"] = request.app.state.llm is not None
        return status

    @app.post("/api/system/emergency-stop")
    async def engage_stop(request: Request, body: ControlRequest) -> dict:
        controls: ControlPlane = request.app.state.controls
        result = controls.engage_emergency_stop(actor=body.actor, reason=body.reason)
        logger.warning("EMERGENCY STOP engaged by %s: %s", body.actor, body.reason)
        return {"controls": result, "status": controls.status(known_agents(request))}

    @app.post("/api/system/resume")
    async def release_stop(request: Request, body: ControlRequest) -> dict:
        controls: ControlPlane = request.app.state.controls
        result = controls.release_emergency_stop(actor=body.actor, reason=body.reason)
        logger.warning("EMERGENCY STOP released by %s: %s", body.actor, body.reason)
        return {"controls": result, "status": controls.status(known_agents(request))}

    @app.post("/api/agents/{agent}/pause")
    async def pause_agent(request: Request, agent: str, body: ControlRequest) -> dict:
        controls: ControlPlane = request.app.state.controls
        if agent not in known_agents(request):
            raise HTTPException(status_code=404, detail=f"Unknown agent: {agent}")
        result = controls.pause_agent(agent=agent, actor=body.actor, reason=body.reason)
        return {"controls": result, "status": controls.status(known_agents(request))}

    @app.post("/api/agents/{agent}/resume")
    async def resume_agent(request: Request, agent: str, body: ControlRequest) -> dict:
        controls: ControlPlane = request.app.state.controls
        if agent not in known_agents(request):
            raise HTTPException(status_code=404, detail=f"Unknown agent: {agent}")
        result = controls.resume_agent(agent=agent, actor=body.actor, reason=body.reason)
        return {"controls": result, "status": controls.status(known_agents(request))}

    @app.get("/api/audit")
    async def audit_entries(request: Request, limit: int = 50) -> dict:
        log: AuditLog = request.app.state.audit
        return {
            "entries": log.recent(limit=min(limit, 500)),
            "count": log.count(),
            "chain": log.verify(),
        }

    @app.get("/api/audit/verify")
    async def audit_verify(request: Request) -> dict:
        log: AuditLog = request.app.state.audit
        return log.verify()

    # ------------------------------------------------------------------ #
    # task queue / orchestration engine (Phase 2)
    # ------------------------------------------------------------------ #
    def orchestrator_of(request: Request) -> Orchestrator:
        return request.app.state.orchestrator

    @app.post("/api/tasks")
    async def create_task(request: Request, body: TaskCreateRequest) -> dict:
        cfg = request.app.state.orchestrator_cfg
        registry: AgentRegistry = request.app.state.registry
        scheduler: Scheduler = request.app.state.scheduler
        assignee = body.assignee or cfg.default_assignee
        if assignee not in registry.enabled():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown or disabled agent: {assignee}. "
                    f"Enabled: {', '.join(registry.enabled()) or 'none'}"
                ),
            )
        # A caller may lower the retry budget but never exceed the configured cap.
        requested = body.max_attempts or cfg.default_max_attempts
        scheduled = body.scheduled_for
        if scheduled is None:
            scheduled = scheduler.schedule_for(urgent=body.urgent or body.critical)
        task = request.app.state.tasks.create(
            subject=body.subject,
            description=body.description,
            assignee=assignee,
            dependencies=body.dependencies,
            priority=body.priority,
            complexity=body.complexity,
            kind=body.kind,
            critical=body.critical,
            max_attempts=min(requested, cfg.max_attempts_cap),
            max_output_tokens=(
                min(body.max_output_tokens, cfg.task_max_tokens_cap)
                if body.max_output_tokens
                else None
            ),
            project_id=body.project_id,
            scheduled_for=scheduled,
            deadline_at=body.deadline_at,
            created_by=body.created_by,
        )
        request.app.state.audit.record(
            actor=body.created_by,
            action="task.create",
            target=task["id"],
            outcome="ok",
            detail=task["subject"][:200],
            metadata={
                "assignee": assignee,
                "priority": body.priority,
                "complexity": body.complexity,
                "dependencies": body.dependencies,
                "critical": body.critical,
                "project_id": body.project_id,
                "scheduled_for": task["scheduled_for"],
                "deadline_at": task["deadline_at"],
            },
        )
        request.app.state.worker.wake()
        return task

    @app.get("/api/tasks")
    async def list_tasks(
        request: Request,
        status: str | None = None,
        assignee: str | None = None,
        limit: int = 50,
    ) -> dict:
        if status is not None and status not in TASK_STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown status '{status}'. Known: {', '.join(TASK_STATUSES)}",
            )
        store: TaskStore = request.app.state.tasks
        return {
            "tasks": store.list(status=status, assignee=assignee, limit=limit),
            "counts": store.counts(),
        }

    @app.get("/api/tasks/{task_id}")
    async def get_task(request: Request, task_id: str) -> dict:
        store: TaskStore = request.app.state.tasks
        task = store.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Unknown task")
        return task

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(request: Request, task_id: str, body: ControlRequest) -> dict:
        store: TaskStore = request.app.state.tasks
        if store.get(task_id) is None:
            raise HTTPException(status_code=404, detail="Unknown task")
        cancelled = store.cancel(task_id, reason=body.reason)
        request.app.state.audit.record(
            actor=body.actor,
            action="task.cancel",
            target=task_id,
            outcome="ok",
            detail=body.reason,
            metadata={"cancelled": cancelled},
        )
        return {"cancelled": cancelled, "task": store.get(task_id)}

    @app.post("/api/tasks/{task_id}/dependencies")
    async def add_task_dependency(
        request: Request, task_id: str, body: DependencyRequest
    ) -> dict:
        store: TaskStore = request.app.state.tasks
        if store.get(task_id) is None:
            raise HTTPException(status_code=404, detail="Unknown task")
        if store.get(body.depends_on) is None:
            raise HTTPException(status_code=404, detail="Unknown dependency task")
        updated = store.add_dependency(task_id, body.depends_on)
        request.app.state.audit.record(
            actor="founder",
            action="task.dependency",
            target=task_id,
            outcome="ok",
            detail=f"depends on {body.depends_on}",
        )
        return updated

    @app.post("/api/orchestrator/run")
    async def orchestrator_run(request: Request, body: OrchestratorRunRequest) -> dict:
        engine = orchestrator_of(request)
        return await engine.drain(
            max_tasks=body.max_tasks, max_cost_bnd=body.max_cost_bnd
        )

    @app.get("/api/orchestrator/status")
    async def orchestrator_status(request: Request) -> dict:
        engine = orchestrator_of(request)
        registry: AgentRegistry = request.app.state.registry
        scheduler: Scheduler = request.app.state.scheduler
        status = engine.status()
        status["known_agents"] = [
            {"name": name, "enabled": name in engine.agents}
            for name in registry.names()
        ]
        status["worker"] = request.app.state.worker.status()
        status["schedule"] = scheduler.describe()
        status["projects"] = len(request.app.state.projects.list(limit=200))
        return status

    # ------------------------------------------------------------------ #
    # projects, shared memory, agent messages
    # ------------------------------------------------------------------ #
    @app.post("/api/projects")
    async def create_project(request: Request, body: ProjectCreateRequest) -> dict:
        project = request.app.state.projects.create(
            objective=body.objective, name=body.name, created_by="founder"
        )
        request.app.state.audit.record(
            actor="founder",
            action="project.create",
            target=project["id"],
            outcome="ok",
            detail=body.objective[:200],
        )
        return project

    @app.get("/api/projects")
    async def list_projects(request: Request, limit: int = 50) -> dict:
        projects: ProjectStore = request.app.state.projects
        return {"projects": projects.list(limit=limit)}

    @app.get("/api/projects/{project_id}")
    async def get_project(request: Request, project_id: str) -> dict:
        projects: ProjectStore = request.app.state.projects
        project = projects.get(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        return {
            "project": project,
            "memory": projects.memory(project_id, limit=50),
            "tasks": request.app.state.tasks.list(project_id=project_id, limit=200),
            "messages": request.app.state.messaging.list(project_id, limit=50),
        }

    @app.post("/api/projects/{project_id}/review")
    async def review_project_files(
        request: Request, project_id: str, body: ProjectReviewRequest
    ) -> dict:
        reviewer: DeliverableReviewer | None = request.app.state.reviewer
        if reviewer is None:
            raise HTTPException(
                status_code=503,
                detail="No reviewer is available: DEEPSEEK_API_KEY is missing.",
            )
        if request.app.state.projects.get(project_id) is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        return await reviewer.review_project(
            project_id,
            expected_hashes=body.expected_hashes,
            max_cost_bnd=body.max_cost_bnd,
        )

    @app.post("/api/projects/{project_id}/memory")
    async def add_memory(
        request: Request, project_id: str, body: MemoryCreateRequest
    ) -> dict:
        projects: ProjectStore = request.app.state.projects
        if projects.get(project_id) is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        entry = projects.add_memory(
            project_id,
            kind=body.kind,
            content=body.content,
            source_task_id=body.source_task_id,
            importance=body.importance,
            created_by="founder",
        )
        request.app.state.audit.record(
            actor="founder",
            action="memory.add",
            target=project_id,
            outcome="ok",
            detail=f"{body.kind}: {body.content[:160]}",
            metadata={"kind": body.kind, "memory_id": entry["id"]},
        )
        return entry

    @app.get("/api/projects/{project_id}/memory")
    async def list_memory(
        request: Request, project_id: str, kind: str | None = None, limit: int = 50
    ) -> dict:
        projects: ProjectStore = request.app.state.projects
        if projects.get(project_id) is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        return {
            "memory": projects.memory(project_id, kind=kind, limit=limit),
            "counts": projects.summary(project_id)["memory_counts"],
        }

    @app.post("/api/projects/{project_id}/messages")
    async def send_message(
        request: Request, project_id: str, body: MessageCreateRequest
    ) -> dict:
        projects: ProjectStore = request.app.state.projects
        if projects.get(project_id) is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        message = request.app.state.messaging.send(
            project_id=project_id,
            sender=body.sender,
            recipient=body.recipient,
            purpose=body.purpose,
            required_action=body.required_action,
            expected_output=body.expected_output,
            payload=body.payload,
            task_id=body.task_id,
            parent_id=body.parent_id,
            actor=body.sender,
        )
        return message

    @app.get("/api/projects/{project_id}/messages")
    async def list_messages(
        request: Request,
        project_id: str,
        agent: str | None = None,
        limit: int = 50,
    ) -> dict:
        projects: ProjectStore = request.app.state.projects
        if projects.get(project_id) is None:
            raise HTTPException(status_code=404, detail="Unknown project")
        return {
            "messages": request.app.state.messaging.list(
                project_id, agent=agent, limit=limit
            )
        }

    # ------------------------------------------------------------------ #
    # Atlas objective: plan -> delegate -> review -> report
    # ------------------------------------------------------------------ #
    @app.post("/api/objectives")
    async def run_objective(request: Request, body: ObjectiveRequest) -> dict:
        objectives = request.app.state.objectives
        if objectives is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    "No objective runner is available: DEEPSEEK_API_KEY is missing "
                    "or no agent executor is enabled."
                ),
            )
        # The objective flow owns the queue while it runs; the worker stands down.
        async with request.app.state.worker.suspended_while():
            return await objectives.submit(
                body.objective,
                max_cost_bnd=body.max_cost_bnd,
                name=body.name,
                urgent=body.urgent,
            )

    # ------------------------------------------------------------------ #
    # Atlas
    # ------------------------------------------------------------------ #
    @app.get("/api/atlas/profile")
    async def atlas_profile(request: Request) -> dict:
        profile: AgentProfile = request.app.state.profile
        return {
            "name": profile.name,
            "role": profile.role,
            "max_tokens": profile.max_tokens,
            "history_limit": profile.history_limit,
            "allowed_tools": profile.config.get("allowed_tools", []),
            "forbidden_actions": profile.config.get("forbidden_actions", []),
            "memory": profile.memory.summary(),
        }

    @app.post("/api/atlas/chat")
    async def atlas_chat(request: Request, body: ChatRequest) -> dict:
        atlas = require_atlas(request)
        result = await atlas.chat(
            message=body.message,
            conversation_id=body.conversation_id,
            complexity=body.complexity,
            task_kind=body.task_kind,
            critical=body.critical,
        )
        return result.as_dict()

    @app.post("/api/atlas/stream")
    async def atlas_stream(request: Request, body: ChatRequest) -> StreamingResponse:
        atlas = require_atlas(request)

        async def events():
            try:
                async for event in atlas.stream(
                    message=body.message,
                    conversation_id=body.conversation_id,
                    complexity=body.complexity,
                    task_kind=body.task_kind,
                    critical=body.critical,
                ):
                    yield f"data: {json.dumps(event)}\n\n"
            except NexusError as exc:
                payload = {"type": "error", "error": type(exc).__name__, "detail": str(exc)}
                yield f"data: {json.dumps(payload)}\n\n"
            except Exception:  # noqa: BLE001 - never leak internals to the browser
                logger.exception("Atlas stream failed")
                payload = {
                    "type": "error",
                    "error": "InternalError",
                    "detail": "Unexpected server error; see backend logs.",
                }
                yield f"data: {json.dumps(payload)}\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/atlas/conversations")
    async def conversations(request: Request, limit: int = 25) -> dict:
        store: ConversationStore = request.app.state.store
        return {"conversations": store.list(limit=min(limit, 100))}

    @app.get("/api/atlas/conversations/{conversation_id}")
    async def conversation(request: Request, conversation_id: str) -> dict:
        store: ConversationStore = request.app.state.store
        try:
            meta = store.get(conversation_id)
        except ConversationNotFound:
            meta = None
        if meta is None:
            raise HTTPException(status_code=404, detail="Unknown conversation")
        return {"conversation": meta, "messages": store.messages(conversation_id)}

    # ------------------------------------------------------------------ #
    # static UI (built with `npm run build` in frontend/)
    # ------------------------------------------------------------------ #
    dist = REPO_ROOT / "frontend" / "dist"
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=str(dist), html=True), name="ui")
    else:
        logger.warning(
            "UI bundle not found at %s. Run `npm install && npm run build` in frontend/ "
            "to serve the chat app; the JSON API works either way.",
            dist,
        )

    return app


app = create_app()
