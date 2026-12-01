from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timezone

import httpx
import pytest

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig, ScheduleConfig
from app.db.connection import connect
from app.errors import (
    AuthError,
    BudgetExceededError,
    CircuitOpenError,
    MaxStepsExceeded,
    SchemaValidationError,
    UpstreamError,
)
from app.llm.client import LLMService

FIXED_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)  # off-peak
API_KEY = "FAKE_TEST_KEY_NOT_REAL"
# Built at runtime so this file contains no key-shaped literal, while still
# exercising the redaction regex against a string that looks like a real key.
LEAK_PROBE = "s" + "k-probe12345shouldnotappear"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def completion(
    content: str = "hello",
    *,
    usage: dict | None = None,
    tool_calls: list[dict] | None = None,
    reasoning: str | None = None,
) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage
        or {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 100,
            "total_tokens": 120,
        },
    }


def tool_call(name: str = "get_x", arguments: str = "{}", call_id: str = "call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def build(
    handler,
    *,
    db_path,
    models_cfg: ModelsConfig,
    budget_cfg: BudgetConfig,
    schedule_cfg: ScheduleConfig,
    delays: list | None = None,
) -> LLMService:
    collected: list[float] = delays if delays is not None else []

    async def fake_sleep(seconds: float) -> None:
        collected.append(seconds)

    return LLMService(
        api_key=API_KEY,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=BudgetEngine(db_path, budget_cfg, utc_offset_hours=8.0),
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(handler),
        clock=lambda: FIXED_NOW,
        sleep=fake_sleep,
    )


def ledger_rows(db_path) -> list[dict]:
    with closing(connect(db_path)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM cost_ledger ORDER BY id")]


def reservations(db_path) -> list[dict]:
    with closing(connect(db_path)) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM reservations ORDER BY rowid")]


# --------------------------------------------------------------------------- #
# happy path + real cost recording
# --------------------------------------------------------------------------- #
async def test_complete_records_real_usage_and_cost(db_path, models_cfg, budget_cfg, schedule_cfg):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=completion("Nexus reporting."))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    response = await service.complete(
        agent="atlas",
        messages=[{"role": "user", "content": "status?"}],
        max_tokens=64,
    )
    await service.aclose()

    assert response.content == "Nexus reporting."
    assert seen[0]["model"] == "deepseek-flash"
    assert seen[0]["thinking"] == {"type": "enabled"}
    assert seen[0]["reasoning_effort"] == "high"
    assert response.peak is False

    rows = ledger_rows(db_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["agent"] == "atlas"
    assert row["model"] == "deepseek-flash"
    assert row["prompt_tokens"] == 100
    assert row["completion_tokens"] == 20
    assert row["cache_miss_tokens"] == 100
    assert row["peak"] == 0
    assert row["status"] == "ok"
    assert row["cost_bnd"] == pytest.approx(response.cost_bnd)
    assert row["cost_bnd"] > 0

    assert [r["status"] for r in reservations(db_path)] == ["settled"]


# --------------------------------------------------------------------------- #
# retry policy
# --------------------------------------------------------------------------- #
async def test_retries_on_429_then_succeeds(db_path, models_cfg, budget_cfg, schedule_cfg):
    attempts: list[int] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json=completion("ok"))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
        delays=delays,
    )
    response = await service.complete(
        agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=32
    )
    await service.aclose()

    assert response.content == "ok"
    assert len(attempts) == 2
    assert len(delays) == 1 and delays[0] >= 0
    assert len(ledger_rows(db_path)) == 1


async def test_auth_error_is_not_retried_and_releases_hold(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(401, json={"error": {"message": f"invalid api key {LEAK_PROBE}"}})

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    with pytest.raises(AuthError) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=32
        )
    await service.aclose()

    assert len(attempts) == 1
    assert API_KEY not in str(exc.value)
    assert LEAK_PROBE not in str(exc.value)
    assert "***REDACTED***" in str(exc.value)  # proves it was scrubbed, not just omitted
    assert ledger_rows(db_path) == []
    assert [r["status"] for r in reservations(db_path)] == ["released"]


async def test_circuit_breaker_opens_after_repeated_failures(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    cfg = models_cfg.model_copy(deep=True)
    cfg.defaults.max_retries = 0
    cfg.defaults.circuit_breaker.failure_threshold = 2
    cfg.defaults.circuit_breaker.cooldown_seconds = 60

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={"error": {"message": "busy"}})

    service = build(
        handler,
        db_path=db_path,
        models_cfg=cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    for _ in range(2):
        with pytest.raises(UpstreamError):
            await service.complete(
                agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=32
            )

    with pytest.raises(CircuitOpenError):
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=32
        )
    await service.aclose()

    assert len(calls) == 2  # third call never hit the network
    assert ledger_rows(db_path) == []
    assert {r["status"] for r in reservations(db_path)} == {"released"}


# --------------------------------------------------------------------------- #
# structured output
# --------------------------------------------------------------------------- #
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


async def test_structured_output_repairs_once(db_path, models_cfg, budget_cfg, schedule_cfg):
    replies = ["not json at all", json.dumps({"answer": "ok"})]
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=completion(replies[len(calls) - 1]))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    data, response = await service.complete_json(
        schema=SCHEMA,
        agent="atlas",
        messages=[{"role": "user", "content": "answer the question"}],
        max_tokens=64,
    )
    await service.aclose()

    assert data == {"answer": "ok"}
    assert len(calls) == 2
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert "json" in calls[0]["messages"][0]["content"].lower()
    assert len(ledger_rows(db_path)) == 2  # both attempts are paid and recorded


async def test_structured_output_fails_after_one_repair(db_path, models_cfg, budget_cfg, schedule_cfg):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion(json.dumps({"wrong": 1})))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    with pytest.raises(SchemaValidationError):
        await service.complete_json(
            schema=SCHEMA,
            agent="atlas",
            messages=[{"role": "user", "content": "answer"}],
            max_tokens=64,
        )
    await service.aclose()
    assert len(ledger_rows(db_path)) == 2


# --------------------------------------------------------------------------- #
# tool loop
# --------------------------------------------------------------------------- #
async def test_tool_loop_echoes_reasoning_content_when_tools_present(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(
                200,
                json=completion("checking", tool_calls=[tool_call()], reasoning="I need the value"),
            )
        return httpx.Response(200, json=completion("final answer"))

    async def executor(name: str, arguments: dict) -> str:
        return "42"

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    response = await service.run_tools(
        agent="atlas",
        messages=[{"role": "user", "content": "what is x?"}],
        tools=[{"type": "function", "function": {"name": "get_x", "parameters": {"type": "object"}}}],
        executor=executor,
        max_steps=4,
        max_tokens=64,
    )
    await service.aclose()

    assert response.content == "final answer"
    second = payloads[1]["messages"]
    assistant = [m for m in second if m["role"] == "assistant"][0]
    assert assistant["reasoning_content"] == "I need the value"
    tool_message = [m for m in second if m["role"] == "tool"][0]
    assert tool_message["content"] == "42"


async def test_tool_loop_hard_step_limit(db_path, models_cfg, budget_cfg, schedule_cfg):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=completion("", tool_calls=[tool_call()]))

    async def executor(name: str, arguments: dict) -> str:
        return "again"

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    with pytest.raises(MaxStepsExceeded):
        await service.run_tools(
            agent="atlas",
            messages=[{"role": "user", "content": "loop"}],
            tools=[{"type": "function", "function": {"name": "get_x", "parameters": {"type": "object"}}}],
            executor=executor,
            max_steps=2,
            max_tokens=32,
        )
    await service.aclose()
    assert len(calls) == 2


# --------------------------------------------------------------------------- #
# budget enforcement happens before any HTTP
# --------------------------------------------------------------------------- #
async def test_budget_refusal_never_calls_the_api(db_path, models_cfg, budget_cfg, schedule_cfg):
    tiny = budget_cfg.model_copy(deep=True)
    tiny.budgets.monthly_hard_cap_bnd = 0.000001
    tiny.budgets.monthly_preferred_bnd = 0.0000005

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=completion("should not happen"))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=tiny,
        schedule_cfg=schedule_cfg,
    )
    with pytest.raises(BudgetExceededError) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )
    await service.aclose()

    assert exc.value.reason == "hard_cap"
    assert calls == []
    assert ledger_rows(db_path) == []


# --------------------------------------------------------------------------- #
# reasoning tokens
# --------------------------------------------------------------------------- #
async def test_reasoning_tokens_recorded_and_not_double_billed(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    usage = {
        "prompt_tokens": 200,
        "completion_tokens": 120,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 200,
        "completion_tokens_details": {"reasoning_tokens": 80},
        "total_tokens": 320,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion("done", usage=usage))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )
    response = await service.complete(
        agent="atlas", messages=[{"role": "user", "content": "hard question"}], max_tokens=256
    )
    await service.aclose()

    assert response.usage.reasoning_tokens == 80
    row = ledger_rows(db_path)[0]
    assert row["reasoning_tokens"] == 80
    assert row["completion_tokens"] == 120  # reasoning is already inside completion

    flash = models_cfg.spec("deepseek-flash")
    prices = flash.pricing_per_1m_tokens_usd.off_peak
    expected = (200 * prices.cache_miss + 120 * prices.output) / 1_000_000
    assert response.cost_usd == pytest.approx(expected, rel=1e-9)

# --------------------------------------------------------------------------- #
# concurrency ceiling: at most 2 paid requests in flight
# --------------------------------------------------------------------------- #
async def test_at_most_two_paid_requests_run_at_once(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    """The semaphore is a gate requirement, not a detail; prove it holds."""
    import asyncio

    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.02)
        async with lock:
            active -= 1
        return httpx.Response(200, json=completion("ok"))

    service = build(
        handler,
        db_path=db_path,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        schedule_cfg=schedule_cfg,
    )

    results = await asyncio.gather(
        *(
            service.complete(
                agent="atlas",
                messages=[{"role": "user", "content": f"call {index}"}],
                max_tokens=32,
            )
            for index in range(6)
        )
    )
    await service.aclose()

    assert len(results) == 6
    assert peak == 2, f"expected exactly 2 in flight, saw {peak}"
    assert len(ledger_rows(db_path)) == 6
    assert all(row["status"] == "ok" for row in ledger_rows(db_path))
