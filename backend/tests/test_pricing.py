from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.config import ScheduleConfig
from app.llm.pricing import compute_cost_usd, is_peak, worst_case_cost_usd


def at(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


def test_peak_window_boundaries(schedule_cfg: ScheduleConfig) -> None:
    assert is_peak(at(2026, 12, 1, 1, 0), schedule_cfg)      # Tue 01:00 UTC start
    assert is_peak(at(2026, 12, 1, 3, 59), schedule_cfg)
    assert not is_peak(at(2026, 12, 1, 4, 0), schedule_cfg)   # end is exclusive
    assert not is_peak(at(2026, 12, 1, 5, 0), schedule_cfg)   # gap
    assert is_peak(at(2026, 12, 1, 6, 0), schedule_cfg)      # second window
    assert is_peak(at(2026, 12, 1, 9, 59), schedule_cfg)
    assert not is_peak(at(2026, 12, 1, 10, 0), schedule_cfg)


def test_weekends_are_off_peak(schedule_cfg: ScheduleConfig) -> None:
    assert not is_peak(at(2026, 12, 5, 3, 0), schedule_cfg)   # Saturday
    assert not is_peak(at(2026, 12, 6, 6, 0), schedule_cfg)   # Sunday


def test_brunei_local_peak_maps_to_utc(schedule_cfg: ScheduleConfig) -> None:
    # 09:30 Brunei (UTC+8) == 01:30 UTC -> peak
    assert is_peak(at(2026, 12, 1, 1, 30), schedule_cfg)
    # 13:00 Brunei == 05:00 UTC -> off-peak
    assert not is_peak(at(2026, 12, 1, 5, 0), schedule_cfg)


def test_configured_holiday_is_off_peak(models_cfg) -> None:
    cfg = ScheduleConfig(
        utc_offset_hours=8,
        peak_utc_windows=[{"start": "01:00", "end": "04:00"}],
        peak_days_utc=[0, 1, 2, 3, 4],
        cn_public_holidays=["2026-12-01"],
    )
    assert not is_peak(at(2026, 12, 1, 2, 0), cfg)


def test_compute_cost_uses_cache_split_and_peak(models_cfg) -> None:
    spec = models_cfg.spec("deepseek-flash")
    off_peak = compute_cost_usd(
        cache_hit_tokens=1_000_000,
        cache_miss_tokens=1_000_000,
        completion_tokens=1_000_000,
        spec=spec,
        peak=False,
    )
    # 0.003 + 0.15 + 0.60
    assert off_peak == pytest.approx(0.753, rel=1e-9)

    peak = compute_cost_usd(
        cache_hit_tokens=1_000_000,
        cache_miss_tokens=1_000_000,
        completion_tokens=1_000_000,
        spec=spec,
        peak=True,
    )
    # 0.006 + 0.30 + 1.20
    assert peak == pytest.approx(1.506, rel=1e-9)
    assert peak == pytest.approx(off_peak * 2, rel=1e-9)


def test_worst_case_prices_all_input_as_cache_miss(models_cfg) -> None:
    spec = models_cfg.spec("deepseek-v4-pro")
    worst = worst_case_cost_usd(
        estimated_input_tokens=10_000,
        max_output_tokens=1_000,
        spec=spec,
        peak=False,
    )
    # 10k * 0.66 + 1k * 1.98, per 1M
    assert worst == pytest.approx((10_000 * 0.66 + 1_000 * 1.98) / 1_000_000, rel=1e-9)


def test_small_request_cost_is_fraction_of_a_cent(models_cfg) -> None:
    spec = models_cfg.spec("deepseek-flash")
    cost = compute_cost_usd(
        cache_hit_tokens=0,
        cache_miss_tokens=300,
        completion_tokens=150,
        spec=spec,
        peak=False,
    )
    assert 0 < cost < 0.001
