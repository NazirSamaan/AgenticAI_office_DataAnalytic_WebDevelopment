"""Budget engine: atomic reservation, real-cost settlement, refusal rules.

The money rules live here, in code — never in a prompt:

  * every paid request reserves its worst-case cost first
  * the check and the reservation happen in one BEGIN IMMEDIATE transaction,
    so two workers can never both spend the last cent
  * preferred budget exceeded -> only critical work may continue
  * hard cap exceeded -> nothing new starts
  * daily target exceeded -> low-priority work is deferred to tomorrow
"""

from __future__ import annotations

import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.config import BudgetConfig
from app.db.connection import connect, write_tx
from app.errors import BudgetExceededError
from app.llm.types import Usage


@dataclass(frozen=True)
class Reservation:
    id: str
    estimated_usd: float
    estimated_bnd: float
    month: str
    day: str


@dataclass(frozen=True)
class BudgetSnapshot:
    month: str
    day: str
    month_spend_bnd: float
    day_spend_bnd: float
    reserved_bnd: float
    pro_spend_bnd: float
    preferred_bnd: float
    hard_cap_bnd: float
    daily_target_bnd: float

    @property
    def remaining_preferred_bnd(self) -> float:
        return round(self.preferred_bnd - self.month_spend_bnd - self.reserved_bnd, 6)

    @property
    def remaining_hard_cap_bnd(self) -> float:
        return round(self.hard_cap_bnd - self.month_spend_bnd - self.reserved_bnd, 6)

    def as_dict(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "day": self.day,
            "month_spend_bnd": round(self.month_spend_bnd, 6),
            "day_spend_bnd": round(self.day_spend_bnd, 6),
            "reserved_bnd": round(self.reserved_bnd, 6),
            "pro_spend_bnd": round(self.pro_spend_bnd, 6),
            "preferred_bnd": self.preferred_bnd,
            "hard_cap_bnd": self.hard_cap_bnd,
            "daily_target_bnd": self.daily_target_bnd,
            "remaining_preferred_bnd": self.remaining_preferred_bnd,
            "remaining_hard_cap_bnd": self.remaining_hard_cap_bnd,
        }


class BudgetEngine:
    def __init__(self, db_path: Path | str, cfg: BudgetConfig, utc_offset_hours: float = 8.0) -> None:
        self.db_path = Path(db_path)
        self.cfg = cfg
        self._tz = timezone(timedelta(hours=utc_offset_hours))

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _connect(self):
        return connect(self.db_path)

    def _local(self, now: datetime | None) -> datetime:
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(self._tz)

    @staticmethod
    def _totals(conn, month: str, day: str, pro_model: str) -> tuple[float, float, float, float]:
        def scalar(sql: str, params: tuple) -> float:  # type: ignore[no-untyped-def]
            row = conn.execute(sql, params).fetchone()
            return float(row[0] or 0.0)

        month_spend = scalar("SELECT SUM(cost_bnd) FROM cost_ledger WHERE month = ?", (month,))
        day_spend = scalar(
            "SELECT SUM(cost_bnd) FROM cost_ledger WHERE month = ? AND day = ?", (month, day)
        )
        reserved = scalar(
            "SELECT SUM(estimated_bnd) FROM reservations WHERE month = ? AND status = 'active'",
            (month,),
        )
        pro_spend = scalar(
            "SELECT SUM(cost_bnd) FROM cost_ledger WHERE month = ? AND model = ?",
            (month, pro_model),
        )
        return month_spend, day_spend, reserved, pro_spend

    # ------------------------------------------------------------------ #
    # reserve / settle / release
    # ------------------------------------------------------------------ #
    def reserve(
        self,
        *,
        agent: str,
        model: str,
        estimated_usd: float,
        task_id: str | None = None,
        priority: str = "normal",
        critical: bool = False,
        now: datetime | None = None,
    ) -> Reservation:
        """Atomically check the budget and place a hold. Raises before any spend."""
        local = self._local(now)
        month = local.strftime("%Y-%m")
        day = local.date().isoformat()
        est_bnd = round(self.cfg.usd_to_bnd(estimated_usd), 10)
        budgets = self.cfg.budgets

        with closing(self._connect()) as conn, write_tx(conn):
            month_spend, day_spend, reserved, pro_spend = self._totals(
                conn, month, day, self.cfg.routing.advanced_model
            )
            projected = month_spend + reserved + est_bnd

            if projected > budgets.monthly_hard_cap_bnd:
                raise BudgetExceededError(
                    "hard_cap",
                    f"Hard monthly cap reached: {projected:.4f} of "
                    f"{budgets.monthly_hard_cap_bnd:.2f} {self.cfg.currency}. "
                    "All new paid work is paused.",
                )

            if projected > budgets.monthly_preferred_bnd and not critical:
                raise BudgetExceededError(
                    "preferred_budget",
                    f"Preferred monthly budget reached: {projected:.4f} of "
                    f"{budgets.monthly_preferred_bnd:.2f} {self.cfg.currency}. "
                    "Only critical, Founder-approved work may continue.",
                )

            if (
                priority == "low"
                and not critical
                and day_spend + est_bnd > budgets.daily_target_bnd
            ):
                raise BudgetExceededError(
                    "daily_target",
                    f"Daily target reached: {day_spend:.4f} of "
                    f"{budgets.daily_target_bnd:.2f} {self.cfg.currency}. "
                    "Low-priority work is deferred to the next day.",
                    defer=True,
                )

            if (
                model == self.cfg.routing.advanced_model
                and not critical
                and self.cfg.routing.pro_monthly_cap_bnd > 0
                and pro_spend + est_bnd > self.cfg.routing.pro_monthly_cap_bnd
            ):
                raise BudgetExceededError(
                    "pro_cap",
                    f"Advanced-model cap reached: {pro_spend:.4f} of "
                    f"{self.cfg.routing.pro_monthly_cap_bnd:.2f} {self.cfg.currency} this month.",
                )

            reservation = Reservation(
                id=str(uuid.uuid4()),
                estimated_usd=estimated_usd,
                estimated_bnd=est_bnd,
                month=month,
                day=day,
            )
            conn.execute(
                "INSERT INTO reservations"
                " (id, created_at, month, day, agent, task_id, model,"
                "  estimated_usd, estimated_bnd, status, settled_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL)",
                (
                    reservation.id,
                    local.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    month,
                    day,
                    agent,
                    task_id,
                    model,
                    estimated_usd,
                    est_bnd,
                ),
            )
        return reservation

    def record_usage(
        self,
        *,
        reservation_id: str,
        agent: str,
        model: str,
        usage: Usage,
        cost_usd: float,
        peak: bool,
        latency_ms: int,
        task_id: str | None = None,
        status: str = "ok",
        routing_reason: str | None = None,
        now: datetime | None = None,
    ) -> float:
        """Write the real cost and settle the hold. Returns cost in BND."""
        local = self._local(now)
        month = local.strftime("%Y-%m")
        day = local.date().isoformat()
        cost_bnd = round(self.cfg.usd_to_bnd(cost_usd), 10)
        with closing(self._connect()) as conn, write_tx(conn):
            conn.execute(
                "INSERT INTO cost_ledger"
                " (created_at, month, day, agent, task_id, model, peak,"
                "  prompt_tokens, completion_tokens, cache_hit_tokens,"
                "  cache_miss_tokens, reasoning_tokens, cost_usd, cost_bnd,"
                "  latency_ms, status, routing_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    local.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    month,
                    day,
                    agent,
                    task_id,
                    model,
                    1 if peak else 0,
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    usage.cache_hit_tokens,
                    usage.cache_miss_tokens,
                    usage.reasoning_tokens,
                    cost_usd,
                    cost_bnd,
                    latency_ms,
                    status,
                    routing_reason,
                ),
            )
            conn.execute(
                "UPDATE reservations SET status = 'settled', settled_at = ?"
                " WHERE id = ? AND status = 'active'",
                (local.astimezone(timezone.utc).isoformat(timespec="seconds"), reservation_id),
            )
        return cost_bnd

    def release(self, reservation_id: str) -> None:
        """Free a hold after a failed request. Never touches the ledger."""
        with closing(self._connect()) as conn, write_tx(conn):
            conn.execute(
                "UPDATE reservations SET status = 'released', settled_at = ?"
                " WHERE id = ? AND status = 'active'",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), reservation_id),
            )

    def recover_open_reservations(self) -> list[dict[str, Any]]:
        """Settle holds left active by a previous process.

        A crash between reserving and settling leaves an active hold that would
        block budget forever, and no recorded cost. Recovery settles it at the
        *estimated* cost and marks the ledger row `recovered_estimate`. That is
        deliberately conservative: the budget may over-count a failed request,
        but it can never quietly under-count one.
        """
        recovered: list[dict[str, Any]] = []
        moment = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, write_tx(conn):
            rows = conn.execute(
                "SELECT id, created_at, month, day, agent, task_id, model,"
                " estimated_usd, estimated_bnd FROM reservations"
                " WHERE status = 'active'"
            ).fetchall()
            for row in rows:
                conn.execute(
                    "INSERT INTO cost_ledger"
                    " (created_at, month, day, agent, task_id, model, peak,"
                    "  prompt_tokens, completion_tokens, cache_hit_tokens,"
                    "  cache_miss_tokens, reasoning_tokens, cost_usd, cost_bnd,"
                    "  latency_ms, status, routing_reason)"
                    " VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, ?, ?, 0,"
                    " 'recovered_estimate', ?)",
                    (
                        moment,
                        row["month"],
                        row["day"],
                        row["agent"],
                        row["task_id"],
                        row["model"],
                        row["estimated_usd"],
                        row["estimated_bnd"],
                        "reservation left open by a previous process; settled at "
                        "the worst-case estimate",
                    ),
                )
                conn.execute(
                    "UPDATE reservations SET status = 'settled', settled_at = ?"
                    " WHERE id = ? AND status = 'active'",
                    (moment, row["id"]),
                )
                recovered.append(dict(row))
        return recovered

    # ------------------------------------------------------------------ #
    # reporting
    # ------------------------------------------------------------------ #
    def snapshot(self, now: datetime | None = None) -> BudgetSnapshot:
        local = self._local(now)
        month = local.strftime("%Y-%m")
        day = local.date().isoformat()
        with closing(self._connect()) as conn:
            month_spend, day_spend, reserved, pro_spend = self._totals(
                conn, month, day, self.cfg.routing.advanced_model
            )
        return BudgetSnapshot(
            month=month,
            day=day,
            month_spend_bnd=month_spend,
            day_spend_bnd=day_spend,
            reserved_bnd=reserved,
            pro_spend_bnd=pro_spend,
            preferred_bnd=self.cfg.budgets.monthly_preferred_bnd,
            hard_cap_bnd=self.cfg.budgets.monthly_hard_cap_bnd,
            daily_target_bnd=self.cfg.budgets.daily_target_bnd,
        )

    def recent_requests(self, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT created_at, agent, task_id, model, peak, prompt_tokens,"
                " completion_tokens, cache_hit_tokens, cache_miss_tokens,"
                " reasoning_tokens, cost_usd, cost_bnd, latency_ms, status,"
                " routing_reason"
                " FROM cost_ledger ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def daily_totals(self, month: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if month:
                rows = conn.execute(
                    "SELECT day, SUM(cost_bnd) AS cost_bnd, COUNT(*) AS requests"
                    " FROM cost_ledger WHERE month = ? GROUP BY day ORDER BY day",
                    (month,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT month, SUM(cost_bnd) AS cost_bnd, COUNT(*) AS requests"
                    " FROM cost_ledger GROUP BY month ORDER BY month"
                ).fetchall()
        return [dict(row) for row in rows]
