from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone

import pytest

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig
from app.db.connection import connect
from app.errors import BudgetExceededError
from app.llm.types import Usage

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)  # Tue 12:00 UTC -> off-peak


def usd_for(bnd: float, cfg: BudgetConfig) -> float:
    return cfg.bnd_to_usd(bnd)


def active_reservations(db_path) -> int:
    with closing(connect(db_path)) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM reservations WHERE status='active'").fetchone()[0])


def test_reserve_places_hold_without_spending(engine: BudgetEngine, budget_cfg: BudgetConfig) -> None:
    engine.reserve(
        agent="atlas",
        model="deepseek-flash",
        estimated_usd=usd_for(0.10, budget_cfg),
        now=NOW,
    )
    snap = engine.snapshot(NOW)
    assert snap.reserved_bnd == pytest.approx(0.10, rel=1e-6)
    assert snap.month_spend_bnd == 0.0


def test_settlement_books_real_cost_and_frees_hold(
    engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    reservation = engine.reserve(
        agent="atlas", model="deepseek-flash", estimated_usd=usd_for(0.10, budget_cfg), now=NOW
    )
    cost_bnd = engine.record_usage(
        reservation_id=reservation.id,
        agent="atlas",
        model="deepseek-flash",
        usage=Usage(prompt_tokens=500, completion_tokens=100, cache_miss_tokens=500),
        cost_usd=0.0002,
        peak=False,
        latency_ms=42,
        now=NOW,
    )
    snap = engine.snapshot(NOW)
    assert snap.reserved_bnd == 0.0
    assert snap.month_spend_bnd == pytest.approx(budget_cfg.usd_to_bnd(0.0002), rel=1e-9)
    assert snap.day_spend_bnd == pytest.approx(cost_bnd)
    assert active_reservations(engine.db_path) == 0


def test_release_frees_hold(engine: BudgetEngine, budget_cfg: BudgetConfig) -> None:
    reservation = engine.reserve(
        agent="atlas", model="deepseek-flash", estimated_usd=usd_for(1.0, budget_cfg), now=NOW
    )
    assert engine.snapshot(NOW).reserved_bnd == pytest.approx(1.0, rel=1e-6)
    engine.release(reservation.id)
    assert engine.snapshot(NOW).reserved_bnd == 0.0
    assert active_reservations(engine.db_path) == 0


def test_hard_cap_refuses_even_critical_work(
    engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    with pytest.raises(BudgetExceededError) as exc:
        engine.reserve(
            agent="atlas",
            model="deepseek-flash",
            estimated_usd=usd_for(15.50, budget_cfg),
            critical=True,
            now=NOW,
        )
    assert exc.value.reason == "hard_cap"
    assert active_reservations(engine.db_path) == 0


def test_preferred_budget_blocks_normal_work_but_allows_critical(
    engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    with pytest.raises(BudgetExceededError) as exc:
        engine.reserve(
            agent="atlas",
            model="deepseek-flash",
            estimated_usd=usd_for(12.50, budget_cfg),
            now=NOW,
        )
    assert exc.value.reason == "preferred_budget"

    reservation = engine.reserve(
        agent="atlas",
        model="deepseek-flash",
        estimated_usd=usd_for(12.50, budget_cfg),
        critical=True,
        now=NOW,
    )
    assert reservation.estimated_bnd == pytest.approx(12.50, rel=1e-6)


def test_daily_target_defers_low_priority_only(
    engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    with pytest.raises(BudgetExceededError) as exc:
        engine.reserve(
            agent="atlas",
            model="deepseek-flash",
            estimated_usd=usd_for(0.45, budget_cfg),
            priority="low",
            now=NOW,
        )
    assert exc.value.reason == "daily_target"
    assert exc.value.defer is True

    # Normal priority work still runs below the monthly budget.
    engine.reserve(
        agent="atlas",
        model="deepseek-flash",
        estimated_usd=usd_for(0.45, budget_cfg),
        priority="normal",
        now=NOW,
    )


def test_pro_cap_limits_advanced_model(engine: BudgetEngine, budget_cfg: BudgetConfig) -> None:
    with pytest.raises(BudgetExceededError) as exc:
        engine.reserve(
            agent="atlas",
            model="deepseek-v4-pro",
            estimated_usd=usd_for(4.50, budget_cfg),
            now=NOW,
        )
    assert exc.value.reason == "pro_cap"


def test_two_holds_cannot_overshoot_hard_cap(
    engine: BudgetEngine, budget_cfg: BudgetConfig
) -> None:
    engine.reserve(
        agent="atlas",
        model="deepseek-flash",
        estimated_usd=usd_for(14.0, budget_cfg),
        critical=True,
        now=NOW,
    )
    with pytest.raises(BudgetExceededError) as exc:
        engine.reserve(
            agent="atlas",
            model="deepseek-flash",
            estimated_usd=usd_for(2.0, budget_cfg),
            critical=True,
            now=NOW,
        )
    assert exc.value.reason == "hard_cap"


def test_daily_totals_group_by_day(engine: BudgetEngine, budget_cfg: BudgetConfig) -> None:
    for _ in range(2):
        reservation = engine.reserve(
            agent="atlas", model="deepseek-flash", estimated_usd=usd_for(0.01, budget_cfg), now=NOW
        )
        engine.record_usage(
            reservation_id=reservation.id,
            agent="atlas",
            model="deepseek-flash",
            usage=Usage(prompt_tokens=100, completion_tokens=10, cache_miss_tokens=100),
            cost_usd=0.00001,
            peak=False,
            latency_ms=5,
            now=NOW,
        )
    rows = engine.daily_totals(month="2026-12")
    assert len(rows) == 1
    assert rows[0]["requests"] == 2
    assert rows[0]["cost_bnd"] == pytest.approx(budget_cfg.usd_to_bnd(0.00002), rel=1e-5)
