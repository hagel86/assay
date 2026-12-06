"""The mutation workflow: when it runs, and what it mutates then."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "mutation.yml"


def _workflow() -> dict[str, Any]:
    """The workflow, with its ``on`` back under that name: a YAML 1.1 parser reads the bare
    word as True."""
    loaded = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {"on" if key is True else key: value for key, value in loaded.items()}


def _ran(job: dict[str, object]) -> list[str]:
    """What a job's steps run, in order."""
    steps = job["steps"]
    assert isinstance(steps, list)
    return [step["run"] for step in steps if isinstance(step, dict) and "run" in step]


def test_a_pull_request_and_a_push_mutate_what_changed_since_the_base() -> None:
    workflow = _workflow()
    assert set(workflow or {}) == {"name", "on", "permissions", "concurrency", "jobs"}
    on = workflow["on"]
    assert set(on) == {"pull_request", "push", "schedule", "workflow_dispatch"}
    assert on["push"] == {"branches": ["main"]}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"changed", "nightly"}
    job = workflow["jobs"]["changed"]
    assert job["if"] == "github.event_name == 'pull_request' || github.event_name == 'push'"
    assert job["runs-on"] == "ubuntu-latest"
    assert [step["uses"] for step in job["steps"] if "uses" in step] == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v6",
    ]
    # The whole history: the base branch, or the commit a push started from, is diffed.
    (checkout,) = [step for step in job["steps"] if step.get("uses") == "actions/checkout@v4"]
    assert checkout["with"]["fetch-depth"] == 0
    ran = _ran(job)
    assert ran[0] == "uv sync --all-groups --locked"
    # The driver, told what to diff against: a pull request's base branch for a pull request,
    # and only otherwise the commit a push started from.
    (command,) = [text for text in ran if text.startswith("uv run python -m tools.mutation ")]
    assert "format('--base origin/{0}', github.event.pull_request.base.ref)" in command
    assert "format('--base {0}', github.event.before)" in command
    assert command.index("pull_request") < command.index("event.before")


def test_the_nightly_run_mutates_everything_in_as_many_parts_as_there_are_jobs() -> None:
    workflow = _workflow()
    assert set(workflow or {}) == {"name", "on", "permissions", "concurrency", "jobs"}
    assert isinstance(workflow["on"]["schedule"], list) and workflow["on"]["schedule"]
    assert len(str(workflow["on"]["schedule"][0]["cron"]).split()) == 5
    job = workflow["jobs"]["nightly"]
    assert (
        job["if"] == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    )
    assert job["runs-on"] == "ubuntu-latest"
    matrix = job["strategy"]["matrix"]
    parts = matrix["part"]
    assert parts == list(range(1, len(parts) + 1)) and len(parts) > 1
    # One part failing cancels no other: each is reported on its own.
    assert job["strategy"]["fail-fast"] is False
    ran = _ran(job)
    assert ran[-1].endswith(
        f"uv run python -m tools.mutation --all --shard ${{{{ matrix.part }}}}/{len(parts)}"
    )


def test_the_nightly_job_s_name_is_one_github_shows_as_written_where_it_skips_the_job() -> None:
    # A pull request's run skips the nightly job before its matrix is expanded, and GitHub
    # shows a skipped job's name as written. With the part's number in the name by an
    # expression, every pull request listed `mutants of everything (${{ matrix.part }} of 6)`
    # among its checks. When the job runs, GitHub puts the part's number after the name
    # itself (`mutants of everything (1)`).
    job = _workflow()["jobs"]["nightly"]

    assert job["name"] == "mutants of everything"


def test_a_run_is_cancelled_by_the_next_one_on_the_same_pull_request_or_branch() -> None:
    # A mutation run is an hour or more on some files. Its verdict on a commit that is no
    # longer the head of its pull request is worth nothing, so the next commit's run cancels
    # it instead of queueing behind it. Each pull request's runs are a group of their own, and
    # so are a branch's: a run cancels the one before it there, and none other.
    workflow = _workflow()

    assert workflow.get("concurrency") == {
        "group": "mutation-${{ github.event.pull_request.number || github.ref }}",
        "cancel-in-progress": True,
    }
