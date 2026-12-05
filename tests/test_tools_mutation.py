"""The mutation run's driver, ``tools/mutation.py``, on a small project of its own.

mutmut makes the mutants and runs the tests on each. The driver says which files to mutate,
reads what came out, and fails the run on a mutant no test could tell from the original.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from conftest import GitRepo

_ROOT = Path(__file__).resolve().parents[1]

_ADD = "def add(a, b):\n    return a + b\n"
_TWICE = "def twice(x):\n    return x * 2\n"
# A test that can tell `a - b` from `a + b`, and one that cannot (0 - 0 is 0 too).
_STRONG_TEST = (
    "from calc.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    "    assert add(-1, 1) == 0\n"
)
_WEAK_TEST = "from calc.calc import add\n\n\ndef test_add():\n    assert add(0, 0) == 0\n"
# `x / 2` and `x * 2` agree on 0, so this one leaves that mutant alive.
_WEAK_TOO = "from calc.other import twice\n\n\ndef test_twice():\n    assert twice(0) == 0\n"


def _project(git_repo: GitRepo, *, test: str = _STRONG_TEST, other: str | None = _WEAK_TOO) -> None:
    """A project of two modules, each with a test. ``HEAD`` holds all of it."""
    files = {
        "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-p no:cacheprovider"\n',
        "src/calc/__init__.py": "",
        "src/calc/calc.py": _ADD,
        "tests/test_calc.py": test,
    }
    if other is not None:
        files["src/calc/other.py"] = _TWICE
        files["tests/test_other.py"] = other
    git_repo.commit(files)


def _run(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The driver, run in ``project`` as CI runs it in the repository."""
    return subprocess.run(
        [sys.executable, "-m", "tools.mutation", *args],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
        env={**os.environ, "PYTHONPATH": str(_ROOT)},
    )


def test_a_mutant_no_test_can_tell_from_the_original_fails_the_run_and_is_shown(
    git_repo: GitRepo,
) -> None:
    _project(git_repo, test=_WEAK_TEST)

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    # Each one by name, with where it is and what it does differently.
    # Each one by name, with where it is and what it does differently.
    for name, where, before, after in (
        ("calc.calc.x_add__mutmut_1", "src/calc/calc.py:2", "return a + b", "return a - b"),
        ("calc.other.x_twice__mutmut_1", "src/calc/other.py:2", "return x * 2", "return x / 2"),
        ("calc.other.x_twice__mutmut_2", "src/calc/other.py:2", "return x * 2", "return x * 3"),
    ):
        assert f"survived  {name}  {where}" in done.stdout, done.stdout
        assert f"-    {before}\n+    {after}" in done.stdout
    assert "3 mutants: 0 killed, 3 survived" in done.stdout, done.stdout


def test_a_test_that_can_tell_the_mutant_from_the_original_passes_the_run(
    git_repo: GitRepo,
) -> None:
    _project(git_repo, test=_STRONG_TEST, other=None)

    done = _run(git_repo.path, "--all")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 killed" in done.stdout and "0 survived" in done.stdout, done.stdout


def test_a_mutant_no_test_reaches_is_counted_and_does_not_fail_the_run(git_repo: GitRepo) -> None:
    # What fails a run is a mutant that survived. One no test reached is a gap in the tests,
    # said here and in the nightly report, not a change that broke anything.
    _project(git_repo, test=_STRONG_TEST, other=None)
    git_repo.commit({"src/calc/other.py": _TWICE})

    done = _run(git_repo.path, "--all")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "3 mutants: 1 killed, 0 survived, 2 no tests" in done.stdout, done.stdout


def test_a_source_file_with_nothing_to_mutate_passes_without_running_mutmut(
    git_repo: GitRepo,
) -> None:
    git_repo.commit(
        {
            "src/calc/__init__.py": "",
            "src/calc/consts.py": "TWO = 2\n",
            "tests/test_consts.py": "from calc.consts import TWO\n\n\ndef test_two():\n"
            "    assert TWO == 2\n",
        }
    )

    done = _run(git_repo.path, "--all")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "nothing to mutate" in done.stdout, done.stdout


def test_only_the_files_changed_since_the_base_are_mutated(git_repo: GitRepo) -> None:
    # calc.py is well tested and other.py is not. A change to calc.py alone must not fail on
    # other.py's surviving mutant; every file at once must.
    _project(git_repo)
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit({"src/calc/calc.py": '"""Sums."""\n\n' + _ADD, "README.md": "words\n"})

    changed = _run(git_repo.path, "--base", base)

    assert changed.returncode == 0, changed.stdout + changed.stderr
    assert "mutation: mutating 1 file(s): src/calc/calc.py" in changed.stdout, changed.stdout
    every = _run(git_repo.path, "--all")
    assert every.returncode == 1 and "calc.other.x_twice__mutmut_1" in every.stdout


def test_a_verdict_from_an_earlier_run_does_not_stand_once_a_test_is_weakened(
    git_repo: GitRepo,
) -> None:
    # A passing run first, so that a cached "killed" would be there to be reused.
    _project(git_repo, test=_STRONG_TEST, other=None)
    assert _run(git_repo.path, "--all").returncode == 0
    git_repo.commit({"tests/test_calc.py": _WEAK_TEST})

    again = _run(git_repo.path, "--all")

    assert again.returncode == 1, again.stdout + again.stderr
    assert "calc.calc.x_add__mutmut_1" in again.stdout


def test_what_an_earlier_run_left_behind_does_not_stand_in_a_later_one(git_repo: GitRepo) -> None:
    # A run on calc.py alone has mutmut copy other.py aside unmutated, and mutmut keeps what
    # it copied for its later runs. The next run, on everything, must mutate it all the same:
    # its surviving mutants are this run's to report.
    _project(git_repo)
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit({"src/calc/calc.py": '"""Sums."""\n\n' + _ADD})
    assert _run(git_repo.path, "--base", base).returncode == 0

    every = _run(git_repo.path, "--all")

    assert every.returncode == 1, every.stdout + every.stderr
    assert "survived  calc.other.x_twice__mutmut_1" in every.stdout, every.stdout


def test_a_base_that_cannot_be_read_fails_the_run_and_says_which(git_repo: GitRepo) -> None:
    _project(git_repo)

    done = _run(git_repo.path, "--base", "origin/no-such-branch")

    assert done.returncode == 1
    assert "origin/no-such-branch" in done.stdout + done.stderr


def test_a_change_that_touches_no_source_file_mutates_nothing_and_passes(git_repo: GitRepo) -> None:
    _project(git_repo)
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit({"README.md": "words\n", "tests/test_calc.py": _WEAK_TEST + "\n"})

    done = _run(git_repo.path, "--base", base)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "nothing to mutate" in done.stdout, done.stdout
