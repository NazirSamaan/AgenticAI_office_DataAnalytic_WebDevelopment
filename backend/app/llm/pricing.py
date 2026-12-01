"""Peak/off-peak detection and cost math. All prices come from config."""

from __future__ import annotations

from datetime import datetime, time, timezone

from app.config import ModelSpec, ScheduleConfig

_USD_PER_UNIT = 1_000_000.0


def _hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def is_peak(when: datetime, schedule: ScheduleConfig) -> bool:
    """True when DeepSeek bills peak rates at *when* (a UTC instant)."""
    utc = when.astimezone(timezone.utc)
    if utc.weekday() not in schedule.peak_days_utc:
        return False
    if utc.date().isoformat() in set(schedule.cn_public_holidays):
        return False
    moment = utc.time().replace(tzinfo=None)
    for window in schedule.peak_utc_windows:
        if _hhmm(window.start) <= moment < _hhmm(window.end):
            return True
    return False


def compute_cost_usd(
    *,
    cache_hit_tokens: int,
    cache_miss_tokens: int,
    completion_tokens: int,
    spec: ModelSpec,
    peak: bool,
) -> float:
    """Exact cost for one request from real usage and configured prices."""
    prices = spec.pricing_per_1m_tokens_usd.prices(peak)
    total = (
        cache_hit_tokens * prices.cache_hit
        + cache_miss_tokens * prices.cache_miss
        + completion_tokens * prices.output
    )
    return round(total / _USD_PER_UNIT, 8)


def worst_case_cost_usd(
    *,
    estimated_input_tokens: int,
    max_output_tokens: int,
    spec: ModelSpec,
    peak: bool,
) -> float:
    """Upper bound used to reserve budget *before* the request is sent.

    Cached input is never more expensive than a cache miss, so pricing all
    input at the miss rate is a safe upper bound.
    """
    prices = spec.pricing_per_1m_tokens_usd.prices(peak)
    total = estimated_input_tokens * prices.cache_miss + max_output_tokens * prices.output
    return round(total / _USD_PER_UNIT, 8)
