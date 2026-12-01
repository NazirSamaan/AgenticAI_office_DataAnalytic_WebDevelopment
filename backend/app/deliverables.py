"""Deliverable files: loading, hashing and evidence audits.

The reviewer must work from the files that were actually written, not from a
summary that hides the end of a document. This module reads every file, records
its size and SHA-256, maps it to the task that produced it, and checks the
things a reviewer should never have to guess:

* every completed task has a non-trivial deliverable file;
* the file's hash still matches the recorded hash (when one is supplied);
* checklist identifiers are defined by the delivered requirements;
* traceability matrices cite only identifiers that appear in real table rows.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

ID_PATTERN = re.compile(r"\b([A-Z]{2,5}-\d{1,4})\b")
TASK_ID_PATTERN = re.compile(r"task id:\s*([0-9a-fA-F-]{36})")
CHECKLIST_OWN_PREFIXES = ("QC-", "TC-", "CHK-", "QA-")
CHECKLIST_MARKERS = ("checklist", "qa-", "qc-")
MATRIX_MARKERS = ("trace", "matrix")
MIN_BODY_CHARS = 80


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """Hash the file's raw bytes, so it matches an external Get-FileHash."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def is_matrix(name: str, text: str) -> bool:
    lowered = f"{name} {text[:300]}".lower()
    return any(marker in lowered for marker in MATRIX_MARKERS)


def is_checklist(name: str, text: str) -> bool:
    lowered = f"{name} {text[:400]}".lower()
    return (not is_matrix(name, text)) and (
        any(marker in lowered for marker in CHECKLIST_MARKERS) or "| qc-" in lowered
    )


def table_codes(text: str) -> set[str]:
    codes: set[str] = set()
    for line in text.splitlines():
        if "|" in line:
            codes |= set(ID_PATTERN.findall(line))
    return codes


def body_of(text: str) -> str:
    """The generated output, after the file's task-id metadata header."""
    return text.split("\n\n", 1)[-1].strip() if "\n\n" in text else text.strip()


@dataclass
class DeliverableFile:
    path: Path
    task_id: str | None
    text: str
    body: str
    sha256: str
    size: int

    @property
    def bytes(self) -> int:
        return self.size

    def as_evidence(self, *, relative_to: Path | None = None) -> dict:
        path = str(self.path.relative_to(relative_to)) if relative_to else str(self.path)
        return {
            "path": path,
            "task_id": self.task_id,
            "bytes": self.bytes,
            "body_chars": len(self.body),
            "sha256": self.sha256,
        }


@dataclass
class DeliverableAudit:
    files: list[DeliverableFile] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.issues

    @property
    def total_body_chars(self) -> int:
        return sum(len(item.body) for item in self.files)

    @property
    def total_chars(self) -> int:
        return sum(len(item.text) for item in self.files)


def load_deliverables(
    project_dir: Path,
    *,
    expected_task_ids: Iterable[str] = (),
    expected_hashes: dict[str, str] | None = None,
) -> DeliverableAudit:
    project_dir = Path(project_dir)
    audit = DeliverableAudit()
    if not project_dir.is_dir():
        audit.issues.append(f"deliverable directory does not exist: {project_dir}")
        return audit

    for path in sorted(project_dir.glob("*.md")):
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        match = TASK_ID_PATTERN.search(text)
        item = DeliverableFile(
            path=path,
            task_id=match.group(1) if match else None,
            text=text,
            body=body_of(text),
            sha256=hashlib.sha256(raw).hexdigest(),
            size=len(raw),
        )
        audit.files.append(item)
        if len(item.body) < MIN_BODY_CHARS:
            audit.issues.append(f"{path.name}: body is only {len(item.body)} characters")

    if not audit.files:
        audit.issues.append("no deliverable files were found")

    # Every completed task with output must have exactly one file.
    by_task: dict[str, list[DeliverableFile]] = {}
    for item in audit.files:
        if item.task_id:
            by_task.setdefault(item.task_id, []).append(item)
    for task_id in expected_task_ids:
        matches = by_task.get(task_id, [])
        if not matches:
            audit.issues.append(f"missing deliverable file for completed task {task_id}")
        elif len(matches) > 1:
            audit.issues.append(f"multiple deliverable files claim task {task_id}")

    # Hashes must match when the caller supplies the recorded set.
    if expected_hashes:
        by_path = {item.path.name: item for item in audit.files}
        for name, expected in expected_hashes.items():
            item = by_path.get(name)
            if item is None:
                audit.issues.append(f"expected file missing: {name}")
            elif item.sha256.lower() != str(expected).lower():
                audit.issues.append(
                    f"{name}: hash mismatch (recorded {str(expected)[:16]}…, "
                    f"current {item.sha256[:16]}…)"
                )

    # Identifier consistency across the delivered documents.
    defined: set[str] = set()
    checklist_rows: set[str] = set()
    checklists: list[tuple[DeliverableFile, set[str]]] = []
    matrices: list[tuple[DeliverableFile, set[str]]] = []
    for item in audit.files:
        if is_matrix(item.path.name, item.body):
            matrices.append((item, table_codes(item.body)))
        elif is_checklist(item.path.name, item.body):
            rows = table_codes(item.body)
            checklist_rows |= rows
            checklists.append(
                (
                    item,
                    {code for code in rows if not code.startswith(CHECKLIST_OWN_PREFIXES)},
                )
            )
        else:
            defined |= set(ID_PATTERN.findall(item.body))

    for item, references in checklists:
        missing = sorted(references - defined)
        if missing:
            audit.issues.append(
                f"{item.path.name}: references undefined identifier(s): {', '.join(missing)}"
            )
    for item, codes in matrices:
        missing = sorted(codes - (defined | checklist_rows))
        if missing:
            audit.issues.append(
                f"{item.path.name}: cites identifiers no delivered document defines: "
                f"{', '.join(missing)}"
            )
    return audit
