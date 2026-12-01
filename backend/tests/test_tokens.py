from __future__ import annotations

from app.llm.tokens import estimate_messages, estimate_tokens, estimate_tools


def test_estimate_tokens_is_zero_for_empty() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens(None) == 0


def test_estimate_tokens_over_estimates_documented_ratio() -> None:
    text = "a" * 300  # ~90-100 tokens by DeepSeek's own ratio
    estimate = estimate_tokens(text)
    assert estimate >= 90
    assert estimate <= 150


def test_estimate_is_monotonic() -> None:
    assert estimate_tokens("x" * 100) < estimate_tokens("x" * 200)


def test_messages_include_per_message_overhead() -> None:
    one = estimate_messages([{"role": "user", "content": "hello"}])
    two = estimate_messages(
        [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    )
    assert two > one


def test_tools_estimate_grows_with_catalog() -> None:
    tool = {
        "type": "function",
        "function": {"name": "get_x", "description": "d", "parameters": {"type": "object"}},
    }
    assert estimate_tools([]) == 0
    assert estimate_tools([tool]) > 0
    assert estimate_tools([tool, tool]) > estimate_tools([tool])
