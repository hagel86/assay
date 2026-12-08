"""No test of the default suite calls the real docker.

``conftest`` puts a fake one first on the PATH for every test not marked ``integration`` or
``openshell``, from before anything is collected, and fails a test that calls it. These are
the guard's own tests.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import fake_docker

_ROOT = Path(__file__).resolve().parents[1]
# How the inner runs are started: with this repository's configuration, and with the
# repository's ``conftest`` as a plugin, since their one test module lives outside it.
_INNER_PYTEST = (
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-q",
    "-p",
    "conftest",
    "-c",
    str(_ROOT / "pyproject.toml"),
)

# A module that asks docker whether there is a daemon while it is imported, as a module of
# the suite does through the ``skipif`` on its tests.
_AT_IMPORT = """\
import os
import shutil
import subprocess

FOUND = shutil.which("docker")
ANSWERED = subprocess.run(["docker", "info", "--quiet"], capture_output=True, check=False)


def test_the_guard_was_in_front_from_before_anything_was_collected() -> None:
    # Behind the guard's docker is the one this run was given. In front of it is another.
    assert FOUND not in (None, os.environ["INNER_DOCKER"])
    # It refuses, so the daemon is never asked.
    assert ANSWERED.returncode != 0
    # What was in front while the module was imported is what is in front in a test.
    assert shutil.which("docker") == FOUND
"""

_CALLS = """\
import subprocess


def test_calls_docker() -> None:
    subprocess.run(["docker", "ps", "-aq", "--filter", "name=assay-eval-"], check=False)
"""

_MARKED = """\
import os
import shutil

import pytest


@pytest.mark.integration
def test_sees_the_docker_behind_the_guard() -> None:
    assert shutil.which("docker") == os.environ["INNER_DOCKER"]
"""

_UNMARKED = """\
import os
import shutil


def test_gets_the_guard_s_docker() -> None:
    assert shutil.which("docker") not in (None, os.environ["INNER_DOCKER"])
"""

_NESTED = """\
import shutil
from pathlib import Path

import conftest
import pytest


def test_runs_pytest_inprocess(pytester: pytest.Pytester) -> None:
    Path(__file__).with_name("guard_dir.txt").write_text(
        str(conftest.fake_docker()), encoding="utf-8"
    )
    pytester.makepyfile(test_inner_one="def test_ok():\\n    assert True\\n")
    run = pytester.runpytest_inprocess(plugins=[conftest])
    run.assert_outcomes(passed=1)


def test_still_sees_the_guard_after_an_inprocess_session() -> None:
    guard = conftest.fake_docker()
    assert (guard / "docker").is_file()
    assert shutil.which("docker") == str(guard / "docker")
"""


def _run_inner(where: Path, source: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pytest on one test module written under ``where``, with the guard active from
    before anything is collected.

    The docker behind the guard refuses too, and is the first on the PATH the run is given
    that exists for certain: with the guard or without it, nothing of these runs reaches a
    daemon. It is named to the module in ``INNER_DOCKER``."""
    (where / "test_inner.py").write_text(source, encoding="utf-8")
    behind = where / "bin"
    behind.mkdir(exist_ok=True)
    (behind / "docker").write_text(
        "#!/bin/sh\necho 'the docker behind the guard' >&2\nexit 1\n", encoding="utf-8"
    )
    (behind / "docker").chmod(0o755)
    guard = str(fake_docker())
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p != guard)
    pythonpath = os.pathsep.join([str(_ROOT / "tests"), os.environ.get("PYTHONPATH", "")])
    # Nothing of the environment's own word on how pytest is to run: with a mark expression
    # in PYTEST_ADDOPTS, an inner run would not be the default suite.
    kept = {
        name: value
        for name, value in os.environ.items()
        if name not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")
    }
    return subprocess.run(
        [sys.executable, *_INNER_PYTEST, str(where / "test_inner.py"), *args],
        cwd=where,
        env={
            **kept,
            "PATH": f"{behind}{os.pathsep}{path}",
            "PYTHONPATH": pythonpath,
            "INNER_DOCKER": str(behind / "docker"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_a_test_of_the_default_suite_finds_the_fake_docker_first() -> None:
    assert shutil.which("docker") == str(fake_docker() / "docker")
    assert os.environ["PATH"].startswith(str(fake_docker()) + os.pathsep)


def test_the_fake_docker_refuses_and_writes_down_how_it_was_called() -> None:
    calls = fake_docker() / "calls"
    before = calls.read_text(encoding="utf-8") if calls.exists() else ""
    try:
        done = subprocess.run(
            [str(fake_docker() / "docker"), "ps", "-aq"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert (done.returncode, done.stdout) == (1, "")
        written = calls.read_text(encoding="utf-8") if calls.exists() else ""
        assert written == before + "ps -aq\n"
    finally:
        # The call was this test's own, and is not to fail it at the guard's.
        if calls.exists():
            calls.write_text(before, encoding="utf-8")


def test_the_fake_docker_is_in_front_from_before_anything_is_collected(tmp_path: Path) -> None:
    done = _run_inner(tmp_path, _AT_IMPORT)

    assert done.returncode == 0, done.stdout + done.stderr


def test_a_test_that_calls_docker_fails_and_says_how(tmp_path: Path) -> None:
    done = _run_inner(tmp_path, _CALLS)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "this test called docker:" in done.stdout, done.stdout
    assert "ps -aq --filter name=assay-eval-" in done.stdout, done.stdout


def test_a_test_marked_integration_is_left_the_docker_behind_the_guard(tmp_path: Path) -> None:
    done = _run_inner(tmp_path, _MARKED, "-m", "integration")

    assert done.returncode == 0, done.stdout + done.stderr


def test_a_test_with_no_marker_gets_the_fake_docker_where_marked_tests_are_selected_too(
    tmp_path: Path,
) -> None:
    # Not the default suite: the marked tests are to run, with the docker of the machine. In
    # such a run the guard is put in front for each unmarked test alone, and taken away after.
    done = _run_inner(tmp_path, _UNMARKED, "-m", "not openshell")

    assert done.returncode == 0, done.stdout + done.stderr


def test_the_inner_run_is_the_default_suite_whatever_the_environment_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whoever runs the suite may have PYTEST_ADDOPTS set, with a mark expression in it. The
    # runs that test the guard are to be the default suite whatever it says.
    monkeypatch.setenv("PYTEST_ADDOPTS", '-m "not integration"')

    done = _run_inner(tmp_path, _AT_IMPORT)

    assert done.returncode == 0, done.stdout + done.stderr


def test_an_inprocess_pytest_session_does_not_remove_the_outer_guard_until_the_outer_ends(
    tmp_path: Path,
) -> None:
    # Tests such as tests/test_must_run.py run pytest in-process with conftest as a plugin.
    # That inner session's pytest_sessionfinish must not delete the outer run's fake docker
    # while later tests still rely on it; the outer session's finish removes it.
    done = _run_inner(tmp_path, _NESTED)

    assert done.returncode == 0, done.stdout + done.stderr
    guard_dir = Path((tmp_path / "guard_dir.txt").read_text(encoding="utf-8"))
    assert not guard_dir.exists(), f"outer session left {guard_dir} behind"


_SEQUENTIAL = """\
import json
import os
import sys

import pytest

dirs: list[str] = []


class _Record:
    @pytest.hookimpl(trylast=True)
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        _ = session
        dirs.append(str(sys.modules["conftest"].fake_docker()))


args = [
    "tests/test_no_real_docker.py::test_a_test_of_the_default_suite_finds_the_fake_docker_first",
    "-x",
    "-q",
    "-p",
    "no:randomly",
    "-p",
    "no:cacheprovider",
]
rc1 = int(pytest.main(args, plugins=[_Record()]))
rc2 = int(pytest.main(args, plugins=[_Record()]))
print(
    "RESULT:"
    + json.dumps({"rc1": rc1, "rc2": rc2, "dirs": dirs, "path": os.environ.get("PATH", "")})
)
"""


def test_sequential_pytest_sessions_keep_fake_docker_aligned_and_clean(tmp_path: Path) -> None:
    # mutmut runs pytest.main() sequentially in one Python process (run_stats, then
    # run_clean_tests). Each session reloads tests/conftest.py while test modules stay cached in
    # sys.modules; fake_docker() must stay aligned with the active session, and each session's
    # finish must remove its temp dir and strip it from PATH.
    inner_tmp = tmp_path / "tmp"
    inner_tmp.mkdir()
    guard = str(fake_docker())
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p != guard)
    kept = {
        name: value
        for name, value in os.environ.items()
        if name not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")
    }
    done = subprocess.run(
        [sys.executable, "-c", _SEQUENTIAL],
        cwd=_ROOT,
        env={**kept, "PATH": path, "TMPDIR": str(inner_tmp)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    result_lines = [line for line in done.stdout.splitlines() if line.startswith("RESULT:")]
    assert len(result_lines) == 1, done.stdout + done.stderr
    result = json.loads(result_lines[0].removeprefix("RESULT:"))

    assert result["rc1"] == 0, done.stdout + done.stderr
    assert result["rc2"] == 0, done.stdout + done.stderr
    assert len(result["dirs"]) == 2
    assert list(inner_tmp.glob("assay-fake-docker-*")) == []
    final_path_entries = result["path"].split(os.pathsep)
    for d in result["dirs"]:
        assert not Path(d).exists(), f"fake-docker dir still exists: {d}"
        assert d not in final_path_entries, f"fake-docker dir still on PATH: {d}"

