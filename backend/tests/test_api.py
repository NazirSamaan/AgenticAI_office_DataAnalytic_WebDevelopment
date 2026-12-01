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


def make_client(tmp_path, *, api_key: str | None = FAKE_KEY) -> TestClient:
    settings = Settings(
        deepseek_api_key=api_key if api_key is not None else "",
        nexus_data_dir=tmp_path,
        nexus_allow_no_key=True,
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
    assert "delta" in types
    assert types[-1] == "done"
    assert events[-1]["reply"] == "Atlas here."
    assert events[-1]["cost_bnd"] > 0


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
