"""Task scheduling: when may non-urgent work start?

Peak/off-peak is a *pricing* fact, not a guess: the windows and the "defer
non-urgent work" policy live in `config/schedule.yaml`, which was filled from
the DeepSeek pricing page recorded in `config/models.yaml`. Nothing here
invents a discount schedule.

Urgent Founder work runs now. Non-urgent work created during a peak window is
scheduled to start when the window ends, so it is billed at the off-peak rate.
Scheduling itself is pure arithmetic and makes **no** model call, so an idle
scheduler costs zero tokens.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from app.config import ScheduleConfig
from app.llm.pricing import is_peak


def _hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def _combine(day: datetime, moment: time) -> datetime:
    return datetime.combine(day.date(), moment, tzinfo=timezone.utc)


class Scheduler:
    def __init__(self, schedule: ScheduleConfig) -> None:
        self.schedule = schedule

    # ------------------------------------------------------------------ #
    # reads
    # ------------------------------------------------------------------ #
    def is_peak(self, now: datetime | None = None) -> bool:
        return is_peak(now or datetime.now(timezone.utc), self.schedule)

    def next_off_peak(self, now: datetime) -> datetime:
        """The next instant billed at the off-peak rate.

        If *now* is already off-peak, it is returned unchanged.
        """
        utc = now.astimezone(timezone.utc)
        if not is_peak(utc, self.schedule):
            return utc

        # Peak windows never cross midnight (validated by how they are written),
        # so the containing window's end is the next off-peak instant.
        for window in self.schedule.peak_utc_windows:
            start = _combine(utc, _hhmm(window.start))
            end = _combine(utc, _hhmm(window.end))
            if start <= utc < end:
                return end

        # Defensive fallback: walk forward in 15-minute steps (bounded one week).
        candidate = utc
        for _ in range(4 * 24 * 7):
            candidate = candidate + timedelta(minutes=15)
            if not is_peak(candidate, self.schedule):
                return candidate
        return utc

    def schedule_for(self, *, urgent: bool, now: datetime | None = None) -> datetime:
        """Earliest start instant for new work."""
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if urgent or not self.schedule.defer_non_urgent_to_off_peak:
            return instant
        return self.next_off_peak(instant)

    def describe(self, now: datetime | None = None) -> dict:
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return {
            "now_utc": instant.isoformat(timespec="seconds"),
            "now_local": instant.astimezone(self.schedule.local_tz).isoformat(timespec="seconds"),
            "timezone": self.schedule.timezone_local,
            "peak": is_peak(instant, self.schedule),
            "defer_non_urgent_to_off_peak": self.schedule.defer_non_urgent_to_off_peak,
            "next_off_peak_utc": self.next_off_peak(instant).isoformat(timespec="seconds"),
        }
