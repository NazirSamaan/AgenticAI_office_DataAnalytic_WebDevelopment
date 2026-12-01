"""Background worker: drain eligible tasks on a timer.

Design constraints from the acceptance brief:

* Cost of idling: **zero tokens**. A tick with no ready task performs only a
  local SQLite count and never touches the LLM.
* Automatic: it wakes on a timer and can be woken immediately when a task is
  created; it drains whatever is eligible.
* Respects the control plane and budget because it calls the same
  `Orchestrator.drain()` as the HTTP endpoint.
* No unbounded loop: one drain per tick, bounded by the engine's own limits.
* Objectives run synchronously through the API; while one is running the worker
  is suspended so it cannot race the explicit drain (and vice versa).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from app.orchestrator.engine import Orchestrator
from app.orchestrator.tasks import TaskStore

logger = logging.getLogger("nexus.worker")


class OrchestrationWorker:
    def __init__(
        self,
        *,
        orchestrator: Orchestrator,
        store: TaskStore,
        tick_seconds: float = 20.0,
    ) -> None:
        self.orchestrator = orchestrator
        self.store = store
        self.tick_seconds = max(0.01, float(tick_seconds))
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._suspended = 0
        self._draining = False
        self.ticks = 0
        self.last_tick: str | None = None
        self.last_summary: dict[str, Any] | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="nexus-orchestration-worker")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._task, timeout=10)
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def suspended(self) -> bool:
        return self._suspended > 0

    @contextlib.asynccontextmanager
    async def suspended_while(self) -> AsyncIterator[None]:
        """Keep the worker away from the queue while a caller owns it."""
        self._suspended += 1
        try:
            while self._draining:
                await asyncio.sleep(0.05)
            yield
        finally:
            self._suspended -= 1
            self.wake()

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #
    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "suspended": self.suspended,
            "tick_seconds": self.tick_seconds,
            "ticks": self.ticks,
            "last_tick": self.last_tick,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ #
    # loop
    # ------------------------------------------------------------------ #
    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self._tick()
            except asyncio.CancelledError:  # pragma: no cover - shutdown path
                raise
            except Exception as exc:  # noqa: BLE001 - a worker must not die silently
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                logger.exception("orchestration worker tick failed")

            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def _tick(self) -> None:
        self.ticks += 1
        self.last_tick = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if self._stop.is_set() or self._suspended > 0:
            return
        # Zero-token idle check: no ready task means no engine call at all.
        if self.store.counts().get("ready", 0) == 0:
            return
        if self.orchestrator.busy:
            return

        self._draining = True
        try:
            summary = await self.orchestrator.drain()
            self.last_summary = {
                "dispatched": summary.get("dispatched"),
                "completed": summary.get("completed"),
                "failed": summary.get("failed"),
                "retried": summary.get("retried"),
                "expired": summary.get("expired"),
                "refused": summary.get("refused"),
                "cost_bnd": summary.get("cost_bnd"),
            }
        finally:
            self._draining = False
