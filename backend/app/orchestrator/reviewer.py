"""Evidence-based review of deliverable files.

The previous reviewer judged 1 200-character excerpts and called a complete
document "truncated". This reviewer is deliberately different:

* it reads the real files from disk, records their size and SHA-256, and maps
  each file to the task that produced it;
* it refuses to run a paid review when the evidence is incomplete (missing
  file, empty file, hash mismatch, identifier inconsistency) — it can never
  return `pass` on incomplete evidence;
* oversized sets are split into bounded blocks, every block is reviewed, and
  coverage is tracked. If any block cannot be reviewed the verdict is never
  `pass`, and the limitation is reported explicitly;
* the model is told exactly which characters and files it is seeing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agents.planner import AtlasPlanner
from app.db.audit import AuditLog
from app.deliverables import DeliverableAudit, DeliverableFile, load_deliverables
from app.errors import NexusError
from app.orchestrator.tasks import TaskStore
from app.projects import ProjectStore

REVIEW_MAX_CHARS = 24_000


@dataclass
class _Chunk:
    label: str
    text: str
    file_names: list[str]
    chars: int


@dataclass
class _ReviewState:
    verdicts: list[str] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str | None = None
    reviewed_chars: int = 0
    limitations: list[str] = field(default_factory=list)


class DeliverableReviewer:
    def __init__(
        self,
        *,
        planner: AtlasPlanner,
        projects: ProjectStore,
        tasks: TaskStore,
        deliveries_dir: Path,
        audit: AuditLog | None = None,
        max_chars: int = REVIEW_MAX_CHARS,
    ) -> None:
        self.planner = planner
        self.projects = projects
        self.tasks = tasks
        self.deliveries_dir = Path(deliveries_dir)
        self.audit = audit
        self.max_chars = max_chars

    # ------------------------------------------------------------------ #
    # public
    # ------------------------------------------------------------------ #
    async def review_project(
        self,
        project_id: str,
        *,
        expected_hashes: dict[str, str] | None = None,
        max_cost_bnd: float | None = None,
    ) -> dict[str, Any]:
        project = self.projects.require(project_id)
        project_dir = self.deliveries_dir / project_id
        listed = self.tasks.list(project_id=project_id, limit=200)
        completed = [
            task
            for task in listed
            if task["status"] == "completed" and str(task.get("output") or "").strip()
        ]
        audit = load_deliverables(
            project_dir,
            expected_task_ids=[task["id"] for task in completed],
            expected_hashes=expected_hashes,
        )

        if audit.issues or not audit.files:
            return self._incomplete(
                project_id,
                project["objective"],
                audit,
                "Review not run: the delivered evidence is incomplete.",
            )

        chunks = self._chunks(audit.files)
        acceptance = self._acceptance(completed)
        state = _ReviewState()

        for index, chunk in enumerate(chunks, start=1):
            spent = round(sum(state.costs), 10)
            if max_cost_bnd is not None and spent >= max_cost_bnd:
                state.limitations.append(
                    f"stopped after block {index - 1}/{len(chunks)}: cost cap "
                    f"BND {max_cost_bnd:.4f} reached"
                )
                break
            try:
                spend_before = self.planner.budget.snapshot().month_spend_bnd
                result = await self.planner.review_evidence(
                    project["objective"],
                    acceptance,
                    chunk.text,
                    label=f"block {index}/{len(chunks)} — {chunk.label}",
                    covered_chars=chunk.chars,
                    total_chars=audit.total_chars,
                    file_names=chunk.file_names,
                )
            except NexusError as exc:
                # A failed/refused call may still have cost money; count the
                # ledger delta so the evidence reports the real spend.
                delta = round(
                    max(
                        0.0,
                        self.planner.budget.snapshot().month_spend_bnd - spend_before,
                    ),
                    10,
                )
                if delta:
                    state.costs.append(delta)
                state.limitations.append(
                    f"block {index}/{len(chunks)} could not be reviewed: "
                    f"{type(exc).__name__}: {str(exc)[:200]}"
                )
                break
            review = result["review"]
            reviewer = result["reviewer"]
            state.verdicts.append(str(review.get("verdict") or "needs_revision"))
            state.summaries.append(str(review.get("summary") or ""))
            state.findings.extend(list(review.get("findings") or []))
            state.costs.append(float(reviewer.get("cost_bnd") or 0.0))
            state.prompt_tokens += int(reviewer.get("prompt_tokens") or 0)
            state.completion_tokens += int(reviewer.get("completion_tokens") or 0)
            state.model = reviewer.get("model") or state.model
            state.reviewed_chars += chunk.chars

        complete = len(state.verdicts) == len(chunks) and len(chunks) > 0
        verdict = self._verdict(state, complete)
        summary = self._summary(state, verdict, complete, len(chunks))
        findings = self._findings(state, complete)
        evidence = self._evidence(audit, state, len(chunks), complete)
        reviewer = {
            "model": state.model,
            "prompt_tokens": state.prompt_tokens,
            "completion_tokens": state.completion_tokens,
            "cost_bnd": round(sum(state.costs), 10),
        }
        result = {
            "project_id": project_id,
            "verdict": verdict,
            "summary": summary,
            "findings": findings,
            "evidence": evidence,
            "reviewer": reviewer,
            "forced": False,
        }
        self._record(project_id, result)
        return result

    # ------------------------------------------------------------------ #
    # assembly
    # ------------------------------------------------------------------ #
    def _chunks(self, files: list[DeliverableFile]) -> list[_Chunk]:
        blocks: list[tuple[str, str, int]] = []
        for item in files:
            header = f"### FILE: {item.path.name} (task {item.task_id})"
            text = f"{header}\n{item.text}"
            if len(text) <= self.max_chars:
                blocks.append((item.path.name, text, len(item.text)))
                continue
            # Split one oversized file at line boundaries; every character is
            # still covered exactly once.
            part = 0
            buffer: list[str] = []
            size = 0
            for line in item.text.splitlines(keepends=True):
                if size + len(line) > self.max_chars and buffer:
                    part += 1
                    blocks.append(
                        (f"{item.path.name} part {part}", "".join(buffer), size)
                    )
                    buffer, size = [], 0
                buffer.append(line)
                size += len(line)
            if buffer:
                part += 1
                blocks.append((f"{item.path.name} part {part}", "".join(buffer), size))

        chunks: list[_Chunk] = []
        current_text: list[str] = []
        current_names: list[str] = []
        current_chars = 0
        for name, text, chars in blocks:
            if current_text and current_chars + chars > self.max_chars:
                chunks.append(
                    _Chunk(
                        label=", ".join(current_names),
                        text="\n\n".join(current_text),
                        file_names=list(current_names),
                        chars=current_chars,
                    )
                )
                current_text, current_names, current_chars = [], [], 0
            current_text.append(text)
            current_names.append(name)
            current_chars += chars
        if current_text:
            chunks.append(
                _Chunk(
                    label=", ".join(current_names),
                    text="\n\n".join(current_text),
                    file_names=list(current_names),
                    chars=current_chars,
                )
            )
        return chunks

    @staticmethod
    def _acceptance(completed: list[dict[str, Any]]) -> list[str]:
        criteria: list[str] = []
        for task in completed:
            description = str(task.get("description") or "")
            marker = "Acceptance criteria:"
            if marker in description:
                block = description.split(marker, 1)[1]
                for line in block.splitlines():
                    if line.strip().startswith("-"):
                        criteria.append(line.strip()[2:].strip()[:300])
            elif description:
                criteria.append(description[:300])
        return criteria[:20]

    # ------------------------------------------------------------------ #
    # verdict policy
    # ------------------------------------------------------------------ #
    @staticmethod
    def _verdict(state: _ReviewState, complete: bool) -> str:
        if not complete or not state.verdicts:
            return "needs_revision"
        if "fail" in state.verdicts:
            return "fail"
        if "needs_revision" in state.verdicts:
            return "needs_revision"
        return "pass"

    @staticmethod
    def _summary(
        state: _ReviewState, verdict: str, complete: bool, chunks: int
    ) -> str:
        parts = " ".join(item for item in state.summaries if item).strip()
        if not complete:
            parts = (
                f"Incomplete review: {len(state.verdicts)} of {chunks} evidence blocks "
                f"were reviewed, so no approval is possible. {parts}"
            ).strip()
        return parts or f"Review finished with verdict {verdict}."

    @staticmethod
    def _findings(state: _ReviewState, complete: bool) -> list[dict[str, Any]]:
        findings = [dict(item) for item in state.findings][:8]
        if not complete:
            findings.insert(
                0,
                {
                    "task_index": 0,
                    "issue": "Review did not cover all delivered evidence.",
                    "required_fix": "Re-run the review with the complete delivered files.",
                },
            )
        return findings

    def _evidence(
        self,
        audit: DeliverableAudit,
        state: _ReviewState,
        chunks: int,
        complete: bool,
    ) -> dict[str, Any]:
        return {
            "files": [item.as_evidence() for item in audit.files],
            "total_chars": audit.total_chars,
            "reviewed_chars": state.reviewed_chars,
            "blocks": chunks,
            "blocks_reviewed": len(state.verdicts),
            "complete": complete,
            "limitations": list(state.limitations),
        }

    def _incomplete(
        self,
        project_id: str,
        objective: str,
        audit: DeliverableAudit,
        summary: str,
    ) -> dict[str, Any]:
        result = {
            "project_id": project_id,
            "verdict": "needs_revision",
            "summary": summary,
            "findings": [
                {
                    "task_index": 0,
                    "issue": issue,
                    "required_fix": "Deliver complete, consistent files before review.",
                }
                for issue in audit.issues
            ]
            or [
                {
                    "task_index": 0,
                    "issue": "No deliverable files were found.",
                    "required_fix": "Deliver the required files.",
                }
            ],
            "evidence": {
                "files": [item.as_evidence() for item in audit.files],
                "total_chars": audit.total_chars,
                "reviewed_chars": 0,
                "blocks": 0,
                "blocks_reviewed": 0,
                "complete": False,
                "limitations": ["review not run: evidence incomplete"],
            },
            "reviewer": {
                "model": None,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_bnd": 0.0,
            },
            "forced": True,
        }
        self._record(project_id, result)
        return result

    def _record(self, project_id: str, result: dict[str, Any]) -> None:
        if self.audit is not None:
            try:
                self.audit.record(
                    actor="atlas",
                    action="project.review",
                    target=project_id,
                    outcome="ok" if result["verdict"] == "pass" else "refused",
                    detail=result["summary"][:400],
                    metadata={
                        "verdict": result["verdict"],
                        "forced": result["forced"],
                        "complete": result["evidence"]["complete"],
                        "files": len(result["evidence"]["files"]),
                        "cost_bnd": result["reviewer"]["cost_bnd"],
                    },
                )
            except Exception:  # noqa: BLE001 - auditing must not block the review
                pass
