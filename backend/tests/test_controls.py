"""Control plane: global emergency stop and per-agent pause.

The property that matters: a stop must take effect *before* money is spent —
before a reservation is written and before any HTTP request leaves the process.
"""

from __future__ import annotations

import httpx
import pytest

from app.budget.ledger import BudgetEngine
from app.config import BudgetConfig, ModelsConfig, ScheduleConfig
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.errors import AgentPaused, EmergencyStopActive
from app.llm.client import LLMService

USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 20,
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 100,
    "total_tokens": 120,
}


def completion() -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": USAGE,
    }


def build(db_path, models_cfg: ModelsConfig, budget_cfg: BudgetConfig, schedule_cfg: ScheduleConfig):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completion())

    audit = AuditLog(db_path)
    controls = ControlPlane(db_path, audit)
    budget = BudgetEngine(db_path, budget_cfg, utc_offset_hours=8.0)
    service = LLMService(
        api_key="FAKE_TEST_KEY_NOT_REAL",
        models_cfg=models_cfg,
        budget_cfg=budget_cfg,
        budget=budget,
        schedule_cfg=schedule_cfg,
        transport=httpx.MockTransport(handler),
        controls=controls,
    )
    return service, controls, audit, budget, calls


def counts(db_path) -> tuple[int, int]:
    import sqlite3

    with sqlite3.connect(db_path) as conn:
        ledger = conn.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0]
        reservations = conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
    return ledger, reservations


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #
def test_emergency_stop_is_off_by_default(db_path) -> None:
    controls = ControlPlane(db_path)
    assert controls.is_stopped() is False
    assert controls.stop_reason() is None
    assert controls.is_paused("atlas") is False


def test_emergency_stop_persists_across_instances(db_path) -> None:
    ControlPlane(db_path).engage_emergency_stop(actor="founder", reason="runaway loop")
    fresh = ControlPlane(db_path)
    assert fresh.is_stopped() is True
    assert fresh.stop_reason() == "runaway loop"


def test_a_reason_and_an_actor_are_mandatory(db_path) -> None:
    controls = ControlPlane(db_path)
    with pytest.raises(ValueError):
        controls.engage_emergency_stop(actor="founder", reason="   ")
    with pytest.raises(ValueError):
        controls.engage_emergency_stop(actor="", reason="why")
    with pytest.raises(ValueError):
        controls.pause_agent(agent="atlas", actor="founder", reason="")


def test_every_control_change_is_audited_with_the_reason(db_path) -> None:
    controls = ControlPlane(db_path)
    audit = AuditLog(db_path)

    controls.engage_emergency_stop(actor="founder", reason="cost spike")
    controls.release_emergency_stop(actor="founder", reason="fixed the loop")
    controls.pause_agent(agent="atlas", actor="founder", reason="reviewing output")
    controls.resume_agent(agent="atlas", actor="founder", reason="review done")

    entries = list(reversed(audit.recent(limit=10)))
    assert [e["action"] for e in entries] == [
        "emergency_stop.engage",
        "emergency_stop.release",
        "agent.pause",
        "agent.resume",
    ]
    assert [e["detail"] for e in entries] == [
        "cost spike",
        "fixed the loop",
        "reviewing output",
        "review done",
    ]
    assert all(e["actor"] == "founder" for e in entries)
    assert all(e["outcome"] == "ok" for e in entries)
    assert audit.verify()["valid"] is True


def test_status_reports_stop_and_agents(db_path) -> None:
    controls = ControlPlane(db_path)
    controls.pause_agent(agent="atlas", actor="founder", reason="audit")

    status = controls.status(["atlas"])
    assert status["emergency_stop"]["active"] is False
    assert status["agents"] == [
        {
            "name": "atlas",
            "paused": True,
            "reason": "audit",
            "changed_by": "founder",
            "changed_at": status["agents"][0]["changed_at"],
        }
    ]
    assert status["audit_rows"] == 1


# --------------------------------------------------------------------------- #
# enforcement, before any spend
# --------------------------------------------------------------------------- #
async def test_emergency_stop_blocks_before_reservation_and_network(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    service, controls, _, budget, calls = build(
        db_path, models_cfg, budget_cfg, schedule_cfg
    )
    controls.engage_emergency_stop(actor="founder", reason="runaway spending")

    with pytest.raises(EmergencyStopActive) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )
    await service.aclose()

    assert "runaway spending" in str(exc.value)
    assert calls == []
    assert counts(db_path) == (0, 0)
    assert budget.snapshot().reserved_bnd == 0


async def test_stream_is_also_blocked_by_the_stop(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    service, controls, _, _, calls = build(db_path, models_cfg, budget_cfg, schedule_cfg)
    controls.engage_emergency_stop(actor="founder", reason="stop")

    with pytest.raises(EmergencyStopActive):
        async for _ in service.stream(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        ):
            pass
    await service.aclose()

    assert calls == []
    assert counts(db_path) == (0, 0)


async def test_releasing_the_stop_restores_paid_calls(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    service, controls, _, _, calls = build(db_path, models_cfg, budget_cfg, schedule_cfg)

    controls.engage_emergency_stop(actor="founder", reason="stop")
    with pytest.raises(EmergencyStopActive):
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )

    controls.release_emergency_stop(actor="founder", reason="cleared")
    response = await service.complete(
        agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
    )
    await service.aclose()

    assert response.content == "ok"
    assert len(calls) == 1
    assert counts(db_path)[0] == 1


async def test_pausing_one_agent_does_not_block_another(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    service, controls, _, _, calls = build(db_path, models_cfg, budget_cfg, schedule_cfg)
    controls.pause_agent(agent="atlas", actor="founder", reason="under review")

    with pytest.raises(AgentPaused) as exc:
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )
    assert "atlas" in str(exc.value)
    assert "under review" in str(exc.value)

    # A different agent is unaffected by Atlas's pause.
    await service.complete(
        agent="analyst", messages=[{"role": "user", "content": "hi"}], max_tokens=64
    )
    await service.aclose()

    assert len(calls) == 1
    assert counts(db_path)[0] == 1


async def test_emergency_stop_takes_precedence_over_agent_pause(
    db_path, models_cfg, budget_cfg, schedule_cfg
):
    service, controls, _, _, calls = build(db_path, models_cfg, budget_cfg, schedule_cfg)
    controls.pause_agent(agent="atlas", actor="founder", reason="paused")
    controls.engage_emergency_stop(actor="founder", reason="global")

    with pytest.raises(EmergencyStopActive):
        await service.complete(
            agent="atlas", messages=[{"role": "user", "content": "hi"}], max_tokens=64
        )
    await service.aclose()

    assert calls == []
