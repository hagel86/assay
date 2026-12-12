"""GitHub Actions workflow triggers and display names.

A push to a pull-request branch must not run the same workflow twice (once for ``push`` and
once for ``pull_request``), and each workflow and job carries a display name that tells a
contributor what it checks without opening the YAML.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _load(path: Path) -> dict[str, Any]:
    """Load one workflow, restoring ``on`` where YAML 1.1 reads the bare word as True."""
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), path.name
    return {"on" if key is True else key: value for key, value in loaded.items()}


def _all_workflows() -> dict[str, dict[str, Any]]:
    paths = sorted([*_WORKFLOWS.glob("*.yml"), *_WORKFLOWS.glob("*.yaml")])
    assert paths, f"no workflow files under {_WORKFLOWS}"
    return {path.name: _load(path) for path in paths}


def test_no_workflow_runs_both_push_and_pull_request_on_a_pr_branch() -> None:
    # A workflow with both an unfiltered `push:` and `pull_request:` runs every job twice on
    # every commit pushed to a pull request. Restricting `push` to `main` runs checks once on
    # PRs and once after merge.
    for filename, workflow in _all_workflows().items():
        triggers = workflow.get("on")
        if isinstance(triggers, dict) and "push" in triggers and "pull_request" in triggers:
            push = triggers["push"]
            assert isinstance(push, dict) and push.get("branches") == ["main"], (
                f"{filename} triggers both push and pull_request without scoping push to main: "
                f"{push!r}"
            )
            assert "branches-ignore" not in push, filename


def test_every_workflow_and_job_has_a_clear_display_name() -> None:
    expected: dict[str, tuple[str, dict[str, str]]] = {
        "ci.yml": (
            "CI",
            {
                "test": "Unit tests & lint (Python ${{ matrix.python-version }})",
                "coverage": "Branch coverage report (informational)",
                "hygiene": "Workflow lint & secret scan",
                "docker": "Docker egress & hostile-agent tests",
            },
        ),
        "mutation.yml": (
            "Mutation Testing",
            {
                "plan": "Plan the gate",
                "shards": "Mutate shard",
                "gate": "Changed files (PR gate)",
                "nightly": "Nightly full suite",
                "ratchet": "Nightly ratchet check",
            },
        ),
        "openshell-prover.yml": (
            "OpenShell Policy",
            {
                "boundary": "Formal boundary proof",
            },
        ),
        "release.yml": (
            "Release",
            {
                "build": "Build sdist and wheel",
                "attest": "Attest build provenance",
                "publish-pypi": "Publish to PyPI",
                "publish-testpypi": "Dry-run publish to TestPyPI",
            },
        ),
        "simulation.yml": (
            "Eval Simulation",
            {
                "seeds": "340-seed fake-harness sweep",
            },
        ),
        "links.yml": (
            "Links",
            {
                "links": "Local links in README.md and docs/",
            },
        ),
    }

    workflows = _all_workflows()
    assert set(workflows) == set(expected)
    for filename, (workflow_name, job_names) in expected.items():
        workflow = workflows[filename]
        assert workflow.get("name") == workflow_name, filename
        jobs = workflow["jobs"]
        assert isinstance(jobs, dict)
        assert {job_id: job.get("name") for job_id, job in jobs.items()} == job_names, filename
        # Any conditionally skipped job is displayed by GitHub with its raw unexpanded name.
        for job_id, job in jobs.items():
            if "if" in job:
                assert "${{" not in str(job.get("name", "")), f"{filename}:{job_id}"
