"""Phase 2 orchestration: durable task queue + bounded engine.

The properties that matter, in order:

* a task with an unfinished dependency is never claimed;
* two concurrent drains never run more tasks than the configured concurrency;
* a refusal (stop, pause, budget) never burns a task's retry budget;
* retries are bounded and a terminal failure cancels work that can never run;
* every transition lands in the append-only audit chain.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import OrchestratorSettings
from app.control import ControlPlane
from app.db.audit import AuditLog
from app.errors import (
    BudgetExceededError,
    OrchestratorBusy,
    TaskNotFound,
    TaskStateError,
    TaskValidationError,
)
from app.orchestrator.engine import Orchestrator
from app.orchestrator.runner import TaskOutcome
from app.orchestrator.tasks import TaskStore
from app.settings import Settings

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def make_settings(**overrides) -> OrchestratorSettings:
    base = dict(
        max_concurrent_tasks=2,
        default_max_attempts=2,
        max_attempts_cap=5,
        task_timeout_seconds=5,
        max_tasks_per_run=20,
        default_assignee="atlas",
    )
    base.update(overrides)
    return OrchestratorSettings(**base)


def make_engine(
    db_path: Path,
    runners: dict,
    *,
    allow_paid_calls: bool = True,
    **cfg_overrides,
) -> Orchestrator:
    return Orchestrator(
        store=TaskStore(db_path),
        runners=runners,
        controls=ControlPlane(db_path),
        cfg=make_settings(**cfg_overrides),
        audit=AuditLog(db_path),
        allow_paid_calls=allow_paid_calls,
    )


class FakeRunner:
    """One agent's executor, with knobs for the failure modes under test."""

    def __init__(
        self,
        agent: str = "atlas",
        *,
        output: str = "finished",
        fail_times: int = 0,
        delay: float = 0.0,
        cost_bnd: float = 0.0005,
        refusal: Exception | None = None,
    ) -> None:
        self.agent = agent
        self.output = output
        self.fail_times = fail_times
        self.delay = delay
        self.cost_bnd = cost_bnd
        self.refusal = refusal
        self.calls: list[str] = []
        self.active = 0
        self.peak = 0

    async def run(self, task):
        self.calls.append(str(task["id"]))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.refusal is not None:
                raise self.refusal
            if self.fail_times > 0:
                self.fail_times -= 1
                raise RuntimeError("simulated executor failure")
            return TaskOutcome(
                output=self.output,
                cost_bnd=self.cost_bnd,
                prompt_tokens=40,
                completion_tokens=10,
                model="deepseek-flash",
                routing_reason="test route",
            )
        finally:
            self.active -= 1


def new_task(store: TaskStore, **overrides):
    payload = dict(subject="Do the thing", assignee="atlas")
    payload.update(overrides)
    return store.create(**payload)


# --------------------------------------------------------------------------- #
# the queue itself
# --------------------------------------------------------------------------- #
def test_a_task_starts_queued_and_ready(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store, description="details", priority="high")

    assert task["status"] == "queued"
    assert task["ready"] is True
    assert task["attempts"] == 0
    assert task["max_attempts"] == 2
    assert task["dependencies"] == []
    assert task["critical"] is False
    assert store.get(task["id"])["description"] == "details"


def test_an_unknown_dependency_is_refused_and_writes_nothing(db_path) -> None:
    store = TaskStore(db_path)
    with pytest.raises(TaskValidationError):
        store.create(subject="orphan", assignee="atlas", dependencies=["nope"])
    assert store.counts()["total"] == 0


def test_a_dependent_task_is_not_claimed_until_its_dependency_completes(db_path) -> None:
    store = TaskStore(db_path)
    first = new_task(store, subject="first")
    second = new_task(store, subject="second", dependencies=[first["id"]])

    assert store.get(second["id"])["ready"] is False
    claimed = store.claim()
    assert claimed["id"] == first["id"]
    assert store.claim() is None  # nothing else is ready

    store.complete(first["id"], output="done")
    assert store.get(second["id"])["ready"] is True
    assert store.claim()["id"] == second["id"]


def test_claim_takes_the_highest_priority_first(db_path) -> None:
    store = TaskStore(db_path)
    low = new_task(store, subject="low", priority="low")
    normal = new_task(store, subject="normal", priority="normal")
    high = new_task(store, subject="high", priority="high")

    order = [store.claim()["id"] for _ in range(3)]
    assert order == [high["id"], normal["id"], low["id"]]


def test_failures_retry_then_stop_at_the_attempt_limit(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store, max_attempts=2)

    store.claim()
    first = store.fail(task["id"], error="boom")
    assert first["status"] == "queued"
    assert first["retry"] is True
    assert first["attempts"] == 1

    store.claim()
    second = store.fail(task["id"], error="boom again")
    assert second["status"] == "failed"
    assert second["retry"] is False
    assert second["attempts"] == 2
    assert store.claim() is None


def test_cancel_cascades_to_queued_dependents(db_path) -> None:
    store = TaskStore(db_path)
    first = new_task(store, subject="first")
    second = new_task(store, subject="second", dependencies=[first["id"]])
    third = new_task(store, subject="third", dependencies=[second["id"]])

    cancelled = store.cancel(first["id"], reason="owner changed their mind")
    assert cancelled == [first["id"], second["id"], third["id"]]
    assert store.get(third["id"])["status"] == "cancelled"
    assert "owner changed" in store.get(third["id"])["error"]


def test_only_a_queued_task_can_be_cancelled(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    store.claim()
    with pytest.raises(TaskStateError):
        store.cancel(task["id"], reason="too late")
    with pytest.raises(TaskNotFound):
        store.cancel("does-not-exist", reason="nothing there")


def test_completing_or_failing_a_task_that_is_not_running_is_refused(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    with pytest.raises(TaskStateError):
        store.complete(task["id"], output="never claimed")
    with pytest.raises(TaskStateError):
        store.fail(task["id"], error="never claimed")


# --------------------------------------------------------------------------- #
# the engine
# --------------------------------------------------------------------------- #
async def test_engine_runs_a_dependency_chain_in_order(db_path) -> None:
    store = TaskStore(db_path)
    runner = FakeRunner()
    first = new_task(store, subject="first")
    second = new_task(store, subject="second", dependencies=[first["id"]])
    engine = make_engine(db_path, {"atlas": runner})

    summary = await engine.drain()

    assert summary["dispatched"] == 2
    assert summary["completed"] == 2
    assert summary["refused"] is None
    assert runner.calls == [first["id"], second["id"]]
    assert store.get(second["id"])["status"] == "completed"
    assert store.get(second["id"])["output"] == "finished"
    assert store.get(second["id"])["cost_bnd"] == pytest.approx(0.0005)
    assert store.get(second["id"])["prompt_tokens"] == 40


async def test_engine_never_exceeds_the_configured_concurrency(db_path) -> None:
    store = TaskStore(db_path)
    for index in range(6):
        new_task(store, subject=f"task {index}")
    runner = FakeRunner(delay=0.02)
    engine = make_engine(db_path, {"atlas": runner}, max_concurrent_tasks=2)

    summary = await engine.drain()

    assert summary["completed"] == 6
    assert runner.peak == 2, "two tasks at a time, never more"
    assert len(runner.calls) == 6


async def test_one_run_is_bounded_by_max_tasks_per_run(db_path) -> None:
    store = TaskStore(db_path)
    for index in range(5):
        new_task(store, subject=f"task {index}")
    engine = make_engine(db_path, {"atlas": FakeRunner()}, max_tasks_per_run=2)

    summary = await engine.drain()

    assert summary["dispatched"] == 2
    assert store.counts()["queued"] == 3


async def test_a_transient_failure_is_retried_and_then_completes(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    runner = FakeRunner(fail_times=1)
    engine = make_engine(db_path, {"atlas": runner})

    summary = await engine.drain()

    assert summary["retried"] == 1
    assert summary["completed"] == 1
    final = store.get(task["id"])
    assert final["status"] == "completed"
    assert final["attempts"] == 2
    assert len(runner.calls) == 2


async def test_a_terminal_failure_cancels_downstream_work(db_path) -> None:
    store = TaskStore(db_path)
    first = new_task(store, max_attempts=1)
    second = new_task(store, subject="waiting", dependencies=[first["id"]])
    engine = make_engine(db_path, {"atlas": FakeRunner(fail_times=1)})

    summary = await engine.drain()

    assert summary["failed"] == 1
    assert store.get(first["id"])["status"] == "failed"
    dependent = store.get(second["id"])
    assert dependent["status"] == "cancelled"
    assert "never become ready" in dependent["error"]


async def test_a_timeout_fails_the_attempt(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store, max_attempts=1)
    engine = make_engine(db_path, {"atlas": FakeRunner(delay=0.2)}, task_timeout_seconds=0.05)

    summary = await engine.drain()

    assert summary["dispatched"] == 1
    assert summary["failed"] == 1
    assert "Timed out" in store.get(task["id"])["error"]


async def test_the_emergency_stop_claims_nothing_and_burns_no_attempt(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    runner = FakeRunner()
    engine = make_engine(db_path, {"atlas": runner})
    ControlPlane(db_path).engage_emergency_stop(actor="founder", reason="spending spike")

    summary = await engine.drain()

    assert summary["dispatched"] == 0
    assert "emergency stop" in summary["refused"]
    assert runner.calls == []
    kept = store.get(task["id"])
    assert kept["status"] == "queued"
    assert kept["attempts"] == 0
    audit = AuditLog(db_path)
    assert audit.recent(limit=5)[0]["action"] == "orchestrator.refused"
    assert audit.verify()["valid"] is True


async def test_a_paused_agent_is_skipped_and_its_attempt_refunded(db_path) -> None:
    store = TaskStore(db_path)
    atlas_task = new_task(store, subject="atlas work", assignee="atlas")
    analyst_task = new_task(store, subject="analyst work", assignee="analyst")
    engine = make_engine(
        db_path, {"atlas": FakeRunner("atlas"), "analyst": FakeRunner("analyst")}
    )
    ControlPlane(db_path).pause_agent(agent="atlas", actor="founder", reason="review")

    summary = await engine.drain()

    assert summary["skipped_agents"] == ["atlas"]
    assert summary["refused"] is None
    atlas_state = store.get(atlas_task["id"])
    assert atlas_state["status"] == "queued"
    assert atlas_state["attempts"] == 0
    assert store.get(analyst_task["id"])["status"] == "completed"


async def test_a_budget_refusal_requeues_instead_of_failing(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    refusal = BudgetExceededError("daily_target", "Daily target reached", defer=True)
    engine = make_engine(db_path, {"atlas": FakeRunner(refusal=refusal)})

    summary = await engine.drain()

    assert summary["refused"] and "Daily target" in summary["refused"]
    kept = store.get(task["id"])
    assert kept["status"] == "queued"
    assert kept["attempts"] == 0
    assert summary["failed"] == 0


async def test_a_task_assigned_to_a_missing_agent_fails_terminally(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store, assignee="ghost")
    engine = make_engine(db_path, {"atlas": FakeRunner()})

    summary = await engine.drain()

    assert summary["failed"] == 1
    final = store.get(task["id"])
    assert final["status"] == "failed"
    assert "ghost" in final["error"]


async def test_paid_calls_disabled_refuses_the_whole_run(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    engine = make_engine(db_path, {"atlas": FakeRunner()}, allow_paid_calls=False)

    summary = await engine.drain()

    assert summary["refused"]
    assert store.get(task["id"])["status"] == "queued"


async def test_a_second_concurrent_drain_is_refused(db_path) -> None:
    store = TaskStore(db_path)
    for index in range(2):
        new_task(store, subject=f"task {index}")
    engine = make_engine(db_path, {"atlas": FakeRunner(delay=0.05)})

    results = await asyncio.gather(engine.drain(), engine.drain(), return_exceptions=True)

    assert any(isinstance(item, OrchestratorBusy) for item in results)
    assert store.counts()["completed"] == 2


async def test_every_transition_is_audited(db_path) -> None:
    store = TaskStore(db_path)
    task = new_task(store)
    engine = make_engine(db_path, {"atlas": FakeRunner()})

    await engine.drain()

    audit = AuditLog(db_path)
    actions = [entry["action"] for entry in reversed(audit.recent(limit=10))]
    assert "task.completed" in actions
    assert actions[-1] == "orchestrator.run"
    completed = next(a for a in audit.recent(limit=10) if a["action"] == "task.completed")
    assert completed["target"] == task["id"]
    assert completed["metadata"]["cost_bnd"] == pytest.approx(0.0005)
    assert audit.verify()["valid"] is True


# --------------------------------------------------------------------------- #
# API surface
# --------------------------------------------------------------------------- #
USAGE = {
    "prompt_tokens": 300,
    "completion_tokens": 40,
    "prompt_cache_hit_tokens": 100,
    "prompt_cache_miss_tokens": 200,
    "total_tokens": 340,
}


def completion(content: str = "Atlas reporting.") -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": USAGE,
    }


def make_client(tmp_path: Path, *, api_key: str = "FAKE_TEST_KEY_NOT_REAL") -> TestClient:
    from app.main import create_app

    settings = Settings(
        deepseek_api_key=api_key,
        nexus_data_dir=tmp_path,
        nexus_allow_no_key=True,
        nexus_worker_enabled=False,
    )
    app = create_app(
        settings, transport=httpx.MockTransport(lambda request: httpx.Response(200, json=completion()))
    )
    return TestClient(app)


def test_task_api_create_list_get_and_cancel(tmp_path) -> None:
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/tasks",
            json={"subject": "Write the report", "description": "summarise Q4", "priority": "high"},
        )
        assert created.status_code == 200, created.text
        task = created.json()
        assert task["status"] == "queued"
        assert task["assignee"] == "atlas"
        assert task["priority"] == "high"

        listed = client.get("/api/tasks").json()
        assert listed["counts"]["queued"] == 1
        assert listed["tasks"][0]["id"] == task["id"]

        fetched = client.get(f"/api/tasks/{task['id']}").json()
        assert fetched["subject"] == "Write the report"

        cancelled = client.post(
            f"/api/tasks/{task['id']}/cancel", json={"reason": "no longer needed"}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["task"]["status"] == "cancelled"

        audit = client.get("/api/audit").json()
        actions = [entry["action"] for entry in reversed(audit["entries"])]
        assert actions == ["task.create", "task.cancel"]

        assert client.get(f"/api/tasks/{task['id']}").status_code == 200  # cancelled, not deleted
        assert client.get("/api/tasks/does-not-exist").status_code == 404


def test_unknown_assignee_is_rejected_at_creation(tmp_path) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/tasks", json={"subject": "hello", "assignee": "ghost"})
    assert response.status_code == 400
    assert "ghost" in response.json()["detail"]


def test_creating_a_task_with_an_unknown_dependency_is_400(tmp_path) -> None:
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/tasks", json={"subject": "hello", "dependencies": ["missing"]}
        )
    assert response.status_code == 400
    assert "unknown dependency" in response.json()["detail"]


def test_the_run_endpoint_drains_the_queue_through_the_real_agent(tmp_path) -> None:
    with make_client(tmp_path) as client:
        task = client.post("/api/tasks", json={"subject": "Say hi"}).json()

        summary = client.post("/api/orchestrator/run", json={}).json()
        assert summary["dispatched"] == 1
        assert summary["completed"] == 1
        assert summary["refused"] is None

        stored = client.get(f"/api/tasks/{task['id']}").json()
        assert stored["status"] == "completed"
        assert stored["output"] == "Atlas reporting."
        assert stored["prompt_tokens"] == 300
        assert stored["cost_bnd"] > 0
        assert stored["routing_reason"]

        # Nothing left to do: a second drain dispatches nothing and costs nothing.
        again = client.post("/api/orchestrator/run", json={}).json()
        assert again["dispatched"] == 0
        assert again["cost_bnd"] == 0

        status = client.get("/api/orchestrator/status").json()
        assert status["busy"] is False
        assert status["agents"] == ["atlas"]
        assert status["known_agents"] == [{"name": "atlas", "enabled": True}]

        ledger = client.get("/api/budget/requests").json()["requests"]
        assert ledger[0]["task_id"] == task["id"], "the ledger row names the task it paid for"


def test_the_run_endpoint_reports_a_stop_refusal(tmp_path) -> None:
    with make_client(tmp_path) as client:
        task = client.post("/api/tasks", json={"subject": "blocked"}).json()
        client.post("/api/system/emergency-stop", json={"reason": "runaway spending"})

        summary = client.post("/api/orchestrator/run", json={}).json()

        assert summary["dispatched"] == 0
        assert "emergency stop" in summary["refused"]
        assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "queued"


def test_without_a_key_the_run_reports_no_executor(tmp_path) -> None:
    with make_client(tmp_path, api_key="") as client:
        client.post("/api/tasks", json={"subject": "nobody home"})
        summary = client.post("/api/orchestrator/run", json={}).json()
    assert summary["dispatched"] == 0
    assert "No agent executor" in summary["refused"]
