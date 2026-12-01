"""Check one project's deliverables for the two failure modes we hit live.

1. A deliverable file exists but is empty or nearly empty.
2. A checklist references identifier codes (FR-01, NFR-02, ...) that the
   requirements documents do not define — the exact traceability failure that
   produced the Step 9 `needs_revision` verdict.

Usage (from the project root):
    .\\.venv\\Scripts\\python.exe scripts\\check_deliverables.py data\\projects\\<project-id>

Exit code 0 means every file is non-trivial and every checklist reference is
defined; 1 means at least one problem was found. This is a verification helper,
not part of the application.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ID_PATTERN = re.compile(r"\b([A-Z]{2,5}-\d{1,4})\b")
# A checklist numbers its own test items; those are definitions, not references.
CHECKLIST_OWN_PREFIXES = ("QC-", "TC-", "CHK-", "QA-")
MIN_BODY_CHARS = 80
CHECKLIST_MARKERS = ("checklist", "qa-", "qc-")
MATRIX_MARKERS = ("trace", "matrix")


def is_matrix(name: str, text: str) -> bool:
    lowered = f"{name} {text[:300]}".lower()
    return any(marker in lowered for marker in MATRIX_MARKERS)


def is_checklist(name: str, text: str) -> bool:
    lowered = f"{name} {text[:400]}".lower()
    return (not is_matrix(name, text)) and (
        any(marker in lowered for marker in CHECKLIST_MARKERS) or "| qc-" in lowered
    )


def table_codes(body: str) -> set[str]:
    """Identifier codes that actually appear in a markdown table row."""
    codes: set[str] = set()
    for line in body.splitlines():
        if "|" in line:
            codes |= set(ID_PATTERN.findall(line))
    return codes


def check(project_dir: Path, expected: int | None = None) -> int:
    files = sorted(project_dir.glob("*.md"))
    if not files:
        print(f"FAIL: no .md deliverables under {project_dir}")
        return 1
    if expected is not None and len(files) != expected:
        print(
            f"FAIL: expected {expected} deliverable file(s), found {len(files)}"
        )
        return 1

    problems: list[str] = []
    bodies: dict[Path, str] = {}
    for path in files:
        text = path.read_text(encoding="utf-8")
        body = text.split("\n\n", 1)[-1].strip() if "\n\n" in text else text.strip()
        bodies[path] = body
        if len(body) < MIN_BODY_CHARS:
            problems.append(f"{path.name}: body is only {len(body)} characters")
        print(f"{path.name}: {len(body)} body chars, {len(text)} total")

    defined: set[str] = set()
    checklists: list[tuple[Path, set[str]]] = []
    checklist_rows: set[str] = set()
    matrices: list[tuple[Path, set[str]]] = []
    for path, body in bodies.items():
        codes = set(ID_PATTERN.findall(body))
        if is_matrix(path.name, body):
            matrices.append((path, table_codes(body)))
            print(
                f"{path.name}: traceability matrix, "
                f"{len(table_codes(body))} table identifiers"
            )
        elif is_checklist(path.name, body):
            rows = table_codes(body)
            references = {
                code
                for code in rows
                if not code.startswith(CHECKLIST_OWN_PREFIXES)
            }
            checklists.append((path, references))
            checklist_rows |= rows
            print(
                f"{path.name}: checklist, {len(references)} requirement references, "
                f"{len(rows)} table rows"
            )
        else:
            defined |= codes
            print(f"{path.name}: defines {len(codes)} identifier codes")

    for path, codes in checklists:
        missing = sorted(codes - defined)
        if missing:
            problems.append(
                f"{path.name}: references undefined identifier(s): {', '.join(missing)}"
            )

    for path, codes in matrices:
        allowed = defined | checklist_rows
        missing = sorted(codes - allowed)
        if missing:
            problems.append(
                f"{path.name}: cites identifier(s) no delivered document defines: "
                f"{', '.join(missing)}"
            )

    if problems:
        print("\nPROBLEMS")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nOK: every deliverable is non-trivial and every checklist reference is defined.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify project deliverables.")
    parser.add_argument("project_dir", type=Path)
    parser.add_argument(
        "--expected",
        type=int,
        default=None,
        help="expected number of completed deliverable files",
    )
    args = parser.parse_args()
    if not args.project_dir.is_dir():
        raise SystemExit(f"not a directory: {args.project_dir}")
    sys.exit(check(args.project_dir, args.expected))


if __name__ == "__main__":
    main()
