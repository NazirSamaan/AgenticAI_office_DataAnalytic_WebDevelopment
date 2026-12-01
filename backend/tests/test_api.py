from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings

FAKE_KEY = "FAKE_TEST_KEY_NOT_REAL"

USAGE = {
    "prompt_tokens": 300,
    "completion_tokens": 40,
    "prompt_cache_hit_tokens": 100,
    "prompt_cache_miss_tokens": 200,
    "completion_tokens_details": {"reasoning_tokens": 15},
    "total_tokens": 340,
}


def completion(content: str = "Atlas reporting.") -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
        "usage": USAGE,
    }


SSE = (
    'data: {"choices":[{"delta":{"content":"Atlas "}}]}\n\n'
    'data: {"choices":[{"delta":{"content":"here."}}]}\n\n'
    'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
    '"usage":{"prompt_tokens":300,"completion_tokens":40,'
    '"prompt_cache_hit_tokens":100,"prompt_cache_miss_tokens":200}}\n\n'
    "data: [DONE]\n\n"
)


def handler(request: httpx.Request) -> httpx.Response:
    payload = json.loads(request.content)
    if payload.get("stream"):
        return httpx.Response(
            200, content=SSE.encode(), headers={"content-type": "text/event-stream"}
        )
    return httpx.Response(200, json=completion())


def make_client(
    tmp_path,
    *,
    api_key: str | None = FAKE_KEY,
    disable_paid_calls: bool = False,
) -> TestClient:
    settings = Settings(
        deepseek_api_key=api_key if api_key is not None else "",
        nexus_data_dir=tmp_path,
        nexus_allow_no_key=True,
        nexus_disable_paid_calls=disable_paid_calls,
        nexus_worker_enabled=False,
    )
    app = create_app(settings, transport=httpx.MockTransport(handler))
    return TestClient(app)


def test_health_reports_key_present(tmp_path) -> None:
    with make_client(tmp_path) as client:
        data = client.get("/health").json()
    assert data["status"] == "ok"
    assert data["key_present"] is True


def test_chat_endpoint_returns_cost_routing_and_usage(tmp_path) -> None:
    with make_client(tmp_path) as client:
        response = client.post("/api/atlas/chat", json={"message": "Status?"})
        assert response.status_code == 200
        data = response.json()

        assert data["reply"] == "Atlas reporting."
        assert data["conversation_id"]
        assert data["routing"]["model"] == "deepseek-flash"
        assert data["routing"]["thinking"] is False
        assert data["routing"]["reason"]
        assert data["cost_bnd"] > 0
        assert data["usage"]["reasoning_tokens"] == 15

        ledger = client.get("/api/budget/requests").json()["requests"]
        assert len(ledger) == 1
        assert ledger[0]["model"] == "deepseek-flash"
        assert ledger[0]["routing_reason"]
        assert ledger[0]["reasoning_tokens"] == 15
        assert ledger[0]["status"] == "ok"

        budget = client.get("/api/budget/status").json()
        assert budget["month_spend_bnd"] > 0
        assert budget["reserved_bnd"] == 0


def test_stream_endpoint_emits_sse_events(tmp_path) -> None:
    with make_client(tmp_path) as client:
        with client.stream("POST", "/api/atlas/stream", json={"message": "Say hello"}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            raw = "".join(response.iter_text())

    events = [
        json.loads(line[len("data: ") :])
        for line in raw.splitlines()
        if line.startswith("data: ")
    ]
    types = [event["type"] for event in events]
    assert types[0] == "routing"
    # The UI reads the nested object; a flat-only event left the chat bubble
    # with no routing chip and no token/cost footer.
    assert events[0]["routing"]["model"] == "deepseek-flash"
    assert events[0]["routing"]["thinking"] is False
    assert events[0]["routing"]["reason"]
    assert events[0]["model"] == "deepseek-flash"
    assert "delta" in types
    assert types[-1] == "done"
    assert events[-1]["reply"] == "Atlas here."
    assert events[-1]["cost_bnd"] > 0
    assert events[-1]["routing"]["model"] == "deepseek-flash"


def test_missing_key_returns_503_without_leaking_anything(tmp_path) -> None:
    with make_client(tmp_path, api_key=None) as client:
        response = client.post("/api/atlas/chat", json={"message": "hi"})
        assert response.status_code == 503
        assert "DEEPSEEK_API_KEY" in response.json()["detail"]
        assert client.get("/health").json()["key_present"] is False


def test_unknown_conversation_is_404(tmp_path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/api/atlas/conversations/does-not-exist")
    assert response.status_code == 404


def test_conversation_history_is_readable(tmp_path) -> None:
    with make_client(tmp_path) as client:
        first = client.post("/api/atlas/chat", json={"message": "One"}).json()
        client.post(
            "/api/atlas/chat",
            json={"message": "Two", "conversation_id": first["conversation_id"]},
        )
        detail = client.get(f"/api/atlas/conversations/{first['conversation_id']}").json()
        listing = client.get("/api/atlas/conversations").json()["conversations"]

    assert [m["role"] for m in detail["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert detail["conversation"]["message_count"] == 4
    assert len(listing) == 1


def test_profile_endpoint_exposes_charter_config(tmp_path) -> None:
    with make_client(tmp_path) as client:
        data = client.get("/api/atlas/profile").json()
    assert data["name"] == "atlas"
    assert data["role"] == "CEO"
    assert data["allowed_tools"] == []
    assert "send_email" in data["forbidden_actions"]
    assert "Preferences:" in data["memory"]


# --------------------------------------------------------------------------- #
# routing policy through the real endpoint
# --------------------------------------------------------------------------- #
def test_hard_architecture_task_goes_to_pro_and_logs_why(tmp_path) -> None:
    payloads: list[dict] = []

    def recording(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return handler(request)

    from app.main import create_app as build_app

    settings = Settings(
        deepseek_api_key=FAKE_KEY, nexus_data_dir=tmp_path, nexus_allow_no_key=True
    )
    app = build_app(settings, transport=httpx.MockTransport(recording))
    with TestClient(app) as client:
        data = client.post(
            "/api/atlas/chat",
            json={
                "message": "Design the multi-agent architecture",
                "complexity": "hard",
                "task_kind": "architecture_design",
            },
        ).json()
        ledger = client.get("/api/budget/requests").json()["requests"]

    assert data["routing"]["model"] == "deepseek-v4-pro"
    assert data["routing"]["reasoning_effort"] == "high"
    assert "architecture_design" in data["routing"]["reason"]

    assert payloads[0]["model"] == "deepseek-v4-pro"
    assert payloads[0]["thinking"] == {"type": "enabled"}
    assert payloads[0]["reasoning_effort"] == "high"

    # The justification is persisted, so no Pro call exists without a reason.
    assert ledger[0]["model"] == "deepseek-v4-pro"
    assert ledger[0]["routing_reason"] == data["routing"]["reason"]
    assert "qualifies and budget allows" in ledger[0]["routing_reason"]


def test_routine_chat_never_sends_reasoning_effort_even_if_marked_critical(tmp_path) -> None:
    payloads: list[dict] = []

    def recording(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return handler(request)

    from app.main import create_app as build_app

    settings = Settings(
        deepseek_api_key=FAKE_KEY, nexus_data_dir=tmp_path, nexus_allow_no_key=True
    )
    app = build_app(settings, transport=httpx.MockTransport(recording))
    with TestClient(app) as client:
        data = client.post(
            "/api/atlas/chat",
            json={"message": "hello", "complexity": "routine", "critical": True},
        ).json()

    assert data["routing"]["model"] == "deepseek-flash"
    assert data["routing"]["thinking"] is False
    assert data["routing"]["reasoning_effort"] is None
    assert payloads[0]["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payloads[0]

# --------------------------------------------------------------------------- #
# control plane: emergency stop, agent pause, audit trail
# --------------------------------------------------------------------------- #
def test_system_status_starts_clear(tmp_path) -> None:
    with make_client(tmp_path) as client:
        data = client.get("/api/system/status").json()

    assert data["emergency_stop"]["active"] is False
    assert data["paid_calls_allowed"] is True
    assert data["key_present"] is True
    names = [agent["name"] for agent in data["agents"]]
    assert "atlas" in names
    assert all(agent["paused"] is False for agent in data["agents"])


def test_emergency_stop_blocks_chat_and_is_audited(tmp_path) -> None:
    with make_client(tmp_path) as client:
        engaged = client.post(
            "/api/system/emergency-stop",
            json={"reason": "runaway spending in a loop"},
        )
        assert engaged.status_code == 200
        assert engaged.json()["controls"]["enabled"] is True

        refused = client.post("/api/atlas/chat", json={"message": "still there?"})
        assert refused.status_code == 400
        assert refused.json()["error"] == "EmergencyStopActive"
        assert "runaway spending" in refused.json()["detail"]

        # Nothing was charged while the stop was engaged.
        assert client.get("/api/budget/requests").json()["requests"] == []
        assert client.get("/api/budget/status").json()["month_spend_bnd"] == 0

        released = client.post(
            "/api/system/resume", json={"reason": "loop fixed and reviewed"}
        )
        assert released.json()["controls"]["enabled"] is False

        allowed = client.post("/api/atlas/chat", json={"message": "back?"})
        assert allowed.status_code == 200
        assert allowed.json()["reply"] == "Atlas reporting."

        audit = client.get("/api/audit").json()
        actions = [entry["action"] for entry in reversed(audit["entries"])]

    assert actions == [
        "emergency_stop.engage",
        "atlas.chat",   # refused while stopped
        "emergency_stop.release",
        "atlas.chat",   # allowed after release
    ]
    assert audit["chain"]["valid"] is True


def test_pause_and_resume_a_single_agent(tmp_path) -> None:
    with make_client(tmp_path) as client:
        paused = client.post(
            "/api/agents/atlas/pause", json={"reason": "reviewing output quality"}
        )
        assert paused.status_code == 200

        refused = client.post("/api/atlas/chat", json={"message": "hello"})
        assert refused.status_code == 400
        assert refused.json()["error"] == "AgentPaused"

        status = client.get("/api/system/status").json()
        atlas = next(a for a in status["agents"] if a["name"] == "atlas")
        assert atlas["paused"] is True
        assert atlas["reason"] == "reviewing output quality"

        resumed = client.post(
            "/api/agents/atlas/resume", json={"reason": "review complete"}
        )
        assert resumed.json()["controls"]["enabled"] is False

        ok = client.post("/api/atlas/chat", json={"message": "hello again"})
        assert ok.status_code == 200


def test_unknown_agent_pause_is_404(tmp_path) -> None:
    with make_client(tmp_path) as client:
        response = client.post(
            "/api/agents/nobody/pause", json={"reason": "does not exist"}
        )
    assert response.status_code == 404


def test_a_control_change_needs_a_real_reason(tmp_path) -> None:
    with make_client(tmp_path) as client:
        short = client.post("/api/system/emergency-stop", json={"reason": "x"})
        empty = client.post("/api/system/emergency-stop", json={})
    assert short.status_code == 422
    assert empty.status_code == 422


def test_successful_chat_turn_is_audited_with_cost_metadata(tmp_path) -> None:
    with make_client(tmp_path) as client:
        client.post("/api/atlas/chat", json={"message": "status please"})
        audit = client.get("/api/audit").json()

    entry = audit["entries"][0]
    assert entry["action"] == "atlas.chat"
    assert entry["outcome"] == "ok"
    assert entry["actor"] == "founder"
    assert entry["metadata"]["model"] == "deepseek-flash"
    assert entry["metadata"]["reasoning_tokens"] == 15
    assert entry["metadata"]["cost_bnd"] > 0
    assert entry["metadata"]["prompt_tokens"] == 300
    assert audit["chain"]["valid"] is True


def test_audit_verify_endpoint_reports_the_chain_head(tmp_path) -> None:
    with make_client(tmp_path) as client:
        client.post("/api/atlas/chat", json={"message": "one"})
        verify = client.get("/api/audit/verify").json()

    assert verify["valid"] is True
    assert verify["checked"] == 1
    assert len(verify["head"]) == 64


def test_stream_refusal_is_reported_as_an_sse_error(tmp_path) -> None:
    with make_client(tmp_path) as client:
        client.post("/api/system/emergency-stop", json={"reason": "stop for test"})
        with client.stream("POST", "/api/atlas/stream", json={"message": "hi"}) as response:
            raw = "".join(response.iter_text())

    events = [
        json.loads(line[len("data: ") :])
        for line in raw.splitlines()
        if line.startswith("data: ")
    ]
    assert events[0]["type"] == "error"
    assert events[0]["error"] == "EmergencyStopActive"
    assert "nothing was charged" in events[0]["detail"]

# --------------------------------------------------------------------------- #
# a refused turn must leave nothing behind
# --------------------------------------------------------------------------- #
def test_paused_agent_leaves_no_half_persisted_turn(tmp_path) -> None:
    with make_client(tmp_path) as client:
        client.post("/api/agents/atlas/pause", json={"reason": "no work while paused"})
        refused = client.post("/api/atlas/chat", json={"message": "answer me anyway"})
        assert refused.status_code == 400

        conversations = client.get("/api/atlas/conversations").json()["conversations"]

    assert conversations == [], "a refused turn must not create a conversation"

    import sqlite3

    with sqlite3.connect(tmp_path / "nexus.db") as conn:
        messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        ledger = conn.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0]
    assert messages == 0
    assert ledger == 0


def test_kill_switch_refusal_is_audited_and_persists_nothing(tmp_path) -> None:
    with make_client(tmp_path, disable_paid_calls=True) as client:
        refused = client.post("/api/atlas/chat", json={"message": "spend nothing"})
        assert refused.status_code == 400
        assert refused.json()["error"] == "PaidCallsDisabled"

        audit = client.get("/api/audit").json()
        conversations = client.get("/api/atlas/conversations").json()["conversations"]

    assert conversations == []
    entry = audit["entries"][0]
    assert entry["action"] == "atlas.chat"
    assert entry["outcome"] == "refused"
    assert "PaidCallsDisabled" not in entry["detail"]  # the message, not the class name
    assert "disabled" in entry["detail"]
    assert audit["chain"]["valid"] is True
