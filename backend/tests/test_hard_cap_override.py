"""Per-run hard-cap override: it must tighten, be enforced, and never raise."""

from __future__ import annotations

import httpx
import pytest

from app.budget.ledger import BudgetEngine
from app.config import load_budget
from app.errors import BudgetExceededError, ConfigError
from app.llm.client import LLMService


def test_no_override_returns_the_configured_cap() -> None:
    assert load_budget().budgets.monthly_hard_cap_bnd == 15.0


def test_override_lowers_the_cap_and_the_related_limits() -> None:
    cfg = load_budget(0.02)
    assert cfg.budgets.monthly_hard_cap_bnd == 0.02
    assert cfg.budgets.monthly_preferred_bnd == 0.02
    assert cfg.budgets.daily_target_bnd == 0.02
    # The 3 BND emergency reserve is meaningless under a 2 cent cap, so it is
    # clamped and the floor cannot go negative.
    assert cfg.budgets.emergency_reserve_bnd <= 0.02
    assert cfg.reserve_floor_bnd >= 0


def test_override_cannot_raise_the_cap() -> None:
    with pytest.raises(ConfigError) as exc:
        load_budget(50.0)
    assert "may only tighten" in str(exc.value)


def test_override_rejects_non_positive_values() -> None:
    for bad in (0, -1.0):
        with pytest.raises(ConfigError):
            load_budget(bad)


def test_override_does_not_mutate_the_cached_config() -> None:
    tightened = load_budget(0.02)
    assert tightened.budgets.monthly_hard_cap_bnd == 0.02
    # A later caller without the override still sees the real budget.
    assert load_budget().budgets.monthly_hard_cap_bnd == 15.0


async def test_engine_refuses_a_call_that_breaks_the_tightened_cap(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    tightened = load_budget(0.02)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls.append(request)
        return httpx.Response(200, json={})

    engine = BudgetEngine(db_path, tightened, utc_offset_hours=8.0)
    service = LLMService(
        api_key="FAKE_TEST_KEY_NOT_REAL",
        models_cfg=models_cfg,
        budget_cfg=tightened,
        budget=engine,
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(handler),
    )

    # Reserve the whole test cap, then ask for more.
    engine.reserve(agent="atlas", model="deepseek-flash", estimated_usd=0.015, critical=True)

    with pytest.raises(BudgetExceededError) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=900
        )
    await service.aclose()

    assert exc.value.reason == "hard_cap"
    assert calls == []
    assert engine.snapshot().hard_cap_bnd == 0.02
