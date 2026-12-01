"""Deterministically repair a legacy checklist that mentions a test case only in prose.

The legacy generator wrote most test cases as table rows but described a
boundary case in a trailing sentence. This script:

1. copies the original files to `<project>/_original/` (audit trail);
2. parses the requirements document for the actual requirement IDs;
3. rebuilds the checklist through the structured renderer, turning any
   prose-only TC-xx case into exactly one table row using the fragments that
   are actually present (ID, requirement ID, scenario, expected result);
4. regenerates the traceability matrix from the delivered requirement IDs and
   the repaired test rows;
5. validates the result with the same consistency module used by orchestration.

No model call is made. Usage (project root):
    .\\.venv\\Scripts\\python.exe scripts\\repair_deliverables.py <project-dir>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.consistency import validate_artifacts  # noqa: E402
from app.structured import (  # noqa: E402
    parse_checklist_cases,
    parse_requirement_statements,
    render_matrix,
    repair_legacy_checklist,
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def split_prefix(text: str) -> tuple[str, str]:
    """Split a deliverable into its metadata header and its document body.

    Files look like: ``# task title`` / metadata bullets / ``# Document title``
    / content. The second level-1 heading starts the document we rewrite; the
    metadata (including the task id used to map files to tasks) is preserved.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if index > 0 and line.startswith("# "):
            prefix = "\n".join(lines[:index]).rstrip() + "\n\n"
            return prefix, "\n".join(lines[index:])
    return "", text


def main() -> None:
    parser = argparse.ArgumentParser(description="Repair legacy deliverables.")
    parser.add_argument("project_dir", type=Path)
    parser.add_argument("--requirements", default=None)
    parser.add_argument("--checklist", default=None)
    parser.add_argument("--matrix", default=None)
    args = parser.parse_args()

    folder = args.project_dir
    files = sorted(folder.glob("*.md"))
    if not files:
        raise SystemExit(f"no .md files in {folder}")

    def pick(keyword: str) -> Path:
        matches = [
            path
            for path in files
            if keyword in path.name.lower()
            and not (keyword == "requirement" and ("matrix" in path.name.lower() or "trace" in path.name.lower()))
        ]
        if len(matches) != 1:
            raise SystemExit(f"expected one *{keyword}*.md, found {len(matches)}")
        return matches[0]

    requirements_path = Path(args.requirements) if args.requirements else pick("requirement")
    checklist_path = Path(args.checklist) if args.checklist else pick("checklist")
    matrix_path = Path(args.matrix) if args.matrix else pick("trace")

    audit = folder / "_original"
    audit.mkdir(exist_ok=True)
    for path in (requirements_path, checklist_path, matrix_path):
        target = audit / path.name
        if not target.exists():
            shutil.copy2(path, target)

    before = {path.name: sha256(path) for path in (requirements_path, checklist_path, matrix_path)}

    requirements_text = requirements_path.read_text(encoding="utf-8")
    statements = parse_requirement_statements(requirements_text)
    known_ids = [item[0] for item in statements]
    if not known_ids:
        raise SystemExit("no requirement IDs found")

    checklist_prefix, checklist_body = split_prefix(checklist_path.read_text(encoding="utf-8"))
    repaired_body, added = repair_legacy_checklist(checklist_body, known_ids)
    checklist_path.write_text(
        checklist_prefix + repaired_body, encoding="utf-8"
    )

    matrix_prefix, _ = split_prefix(matrix_path.read_text(encoding="utf-8"))
    cases = parse_checklist_cases(repaired_body)
    matrix_body = render_matrix(statements, cases)
    matrix_path.write_text(matrix_prefix + matrix_body, encoding="utf-8")

    report = validate_artifacts(
        {
            "requirements": requirements_text,
            "checklist": checklist_path.read_text(encoding="utf-8"),
            "matrix": matrix_path.read_text(encoding="utf-8"),
        }
    )
    after = {path.name: sha256(path) for path in (requirements_path, checklist_path, matrix_path)}
    print(json.dumps({"added": added, "before": before, "after": after, "validation": report.as_dict()}, indent=2))
    sys.exit(0 if report.valid else 1)


if __name__ == "__main__":
    main()
