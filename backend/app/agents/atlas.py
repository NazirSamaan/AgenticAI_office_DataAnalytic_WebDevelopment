"""Atlas — the CEO agent service.

Chat is event-driven: a message arrives, Atlas answers, nothing runs while idle.
Routine chat is routed to Flash with thinking off; the router logs (and the
ledger stores) the reason behind every model/effort choice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator

from app.agents.profile import AgentProfile
from app.db.audit import AuditLog
from app.db.conversations import ConversationStore
from app.errors import ConversationNotFound, NexusError
from app.llm.client import LLMService
from app.llm.router import ModelRouter
from app.llm.types import Usage

logger = logging.getLogger("nexus.atlas")


def usage_dict(usage: Usage) -> dict[str, int]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "cache_hit_tokens": usage.cache_hit_tokens,
        "cache_miss_tokens": usage.cache_miss_tokens,
        # Reasoning tokens are reported separately for visibility, but they are
        # already included inside completion_tokens and are never billed twice.
        "reasoning_tokens": usage.reasoning_tokens,
        "total_tokens": usage.total_tokens,
    }


@dataclass
class ChatResult:
    conversation_id: str
    reply: str
    routing: dict[str, Any]
    usage: dict[str, int]
    cost_bnd: float
    model: str
    reasoning: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "reply": self.reply,
            "reasoning": self.reasoning,
            "routing": self.routing,
            "usage": self.usage,
            "cost_bnd": self.cost_bnd,
            "model": self.model,
        }


class AtlasService:
    def __init__(
        self,
        *,
        llm: LLMService,
        profile: AgentProfile,
        store: ConversationStore,
        router: ModelRouter,
        audit: AuditLog | None = None,
    ) -> None:
        self.llm = llm
        self.profile = profile
        self.store = store
        self.router = router
        self.audit = audit

    # ------------------------------------------------------------------ #
    # audit
    # ------------------------------------------------------------------ #
    def _audit(
        self,
        *,
        action: str,
        target: str | None,
        outcome: str,
        detail: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                actor="founder",
                action=action,
                target=target,
                outcome=outcome,
                detail=detail,
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - auditing must not break the reply
            logger.exception("audit write failed for %s", action)

    # ------------------------------------------------------------------ #
    # prompt assembly
    # ------------------------------------------------------------------ #
    def _start(self, message: str, conversation_id: str | None) -> tuple[str, list[dict[str, str]]]:
        if conversation_id:
            if not self.store.exists(conversation_id):
                raise ConversationNotFound(f"Unknown conversation: {conversation_id}")
            cid = conversation_id
        else:
            cid = self.store.create(title=message.strip()[:60])

        history = self.store.history(cid, limit=self.profile.history_limit)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": self.profile.build_system_prompt()}
        ]
        messages.extend(history)
        messages.append({"role": "user", "content": message})
        self.store.append(cid, role="user", content=message)
        return cid, messages

    def _persist_assistant(
        self,
        cid: str,
        *,
        reply: str,
        reasoning: str | None,
        model: str,
        routing_reason: str,
        usage: Usage,
        cost_bnd: float,
    ) -> None:
        self.store.append(
            cid,
            role="assistant",
            content=reply,
            reasoning=reasoning,
            model=model,
            routing_reason=routing_reason,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cache_hit_tokens=usage.cache_hit_tokens,
            cache_miss_tokens=usage.cache_miss_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cost_bnd=cost_bnd,
        )

    # ------------------------------------------------------------------ #
    # chat (non-streaming)
    # ------------------------------------------------------------------ #
    async def chat(
        self,
        *,
        message: str,
        conversation_id: str | None = None,
        complexity: str = "routine",
        task_kind: str = "chat",
        critical: bool = False,
    ) -> ChatResult:
        # Refuse before creating a conversation, so a stopped system does not
        # leave a persisted turn that was never answered. The check sits inside
        # the try so the refusal itself is audited.
        cid: str | None = conversation_id
        try:
            self.llm.check_can_pay(self.profile.name)

            decision = self.router.route(
                complexity=complexity, task_kind=task_kind, critical=critical
            )
            cid, messages = self._start(message, conversation_id)

            response = await self.llm.complete(
                agent=self.profile.name,
                messages=messages,
                max_tokens=self.profile.max_tokens,
                model=decision.model,
                thinking=decision.thinking,
                reasoning_effort=decision.reasoning_effort,
                critical=critical,
                routing_reason=decision.reason,
            )
            self._persist_assistant(
                cid,
                reply=response.content,
                reasoning=response.reasoning_content,
                model=decision.model,
                routing_reason=decision.reason,
                usage=response.usage,
                cost_bnd=response.cost_bnd,
            )
        except NexusError as exc:
            self._audit(
                action="atlas.chat",
                target=cid,
                outcome="refused",
                detail=str(exc)[:500],
                metadata={"complexity": complexity, "critical": critical},
            )
            raise

        self._audit(
            action="atlas.chat",
            target=cid,
            outcome="ok",
            detail=f"{decision.model}: {decision.reason}",
            metadata={
                "model": decision.model,
                "thinking": decision.thinking,
                "reasoning_effort": decision.reasoning_effort,
                "complexity": complexity,
                "critical": critical,
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "reasoning_tokens": response.usage.reasoning_tokens,
                "cost_bnd": response.cost_bnd,
            },
        )
        return ChatResult(
            conversation_id=cid,
            reply=response.content,
            routing=decision.as_dict(),
            usage=usage_dict(response.usage),
            cost_bnd=response.cost_bnd,
            model=decision.model,
            reasoning=response.reasoning_content,
        )

    # ------------------------------------------------------------------ #
    # chat (streaming, SSE-ready event dicts)
    # ------------------------------------------------------------------ #
    async def stream(
        self,
        *,
        message: str,
        conversation_id: str | None = None,
        complexity: str = "routine",
        task_kind: str = "chat",
        critical: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        cid: str | None = conversation_id
        decision = None
        try:
            self.llm.check_can_pay(self.profile.name)

            decision = self.router.route(
                complexity=complexity, task_kind=task_kind, critical=critical
            )
            cid, messages = self._start(message, conversation_id)
            yield {
                "type": "routing",
                "conversation_id": cid,
                # Flat fields for simple consumers, plus the nested object the
                # UI renders. Without the nested copy the chat bubble had no
                # routing chip and never showed tokens or cost.
                **decision.as_dict(),
                "routing": decision.as_dict(),
            }

            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            usage = Usage()
            cost_bnd = 0.0
            finish_reason: str | None = None

            async for event in self.llm.stream(
                agent=self.profile.name,
                messages=messages,
                max_tokens=self.profile.max_tokens,
                model=decision.model,
                thinking=decision.thinking,
                reasoning_effort=decision.reasoning_effort,
                critical=critical,
                routing_reason=decision.reason,
            ):
                if event.kind == "delta":
                    text_parts.append(event.text)
                    yield {"type": "delta", "text": event.text}
                elif event.kind == "reasoning":
                    reasoning_parts.append(event.text)
                    yield {"type": "reasoning", "text": event.text}
                elif event.kind == "usage":
                    if event.usage:
                        usage = event.usage
                    cost_bnd = event.cost_bnd
                elif event.kind == "done":
                    if event.usage:
                        usage = event.usage
                    cost_bnd = event.cost_bnd or cost_bnd
                    finish_reason = event.finish_reason

            reply = "".join(text_parts)
            reasoning = "".join(reasoning_parts) or None
            self._persist_assistant(
                cid,
                reply=reply,
                reasoning=reasoning,
                model=decision.model,
                routing_reason=decision.reason,
                usage=usage,
                cost_bnd=cost_bnd,
            )
        except NexusError as exc:
            self._audit(
                action="atlas.stream",
                target=cid,
                outcome="refused",
                detail=str(exc)[:500],
                metadata={"complexity": complexity, "critical": critical},
            )
            raise

        self._audit(
            action="atlas.stream",
            target=cid,
            outcome="ok",
            detail=f"{decision.model}: {decision.reason}",
            metadata={
                "model": decision.model,
                "thinking": decision.thinking,
                "reasoning_effort": decision.reasoning_effort,
                "complexity": complexity,
                "critical": critical,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "reasoning_tokens": usage.reasoning_tokens,
                "cost_bnd": cost_bnd,
            },
        )
        yield {
            "type": "done",
            "conversation_id": cid,
            "reply": reply,
            "model": decision.model,
            "routing": decision.as_dict(),
            "usage": usage_dict(usage),
            "cost_bnd": cost_bnd,
            "finish_reason": finish_reason,
        }
