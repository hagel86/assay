"""What the CI does with coverage: measures it with its branches, reports it in the job's
summary, and gates nothing on it (item 8 of the testing-methods brief).

These read the two files the CI is written in. A report that quietly became a gate, or a
measurement that left the branches out, is seen here first.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
# How a command narrows the tests it runs.
_NARROWING = (" -k ", " -m ", "--deselect", "--ignore", " -x ", "--lf", "--ff", "--maxfail")


def _pyproject() -> dict[str, object]:
    with (_ROOT / "pyproject.toml").open("rb") as held:
        loaded = tomllib.load(held)
    assert isinstance(loaded, dict)
    return loaded


def _workflow_text() -> str:
    return (_ROOT / ".github" / "workflows" / "ci.yml").read_text()


def _jobs() -> dict[str, dict[str, object]]:
    with (_ROOT / ".github" / "workflows" / "ci.yml").open() as held:
        loaded = yaml.safe_load(held)
    assert isinstance(loaded, dict)
    jobs = loaded["jobs"]
    assert isinstance(jobs, dict)
    return {name: job for name, job in jobs.items() if isinstance(job, dict)}


def _named(prefix: str) -> tuple[str, dict[str, object]]:
    """The one job whose name begins with ``prefix``."""
    found = [
        (name, job) for name, job in _jobs().items() if str(job.get("name", "")).startswith(prefix)
    ]
    assert len(found) == 1, f"one job is named {prefix!r}: {[name for name, _ in found]}"
    return found[0]


def _commands(job: dict[str, object], *words: str) -> list[str]:
    """The commands of the job's steps that mention every one of ``words``."""
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    return [
        step["run"]
        for step in steps
        if isinstance(step, dict)
        and isinstance(step.get("run"), str)
        and all(word in step["run"] for word in words)
    ]


def _measures(lines: Iterable[object]) -> bool:
    return any(
        isinstance(line, str) and re.match(r"coverage(\[|>=|<=|==|~=|>|<|$|@)", line) is not None
        for line in lines
    )


def test_the_coverage_is_measured_with_its_branches_by_a_development_dependency() -> None:
    pyproject = _pyproject()
    tool = pyproject.get("tool", {})
    assert isinstance(tool, dict)
    coverage = tool.get("coverage", {})
    assert isinstance(coverage, dict)
    run = coverage.get("run", {})
    assert isinstance(run, dict)
    assert run.get("branch") is True
    assert "src/assay" in run.get("source", [])
    groups = pyproject.get("dependency-groups", {})
    assert isinstance(groups, dict)
    assert _measures(groups.get("dev", [])), "coverage is a dependency of development only"
    report = coverage.get("report", {})
    assert isinstance(report, dict)
    assert "fail_under" not in report, "no floor is written in the coverage's own config either"
    project = pyproject.get("project", {})
    assert isinstance(project, dict)
    assert not _measures(project.get("dependencies", []))


def test_the_coverage_is_reported_in_the_summary() -> None:
    _, job = _named("Branch coverage report")
    assert _commands(job, "coverage run", "pytest"), "the tests run under coverage"
    reported = _commands(job, "coverage report", "$GITHUB_STEP_SUMMARY")
    assert reported, "the report goes to the job's summary"
    assert all("--format=markdown" in command for command in reported)


def test_the_coverage_is_no_gate() -> None:
    _, job = _named("Branch coverage report")
    assert job.get("continue-on-error") is True, "nothing may wait on the report"
    for command in _commands(job, "coverage"):
        assert "fail-under" not in command and "fail_under" not in command
    # No other job waits on it, and it hands nothing on.
    name, job = _named("Branch coverage report")
    for other, other_job in _jobs().items():
        if other != name:
            needs = other_job.get("needs", [])
            needs = needs if isinstance(needs, list) else [needs]
            assert name not in needs, f"{other} waits on the coverage"
    assert not job.get("outputs"), "nothing is handed on from the report"
    # The tests stay where they were, and are the gate themselves.
    _, tests = _named("Unit tests & lint (")
    assert tests.get("continue-on-error") is not True
    ran = _commands(tests, "pytest")
    assert ran and all("coverage" not in command for command in ran)


def test_the_coverage_job_runs_every_test_the_test_job_runs() -> None:
    _, job = _named("Branch coverage report")
    under = _commands(job, "coverage run", "pytest")
    assert under
    for command in under:
        # What comes after the module is pytest's own: `-m` before it is coverage's.
        after_module = command.split("pytest", 1)[1]
        for narrowing in _NARROWING:
            assert narrowing not in after_module, command
    assert "--timeout" not in "".join(under), (
        "a test that hangs is left to fail as it does elsewhere"
    )
    # What pytest reads from its environment is narrowed by nothing, anywhere in the file.
    assert "PYTEST_ADDOPTS" not in _workflow_text()
