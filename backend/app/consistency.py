"""Deterministic consistency checks for generated documents.

One canonical requirements document is the single source of truth. These
functions extract identifiers from real text, then prove that checklists only
reference delivered requirement IDs and that the traceability matrix only
references delivered requirement IDs and real test-case IDs. No model call is
involved, so validation is free and repeatable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

ID_PATTERN = re.compile(r"\b([A-Z]{2,5}-\d{1,4})\b")
_SEPARATOR = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_TRUNCATED_ENDINGS = (
    ",",
    "-",
    "(",
    ":",
    " and",
    " the",
    " to",
    " of",
    " with",
    " for",
    " is",
    " are",
)
ARTIFACT_KINDS = ("requirements", "checklist", "matrix")


@dataclass
class Report:
    valid: bool = True
    issues: list[str] = field(default_factory=list)
    requirements: list[str] = field(default_factory=list)
    test_cases: list[str] = field(default_factory=list)
    covered: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "issues": list(self.issues),
            "requirements": list(self.requirements),
            "test_cases": list(self.test_cases),
            "covered": list(self.covered),
            "missing": list(self.missing),
            "coverage": (
                f"{len(self.covered)}/{len(self.requirements)}"
                if self.requirements
                else "0/0"
            ),
            "files": dict(self.files),
        }


def is_truncated(text: str) -> bool:
    stripped = text.rstrip()
    if not stripped:
        return True
    last = stripped.splitlines()[-1].strip()
    if not last:
        return False
    if last.endswith(_TRUNCATED_ENDINGS):
        return True
    # A markdown table row that does not close with a pipe is cut off.
    if last.startswith("|") and not last.endswith("|"):
        return True
    return False


def _table_lines(text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if "|" in line and not _SEPARATOR.match(line)
    ]


def _first_cell(line: str) -> str:
    parts = line.split("|")
    for part in parts:
        value = part.strip()
        if value:
            return value
    return ""


def table_first_column_ids(text: str) -> list[str]:
    ids: list[str] = []
    for line in _table_lines(text):
        cell = _first_cell(line)
        found = ID_PATTERN.findall(cell)
        if found:
            ids.append(found[0])
    return ids


def bullet_defined_ids(text: str) -> list[str]:
    ids: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^\s*(?:[-*]|\d+\.)\s+\**\s*([A-Z]{2,5}-\d{1,4})\b", line)
        if match:
            ids.append(match.group(1))
    return ids


def requirement_definitions(text: str) -> list[str]:
    """IDs this document *defines* (table first column or bullet heading)."""
    ordered = table_first_column_ids(text) + bullet_defined_ids(text)
    seen: list[str] = []
    for code in ordered:
        if code not in seen:
            seen.append(code)
    return seen


def all_ids(text: str) -> list[str]:
    return ID_PATTERN.findall(table_text(text))


def table_text(text: str) -> str:
    return "\n".join(_table_lines(text))


def _duplicates(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for item in items:
        if item in seen:
            duplicates.add(item)
        seen.add(item)
    return sorted(duplicates)


def validate_requirements(text: str, *, label: str) -> Report:
    report = Report()
    if not text.strip():
        report.issues.append(f"{label}: file is empty")
    elif is_truncated(text):
        report.issues.append(f"{label}: document appears truncated")
    definitions = table_first_column_ids(text) + bullet_defined_ids(text)
    if not definitions:
        report.issues.append(f"{label}: no requirement IDs are defined")
    duplicates = _duplicates(definitions)
    if duplicates:
        report.issues.append(
            f"{label}: duplicate requirement IDs: {', '.join(duplicates)}"
        )
    report.requirements = sorted(set(definitions))
    report.valid = not report.issues
    return report


def _row_references(line: str) -> set[str]:
    return set(ID_PATTERN.findall(line))


def validate_checklist(
    text: str, requirement_ids: Iterable[str], *, label: str
) -> Report:
    report = Report(requirements=sorted(set(requirement_ids)))
    if not text.strip():
        report.issues.append(f"{label}: file is empty")
    elif is_truncated(text):
        report.issues.append(f"{label}: document appears truncated")

    known = set(report.requirements)
    test_ids: list[str] = []
    covered: set[str] = set()
    for line in _table_lines(text):
        row = _row_references(line)
        if not row:
            continue
        cell = _first_cell(line)
        own = ID_PATTERN.findall(cell)
        if own:
            test_ids.append(own[0])
        refs = row - set(own)
        unknown = sorted(refs - known)
        if unknown:
            report.issues.append(
                f"{label}: references unknown requirement ID(s): {', '.join(unknown)}"
            )
        covered |= refs & known

    duplicates = _duplicates(test_ids)
    if duplicates:
        report.issues.append(
            f"{label}: duplicate test-case IDs: {', '.join(duplicates)}"
        )
    if not test_ids:
        report.issues.append(f"{label}: no test-case rows were found")

    report.test_cases = sorted(set(test_ids))
    report.covered = sorted(covered)
    report.missing = sorted(known - covered)
    if report.missing:
        report.issues.append(
            f"{label}: requirements with no test case: {', '.join(report.missing)}"
        )
    report.valid = not report.issues
    return report


def validate_matrix(
    text: str,
    requirement_ids: Iterable[str],
    test_case_ids: Iterable[str],
    *,
    label: str,
) -> Report:
    report = Report(
        requirements=sorted(set(requirement_ids)), test_cases=sorted(set(test_case_ids))
    )
    if not text.strip():
        report.issues.append(f"{label}: file is empty")
    elif is_truncated(text):
        report.issues.append(f"{label}: document appears truncated")

    known_req = set(report.requirements)
    known_tests = set(report.test_cases)
    covered: set[str] = set()
    for line in _table_lines(text):
        row = _row_references(line)
        if not row:
            continue
        refs = row & known_req
        tests = row & known_tests
        unknown = sorted(row - known_req - known_tests)
        if unknown:
            report.issues.append(
                f"{label}: cites unknown ID(s): {', '.join(unknown)}"
            )
        if not refs:
            report.issues.append(f"{label}: a matrix row cites no requirement ID")
        if not tests:
            report.issues.append(
                f"{label}: a matrix row cites no delivered test-case ID"
            )
        covered |= refs

    report.covered = sorted(covered)
    report.missing = sorted(known_req - covered)
    if report.missing:
        report.issues.append(
            f"{label}: requirements not covered by the matrix: "
            f"{', '.join(report.missing)}"
        )
    report.valid = not report.issues
    return report


def validate_artifacts(artifacts: Mapping[str, str]) -> Report:
    """Validate one task per artifact role, with cross-document consistency."""
    report = Report(files=dict(artifacts))
    for kind in artifacts:
        if kind not in ARTIFACT_KINDS:
            report.issues.append(f"unknown artifact type: {kind}")

    requirements_text = artifacts.get("requirements")
    checklist_text = artifacts.get("checklist")
    matrix_text = artifacts.get("matrix")

    if requirements_text is None:
        report.issues.append("no canonical requirements document was delivered")
        report.valid = False
        return report
    if checklist_text is not None and matrix_text is None:
        report.issues.append("a checklist exists but no traceability matrix")
    if matrix_text is not None and checklist_text is None:
        report.issues.append("a matrix exists but no checklist")

    requirements = validate_requirements(requirements_text, label="requirements")
    report.issues.extend(requirements.issues)
    req_ids = set(requirements.requirements)

    if checklist_text is not None:
        checklist = validate_checklist(
            checklist_text, req_ids, label="checklist"
        )
        report.issues.extend(checklist.issues)
        report.test_cases = checklist.test_cases
        report.covered = checklist.covered
        report.missing = checklist.missing
        test_ids = set(checklist.test_cases)
    else:
        test_ids = set()

    if matrix_text is not None:
        matrix = validate_matrix(
            matrix_text, req_ids, test_ids, label="matrix"
        )
        report.issues.extend(matrix.issues)
        if not checklist_text:
            report.missing = matrix.missing

    report.requirements = sorted(req_ids)
    report.valid = not report.issues
    return report


def validate_task_outputs(tasks: Iterable[Mapping[str, Any]]) -> Report | None:
    """Validate artifact outputs from task rows. None when no artifacts exist."""
    by_kind: dict[str, str] = {}
    duplicates: list[str] = []
    for task in tasks:
        kind = task.get("artifact")
        if kind not in ARTIFACT_KINDS:
            continue
        output = str(task.get("output") or "")
        if kind in by_kind:
            duplicates.append(kind)
            continue
        by_kind[kind] = output
    if not by_kind:
        return None
    report = validate_artifacts(by_kind)
    for kind in duplicates:
        report.issues.append(f"more than one task produced artifact '{kind}'")
    report.valid = not report.issues
    return report
