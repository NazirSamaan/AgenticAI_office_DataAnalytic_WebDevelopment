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
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.agents.atlas import AtlasService
from app.agents.profile import AgentProfile
from app.budget.ledger import BudgetEngine
from app.config import REPO_ROOT, load_budget, load_models, load_orchestrator, load_schedule
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.db.conversations import ConversationStore
from app.db.migrate import apply_migrations
from app.errors import ConversationNotFound, NexusError
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.orchestrator.engine import Orchestrator
from app.orchestrator.registry import AgentRegistry
from app.orchestrator.tasks import STATUSES as TASK_STATUSES
from app.orchestrator.tasks import TaskStore
from app.settings import Settings, get_settings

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
    created_by: str = Field(default="founder", min_length=1, max_length=64)


class OrchestratorRunRequest(BaseModel):
    max_tasks: int | None = Field(default=None, ge=1, le=200)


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
        orchestrator_cfg = load_orchestrator()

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
        registry = AgentRegistry()
        tasks = TaskStore(settings.db_path)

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

        # Executors are built once at startup. A newly added agent directory
        # needs a restart; that is deliberate — no hot path re-reads config.
        runners = registry.build_runners(llm=llm, router=router) if llm is not None else {}
        orchestrator = Orchestrator(
            store=tasks,
            runners=runners,
            controls=controls,
            cfg=orchestrator_cfg,
            audit=audit,
            allow_paid_calls=not settings.nexus_disable_paid_calls,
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
        app.state.orchestrator = orchestrator
        app.state.orchestrator_cfg = orchestrator_cfg

        logger.info(
            "Nexus AI Office %s ready. Data dir: %s. Task executors: %s",
            __version__,
            settings.nexus_data_dir,
            ", ".join(orchestrator.agents) or "none",
        )
        try:
            yield
        finally:
            if llm is not None:
                await llm.aclose()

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
        registry = REPO_ROOT / "agents"
        if registry.is_dir():
            for entry in sorted(registry.iterdir()):
                if entry.is_dir() and entry.name not in names:
                    names.append(entry.name)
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
            },
        )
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

    @app.post("/api/orchestrator/run")
    async def orchestrator_run(request: Request, body: OrchestratorRunRequest) -> dict:
        engine = orchestrator_of(request)
        return await engine.drain(max_tasks=body.max_tasks)

    @app.get("/api/orchestrator/status")
    async def orchestrator_status(request: Request) -> dict:
        engine = orchestrator_of(request)
        registry: AgentRegistry = request.app.state.registry
        status = engine.status()
        status["known_agents"] = [
            {"name": name, "enabled": name in engine.agents}
            for name in registry.names()
        ]
        return status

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
