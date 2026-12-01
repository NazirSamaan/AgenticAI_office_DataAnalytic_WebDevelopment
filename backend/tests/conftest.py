from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.budget.ledger import BudgetEngine  # noqa: E402
from app.config import (  # noqa: E402
    BudgetConfig,
    ModelsConfig,
    ScheduleConfig,
    load_budget,
    load_models,
    load_schedule,
)
from app.db.migrate import apply_migrations  # noqa: E402


@pytest.fixture
def models_cfg() -> ModelsConfig:
    return load_models()


@pytest.fixture
def budget_cfg() -> BudgetConfig:
    return load_budget()


@pytest.fixture
def schedule_cfg() -> ScheduleConfig:
    return load_schedule()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "nexus.db"
    apply_migrations(path)
    return path


@pytest.fixture
def engine(db_path: Path, budget_cfg: BudgetConfig) -> BudgetEngine:
    return BudgetEngine(db_path, budget_cfg, utc_offset_hours=8.0)
