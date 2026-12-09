"""The link check: what it runs over, and why it cannot fail on the network.

The check is a workflow of its own (not a job in ci.yml): lychee in offline mode over
README.md and everything under docs/. A relative link whose target does not exist fails
it; offline mode excludes the remote links, so the network cannot.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "links.yml"
# The tag is one that exists on Docker Hub. It is pinned here so that a bump has to
# change this test too, the way ci.yml's own tool images are held.
_IMAGE = "lycheeverse/lychee:0.24.2"


def _workflow() -> dict[str, Any]:
    """The workflow, with its ``on`` back under that name: a YAML 1.1 parser reads the bare
    word as True."""
    assert _WORKFLOW.is_file(), ".github/workflows/links.yml does not exist"
    loaded = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {"on" if key is True else key: value for key, value in loaded.items()}


def _check_command() -> str:
    """What the one step that runs lychee runs, as the shell reads it."""
    workflow = _workflow()
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    commands: list[str] = [
        step["run"]
        for job in jobs.values()
        for step in job["steps"]
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    ]
    found = [command for command in commands if "lycheeverse/lychee" in command]
    assert len(found) == 1, f"one step runs lychee: {found}"
    return found[0]


def test_the_check_runs_on_pull_requests_and_after_a_push_to_main() -> None:
    workflow = _workflow()
    assert workflow["permissions"] == {"contents": "read"}
    triggers = workflow["on"]
    assert set(triggers) == {"push", "pull_request"}
    # A push to a pull-request branch runs the pull_request trigger alone; the merge to
    # main runs the push trigger alone. The same rule test_ci_workflows.py holds for all.
    assert triggers["push"] == {"branches": ["main"]}
    assert triggers["pull_request"] is None


def test_the_check_is_lychee_offline_over_readme_and_docs() -> None:
    command = _check_command()
    assert "docker run" in command, "the tool image is run as ci.yml runs its tool images"
    assert _IMAGE in command
    assert "--offline" in command, "offline mode: a remote link and a badge cannot fail it"
    assert "--include-fragments" in command, "a #heading link is read against the headings"
    assert "README.md" in command and "docs/" in command
