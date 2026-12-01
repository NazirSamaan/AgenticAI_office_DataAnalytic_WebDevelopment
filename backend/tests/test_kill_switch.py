"""The paid-call kill switch must stop spending before any side effect."""

from __future__ import annotations

import httpx
import pytest

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig, ScheduleConfig
from app.errors import PaidCallsDisabled
from app.llm.client import LLMService


def build(db_path, models_cfg: ModelsConfig, budget_cfg: BudgetConfig, schedule_cfg: ScheduleConfig, handler):
    calls: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    budget = BudgetEngine(db_path, budget_cfg, utc_offset_hours=8.0)
    service = LLMService(
        api_key="FAKE_TEST_KEY_NOT_REAL",
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=budget,
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(recording),
        allow_paid_calls=False,
    )
    return service, budget, calls


def ledger_count(db_path) -> int:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0]


def reservations_count(db_path) -> int:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]


async def test_complete_is_refused_before_network_and_before_budget(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("network must not be reached when paid calls are disabled")

    service, budget, calls = build(
        db_path, models_cfg, budget_cfg, schedule_cfg, handler
    )
    with pytest.raises(PaidCallsDisabled) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )
    await service.aclose()

    assert calls == []
    assert ledger_count(db_path) == 0
    assert reservations_count(db_path) == 0
    assert budget.snapshot().reserved_bnd == 0
    assert "NEXUS_DISABLE_PAID_CALLS" in str(exc.value)
    assert "nothing was charged" in str(exc.value).lower()


async def test_stream_is_refused_before_yielding_anything(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("network must not be reached")

    service, _, calls = build(db_path, models_cfg, budget_cfg, schedule_cfg, handler)
    with pytest.raises(PaidCallsDisabled):
        async for _ in service.stream(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        ):
            pass
    await service.aclose()

    assert calls == []
    assert ledger_count(db_path) == 0
