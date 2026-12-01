from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from app.agents.atlas import AtlasService
from app.agents.profile import AgentProfile
from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig, ScheduleConfig
from app.db.conversations import ConversationStore
from app.db.migrate import apply_migrations
from app.llm.client import LLMService
from app.llm.router import ModelRouter

FIXED_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FAKE_KEY = "FAKE_TEST_KEY_NOT_REAL"


def completion(content: str = "Atlas here.", usage: dict | None = None) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
        "usage": usage
        or {
            "prompt_tokens": 300,
            "completion_tokens": 40,
            "prompt_cache_hit_tokens": 200,
            "prompt_cache_miss_tokens": 100,
            "total_tokens": 340,
        },
    }


def build(tmp_path, handler, models_cfg, budget_cfg, schedule_cfg):
    db = tmp_path / "atlas.db"
    apply_migrations(db)
    budget = BudgetEngine(db, budget_cfg, utc_offset_hours=8.0)
    llm = LLMService(
        api_key=FAKE_KEY,
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=budget,
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(handler),
        clock=lambda: FIXED_NOW,
    )
    profile = AgentProfile.load("atlas")
    store = ConversationStore(db)
    router = ModelRouter(models_cfg, budget_cfg, budget)
    service = AtlasService(llm=llm, profile=profile, store=store, router=router)
    return service, store, db, budget


def test_profile_loads_charter_config_and_memory() -> None:
    profile = AgentProfile.load("atlas")
    assert profile.name == "atlas"
    assert profile.role == "CEO"
    assert profile.max_tokens == 900
    assert profile.config["allowed_tools"] == []
    assert "send_email" in profile.config["forbidden_actions"]
    assert profile.output_schema["required"][-1] == "open_questions"
    prompt = profile.build_system_prompt()
    assert "You are Atlas" in prompt
    assert "Preferences:" in prompt  # memory injected at the START of the prompt
    assert "Asia/Brunei" in prompt


async def test_chat_uses_flash_thinking_off_and_persists(
    tmp_path, models_cfg, budget_cfg, schedule_cfg
):
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=completion("Founder, the gate is not met yet."))

    service, store, db, _ = build(tmp_path, handler, models_cfg, budget_cfg, schedule_cfg)
    result = await service.chat(message="Are we ready to enable the agents?")
    await service.llm.aclose()

    assert result.reply == "Founder, the gate is not met yet."
    assert result.routing["model"] == "deepseek-flash"
    assert result.routing["thinking"] is False
    assert result.cost_bnd > 0

    prompt = captured[0]
    assert prompt["model"] == "deepseek-flash"
    assert prompt["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in prompt  # thinking off means no effort sent
    assert prompt["messages"][0]["role"] == "system"
    assert "You are Atlas" in prompt["messages"][0]["content"]
    assert prompt["messages"][-1]["content"] == "Are we ready to enable the agents?"

    messages = store.messages(result.conversation_id)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["model"] == "deepseek-flash"
    assert messages[1]["cost_bnd"] == pytest.approx(result.cost_bnd)
    assert messages[1]["routing_reason"] == result.routing["reason"]


async def test_reasoning_tokens_are_recorded_and_not_double_billed(
    tmp_path, models_cfg, budget_cfg, schedule_cfg
):
    usage = {
        "prompt_tokens": 300,
        "completion_tokens": 120,
        "prompt_cache_hit_tokens": 200,
        "prompt_cache_miss_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 80},
        "total_tokens": 420,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=completion("deep answer", usage=usage))

    service, store, db, _ = build(tmp_path, handler, models_cfg, budget_cfg, schedule_cfg)
    result = await service.chat(message="Explain the budget math", complexity="hard")
    await service.llm.aclose()

    assert result.usage["reasoning_tokens"] == 80
    messages = store.messages(result.conversation_id)
    assert messages[1]["reasoning_tokens"] == 80
    assert messages[1]["completion_tokens"] == 120

    # Billed once: 200 hit + 100 miss + 120 output. Reasoning is a subset of output.
    flash = models_cfg.spec("deepseek-flash")
    prices = flash.pricing_per_1m_tokens_usd.off_peak
    expected_usd = (200 * prices.cache_hit + 100 * prices.cache_miss + 120 * prices.output) / 1_000_000
    assert result.cost_bnd == pytest.approx(budget_cfg.usd_to_bnd(expected_usd), rel=1e-6)


async def test_stream_emits_routing_deltas_and_done(tmp_path, models_cfg, budget_cfg, schedule_cfg):
    sse = (
        'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":250,"completion_tokens":2,'
        '"prompt_cache_hit_tokens":0,"prompt_cache_miss_tokens":250}}\n\n'
        "data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=sse.encode(), headers={"content-type": "text/event-stream"}
        )

    service, store, db, _ = build(tmp_path, handler, models_cfg, budget_cfg, schedule_cfg)
    events = [event async for event in service.stream(message="Say hello")]
    await service.llm.aclose()

    types = [event["type"] for event in events]
    assert types[0] == "routing"
    assert "delta" in types and "done" in types
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello"

    done = events[-1]
    assert done["reply"] == "Hello"
    assert done["usage"]["prompt_tokens"] == 250
    assert done["cost_bnd"] > 0

    messages = store.messages(done["conversation_id"])
    assert messages[1]["content"] == "Hello"


async def test_second_turn_reuses_conversation_and_stable_prefix(
    tmp_path, models_cfg, budget_cfg, schedule_cfg
):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json=completion("ok"))

    service, store, _, _ = build(tmp_path, handler, models_cfg, budget_cfg, schedule_cfg)
    first = await service.chat(message="First question")
    second = await service.chat(message="Second question", conversation_id=first.conversation_id)
    await service.llm.aclose()

    assert second.conversation_id == first.conversation_id
    # System prompt identical on both turns -> DeepSeek prefix cache can hit.
    assert payloads[0]["messages"][0]["content"] == payloads[1]["messages"][0]["content"]
    assert len(payloads[1]["messages"]) > len(payloads[0]["messages"])
    assert len(store.messages(first.conversation_id)) == 4
