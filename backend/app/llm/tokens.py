"""Local, offline token estimation.

DeepSeek documents ~0.3 tokens per English character (~3.33 chars per token).
We deliberately over-estimate (fewer chars per token + safety factor) because
this number is used to reserve budget before a request is sent: an under-estimate
could let a request exceed the hard cap.

The API's returned usage is always the source of truth for billing; this is only
for pre-flight reservation and for streaming responses that report no usage.
"""

from __future__ import annotations

import json
import math
from typing import Any, Iterable

CHARS_PER_TOKEN = 3.0
SAFETY_FACTOR = 1.15
PER_MESSAGE_OVERHEAD = 4
REQUEST_OVERHEAD = 8


def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    return int(math.ceil((len(text) / CHARS_PER_TOKEN) * SAFETY_FACTOR))


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False)


def estimate_messages(messages: Iterable[dict[str, Any]]) -> int:
    total = REQUEST_OVERHEAD
    for message in messages:
        total += PER_MESSAGE_OVERHEAD
        total += estimate_tokens(_content_to_text(message.get("content")))
        if message.get("reasoning_content"):
            total += estimate_tokens(_content_to_text(message.get("reasoning_content")))
        if message.get("tool_calls"):
            total += estimate_tokens(json.dumps(message["tool_calls"], ensure_ascii=False))
    return total


def estimate_tools(tools: list[dict[str, Any]] | None) -> int:
    if not tools:
        return 0
    return estimate_tokens(json.dumps(tools, ensure_ascii=False)) + 12 * len(tools)
