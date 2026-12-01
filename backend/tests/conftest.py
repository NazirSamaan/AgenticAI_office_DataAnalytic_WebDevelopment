from __future__ import annotations

import pathlib
import sys
from pathlib import Path

import pytest

# --------------------------------------------------------------------------- #
# Windows file-sandbox workaround: pytest temp directories must be listable.
# --------------------------------------------------------------------------- #
# pytest creates every temporary directory with mode=0o700
# (_pytest/tmpdir.py: basetemp and each per-test dir; _pytest/pathlib.py:
# numbered dirs). On Windows that mode is normally ignored, but a file sandbox
# that emulates POSIX permissions turns it into an ACL the creating process
# cannot read back — so the first tmp_path fixture fails with "Access is
# denied", long before any test runs. `--basetemp=.pytest_tmp` alone does not
# help: pytest recreates that directory with mode 0o700 too.
#
# Relax exactly that one mode (0o700 -> 0o750, owner/group only) while the suite runs. App code
# never calls mkdir() with an explicit 0o700, so this is a test-runner shim,
# not a change in application behaviour.
_original_mkdir = pathlib.Path.mkdir


def _mkdir_owner_rx(self: pathlib.Path, mode: int = 0o777, *args, **kwargs):
    if mode == 0o700:
        mode = 0o750
    return _original_mkdir(self, mode, *args, **kwargs)


if not getattr(pathlib.Path.mkdir, "_nexus_sandbox_shim", False):
    _mkdir_owner_rx._nexus_sandbox_shim = True  # type: ignore[attr-defined]
    pathlib.Path.mkdir = _mkdir_owner_rx  # type: ignore[method-assign]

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
