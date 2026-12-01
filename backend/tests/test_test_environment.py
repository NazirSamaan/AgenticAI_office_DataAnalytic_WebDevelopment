"""Regression guards for the test environment itself.

pytest creates its temporary directories with mode 0o700. Outside a sandbox
that is harmless on Windows, but a Windows file sandbox that emulates POSIX
permissions makes such a directory unreadable to its own creator. conftest.py
relaxes that one mode; these tests fail if the shim is ever removed or if the
project-local basetemp stops being inside the project.
"""

from __future__ import annotations

from pathlib import Path


def test_a_0700_directory_is_readable_by_its_creator(tmp_path: Path) -> None:
    target = tmp_path / "owner-only"
    target.mkdir(mode=0o700)
    (target / "probe.txt").write_text("ok", encoding="utf-8")

    assert [entry.name for entry in target.iterdir()] == ["probe.txt"]


def test_the_default_basetemp_is_inside_the_project(pytestconfig) -> None:
    given = pytestconfig.option.basetemp
    assert given, "backend/pyproject.toml must set --basetemp"

    project_root = Path(__file__).resolve().parents[2]
    assert Path(given).resolve().is_relative_to(project_root)
