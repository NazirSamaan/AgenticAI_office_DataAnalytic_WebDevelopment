"""The one reusable DeepSeek client.

Design points that matter:

* async httpx client, per-request timeout
* retries with exponential backoff **and jitter** only on 429 / 5xx / timeouts;
  4xx auth and validation errors fail immediately
* circuit breaker after repeated upstream failures
* every paid call reserves worst-case budget first and settles with real usage
* structured JSON output validated against a schema, with exactly one repair attempt
* tool-call loop with a hard step limit, echoing reasoning_content back when
  `tools` is present (the API rejects the history with a 400 otherwise)
* SSE streaming for the chat UI
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

import httpx
from jsonschema import ValidationError as JsonSchemaValidationError
from jsonschema import validate as jsonschema_validate

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig, ScheduleConfig
from app.errors import (
    AuthError,
    BadRequestError,
    BudgetExceededError,
    CircuitOpenError,
    LLMError,
    LLMTimeoutError,
    MaxStepsExceeded,
    PaidCallsDisabled,
    RateLimitError,
    SchemaValidationError,
    UpstreamError,
    redact_secrets,
)
from app.llm.pricing import compute_cost_usd, is_peak, worst_case_cost_usd
from app.llm.tokens import estimate_messages, estimate_tokens, estimate_tools
from app.llm.types import LLMResponse, StreamEvent, Usage

if TYPE_CHECKING:  # avoids an import cycle: control imports errors, not the client
    from app.control import ControlPlane

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504, 529})
REASONING_EFFORTS = frozenset({"low", "high", "max"})


class CircuitBreaker:
    def __init__(
        self,
        threshold: int,
        cooldown_seconds: float,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.threshold = threshold
        self.cooldown = cooldown_seconds
        self._clock = clock or time.monotonic
        self._failures = 0
        self._open_until = 0.0

    def is_open(self) -> bool:
        if self._open_until == 0.0:
            return False
        if self._clock() >= self._open_until:
            # Cooldown elapsed: allow one probe request through.
            self._open_until = 0.0
            self._failures = 0
            return False
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._open_until = self._clock() + self.cooldown


class LLMService:
    def __init__(
        self,
        *,
        api_key: str,
        models_cfg: ModelsConfig,
        budget_cfg: BudgetConfig,
        budget: BudgetEngine,
        schedule_cfg: ScheduleConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        allow_paid_calls: bool = True,
        controls: "ControlPlane | None" = None,
        spend_guard: Callable[[], float] | None = None,
    ) -> None:
        self._api_key = api_key
        self.allow_paid_calls = allow_paid_calls
        self.controls = controls
        # Returns the BND still available under the cumulative testing cap, or
        # None when the guard is inactive. Checked before every reservation.
        self.spend_guard = spend_guard
        self.models = models_cfg
        self.budget_cfg = budget_cfg
        self.budget = budget
        self.schedule = schedule_cfg
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep or asyncio.sleep
        self._rng = rng or random.Random()
        self._client = httpx.AsyncClient(
            base_url=models_cfg.api.base_url.rstrip("/"),
            transport=transport,
            timeout=httpx.Timeout(models_cfg.defaults.timeout_seconds),
        )
        self._sem = asyncio.Semaphore(budget_cfg.limits.max_concurrent_paid_requests)
        breaker = models_cfg.defaults.circuit_breaker
        self._breaker = CircuitBreaker(breaker.failure_threshold, breaker.cooldown_seconds)

    # ------------------------------------------------------------------ #
    # pre-flight
    # ------------------------------------------------------------------ #
    def check_can_pay(self, agent: str) -> None:
        """Raise the same refusal `_reserve` would, without reserving budget.

        Lets a caller fail before it persists a turn that can never be
        answered, while `_reserve` keeps the check as defence in depth.
        """
        if not self.allow_paid_calls:
            raise PaidCallsDisabled(
                "Paid DeepSeek calls are disabled (NEXUS_DISABLE_PAID_CALLS=1). "
                "No request was sent and nothing was charged."
            )
        if self.controls is not None:
            self.controls.guard(agent)

    # ------------------------------------------------------------------ #
    # public API
    # ------------------------------------------------------------------ #
    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(
        self,
        *,
        agent: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        task_id: str | None = None,
        model: str | None = None,
        thinking: bool | None = None,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        priority: str = "normal",
        critical: bool = False,
        routing_reason: str | None = None,
        timeout: float | None = None,
    ) -> LLMResponse:
        name, spec = self._resolve(model)
        max_tokens = self._clamp_max_tokens(max_tokens, spec)
        payload = self._build_payload(
            spec_key=name,
            messages=messages,
            max_tokens=max_tokens,
            stream=False,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            response_format=response_format,
            tools=tools,
        )
        reservation, peak, estimated_input = self._reserve(
            agent=agent,
            task_id=task_id,
            model_key=name,
            spec=spec,
            messages=messages,
            tools=tools,
            max_tokens=max_tokens,
            priority=priority,
            critical=critical,
        )

        started = time.perf_counter()
        try:
            async with self._sem:
                body = await self._post(payload, timeout=timeout)
        except BaseException:
            self.budget.release(reservation.id)
            raise
        latency_ms = int((time.perf_counter() - started) * 1000)

        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = Usage.from_api(body.get("usage"))
        if usage.prompt_tokens == 0:
            usage.prompt_tokens = estimated_input
        cost_usd = compute_cost_usd(
            cache_hit_tokens=usage.cache_hit_tokens,
            cache_miss_tokens=usage.cache_miss_tokens or usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            spec=spec,
            peak=peak,
        )
        cost_bnd = self.budget.record_usage(
            reservation_id=reservation.id,
            agent=agent,
            task_id=task_id,
            model=name,
            usage=usage,
            cost_usd=cost_usd,
            peak=peak,
            latency_ms=latency_ms,
            routing_reason=routing_reason,
        )
        return LLMResponse(
            content=message.get("content") or "",
            model=name,
            usage=usage,
            cost_usd=cost_usd,
            cost_bnd=cost_bnd,
            peak=peak,
            latency_ms=latency_ms,
            finish_reason=choice.get("finish_reason"),
            reasoning_content=message.get("reasoning_content"),
            tool_calls=message.get("tool_calls") or [],
            reservation_id=reservation.id,
        )

    async def stream(
        self,
        *,
        agent: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        task_id: str | None = None,
        model: str | None = None,
        thinking: bool | None = None,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        priority: str = "normal",
        critical: bool = False,
        routing_reason: str | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[StreamEvent]:
        name, spec = self._resolve(model)
        max_tokens = self._clamp_max_tokens(max_tokens, spec)
        payload = self._build_payload(
            spec_key=name,
            messages=messages,
            max_tokens=max_tokens,
            stream=True,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            response_format=None,
            tools=None,
        )
        reservation, peak, estimated_input = self._reserve(
            agent=agent,
            task_id=task_id,
            model_key=name,
            spec=spec,
            messages=messages,
            tools=None,
            max_tokens=max_tokens,
            priority=priority,
            critical=critical,
        )

        collected: list[str] = []
        usage = Usage()
        finish_reason: str | None = None
        started = time.perf_counter()
        try:
            async with self._sem:
                async with self._client.stream(
                    "POST",
                    "/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=httpx.Timeout(timeout or self.models.defaults.timeout_seconds),
                ) as response:
                    if response.status_code != 200:
                        await response.aread()
                        raise self._error_for(response)
                    async for line in response.aiter_lines():
                        if not line or line.startswith(":"):
                            continue  # SSE keep-alive comment
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        chunk = json.loads(data)
                        if chunk.get("usage"):
                            usage = Usage.from_api(chunk["usage"])
                        for choice in chunk.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if delta.get("reasoning_content"):
                                yield StreamEvent(kind="reasoning", text=delta["reasoning_content"])
                            if delta.get("content"):
                                collected.append(delta["content"])
                                yield StreamEvent(kind="delta", text=delta["content"])
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]
            self._breaker.record_success()
        except BaseException:
            self.budget.release(reservation.id)
            raise

        latency_ms = int((time.perf_counter() - started) * 1000)
        status = "ok"
        if usage.prompt_tokens == 0:
            usage = Usage(
                prompt_tokens=estimated_input,
                completion_tokens=estimate_tokens("".join(collected)),
            )
            status = "estimated_usage"
        cost_usd = compute_cost_usd(
            cache_hit_tokens=usage.cache_hit_tokens,
            cache_miss_tokens=usage.cache_miss_tokens or usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            spec=spec,
            peak=peak,
        )
        cost_bnd = self.budget.record_usage(
            reservation_id=reservation.id,
            agent=agent,
            task_id=task_id,
            model=name,
            usage=usage,
            cost_usd=cost_usd,
            peak=peak,
            latency_ms=latency_ms,
            status=status,
            routing_reason=routing_reason,
        )
        yield StreamEvent(kind="usage", usage=usage, cost_bnd=cost_bnd)
        yield StreamEvent(kind="done", usage=usage, cost_bnd=cost_bnd, finish_reason=finish_reason)

    async def complete_json(
        self,
        *,
        schema: dict[str, Any],
        agent: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], LLMResponse]:
        """Structured output with schema validation and exactly one repair attempt."""
        prepared = _ensure_json_hint(messages)
        response = await self.complete(
            agent=agent,
            messages=prepared,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            **kwargs,
        )
        error = _validate_json(response.content, schema)
        if error is None:
            return json.loads(response.content), response

        logger.warning("Structured output invalid (%s); attempting one repair.", error)
        repair_messages = list(prepared) + [
            {"role": "assistant", "content": response.content or ""},
            {
                "role": "user",
                "content": (
                    f"That response was rejected: {error}. "
                    "Return corrected json only, matching the required schema."
                ),
            },
        ]
        repaired = await self.complete(
            agent=agent,
            messages=repair_messages,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            **kwargs,
        )
        error = _validate_json(repaired.content, schema)
        if error is not None:
            raise SchemaValidationError(f"Structured output invalid after one repair attempt: {error}")
        return json.loads(repaired.content), repaired

    async def run_tools(
        self,
        *,
        agent: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        executor: Callable[[str, dict[str, Any]], Awaitable[Any]],
        max_steps: int = 8,
        **kwargs: Any,
    ) -> LLMResponse:
        """Bounded tool-call loop. Never open-ended."""
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        working = list(messages)
        for step in range(1, max_steps + 1):
            response = await self.complete(
                agent=agent, messages=working, tools=tools, **kwargs
            )
            assistant: dict[str, Any] = {
                "role": "assistant",
                "content": response.content or "",
            }
            if response.reasoning_content:
                assistant["reasoning_content"] = response.reasoning_content
            if response.tool_calls:
                assistant["tool_calls"] = response.tool_calls
            working.append(assistant)

            if not response.tool_calls:
                return response

            for call in response.tool_calls:
                function = call.get("function") or {}
                name = function.get("name") or ""
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                result = await executor(name, arguments)
                working.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": result if isinstance(result, str) else json.dumps(result),
                    }
                )
            logger.debug("Tool loop step %d/%d complete", step, max_steps)
        raise MaxStepsExceeded(f"Tool loop hit its hard limit of {max_steps} steps.")

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _resolve(self, model: str | None) -> tuple[str, Any]:
        name = model or self.models.defaults.model
        return name, self.models.spec(name)

    def _clamp_max_tokens(self, max_tokens: int, spec: Any) -> int:
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        if max_tokens > spec.max_output_tokens:
            raise BadRequestError(
                f"max_tokens {max_tokens} exceeds {spec.provider_model} limit of "
                f"{spec.max_output_tokens}"
            )
        return int(max_tokens)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _build_payload(
        self,
        *,
        spec_key: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: bool,
        thinking: bool | None,
        reasoning_effort: str | None,
        temperature: float | None,
        response_format: dict[str, Any] | None,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        spec = self.models.spec(spec_key)
        use_thinking = self.models.defaults.thinking if thinking is None else thinking
        effort = reasoning_effort or self.models.defaults.reasoning_effort
        if effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning_effort must be one of {sorted(REASONING_EFFORTS)}")
        payload: dict[str, Any] = {
            "model": spec.provider_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": stream,
            "thinking": {"type": "enabled" if use_thinking else "disabled"},
        }
        if use_thinking:
            payload["reasoning_effort"] = effort
        if temperature is not None and not use_thinking:
            payload["temperature"] = temperature
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
        return payload

    def _reserve(
        self,
        *,
        agent: str,
        task_id: str | None,
        model_key: str,
        spec: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        max_tokens: int,
        priority: str,
        critical: bool,
    ):
        self.check_can_pay(agent)

        now = self._clock()
        peak = is_peak(now, self.schedule)
        estimated_input = estimate_messages(messages) + estimate_tools(tools)
        worst_case = worst_case_cost_usd(
            estimated_input_tokens=estimated_input,
            max_output_tokens=max_tokens,
            spec=spec,
            peak=peak,
        )
        if self.spend_guard is not None:
            remaining = float(self.spend_guard())
            worst_bnd = self.budget_cfg.usd_to_bnd(worst_case)
            if worst_bnd > remaining:
                raise BudgetExceededError(
                    "test_cumulative_cap",
                    "Cumulative testing cap reached: the worst-case cost of this "
                    f"call ({worst_bnd:.6f} BND) exceeds the {remaining:.6f} BND "
                    "left across all recorded test ledgers. No request was sent.",
                )
        reservation = self.budget.reserve(
            agent=agent,
            task_id=task_id,
            model=model_key,
            estimated_usd=worst_case,
            priority=priority,
            critical=critical,
            now=now,
        )
        return reservation, peak, estimated_input

    async def _post(self, payload: dict[str, Any], *, timeout: float | None) -> dict[str, Any]:
        defaults = self.models.defaults
        attempt = 0
        wait_seconds = timeout or defaults.timeout_seconds
        while True:
            if self._breaker.is_open():
                raise CircuitOpenError(
                    "DeepSeek circuit breaker is open after repeated failures; "
                    "paid requests are paused briefly.",
                    status_code=503,
                )
            try:
                response = await self._client.post(
                    "/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=httpx.Timeout(wait_seconds),
                )
            except httpx.TimeoutException as exc:
                self._breaker.record_failure()
                error: LLMError = LLMTimeoutError(f"Request timed out after {wait_seconds}s")
                retryable = True
            except httpx.TransportError as exc:
                self._breaker.record_failure()
                error = UpstreamError(f"Network error talking to DeepSeek: {exc.__class__.__name__}")
                retryable = True
            else:
                if response.status_code == 200:
                    self._breaker.record_success()
                    return response.json()
                error = self._error_for(response)
                retryable = response.status_code in RETRYABLE_STATUS
                if retryable:
                    self._breaker.record_failure()

            if not retryable or attempt >= defaults.max_retries:
                raise error

            delay = min(
                defaults.backoff_base_seconds * (2**attempt),
                defaults.backoff_max_seconds,
            )
            delay += self._rng.uniform(0, defaults.backoff_base_seconds)
            logger.warning(
                "Retrying DeepSeek request in %.2fs (attempt %d/%d): %s",
                delay,
                attempt + 1,
                defaults.max_retries,
                error,
            )
            await self._sleep(delay)
            attempt += 1

    def _error_for(self, response: httpx.Response) -> LLMError:
        status = response.status_code
        message = ""
        try:
            detail = response.json().get("error") or {}
            message = str(detail.get("message") or "")
        except (json.JSONDecodeError, ValueError):
            message = (response.text or "")[:300]
        message = redact_secrets(message, [self._api_key])[:500]

        if status in (401, 403):
            detail = f" Upstream said: {message}" if message else ""
            return AuthError(
                "DeepSeek rejected the credentials (HTTP "
                f"{status}). Check DEEPSEEK_API_KEY in backend/.env.{detail}",
                status_code=status,
            )
        if status == 429:
            return RateLimitError(
                f"Rate limited by DeepSeek (HTTP 429). {message}".strip(), status_code=status
            )
        if status >= 500:
            return UpstreamError(
                f"DeepSeek upstream error (HTTP {status}). {message}".strip(), status_code=status
            )
        return BadRequestError(
            f"DeepSeek rejected the request (HTTP {status}). {message}".strip(), status_code=status
        )


# --------------------------------------------------------------------------- #
# module helpers
# --------------------------------------------------------------------------- #
def _ensure_json_hint(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """JSON mode requires the word 'json' somewhere in the prompt."""
    blob = " ".join(
        str(message.get("content") or "") for message in messages if message.get("role") != "assistant"
    )
    if "json" in blob.lower():
        return list(messages)
    hint = {
        "role": "system",
        "content": "Return valid json only. Output must parse with json.loads and match the schema.",
    }
    return [hint, *messages]


def _validate_json(text: str, schema: dict[str, Any]) -> str | None:
    if not text or not text.strip():
        return "empty response body"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return f"invalid json ({exc.msg})"
    try:
        jsonschema_validate(data, schema)
    except JsonSchemaValidationError as exc:
        return f"schema mismatch: {exc.message}"
    return None
