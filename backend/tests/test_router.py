from __future__ import annotations

import logging

import pytest

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig
from app.llm.router import ModelRouter
from app.llm.types import Usage


@pytest.fixture
def router(models_cfg: ModelsConfig, budget_cfg: BudgetConfig, engine: BudgetEngine) -> ModelRouter:
    return ModelRouter(models_cfg, budget_cfg, engine)


def test_routine_chat_uses_flash_with_thinking_off(router: ModelRouter) -> None:
    decision = router.route()
    assert decision.model == "deepseek-flash"
    assert decision.thinking is False
    assert decision.reasoning_effort is None
    assert "thinking off" in decision.reason


def test_standard_work_uses_low_effort(router: ModelRouter) -> None:
    decision = router.route(complexity="standard")
    assert decision.model == "deepseek-flash"
    assert decision.thinking is True
    assert decision.reasoning_effort == "low"


def test_hard_chat_stays_on_flash_at_high_effort(router: ModelRouter) -> None:
    decision = router.route(complexity="hard", task_kind="chat")
    assert decision.model == "deepseek-flash"
    assert decision.reasoning_effort == "high"
    assert "not in the Pro justification list" in decision.reason


def test_hard_architecture_task_uses_pro_with_reason(router: ModelRouter) -> None:
    decision = router.route(complexity="hard", task_kind="architecture_design")
    assert decision.model == "deepseek-v4-pro"
    assert "architecture_design" in decision.reason
    assert "budget allows" in decision.reason


def test_max_effort_requires_critical_work(router: ModelRouter) -> None:
    normal = router.route(complexity="hard", task_kind="hard_debugging")
    critical = router.route(complexity="hard", task_kind="hard_debugging", critical=True)
    assert normal.reasoning_effort == "high"
    assert critical.reasoning_effort == "max"
    assert "critical work approved" in critical.reason


def test_pro_is_refused_when_monthly_pro_cap_is_reached(
    router: ModelRouter, engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    reservation = engine.reserve(
        agent="atlas",
        model="deepseek-v4-pro",
        estimated_usd=5.0,
        critical=True,
    )
    engine.record_usage(
        reservation_id=reservation.id,
        agent="atlas",
        model="deepseek-v4-pro",
        usage=Usage(prompt_tokens=1000, completion_tokens=100, cache_miss_tokens=1000),
        cost_usd=5.0,
        peak=False,
        latency_ms=100,
    )
    decision = router.route(complexity="hard", task_kind="architecture_design")
    assert decision.model == "deepseek-flash"
    assert "cap reached" in decision.reason.lower()


def test_unknown_complexity_falls_back_to_routine(router: ModelRouter) -> None:
    decision = router.route(complexity="nonsense")
    assert decision.thinking is False
    assert decision.model == "deepseek-flash"


def test_every_decision_is_logged_with_reason(router: ModelRouter, caplog) -> None:
    with caplog.at_level(logging.INFO, logger="nexus.router"):
        router.route(complexity="hard", task_kind="architecture_design")
    messages = [record.getMessage() for record in caplog.records]
    assert any("route" in message and "reason=" in message for message in messages)
