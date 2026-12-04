"""How the repository's pytest configuration selects tests by marker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


def _run_pytest(probe: Path, *args: str) -> tuple[int, str]:
    """Run the repository's pytest configuration over ``probe``, a test outside the tree."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(_REPO / "pyproject.toml"),
            "--rootdir",
            str(_REPO),
            *args,
            str(probe),
        ],
        capture_output=True,
        text=True,
        cwd=_REPO,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def test_a_test_marked_openshell_runs_only_when_asked_for(tmp_path: Path) -> None:
    # A default run has no live OpenShell. A test that needs one is marked openshell, and
    # is left out of a default run the way an integration test is; `-m openshell` asks
    # for it. The marker is a known one, so --strict-markers takes it.
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "import pytest\n"
        "\n"
        "\n"
        "@pytest.mark.openshell\n"
        "def test_needs_a_live_openshell() -> None:\n"
        "    raise AssertionError('ran without being asked for')\n",
        encoding="utf-8",
    )

    code, out = _run_pytest(probe)
    assert "1 deselected" in out, out
    assert "ran without being asked for" not in out, out

    code, out = _run_pytest(probe, "-m", "openshell")
    assert code == 1, out
    assert "ran without being asked for" in out, out

    code, out = _run_pytest(probe, "--strict-markers", "-m", "openshell")
    assert code == 1, out
    assert "not found in `markers`" not in out, out
