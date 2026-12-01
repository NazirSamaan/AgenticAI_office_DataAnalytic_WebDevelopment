"""Deterministic consistency report for one project's artifact outputs.

Usage (from the project root):
    .\\.venv\\Scripts\\python.exe scripts\\validate_project.py <db> <project-id>

Exit code 0 when the requirements/checklist/matrix set is consistent, 1 when it
is not. No model call is made.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from app.consistency import validate_task_outputs  # noqa: E402
from app.orchestrator.tasks import TaskStore  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate artifact consistency.")
    parser.add_argument("db", type=Path)
    parser.add_argument("project_id")
    args = parser.parse_args()

    tasks = TaskStore(args.db).list(project_id=args.project_id, limit=200)
    report = validate_task_outputs(tasks)
    if report is None:
        print("No artifact roles declared for this project.")
        sys.exit(0)
    print(json.dumps(report.as_dict(), indent=2))
    sys.exit(0 if report.valid else 1)


if __name__ == "__main__":
    main()
