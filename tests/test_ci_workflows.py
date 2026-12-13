"""GitHub Actions workflow triggers, display names, and the Docker job's cache.

A push to a pull-request branch must not run the same workflow twice (once for ``push`` and
once for ``pull_request``), and each workflow and job carries a display name that tells a
contributor what it checks without opening the YAML. The Docker job builds the Java sample's
image through a cache before its tests build it.
"""

from __future__ import annotations

import re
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


def test_the_docker_job_builds_the_java_sample_s_image_from_the_cache_of_the_last_run() -> None:
    # The Docker tests build the Java sample's image from its Dockerfile, and its one step that
    # downloads from Maven Central was refused now and then on the runner: Maven Central
    # answers 429 to the runner's address, and Maven's own three retries span half a minute
    # (runs 49067701132 and 49071545025, 13 December 2026). So the image is built first
    # through the cache BuildKit keeps in the workflow's cache, which gives back the layer of
    # the dependencies and asks Maven Central for nothing; the tests' own build of the same
    # Dockerfile then finds every layer in the daemon.
    #
    # Through the build action, and not through `docker buildx build` in a script: that cache
    # reads three variables of the job which the runner gives to actions and to no script.
    # Given none of them, BuildKit reads and writes no cache and says nothing (runs
    # 49129136096, 49129435001 and 49130251870).
    workflow = _load(_WORKFLOWS / "ci.yml")
    assert isinstance(workflow["jobs"]["docker"]["steps"], list)
    steps: list[dict[str, Any]] = workflow["jobs"]["docker"]["steps"]

    builders = [
        step for step in steps if str(step.get("uses", "")).startswith("docker/build-push-action@")
    ]
    assert len(builders) == 1, "the Java sample's image is built once, through the build action"
    built = builders[0]
    # The Dockerfile and its context as the tests give them to `build_image`, and the tag the
    # Java sample's tests build under: the same image twice.
    dockerfile = _WORKFLOWS.parents[1] / "tests" / "sample_tasks" / "java" / "Dockerfile"
    assert dockerfile.is_file(), "the Java sample must ship a Dockerfile"
    tags = re.findall(
        r'^\s+tag = "([^"]+)"$',
        (_WORKFLOWS.parents[1] / "tests" / "test_sample_task_java_docker.py").read_text(
            encoding="utf-8"
        ),
        re.MULTILINE,
    )
    assert len(tags) == 1, tags
    assert built["with"] == {
        "context": "tests/sample_tasks/java",
        "file": "tests/sample_tasks/java/Dockerfile",
        "tags": tags[0],
        "load": True,
        "cache-from": "type=gha,scope=java-sample",
        "cache-to": "type=gha,scope=java-sample",
    }, built
    # Before the tests that build it again.
    tests = [
        step
        for step in steps
        if str(step.get("run", "")).startswith("uv run pytest -m integration -v")
    ]
    assert len(tests) == 1, len(tests)
    assert steps.index(built) < steps.index(tests[0]), [
        step.get("name") or step.get("uses") for step in steps
    ]
