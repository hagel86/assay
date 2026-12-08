"""Release workflow, release tag check script, and changelog pins.

The release workflow builds sdist and wheel with uv, attests them with
``actions/attest-build-provenance``, and publishes via OIDC trusted publishing
(PyPI on ``v*`` tag push, TestPyPI on ``workflow_dispatch``). Before building,
``tools/check_release_tag.py`` verifies that the tag matches ``v`` plus the
version in ``pyproject.toml``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tools import check_release_tag

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "release.yml"
_CHANGELOG = _ROOT / "CHANGELOG.md"

_MISMATCHED_TAGS = ("0.1.0", "v0.2.0", "v0.1", "v0.1.0-rc1", "release")


def _workflow() -> dict[str, Any]:
    """Load the release workflow, restoring ``on`` where YAML 1.1 parses it as True."""
    loaded = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return {"on" if key is True else key: value for key, value in loaded.items()}


def _jobs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), f"expected jobs mapping, got {jobs!r}"
    return {name: job for name, job in jobs.items() if isinstance(job, dict)}


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    assert isinstance(steps, list), f"expected steps list, got {steps!r}"
    return [step for step in steps if isinstance(step, dict)]


def _step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    """Return the single step in *job* invoking *action*."""
    matches = [step for step in _steps(job) if step.get("uses") == action]
    assert len(matches) == 1, f"expected one step using {action!r}, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------------------
# tools/check_release_tag.py: module API and CLI
# ---------------------------------------------------------------------------


def test_read_project_version_reads_repo_pyproject_and_custom_file(tmp_path: Path) -> None:
    assert check_release_tag.read_project_version() == "0.1.0"

    custom = tmp_path / "pyproject.toml"
    custom.write_text('[project]\nname = "demo"\nversion = "2.4.1"\n', encoding="utf-8")
    assert check_release_tag.read_project_version(custom) == "2.4.1"


def test_read_project_version_rejects_missing_version(tmp_path: Path) -> None:
    missing = tmp_path / "pyproject.toml"
    missing.write_text('[project]\nname = "demo"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="version"):
        check_release_tag.read_project_version(missing)


def test_check_tag_accepts_v_prefixed_version() -> None:
    assert check_release_tag.check_tag("v0.1.0", "0.1.0") is None
    assert check_release_tag.check_tag("v1.2.3", "1.2.3") is None


@pytest.mark.parametrize("bad_tag", _MISMATCHED_TAGS)
def test_check_tag_rejects_mismatched_tag_and_names_both(bad_tag: str) -> None:
    message = check_release_tag.check_tag(bad_tag, "0.1.0")
    assert message is not None
    assert bad_tag in message
    assert "0.1.0" in message
    assert "v0.1.0" in message


def test_cli_exits_0_for_matching_tag(tmp_path: Path) -> None:
    assert check_release_tag.main(["v0.1.0"]) == 0

    proc = subprocess.run(
        [sys.executable, "-m", "tools.check_release_tag", "v0.1.0"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""

    custom = tmp_path / "pyproject.toml"
    custom.write_text('[project]\nname = "demo"\nversion = "3.0.0"\n', encoding="utf-8")
    custom_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.check_release_tag",
            "--pyproject",
            str(custom),
            "v3.0.0",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert custom_proc.returncode == 0
    assert custom_proc.stderr == ""


@pytest.mark.parametrize("bad_tag", _MISMATCHED_TAGS)
def test_cli_exits_1_and_names_both_for_mismatched_tag(
    bad_tag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = check_release_tag.main([bad_tag])
    captured = capsys.readouterr()
    assert code == 1
    assert bad_tag in captured.err
    assert "0.1.0" in captured.err
    assert "v0.1.0" in captured.err

    proc = subprocess.run(
        [sys.executable, "-m", "tools.check_release_tag", bad_tag],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert bad_tag in proc.stderr
    assert "0.1.0" in proc.stderr
    assert "v0.1.0" in proc.stderr


# ---------------------------------------------------------------------------
# .github/workflows/release.yml
# ---------------------------------------------------------------------------


def test_release_workflow_triggers_on_v_tags_and_dispatch_only() -> None:
    workflow = _workflow()
    assert set(workflow) == {"name", "on", "permissions", "jobs"}
    on = workflow["on"]
    assert isinstance(on, dict)
    assert set(on) == {"push", "workflow_dispatch"}
    assert on["push"] == {"tags": ["v*"]}
    assert on["workflow_dispatch"] is None


def test_tag_check_runs_before_uv_build() -> None:
    workflow = _workflow()
    jobs = _jobs(workflow)
    assert "build" in jobs
    build = jobs["build"]
    assert build.get("runs-on") == "ubuntu-latest"

    steps = _steps(build)
    uses = [step["uses"] for step in steps if "uses" in step]
    assert uses == [
        "actions/checkout@v4",
        "astral-sh/setup-uv@v6",
        "actions/upload-artifact@v4",
    ]

    check_indices = [
        i
        for i, step in enumerate(steps)
        if isinstance(step.get("run"), str) and "tools.check_release_tag" in step["run"]
    ]
    build_indices = [
        i
        for i, step in enumerate(steps)
        if isinstance(step.get("run"), str) and "uv build" in step["run"]
    ]
    assert len(check_indices) == 1
    assert len(build_indices) == 1
    assert check_indices[0] < build_indices[0]

    check_step = steps[check_indices[0]]
    assert check_step.get("if") == "github.event_name == 'push' || github.ref_type == 'tag'"
    assert check_step.get("env") == {"RELEASE_TAG": "${{ github.ref_name }}"}
    assert "${{" not in check_step["run"]


def test_permissions_are_narrow_and_id_token_write_is_only_on_attest_and_publish() -> None:
    workflow = _workflow()
    assert workflow.get("permissions") == {"contents": "read"}

    jobs = _jobs(workflow)
    assert set(jobs) == {"build", "attest", "publish-pypi", "publish-testpypi"}

    # The build job never receives id-token: write or attestations: write.
    build_perms = jobs["build"].get("permissions")
    assert build_perms is None or build_perms == {"contents": "read"}

    # Attestation runs after build with id-token: write and attestations: write.
    attest = jobs["attest"]
    assert attest.get("needs") == "build"
    assert attest.get("permissions") == {
        "id-token": "write",
        "attestations": "write",
    }
    attest_steps = _steps(attest)
    assert [step["uses"] for step in attest_steps if "uses" in step] == [
        "actions/download-artifact@v4",
        "actions/attest-build-provenance@v4",
    ]
    attest_step = _step_using(attest, "actions/attest-build-provenance@v4")
    assert attest_step.get("with") == {"subject-path": "dist/*"}

    # Both publish jobs depend on attestation and grant only id-token: write.
    for job_id in ("publish-pypi", "publish-testpypi"):
        job = jobs[job_id]
        assert job.get("needs") == "attest"
        assert job.get("permissions") == {"id-token": "write"}


def test_publish_steps_use_trusted_publishing_without_token_or_password() -> None:
    raw = _WORKFLOW.read_text(encoding="utf-8")
    assert "secrets." not in raw

    workflow = _workflow()
    jobs = _jobs(workflow)
    assert {"publish-pypi", "publish-testpypi"} <= set(jobs)

    for job_id in ("publish-pypi", "publish-testpypi"):
        steps = _steps(jobs[job_id])
        assert [step["uses"] for step in steps if "uses" in step] == [
            "actions/download-artifact@v4",
            "pypa/gh-action-pypi-publish@release/v1",
        ]
        publish_step = _step_using(jobs[job_id], "pypa/gh-action-pypi-publish@release/v1")
        step_with = publish_step.get("with")
        assert isinstance(step_with, dict)
        for forbidden in ("password", "user", "token"):
            assert forbidden not in step_with, f"{job_id} passes {forbidden!r}"
        assert step_with.get("attestations") is True


def test_dispatch_publishes_only_to_testpypi_and_tag_push_publishes_to_pypi() -> None:
    workflow = _workflow()
    jobs = _jobs(workflow)
    assert {"publish-pypi", "publish-testpypi"} <= set(jobs)

    pypi = jobs["publish-pypi"]
    assert pypi.get("if") == "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
    assert pypi.get("environment") == "pypi"
    pypi_step = _step_using(pypi, "pypa/gh-action-pypi-publish@release/v1")
    pypi_with = pypi_step.get("with") or {}
    assert "repository-url" not in pypi_with
    assert "repository_url" not in pypi_with

    testpypi = jobs["publish-testpypi"]
    assert testpypi.get("if") == "github.event_name == 'workflow_dispatch'"
    assert testpypi.get("environment") == "testpypi"
    testpypi_step = _step_using(testpypi, "pypa/gh-action-pypi-publish@release/v1")
    testpypi_with = testpypi_step.get("with")
    assert isinstance(testpypi_with, dict)
    assert testpypi_with.get("repository-url") == "https://test.pypi.org/legacy/"


def test_every_condition_in_release_workflow_is_evaluated_by_github() -> None:
    workflow = _workflow()
    jobs = _jobs(workflow)
    conditions = [job["if"] for job in jobs.values() if "if" in job]
    conditions += [step["if"] for job in jobs.values() for step in _steps(job) if "if" in step]

    # Tag check step, PyPI publish job, and TestPyPI dispatch job.
    assert len(conditions) == 3, conditions
    for condition in conditions:
        assert isinstance(condition, str) and condition.strip(), condition
        if "${{" in condition:
            assert condition.startswith("${{") and condition.endswith("}}"), condition
            assert condition.count("${{") == 1, condition


# ---------------------------------------------------------------------------
# CHANGELOG.md
# ---------------------------------------------------------------------------


def test_changelog_follows_keep_a_changelog_for_current_version() -> None:
    text = _CHANGELOG.read_text(encoding="utf-8")
    assert text.startswith("# Changelog\n")
    assert "https://keepachangelog.com/en/1.1.0/" in text
    assert "## [0.1.0]" in text
    assert "### Added" in text
