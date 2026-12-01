"""Structured artifacts: validated JSON in, deterministic Markdown out.

Models generate JSON that satisfies a schema; Python renders every table. This
removes the class of failure where a test case is mentioned in prose but never
becomes a table row: a valid test case object produces exactly one row, and the
traceability matrix is built from the rendered requirement and test IDs.

Only the *content* is model-generated. Formatting, row counts, escaping and the
matrix are deterministic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

ID_PATTERN = re.compile(r"\b([A-Z]{2,5}-\d{1,4})\b")
REQUIREMENT_ID = re.compile(r"^(FR|NFR|DR|REQ)-\d{1,4}$")
TEST_ID = re.compile(r"^(TC|QA|QC|T)-\d{1,4}$")

REQUIREMENTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "requirements", "assumptions", "out_of_scope"],
    "properties": {
        "title": {"type": "string"},
        "requirements": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "statement", "category"],
                "properties": {
                    "id": {"type": "string", "pattern": "^(FR|NFR|DR|REQ)-\\d{1,4}$"},
                    "title": {"type": "string"},
                    "statement": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": ["functional", "nonfunctional"],
                    },
                },
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "out_of_scope": {"type": "array", "items": {"type": "string"}},
    },
}

CHECKLIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "test_cases"],
    "properties": {
        "title": {"type": "string"},
        "test_cases": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "requirement_ids",
                    "title",
                    "preconditions",
                    "steps",
                    "expected_result",
                ],
                "properties": {
                    "id": {"type": "string", "pattern": "^(TC|QA|QC|T)-\\d{1,4}$"},
                    "requirement_ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "string",
                            "pattern": "^(FR|NFR|DR|REQ)-\\d{1,4}$",
                        },
                    },
                    "title": {"type": "string"},
                    "preconditions": {"type": "string"},
                    "steps": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                    "expected_result": {"type": "string"},
                },
            },
        },
    },
}


class StructuredError(ValueError):
    """Structured content is missing fields, duplicated or inconsistent."""


@dataclass
class Requirement:
    id: str
    title: str
    statement: str
    category: str = "functional"


@dataclass
class TestCase:
    id: str
    requirement_ids: list[str]
    title: str
    preconditions: str
    steps: list[str]
    expected_result: str


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _require_text(value: Any, field: str, where: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise StructuredError(f"{where}: '{field}' must not be empty")
    return text


def validate_requirements(data: dict[str, Any]) -> tuple[str, list[Requirement], list[str], list[str]]:
    if not isinstance(data, dict):
        raise StructuredError("requirements payload must be an object")
    title = _require_text(data.get("title"), "title", "requirements")
    items = data.get("requirements")
    if not isinstance(items, list) or not items:
        raise StructuredError("requirements: 'requirements' must be a non-empty list")
    seen: set[str] = set()
    requirements: list[Requirement] = []
    for index, item in enumerate(items):
        where = f"requirements[{index}]"
        if not isinstance(item, dict):
            raise StructuredError(f"{where} must be an object")
        req_id = _require_text(item.get("id"), "id", where)
        if not REQUIREMENT_ID.match(req_id):
            raise StructuredError(f"{where}: invalid requirement id '{req_id}'")
        if req_id in seen:
            raise StructuredError(f"{where}: duplicate requirement id '{req_id}'")
        seen.add(req_id)
        category = str(item.get("category") or "functional")
        if category not in ("functional", "nonfunctional"):
            raise StructuredError(f"{where}: invalid category '{category}'")
        requirements.append(
            Requirement(
                id=req_id,
                title=_require_text(item.get("title"), "title", where),
                statement=_require_text(item.get("statement"), "statement", where),
                category=category,
            )
        )
    assumptions = [str(item).strip() for item in data.get("assumptions") or [] if str(item).strip()]
    out_of_scope = [
        str(item).strip() for item in data.get("out_of_scope") or [] if str(item).strip()
    ]
    return title, requirements, assumptions, out_of_scope


def validate_checklist(
    data: dict[str, Any], known_requirement_ids: Iterable[str]
) -> tuple[str, list[TestCase]]:
    if not isinstance(data, dict):
        raise StructuredError("checklist payload must be an object")
    title = _require_text(data.get("title"), "title", "checklist")
    items = data.get("test_cases")
    if not isinstance(items, list) or not items:
        raise StructuredError("checklist: 'test_cases' must be a non-empty list")
    known = set(known_requirement_ids)
    seen: set[str] = set()
    cases: list[TestCase] = []
    for index, item in enumerate(items):
        where = f"test_cases[{index}]"
        if not isinstance(item, dict):
            raise StructuredError(f"{where} must be an object")
        case_id = _require_text(item.get("id"), "id", where)
        if not TEST_ID.match(case_id):
            raise StructuredError(f"{where}: invalid test id '{case_id}'")
        if case_id in seen:
            raise StructuredError(f"{where}: duplicate test id '{case_id}'")
        seen.add(case_id)
        refs = [str(ref).strip() for ref in item.get("requirement_ids") or []]
        if not refs:
            raise StructuredError(f"{where}: requirement_ids must not be empty")
        unknown = sorted({ref for ref in refs if ref not in known})
        if unknown:
            raise StructuredError(
                f"{where}: references requirement IDs that were not delivered: "
                f"{', '.join(unknown)}"
            )
        steps = [str(step).strip() for step in item.get("steps") or [] if str(step).strip()]
        if not steps:
            raise StructuredError(f"{where}: steps must not be empty")
        cases.append(
            TestCase(
                id=case_id,
                requirement_ids=list(dict.fromkeys(refs)),
                title=_require_text(item.get("title"), "title", where),
                preconditions=_require_text(
                    item.get("preconditions"), "preconditions", where
                ),
                steps=steps,
                expected_result=_require_text(
                    item.get("expected_result"), "expected_result", where
                ),
            )
        )
    return title, cases


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _cell(value: str) -> str:
    """Escape a Markdown table cell: pipes and newlines must not break rows."""
    text = str(value).replace("\r", " ").replace("\n", "<br>")
    text = text.replace("|", "\\|")
    return " ".join(text.split())


def render_requirements(
    title: str,
    requirements: list[Requirement],
    assumptions: list[str],
    out_of_scope: list[str],
) -> str:
    lines = [f"# {title}", "", "## Requirements", "", "| ID | Requirement |", "|---|---|"]
    for item in requirements:
        lines.append(f"| {item.id} | {_cell(item.statement)} |")
    lines.extend(["", "## Assumptions", ""])
    lines.extend(f"- {_cell(item)}" for item in assumptions) if assumptions else lines.append(
        "- None recorded."
    )
    lines.extend(["", "## Out of scope", ""])
    lines.extend(f"- {_cell(item)}" for item in out_of_scope) if out_of_scope else lines.append(
        "- None recorded."
    )
    return "\n".join(lines) + "\n"


def render_checklist(title: str, cases: list[TestCase]) -> str:
    lines = [
        f"# {title}",
        "",
        "## How to run these checks",
        "All items are manual unless the verification method says otherwise. "
        "Execute them in ID order and record pass/fail and notes in-place.",
        "",
        "| Test ID | Requirement IDs | Title | Preconditions | Steps | Expected result | Pass/Fail | Notes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for case in cases:
        steps = "<br>".join(
            f"{index}. {_cell(step)}" for index, step in enumerate(case.steps, start=1)
        )
        lines.append(
            f"| {case.id} | {', '.join(case.requirement_ids)} | {_cell(case.title)} | "
            f"{_cell(case.preconditions)} | {steps} | {_cell(case.expected_result)} | ☐ | |"
        )
    return "\n".join(lines) + "\n"


def render_matrix(requirements: list[tuple[str, str]], cases: list[TestCase]) -> str:
    lines = [
        "# Requirements Traceability Matrix",
        "",
        "| Requirement ID | Requirement summary | Test case ID(s) | Verification method | Status |",
        "|---|---|---|---|---|",
    ]
    covered = 0
    gaps: list[tuple[str, str]] = []
    for req_id, statement in requirements:
        tests = [case.id for case in cases if req_id in case.requirement_ids]
        if tests:
            covered += 1
        else:
            gaps.append((req_id, statement))
        lines.append(
            f"| {req_id} | {_cell(statement)} | "
            f"{', '.join(tests) if tests else '— (gap)'} | Manual | Not verified |"
        )
    total = len(requirements)
    lines.extend(["", "## Gaps", ""])
    if gaps:
        lines.extend(f"- {req_id}: {_cell(statement)}" for req_id, statement in gaps)
    else:
        lines.append("None. Every delivered requirement has at least one test case.")
    lines.extend(
        [
            "",
            f"Coverage: {covered}/{total} requirements have at least one test case.",
        ]
    )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# parsing existing markdown
# --------------------------------------------------------------------------- #
def _table_rows(text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not cells or all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    return rows


def parse_requirement_statements(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cells in _table_rows(text):
        match = ID_PATTERN.search(cells[0]) if cells else None
        if match and match.group(1) not in seen:
            seen.add(match.group(1))
            statement = cells[1] if len(cells) > 1 else ""
            found.append((match.group(1), statement))
    for line in text.splitlines():
        match = re.match(
            r"^\s*[-*]\s+\**\s*([A-Z]{2,5}-\d{1,4})\**\s*[:：-]?\s*(.*)$", line
        )
        if match and match.group(1) not in seen:
            seen.add(match.group(1))
            found.append((match.group(1), match.group(2).strip()))
    return found


def parse_checklist_cases(text: str) -> list[TestCase]:
    """Parse the standard structured checklist table back into test cases."""
    cases: list[TestCase] = []
    for cells in _table_rows(text):
        if not cells or not TEST_ID.match(cells[0]):
            continue
        if len(cells) < 6:
            continue
        refs = ID_PATTERN.findall(cells[1])
        steps_cell = cells[4].replace("<br>", "\n")
        steps = [
            re.sub(r"^\s*\d+\.\s*", "", line).strip()
            for line in steps_cell.splitlines()
            if line.strip()
        ]
        cases.append(
            TestCase(
                id=cells[0],
                requirement_ids=refs,
                title=cells[2],
                preconditions=cells[3],
                steps=steps or [steps_cell],
                expected_result=cells[5],
            )
        )
    return cases


def repair_legacy_checklist(text: str, known_requirement_ids: Iterable[str]) -> tuple[str, list[str]]:
    """Turn prose-only boundary cases into real table rows, deterministically.

    The legacy checklist has columns TC ID | Req | Precondition | Steps |
    Expected result | Pass/Fail | Notes, and may mention a test case only in a
    trailing prose sentence. This parses the table, recovers those prose cases
    from their ID / requirement / expectation fragments, and re-renders through
    the same deterministic renderer used for new documents.
    """
    known = set(known_requirement_ids)
    cases: list[TestCase] = []
    seen: set[str] = set()
    for cells in _table_rows(text):
        if not cells or not TEST_ID.match(cells[0]):
            continue
        case_id = cells[0]
        if case_id in seen:
            continue
        seen.add(case_id)
        refs = [code for code in ID_PATTERN.findall(" ".join(cells[1:])) if code in known]
        expected = cells[4] if len(cells) > 4 else "As described"
        steps_cell = cells[3] if len(cells) > 3 else cells[1] if len(cells) > 1 else "Execute the check"
        preconditions = cells[2] if len(cells) > 2 else "None"
        title_text = expected if expected and not ID_PATTERN.match(expected) else case_id
        cases.append(
            TestCase(
                id=case_id,
                requirement_ids=refs or sorted(known)[:1],
                title=title_text,
                preconditions=preconditions or "None",
                steps=[step.strip() for step in re.split(r"[;\n]", steps_cell) if step.strip()],
                expected_result=expected or "As described",
            )
        )

    added: list[str] = []
    title = "QA Checklist"
    for line in text.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
        if line.startswith("## "):
            break
    for match in re.finditer(
        r"\b(TC-[0-9]+)[ \t]*\(([A-Z]{2,5}-\d{1,4})([^)]*)\)([^\n]*)", text
    ):
        case_id, req_id, scenario, tail = match.groups()
        if case_id in seen:
            continue
        expected = re.sub(r"^[\s*→\-—:]+", "", tail).strip()
        expected = re.sub(r"[\s:;☐□✓]+$", "", expected).strip()
        scenario_text = scenario.strip(" ,")
        cases.append(
            TestCase(
                id=case_id,
                requirement_ids=[req_id] if req_id in known else [],
                title=(scenario_text or case_id) + " boundary case",
                preconditions=(scenario_text or "As described"),
                steps=[f"Run the {scenario_text or case_id} scenario"],
                expected_result=expected or "As described",
            )
        )
        seen.add(case_id)
        added.append(case_id)
    return render_checklist(title, cases), added
