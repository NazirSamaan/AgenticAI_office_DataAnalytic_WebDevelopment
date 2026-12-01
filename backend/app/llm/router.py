"""Model and reasoning-effort router.

Founder's rule, enforced in code:

  * routine chat  -> deepseek-flash, thinking OFF
  * standard work -> deepseek-flash, thinking ON, low effort
  * hard work     -> flash at high effort, or pro when the task kind justifies it
  * max effort    -> only for critical work that the router explicitly approves

Every decision carries a human-readable reason, which is logged and persisted
on the cost-ledger row, so no Pro call exists without a recorded justification.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig

logger = logging.getLogger("nexus.router")

ROUTINE = "routine"
STANDARD = "standard"
HARD = "hard"
COMPLEXITIES = (ROUTINE, STANDARD, HARD)


@dataclass(frozen=True)
class RoutingDecision:
    model: str
    thinking: bool
    reasoning_effort: str | None
    reason: str

    def as_dict(self) -> dict:
        return {
            "model": self.model,
            "thinking": self.thinking,
            "reasoning_effort": self.reasoning_effort,
            "reason": self.reason,
        }


class ModelRouter:
    def __init__(
        self,
        models_cfg: ModelsConfig,
        budget_cfg: BudgetConfig,
        budget: BudgetEngine | None = None,
    ) -> None:
        self.models = models_cfg
        self.budget_cfg = budget_cfg
        self.budget = budget

    def route(
        self,
        *,
        complexity: str = ROUTINE,
        task_kind: str = "chat",
        critical: bool = False,
    ) -> RoutingDecision:
        if complexity not in COMPLEXITIES:
            complexity = ROUTINE

        flash = self.models.defaults.model
        pro = self.models.defaults.advanced_model

        if complexity == ROUTINE:
            decision = RoutingDecision(
                model=flash,
                thinking=False,
                reasoning_effort=None,
                reason=f"routine {task_kind}: flash with thinking off (cheapest reliable path)",
            )
        elif complexity == STANDARD:
            decision = RoutingDecision(
                model=flash,
                thinking=True,
                reasoning_effort="low",
                reason=f"standard {task_kind}: flash with low effort",
            )
        else:
            allowed, why = self._pro_allowed(task_kind)
            effort = "max" if critical else "high"
            if critical:
                approval = "critical work approved by Founder/Atlas"
            else:
                approval = "not critical, effort capped at high"
            if allowed:
                decision = RoutingDecision(
                    model=pro,
                    thinking=True,
                    reasoning_effort=effort,
                    reason=f"hard {task_kind}: pro because {why}; effort {effort} ({approval})",
                )
            else:
                decision = RoutingDecision(
                    model=flash,
                    thinking=True,
                    reasoning_effort=effort,
                    reason=f"hard {task_kind}: flash because {why}; effort {effort} ({approval})",
                )

        logger.info(
            "route complexity=%s task_kind=%s critical=%s model=%s thinking=%s effort=%s reason=%s",
            complexity,
            task_kind,
            critical,
            decision.model,
            decision.thinking,
            decision.reasoning_effort,
            decision.reason,
        )
        return decision

    def _pro_allowed(self, task_kind: str) -> tuple[bool, str]:
        reasons = self.budget_cfg.routing.pro_reasons
        if task_kind not in reasons:
            return False, f"'{task_kind}' is not in the Pro justification list"
        if self.budget is None:
            return False, "no budget engine to prove the spend is affordable"

        snapshot = self.budget.snapshot()
        cap = self.budget_cfg.routing.pro_monthly_cap_bnd
        if cap > 0 and snapshot.pro_spend_bnd >= cap:
            return False, f"Pro monthly cap reached ({snapshot.pro_spend_bnd:.4f}/{cap:.2f} BND)"
        if snapshot.remaining_preferred_bnd <= 0:
            return False, "preferred monthly budget exhausted"

        return (
            True,
            f"'{task_kind}' qualifies and budget allows "
            f"(Pro {snapshot.pro_spend_bnd:.4f}/{cap:.2f} BND used)",
        )
