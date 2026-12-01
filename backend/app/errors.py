"""Typed error hierarchy and secret redaction.

Every failure the backend can produce has a named type, so callers can decide
(retry / defer / escalate) without string matching.
"""

from __future__ import annotations

import re


class NexusError(Exception):
    """Base class for all application errors."""


# --------------------------------------------------------------------------- #
# Configuration / startup
# --------------------------------------------------------------------------- #
class ConfigError(NexusError):
    """A config file is missing or invalid."""


class MissingApiKeyError(NexusError):
    """DEEPSEEK_API_KEY is not configured. The message never contains the key."""


class ConversationNotFound(NexusError):
    """No such conversation id for this agent."""


class PaidCallsDisabled(NexusError):
    """Paid calls are switched off by the operator (NEXUS_DISABLE_PAID_CALLS=1).

    Raised *before* any reservation or HTTP request, so nothing is charged.
    """


class EmergencyStopActive(NexusError):
    """The global emergency stop is engaged; every paid call is refused."""

    def __init__(self, reason: str | None = None) -> None:
        detail = f" Reason on record: {reason}" if reason else ""
        super().__init__(
            "The global emergency stop is engaged; no paid request was sent "
            f"and nothing was charged.{detail}"
        )
        self.reason = reason


class AgentPaused(NexusError):
    """A single agent is paused by the operator."""

    def __init__(self, agent: str, reason: str | None = None) -> None:
        detail = f" Reason on record: {reason}" if reason else ""
        super().__init__(
            f"Agent '{agent}' is paused; no paid request was sent and nothing "
            f"was charged.{detail}"
        )
        self.agent = agent
        self.reason = reason


# --------------------------------------------------------------------------- #
# LLM transport
# --------------------------------------------------------------------------- #
class LLMError(NexusError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AuthError(LLMError):
    """401/403. Never retried."""


class BadRequestError(LLMError):
    """400/404/422 — our payload is wrong. Never retried."""


class RateLimitError(LLMError):
    """429. Retried with backoff."""


class UpstreamError(LLMError):
    """5xx. Retried with backoff, trips the circuit breaker."""


class LLMTimeoutError(LLMError):
    """Read/connect timeout. Retried with backoff."""


class CircuitOpenError(LLMError):
    """Circuit breaker is open: we stop hammering a failing upstream."""


class SchemaValidationError(LLMError):
    """Structured output failed validation even after the repair attempt."""


class MaxStepsExceeded(LLMError):
    """The tool-call loop hit its hard step limit."""


# --------------------------------------------------------------------------- #
# Orchestration / task queue
# --------------------------------------------------------------------------- #
class TaskNotFound(NexusError):
    """No task with that id."""


class TaskValidationError(NexusError):
    """A task was described in a way the engine cannot accept (bad dependency,
    unknown priority, attempts above the cap)."""


class TaskStateError(NexusError):
    """The requested transition is not legal for the task's current status."""


class OrchestratorBusy(NexusError):
    """A scheduler run is already draining the queue in this process."""


class NoRunnerAvailable(NexusError):
    """No agent executor is configured, so nothing can be dispatched."""


class ProjectNotFound(NexusError):
    """No such project; shared memory is never read across projects."""


class MessagingError(NexusError):
    """A message was refused: unknown agent, wrong project, hop limit, token
    budget, or a circular delegation."""


class PlanValidationError(NexusError):
    """Atlas produced a plan the engine will not execute (unknown agent,
    dependency cycle, too many tasks, or a cost above the allowed budget)."""


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #
class BudgetExceededError(NexusError):
    """A paid request was refused *before* being sent.

    reason: hard_cap | preferred_budget | daily_target | pro_cap
    defer:  True when the work should be rescheduled (daily target, off-peak).
    """

    def __init__(self, reason: str, message: str, *, defer: bool = False) -> None:
        super().__init__(message)
        self.reason = reason
        self.defer = defer


# --------------------------------------------------------------------------- #
# Secrets
# --------------------------------------------------------------------------- #
_REDACTED = "***REDACTED***"


def redact_secrets(text: str, secrets: list[str] | tuple[str, ...]) -> str:
    """Replace any known secret value in *text*. Use before logging."""
    if not text:
        return text
    out = text
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, _REDACTED)
    # Catch obvious bearer tokens / DeepSeek keys even if not in the secret list.
    out = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1" + _REDACTED, out)
    out = re.sub(r"\bsk-[A-Za-z0-9]{8,}\b", _REDACTED, out)
    return out
