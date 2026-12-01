"""Response and usage types shared by the LLM service, ledger and API layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_api(cls, raw: dict[str, Any] | None) -> "Usage":
        """Parse DeepSeek's usage block.

        Cache fields documented in Context Caching:
          prompt_cache_hit_tokens / prompt_cache_miss_tokens
        """
        raw = raw or {}
        prompt = int(raw.get("prompt_tokens") or 0)
        hit = int(raw.get("prompt_cache_hit_tokens") or 0)
        miss = raw.get("prompt_cache_miss_tokens")
        if miss is None:
            miss = max(prompt - hit, 0)
        details = raw.get("completion_tokens_details") or {}
        completion = int(raw.get("completion_tokens") or 0)
        return cls(
            prompt_tokens=prompt,
            completion_tokens=completion,
            cache_hit_tokens=hit,
            cache_miss_tokens=int(miss),
            reasoning_tokens=int(details.get("reasoning_tokens") or 0),
            total_tokens=int(raw.get("total_tokens") or (prompt + completion)),
        )

    def merge(self, other: "Usage") -> "Usage":
        return Usage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cache_hit_tokens=self.cache_hit_tokens + other.cache_hit_tokens,
            cache_miss_tokens=self.cache_miss_tokens + other.cache_miss_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


@dataclass
class LLMResponse:
    content: str
    model: str
    usage: Usage
    cost_usd: float = 0.0
    cost_bnd: float = 0.0
    peak: bool = False
    latency_ms: int = 0
    finish_reason: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    reservation_id: str | None = None
    status: str = "ok"


@dataclass
class StreamEvent:
    """One event in a streamed chat response.

    kind: delta | reasoning | tool_call | usage | done | error
    """

    kind: str
    text: str = ""
    usage: Usage | None = None
    cost_bnd: float = 0.0
    finish_reason: str | None = None
    error: str | None = None
