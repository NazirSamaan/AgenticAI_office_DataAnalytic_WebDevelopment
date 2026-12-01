"""Typed loaders for config/*.yaml.

Rule: no model ID, price, budget number or schedule constant is ever hardcoded
in logic. It is read here, validated once, and injected.
"""

from __future__ import annotations

import os
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = Path(os.environ.get("NEXUS_CONFIG_DIR") or (REPO_ROOT / "config"))


def _load_yaml(name: str) -> dict[str, Any]:
    path = CONFIG_DIR / name
    if not path.exists():
        raise ConfigError(f"Missing config file: {path}")
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    return data


# --------------------------------------------------------------------------- #
# Models and pricing
# --------------------------------------------------------------------------- #
class TokenPrices(BaseModel):
    """USD per 1M tokens."""

    cache_hit: float
    cache_miss: float
    output: float


class ModelPricing(BaseModel):
    peak: TokenPrices
    off_peak: TokenPrices

    def prices(self, peak: bool) -> TokenPrices:
        return self.peak if peak else self.off_peak


class ModelSpec(BaseModel):
    provider_model: str
    version: str
    tier: str
    max_output_tokens: int
    concurrency_limit: int = 0
    capabilities: dict[str, bool] = Field(default_factory=dict)
    pricing_per_1m_tokens_usd: ModelPricing


class ApiConfig(BaseModel):
    base_url: str
    protocol: str
    context_window_tokens: int
    max_output_tokens: int


class DocsInfo(BaseModel):
    source: str
    retrieved: str
    pages: list[str] = Field(default_factory=list)


class CircuitBreakerConfig(BaseModel):
    failure_threshold: int = 5
    cooldown_seconds: float = 60.0


class Defaults(BaseModel):
    model: str
    advanced_model: str
    thinking: bool = True
    reasoning_effort: str = "high"
    timeout_seconds: float = 120.0
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 20.0
    circuit_breaker: CircuitBreakerConfig = Field(default_factory=CircuitBreakerConfig)


class ModelsConfig(BaseModel):
    api: ApiConfig
    docs: DocsInfo
    defaults: Defaults
    models: dict[str, ModelSpec]

    def spec(self, name: str | None = None) -> ModelSpec:
        key = name or self.defaults.model
        if key not in self.models:
            raise ConfigError(f"Unknown model '{key}'. Known models: {sorted(self.models)}")
        return self.models[key]


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #
class FxConfig(BaseModel):
    bnd_per_usd: float
    source: str = ""
    as_of: str = ""


class BudgetAmounts(BaseModel):
    monthly_preferred_bnd: float
    monthly_hard_cap_bnd: float
    emergency_reserve_bnd: float
    daily_target_bnd: float


class LimitsConfig(BaseModel):
    max_concurrent_paid_requests: int = 2


class RoutingConfig(BaseModel):
    default_model: str
    advanced_model: str
    pro_reasons: list[str] = Field(default_factory=list)
    pro_monthly_cap_bnd: float = 0.0


class ApprovalsConfig(BaseModel):
    spend_threshold_bnd: float
    always_require_approval: list[str] = Field(default_factory=list)


class CumulativeBudget(BaseModel):
    """Cumulative ceiling across run-scoped/test ledgers.

    Production budgets cover the production database. Live acceptance runs use
    separate databases, so this is the guard that keeps their *total* real spend
    bounded no matter how many test databases exist.
    """

    cumulative_cap_bnd: float = Field(default=0.10, gt=0)


class BudgetConfig(BaseModel):
    currency: str = "BND"
    fx: FxConfig
    budgets: BudgetAmounts
    limits: LimitsConfig
    routing: RoutingConfig
    approvals: ApprovalsConfig
    testing: CumulativeBudget = Field(default_factory=CumulativeBudget)

    def usd_to_bnd(self, usd: float) -> float:
        return usd * self.fx.bnd_per_usd

    def bnd_to_usd(self, bnd: float) -> float:
        return bnd / self.fx.bnd_per_usd

    @property
    def reserve_floor_bnd(self) -> float:
        return self.budgets.monthly_hard_cap_bnd - self.budgets.emergency_reserve_bnd


# --------------------------------------------------------------------------- #
# Schedule
# --------------------------------------------------------------------------- #
class PeakWindow(BaseModel):
    start: str  # "HH:MM" UTC
    end: str


class ScheduleConfig(BaseModel):
    timezone_local: str = "Asia/Brunei"
    utc_offset_hours: float = 8.0
    peak_utc_windows: list[PeakWindow] = Field(default_factory=list)
    peak_days_utc: list[int] = Field(default_factory=list)
    cn_public_holidays: list[str] = Field(default_factory=list)
    defer_non_urgent_to_off_peak: bool = True

    @property
    def local_tz(self) -> timezone:
        # Fixed offset on purpose: Brunei has no DST and Windows lacks tzdata.
        return timezone(timedelta(hours=self.utc_offset_hours))


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
class OrchestratorSettings(BaseModel):
    max_concurrent_tasks: int = Field(default=2, ge=1, le=8)
    default_max_attempts: int = Field(default=2, ge=1, le=10)
    max_attempts_cap: int = Field(default=5, ge=1, le=10)
    task_timeout_seconds: float = Field(default=180.0, gt=0)
    max_tasks_per_run: int = Field(default=20, ge=1, le=200)
    default_assignee: str = "atlas"
    worker_enabled: bool = True
    worker_tick_seconds: float = Field(default=20.0, ge=1.0)
    max_plan_tasks: int = Field(default=8, ge=1, le=20)
    max_review_rounds: int = Field(default=1, ge=0, le=2)
    planner_max_tokens: int = Field(default=2000, ge=200)
    # Deliverable tasks (plan/review artefacts) get a larger output ceiling
    # because the model's reasoning tokens are part of max_tokens. The cap
    # bounds any caller-supplied value.
    plan_task_max_tokens: int = Field(default=2800, ge=200, le=8000)
    task_max_tokens_cap: int = Field(default=4000, ge=200, le=8000)
    max_objective_cost_bnd: float = Field(default=1.0, gt=0)


class MessagingSettings(BaseModel):
    max_hops: int = Field(default=4, ge=0, le=10)
    max_messages_per_task: int = Field(default=20, ge=1, le=200)
    max_message_tokens: int = Field(default=20000, ge=1)
    max_payload_chars: int = Field(default=4000, ge=1)


class MemorySettings(BaseModel):
    max_injected_chars: int = Field(default=1500, ge=100)
    max_content_chars: int = Field(default=4000, ge=100)
    max_entries: int = Field(default=500, ge=10)


class OrchestrationConfig(BaseModel):
    orchestrator: OrchestratorSettings = Field(default_factory=OrchestratorSettings)
    messaging: MessagingSettings = Field(default_factory=MessagingSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)


# --------------------------------------------------------------------------- #
# Loaders
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def load_models() -> ModelsConfig:
    return ModelsConfig.model_validate(_load_yaml("models.yaml"))


@lru_cache(maxsize=1)
def _budget_cached() -> BudgetConfig:
    return BudgetConfig.model_validate(_load_yaml("budget.yaml"))


def load_budget(hard_cap_bnd: float | None = None) -> BudgetConfig:
    """Load the budget, optionally with a tightened hard cap.

    The override exists so a test run can be capped at, say, BND 0.02 by the
    same enforcement path that protects the real budget. It can only *tighten*:
    a value above the configured cap is a configuration error, never a way to
    spend more than the file allows.
    """
    cfg = _budget_cached()
    if hard_cap_bnd is None:
        return cfg

    if hard_cap_bnd <= 0:
        raise ConfigError("NEXUS_HARD_CAP_BND must be greater than zero")
    if hard_cap_bnd > cfg.budgets.monthly_hard_cap_bnd:
        raise ConfigError(
            f"NEXUS_HARD_CAP_BND ({hard_cap_bnd}) may only tighten the configured "
            f"hard cap ({cfg.budgets.monthly_hard_cap_bnd}); it cannot raise it."
        )

    budgets = cfg.budgets.model_copy(
        update={
            "monthly_hard_cap_bnd": hard_cap_bnd,
            "monthly_preferred_bnd": min(cfg.budgets.monthly_preferred_bnd, hard_cap_bnd),
            "emergency_reserve_bnd": min(cfg.budgets.emergency_reserve_bnd, hard_cap_bnd),
            "daily_target_bnd": min(cfg.budgets.daily_target_bnd, hard_cap_bnd),
        }
    )
    return cfg.model_copy(deep=True, update={"budgets": budgets})


@lru_cache(maxsize=1)
def load_schedule() -> ScheduleConfig:
    return ScheduleConfig.model_validate(_load_yaml("schedule.yaml"))


@lru_cache(maxsize=1)
def load_orchestration() -> OrchestrationConfig:
    raw = _load_yaml("orchestrator.yaml")
    section = raw.get("orchestrator")
    if not isinstance(section, dict):
        raise ConfigError("config/orchestrator.yaml must contain an 'orchestrator:' mapping")
    return OrchestrationConfig.model_validate(
        {
            "orchestrator": section,
            "messaging": raw.get("messaging") or {},
            "memory": raw.get("memory") or {},
        }
    )


@lru_cache(maxsize=1)
def load_orchestrator() -> OrchestratorSettings:
    """Backwards-compatible access to the engine settings only."""
    return load_orchestration().orchestrator
