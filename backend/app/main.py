"""FastAPI entry point.

Run:  .venv\\Scripts\\python -m uvicorn app.main:app --reload --port 8000
       (from the backend/ directory, with backend/.env in place)

Atlas chat endpoints arrive in Step 4; this step exposes health, model
metadata and live budget reporting so the engines can be verified end to end.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import __version__
from app.budget.ledger import BudgetEngine
from app.config import load_budget, load_models, load_schedule
from app.db.migrate import apply_migrations
from app.errors import NexusError
from app.llm.client import LLMService
from app.settings import Settings, get_settings

logger = logging.getLogger("nexus")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.nexus_log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        models_cfg = load_models()
        budget_cfg = load_budget()
        schedule_cfg = load_schedule()

        applied = apply_migrations(settings.db_path)
        if applied:
            logger.info("Applied migrations: %s", ", ".join(applied))

        api_key = settings.require_api_key()  # raises a clear, key-free error
        budget = BudgetEngine(settings.db_path, budget_cfg, schedule_cfg.utc_offset_hours)
        service = (
            LLMService(
                api_key=api_key,
                models_cfg=models_cfg,
                budget_cfg=budget_cfg,
                budget=budget,
                schedule_cfg=schedule_cfg,
            )
            if api_key
            else None
        )
        if service is None:
            logger.warning(
                "DEEPSEEK_API_KEY is not set; the UI can start but paid calls will fail."
            )

        app.state.settings = settings
        app.state.models = models_cfg
        app.state.budget_cfg = budget_cfg
        app.state.schedule = schedule_cfg
        app.state.budget = budget
        app.state.llm = service

        logger.info("Nexus AI Office %s ready. Data dir: %s", __version__, settings.nexus_data_dir)
        try:
            yield
        finally:
            if service is not None:
                await service.aclose()

    app = FastAPI(title="Nexus AI Office", version=__version__, lifespan=lifespan)

    @app.exception_handler(NexusError)
    async def nexus_error_handler(_: Request, exc: NexusError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"error": type(exc).__name__, "detail": str(exc)},
        )

    @app.get("/health")
    async def health(request: Request) -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "key_present": request.app.state.llm is not None,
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
        return request.app.state.budget.snapshot().as_dict()

    @app.get("/api/budget/requests")
    async def budget_requests(request: Request, limit: int = 25) -> dict:
        return {"requests": request.app.state.budget.recent_requests(limit=min(limit, 200))}

    return app


app = create_app()
