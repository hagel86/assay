"""The mutation run's driver, ``tools/mutation.py``, on a small project of its own.

mutmut makes the mutants and runs the tests on each. The driver says which files to mutate,
reads what came out, and fails the run on a mutant no test could tell from the original.
"""

from __future__ import annotations

import configparser
import json
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import GitRepo

from tools import mutation, mutation_temps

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
_ALLOWLIST = "mutmut-allowlist.txt"
# What each part's baseline holds for it: a count of survivors.
_BASELINE = "mutmut-baseline.json"
# What `mutmut show` says of calc.py's one mutant.
_ADD_DIFF = "-    return a + b\n+    return a - b"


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


def _run(
    project: Path, *args: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """The driver, run in ``project`` as CI runs it in the repository, in ``project``'s
    environment with ``env`` over it."""
    return subprocess.run(
        [sys.executable, "-m", "tools.mutation", *args],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
        env={**os.environ, "PYTHONPATH": str(_ROOT), **(env or {})},
    )


def test_a_mutant_no_test_can_tell_from_the_original_fails_the_run_and_is_shown(
    git_repo: GitRepo,
) -> None:
    _project(git_repo, test=_WEAK_TEST)

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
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
    # It says why, and where to look.
    assert (
        done.stdout.strip() == "mutation: nothing to mutate: no function in the files under src/"
    ), done.stdout


@pytest.mark.parametrize("unreadable", ["src/calc/hidden", "src"])
def test_a_source_directory_that_cannot_be_read_fails_the_run_and_is_named(
    git_repo: GitRepo, unreadable: str
) -> None:
    if os.geteuid() == 0:  # root reads anything, whatever the mode bits say
        pytest.skip("running as root")
    # A module in a directory the run cannot look into, with no test of its own. Passed over
    # as if it were not there, no mutant of it is made and nothing in the run says so.
    _project(git_repo, other=None)
    git_repo.commit({"src/calc/hidden/__init__.py": "", "src/calc/hidden/other.py": _TWICE})
    locked = git_repo.path / unreadable
    locked.chmod(0)
    try:
        done = _run(git_repo.path, "--all")
    finally:
        locked.chmod(0o700)

    assert done.returncode == 1, done.stdout + done.stderr
    assert f"mutation: {unreadable}: cannot be read" in done.stderr, done.stdout + done.stderr
    assert "mutating" not in done.stdout, done.stdout


def test_a_checkout_with_no_src_at_all_fails_the_run_instead_of_passing(git_repo: GitRepo) -> None:
    # Nothing found under what is not there was a run with nothing to mutate, and a pass.
    git_repo.commit({"README.md": "words\n"})

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: src: cannot be read" in done.stderr, done.stdout + done.stderr
    assert "mutating" not in done.stdout, done.stdout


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


def test_a_stale_bytecode_file_masks_what_the_source_says_now_until_the_cache_is_cleared(
    tmp_path: Path,
) -> None:
    # A mutation run puts a mutated line into a source file and the original back afterwards.
    # Where the two are the same size and the file keeps its mtime, a .pyc compiled from one
    # is taken for the other's: Python checks nothing else.
    package = tmp_path / "pkg"
    package.mkdir()
    source = package / "mod.py"
    source.write_text("def answer():\n    return 1\n")
    env = {**os.environ, "PYTHONPATH": str(package)}
    env.pop("PYTHONDONTWRITEBYTECODE", None)

    def what_python_says() -> str:
        done = subprocess.run(
            [sys.executable, "-c", "import mod; print(mod.answer())"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    assert what_python_says() == "1"  # which compiles the source and leaves its .pyc behind
    assert list((package / "__pycache__").glob("mod.*.pyc"))
    before = source.stat()
    source.write_text("def answer():\n    return 2\n")  # the same size
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))  # and the same mtime
    assert what_python_says() == "1"  # not what the source says
    # What the interpreter is installed with is nobody's source, and is left alone.
    installed = tmp_path / ".venv" / "lib" / "__pycache__" / "x.pyc"
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")

    assert mutation.clear_pycache(tmp_path) == 1

    assert installed.exists()
    assert what_python_says() == "2"


def test_the_run_clears_every_bytecode_cache_before_it_copies_the_tree(git_repo: GitRepo) -> None:
    # mutmut copies src/ and tests/ into its own directory; what is compiled in either is
    # copied with it.
    _project(git_repo, test=_STRONG_TEST, other=None)
    stale = [
        git_repo.path / "src" / "calc" / "__pycache__" / "calc.cpython-312.pyc",
        git_repo.path / "tests" / "__pycache__" / "test_calc.cpython-312.pyc",
    ]
    for path in stale:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"stale")

    done = _run(git_repo.path, "--all")

    assert done.returncode == 0, done.stdout + done.stderr
    assert not [path.parent for path in stale if path.parent.exists()]


def test_whatever_else_is_at_the_root_goes_along_for_the_tests_to_read(tmp_path: Path) -> None:
    # The tests read README.md, docs/, policies/ and .github/ from the repository's root.
    # mutmut runs them from its own copy of the tree, so each has to be in it: everything at
    # the root goes, but for the checkout, the environment and mutmut's own directories.
    for name in ("docs", ".github", "policies", "tools", ".venv", ".git", "src", "mutants"):
        (tmp_path / name).mkdir()
    (tmp_path / "README.md").write_text("# a repository\n", encoding="utf-8")
    (tmp_path / ".venv" / "lib").mkdir()

    config = mutation.write_config(tmp_path, None)

    read = configparser.ConfigParser()
    read.read(config)
    assert [name for name in read.get("mutmut", "also_copy").split("\n") if name] == [
        ".github/",
        "README.md",
        "docs/",
        "policies/",
        "tools/",
    ]


# --- The temporary files of the sessions a run makes ---


def _root(temproot: Path, number: int, rest: str) -> Path:
    """A temporary root as a session of a run names one, directly under ``temproot``: the
    prefix, the number of the session's process, and what keeps the name its own."""
    path = temproot / f"{mutation_temps.PREFIX}{number}-{rest}"
    path.mkdir()
    return path


def _a_process_that_is_no_more() -> int:
    """The number of a process that has ended: one started for this and waited for."""
    done = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(done.stdout)


def test_mutmut_is_started_where_the_plugin_can_be_imported_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The configuration has every session load the plugin by its name, and pytest asks for it
    # before anything puts a directory on the path: the driver puts its own there for the
    # mutmut it starts.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    asks = tmp_path / "asks.py"
    asks.write_text(
        "import importlib.util\n"
        "print(\n"
        "    importlib.util.find_spec('tools') is not None\n"
        "    and importlib.util.find_spec('tools.mutation_temps') is not None\n"
        ")\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mutation, "_mutmut", lambda: sys.executable)

    done = mutation._mutmut_in(tmp_path, str(asks))

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "True", done.stdout


def test_the_command_takes_away_the_roots_of_processes_that_are_no_more_and_roots_a_day_old(
    tmp_path: Path,
) -> None:
    # A session that is killed before it ends leaves its root behind. One whose process is no
    # more goes, and one a day old goes too, since a process number is used again in time; a
    # session still running keeps its root.
    temproot = tmp_path / "temps"
    temproot.mkdir()
    _root(temproot, _a_process_that_is_no_more(), "gone0000")
    old = _root(temproot, os.getpid(), "old00000")
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    os.utime(old, (two_days_ago, two_days_ago))
    running = _root(temproot, os.getpid(), "running0")

    done = _run(tmp_path, "--clean-temp", env={"PYTEST_DEBUG_TEMPROOT": str(temproot)})

    assert done.returncode == 0, done.stdout + done.stderr
    assert [path.name for path in temproot.iterdir()] == [running.name]
    assert done.stdout.strip() == "mutation: removed 2 temporary root(s) left behind", done.stdout


def test_nothing_else_lying_in_the_temporary_directory_is_touched(tmp_path: Path) -> None:
    # However old it is, and whatever its name says: only a directory a session named, directly
    # under the root the sessions use, is the run's to take away.
    temproot = tmp_path / "temps"
    temproot.mkdir()
    dead = _a_process_that_is_no_more()
    # pytest's own directory for the user, and one of another naming; a name with no process
    # number in it; a file named as a root is; a link named as a root is. And, a level below,
    # a root that is not directly under the root the sessions use.
    top = [temproot / "pytest-of-runner", temproot / f"other-{dead}-abcdefgh"]
    top += [temproot / f"pytest-mutmut-n{dead}-abcdefgh", temproot / "elsewhere"]
    for path in top:
        path.mkdir()
    a_file = temproot / f"pytest-mutmut-{dead}-afile000"
    a_file.write_text("", encoding="utf-8")
    link = temproot / f"pytest-mutmut-{dead}-link0000"
    link.symlink_to(temproot / "pytest-of-runner")
    top += [a_file, link]
    below = _root(temproot / "elsewhere", dead, "below000")
    two_days_ago = time.time() - 2 * 24 * 60 * 60
    for path in [*top, below]:
        os.utime(path, (two_days_ago, two_days_ago), follow_symlinks=False)

    done = _run(tmp_path, "--clean-temp", env={"PYTEST_DEBUG_TEMPROOT": str(temproot)})

    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(path.name for path in temproot.iterdir()) == sorted(path.name for path in top), (
        done.stdout
    )
    assert below.is_dir() and link.is_symlink(), done.stdout
    assert done.stdout.strip() == "mutation: removed 0 temporary root(s) left behind", done.stdout


def test_a_temporary_directory_that_cannot_be_looked_in_fails_the_command_and_is_named(
    tmp_path: Path,
) -> None:
    # The sessions cannot make their roots in it either.
    if os.geteuid() == 0:  # root goes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    temproot = tmp_path / "temps"
    temproot.mkdir()
    temproot.chmod(0o000)
    try:
        done = _run(tmp_path, "--clean-temp", env={"PYTEST_DEBUG_TEMPROOT": str(temproot)})
    finally:
        temproot.chmod(0o755)

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout == "", done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot look into the temporary directory: "
        f"[Errno 13] Permission denied: '{temproot}'"
    ), done.stderr


# A test of the small project that keeps a file of its own, as the tests of the repository do.
_KEEPS_A_FILE = (
    "from calc.calc import add\n\n\n"
    "def test_add(tmp_path):\n"
    "    assert add(2, 3) == 5\n"
    "    (tmp_path / 'kept').write_text('yes', encoding='utf-8')\n"
)


def test_a_gate_run_takes_away_what_was_left_behind_first_and_leaves_nothing_of_its_own(
    tmp_path: Path, git_repo: GitRepo
) -> None:
    # Every session of a run keeps its temporary files under a root of its own and takes it
    # away when it ends. A session that was killed left its behind: the run that follows takes
    # such roots away before it starts, and leaves nothing of its own for the run after it.
    _project(git_repo, test=_KEEPS_A_FILE, other=None)
    temproot = tmp_path / "temps"
    temproot.mkdir()
    _root(temproot, _a_process_that_is_no_more(), "left0000")

    done = _run(git_repo.path, "--all", env={"PYTEST_DEBUG_TEMPROOT": str(temproot)})

    assert done.returncode == 0, done.stdout + done.stderr
    assert "mutation: removed 1 temporary root(s) left behind" in done.stdout, done.stdout
    assert list(temproot.iterdir()) == [], list(temproot.iterdir())


# Four files of the small project, with what mutmut makes of each: a file is as long as its
# comment, and one mutant is all it has.
_FEW = "def add(a, b):\n    # " + "words and more words " * 20 + "\n    return a + b\n"
_MANY = (
    "def total(a, b, c, d, e):\n    return a + b + c + d + e\n\n\ndef twice(x):\n    return x * 2\n"
)
_SOME = "def tri(a, b, c):\n    return a + b + c\n"
_PAIR = "def less(a, b, c):\n    return a - b - c\n"
_MUTANTS = {"few.py": 1, "many.py": 6, "some.py": 2, "pair.py": 2}
_SOURCES = {"few.py": _FEW, "many.py": _MANY, "some.py": _SOME, "pair.py": _PAIR}


def test_a_shard_is_its_share_of_the_mutants_and_no_more(tmp_path: Path) -> None:
    # The nightly run is cut into parts that each fit a job. Every file is in one part,
    # and the mutants are spread as evenly as the files allow: 11 mutants over two parts,
    # and neither has more than 6. The bytes of a file say nothing of the work it is: cut
    # by them, the one file with a comment in it would be a part of one mutant on its own,
    # against a part of ten.
    for name, text in _SOURCES.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    parts = [mutation.shard(tmp_path, sorted(_SOURCES), index, 2) for index in (1, 2)]

    assert sorted(name for part in parts for name in part) == sorted(_SOURCES)
    assert not set(parts[0]) & set(parts[1])
    assert [sum(_MUTANTS[name] for name in part) for part in parts] == [6, 5]


def test_a_shard_of_the_full_run_mutates_its_own_files_alone(git_repo: GitRepo) -> None:
    _project(git_repo)
    files = ("src/calc/calc.py", "src/calc/other.py")

    runs = [_run(git_repo.path, "--all", "--shard", f"{index}/2") for index in (1, 2)]

    by_file = {}
    for done in runs:
        (said,) = [
            line for line in done.stdout.splitlines() if line.startswith("mutation: mutating")
        ]
        (name,) = [name for name in files if name in said]
        by_file[name] = done
    assert set(by_file) == set(files), [done.stdout for done in runs]
    assert by_file[files[0]].returncode == 0, by_file[files[0]].stdout
    assert by_file[files[1]].returncode == 1, by_file[files[1]].stdout + by_file[files[1]].stderr
    assert "survived  calc.other.x_twice__mutmut_1" in by_file[files[1]].stdout


def test_each_part_of_the_full_run_is_given_about_as_many_mutants_as_the_others(
    git_repo: GitRepo,
) -> None:
    # Through the driver: the four files above, in two parts, with what each part wrote.
    git_repo.commit(
        {
            "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-p no:cacheprovider"\n',
            "src/calc/__init__.py": "",
            **{f"src/calc/{name}": text for name, text in _SOURCES.items()},
            "tests/test_all.py": (
                "from calc.few import add\nfrom calc.many import total\n"
                "from calc.pair import less\nfrom calc.some import tri\n\n\n"
                "def test_all():\n    assert add(1, 2) == 3\n    assert total(1, 1, 1, 1, 1) == 5\n"
                "    assert tri(1, 1, 1) == 3\n    assert less(5, 1, 1) == 3\n"
            ),
        }
    )
    git_repo.commit(
        {
            _BASELINE: _baseline(
                {f"src/calc/{name}": mutants for name, mutants in _MUTANTS.items()}, parts=2
            )
        }
    )
    (git_repo.path / "results").mkdir()
    made = []
    for index in (1, 2):
        kept = f"results/part-{index}.json"

        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            f"{index}/2",
            "--baseline",
            _BASELINE,
            "--result",
            kept,
        )

        assert done.returncode == 0, done.stdout + done.stderr
        found = json.loads((git_repo.path / kept).read_text(encoding="utf-8"))
        made.append(
            (found["mutants"], sum(_MUTANTS[file.split("/")[-1]] for file in found["files"]))
        )

    assert made == [(6, 6), (5, 5)], made


def test_a_file_mutmut_s_generator_refuses_fails_the_cut_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The count of a file's mutants is what a part is cut by. A file Python reads and
    # mutmut's generator does not, as one with syntax newer than its parser, is to fail the
    # run by name, and not in a traceback out of the generator.
    (tmp_path / "m.py").write_text(_ADD, encoding="utf-8")

    def refuses(*args: object) -> None:
        raise RuntimeError("no mutant of this")

    with monkeypatch.context() as patched:
        patched.setattr("mutmut.mutation.file_mutation.mutate_file_contents", refuses)
        with pytest.raises(
            mutation.MutationError, match=r"m\.py: mutmut makes no mutant of it "
        ) as failed:
            mutation.shard(tmp_path, ["m.py"], 1, 1)

    assert str(failed.value).startswith("m.py: mutmut makes no mutant of it (no mutant of this)")


def test_a_file_that_is_not_text_fails_the_cut_and_is_named(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_bytes(b"\xff\xfe\x00")

    with pytest.raises(mutation.MutationError, match=r"m\.py: not text "):
        mutation.shard(tmp_path, ["m.py"], 1, 1)


def test_a_shard_that_is_not_one_part_of_the_whole_is_refused(git_repo: GitRepo) -> None:
    _project(git_repo)
    for scope, shard in (
        (("--base", "HEAD"), "0/2"),
        (("--base", "HEAD"), "3/2"),
        (("--all",), "0/2"),
        (("--all",), "3/2"),
        (("--all",), "2"),
    ):
        done = _run(git_repo.path, *scope, "--shard", shard)

        assert done.returncode == 2 and "usage:" in done.stderr, done.stdout + done.stderr


# --- The nightly run as a ratchet ---


_CALC = "src/calc/calc.py"
_OTHER = "src/calc/other.py"
_MORE = "src/calc/more.py"


def _baseline(
    survived: dict[str, int],
    parts: int = 1,
    run: str = "https://example.com/runs/1",
    names: Mapping[str, Sequence[object]] | None = None,
) -> str:
    """A baseline as it is committed: for each file under ``src/``, how many of its mutants
    survived in the run the baseline was cut from, a nightly of ``parts`` parts, and the
    survivors of each file as ``names`` gives them, in its order."""
    held: dict[str, object] = {"run": run, "parts": parts, "survived": survived}
    if names is not None:
        held["names"] = {file: list(found) for file, found in names.items()}
    return json.dumps(held)


def test_a_part_may_leave_its_baseline_and_the_margin_on_it_and_not_one_more(
    git_repo: GitRepo,
) -> None:
    # The nightly run fails every night on the mutants that survive it, so its red says
    # nothing. As a ratchet it fails only when a part leaves more alive than its baseline
    # holds for the files in it, and a margin over that: as many passes, so does fewer, and
    # so does what is inside the margin.
    _project(git_repo)
    for held, code, said in (
        (2, 0, "2 survived, as many as the baseline of 2"),
        (1, 0, "2 survived, 1 more than the baseline of 1, inside its margin of 1"),
        (0, 1, "2 survived, 2 more than the baseline of 0, over its margin of 0"),
        (
            3,
            0,
            "2 survived, 1 fewer than the baseline of 3: to lower it, lower what "
            f"{_BASELINE} holds for the files of this part",
        ),
    ):
        git_repo.commit({_BASELINE: _baseline({_OTHER: held}, parts=1)})

        done = _run(git_repo.path, "--all", "--shard", "1/1", "--baseline", _BASELINE)

        assert done.returncode == code, done.stdout + done.stderr
        assert said in done.stdout, done.stdout
    # A run that is not given the baseline is not a ratchet: one survivor fails it, as a
    # pull request's run is failed.
    plain = _run(git_repo.path, "--all")
    assert plain.returncode == 1, plain.stdout + plain.stderr


@pytest.mark.parametrize(
    "held, limit",
    [
        (0, 0),
        (1, 2),
        (49, 50),
        (50, 51),
        (51, 53),
        (100, 102),
        (764, 780),
        (926, 945),
        (1136, 1159),
        (1358, 1386),
        (1839, 1876),
    ],
)
def test_the_margin_is_two_per_cent_of_the_baseline_rounded_up(
    tmp_path: Path, held: int, limit: int
) -> None:
    # The count of a part's survivors is not the same from one run to the next: of two runs
    # of one code, each had parts some survivors over the other's, with nothing changed. So a
    # part passes at its baseline, and at the baseline with two per cent over it, and fails
    # one survivor past that.
    baseline = mutation.read_baseline(_baseline({_OTHER: held}))

    def verdict_of(alive: int) -> int:
        ratchet = mutation.Ratchet(baseline, 1, 1, tmp_path / "mutation-result-1.json", (_OTHER,))
        mutants = [mutation.Mutant(f"m{n}", "survived") for n in range(alive)]
        return mutation.verdict(mutants, mutants, {}, ratchet)

    assert verdict_of(held) == 0
    assert verdict_of(limit) == 0
    assert verdict_of(limit + 1) == 1


def test_a_run_of_another_number_of_parts_than_the_baseline_is_refused(git_repo: GitRepo) -> None:
    # The baseline is of parts: what the first of six left alive says nothing of the first
    # of five. A run cut otherwise is not the run the baseline is for.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, parts=1)})

    done = _run(git_repo.path, "--all", "--shard", "1/2", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "the baseline is of 1 part, and this run is of 2" in done.stdout + done.stderr


def test_a_baseline_that_is_not_one_fails_the_run_and_says_what_is_wrong_with_it() -> None:
    # The file is read once a night and by nothing else, so what is wrong with it is said
    # then, or it would pass for a baseline. What is wrong with it as a baseline by file is
    # asked further down, where a night is read against one.
    good = json.loads(
        _baseline(
            {_CALC: 1, _OTHER: 2},
            parts=2,
            names={_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_2]},
        )
    )
    for broken, said in (
        ("", "not JSON"),
        ("[]", "not an object"),
        (json.dumps({key: value for key, value in good.items() if key != "run"}), "names no run"),
        (json.dumps({**good, "parts": "2"}), "parts: '2' is not a number"),
        (json.dumps({**good, "parts": 0}), "parts: 0 is not a number of parts"),
        (json.dumps({**good, "extra": 1}), "extra"),
        (json.dumps({**good, "names": []}), r"names: \[\] is not an object"),
    ):
        with pytest.raises(mutation.MutationError, match=said):
            mutation.read_baseline(broken)


def test_a_part_writes_what_it_found_for_the_ratchet_to_read(git_repo: GitRepo) -> None:
    # Written whatever the verdict: a part past what it is allowed fails, and the run's
    # table is to say by how much.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 0})})
    result = "mutation-result-1.json"

    done = _run(
        git_repo.path,
        "--all",
        "--shard",
        "1/1",
        "--baseline",
        _BASELINE,
        "--result",
        result,
    )

    assert done.returncode == 1, done.stdout + done.stderr
    assert (git_repo.path / result).is_file(), done.stdout + done.stderr
    written = json.loads((git_repo.path / result).read_text(encoding="utf-8"))
    assert written == {
        "part": 1,
        "parts": 1,
        "mutants": 3,
        "killed": 1,
        "survived": 2,
        "names": ["calc.other.x_twice__mutmut_1", "calc.other.x_twice__mutmut_2"],
        "files": [_CALC, _OTHER],
    }


def test_what_a_part_wrote_counts_as_killed_only_what_a_test_killed(tmp_path: Path) -> None:
    # A mutant whose tests ran out of their time was caught, but by no test that could tell
    # it from the original: the night's table is not to count it among the killed.
    mutants = [
        mutation.Mutant("a", "killed"),
        mutation.Mutant("b", "timeout"),
        mutation.Mutant("c", "no tests"),
        mutation.Mutant("d", "survived"),
        mutation.Mutant("e", "skipped"),
    ]
    result = tmp_path / "mutation-result-1.json"
    ratchet = mutation.Ratchet(
        mutation.read_baseline(_baseline({_OTHER: 1})), 1, 1, result, (_OTHER,)
    )

    assert mutation.verdict(mutants, [mutants[3]], {}, ratchet) == 0
    assert json.loads(result.read_text(encoding="utf-8")) == {
        "part": 1,
        "parts": 1,
        "mutants": 5,
        "killed": 1,
        "survived": 1,
        "names": ["d"],
        "files": [_OTHER],
    }


def test_what_a_part_wrote_counts_an_inconclusive_mutant_as_neither_killed_nor_survived(
    tmp_path: Path,
) -> None:
    # A mutant that came to no verdict is no survivor, so it raises no part's count;
    # and no test killed it, so the night's table does not count it among the killed.
    mutants = [
        mutation.Mutant("a", "killed"),
        mutation.Mutant("b", "inconclusive"),
        mutation.Mutant("c", "survived"),
    ]
    result = tmp_path / "mutation-result-1.json"
    ratchet = mutation.Ratchet(
        mutation.read_baseline(_baseline({_OTHER: 1})), 1, 1, result, (_OTHER,)
    )

    assert mutation.verdict(mutants, [mutants[2]], {}, ratchet) == 0
    assert json.loads(result.read_text(encoding="utf-8")) == {
        "part": 1,
        "parts": 1,
        "mutants": 3,
        "killed": 1,
        "survived": 1,
        "names": ["c"],
        "files": [_OTHER],
    }


def test_a_part_s_result_names_its_survivors_in_order(tmp_path: Path) -> None:
    # The names are what one night is read against another by. The same survivors are the
    # same file, whatever order the run listed them in.
    mutants = [mutation.Mutant(name, "survived") for name in ("d", "b", "c", "a")]
    result = tmp_path / "mutation-result-1.json"
    ratchet = mutation.Ratchet(
        mutation.read_baseline(_baseline({_OTHER: 4})), 1, 1, result, (_OTHER,)
    )

    assert (
        mutation.verdict(mutants, [mutants[2], mutants[0], mutants[3], mutants[1]], {}, ratchet)
        == 0
    )
    assert json.loads(result.read_text(encoding="utf-8"))["names"] == ["a", "b", "c", "d"]


def test_a_mutant_mutmut_left_out_fails_no_run() -> None:
    # Caught is caught, by whichever way it came. A mutant mutmut skipped was left alive by
    # no test, and counted with the survivors it would raise a part's count by as many as
    # mutmut left out.
    for caught in ("killed", "timeout", "skipped", "caught by type check", "no tests"):
        assert not mutation.fails_the_run(mutation.Mutant("a", caught)), caught
    assert mutation.fails_the_run(mutation.Mutant("a", "survived"))


def test_a_refused_allowlist_entry_fails_a_part_however_few_survivors_it_left(
    tmp_path: Path,
) -> None:
    # An entry that no longer holds is refused, and the mutant it named is one that survived.
    # The baseline is not to let that through: at its count or under it, the part fails.
    survived = mutation.Mutant("d", "survived")
    at = mutation.Ratchet(mutation.read_baseline(_baseline({_OTHER: 1})), 1, 1, None, (_OTHER,))
    under = mutation.Ratchet(mutation.read_baseline(_baseline({_OTHER: 5})), 1, 1, None, (_OTHER,))

    assert mutation.verdict([survived], [survived], {}, at) == 0
    assert mutation.verdict([survived], [survived], {"x": "stale"}, at) == 1
    assert mutation.verdict([survived], [survived], {"x": "stale"}, under) == 1


def test_a_part_of_the_nightly_run_with_nothing_to_mutate_fails_rather_than_pass(
    git_repo: GitRepo,
) -> None:
    # A run with nothing to mutate passes. Not a part of the nightly run: the run is cut
    # into parts for each of them to mutate something, and a part that finds nothing is no
    # verdict on the files it should have had, so it is not to pass as if it had killed them.
    _project(git_repo, test=_STRONG_TEST, other=None)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, parts=2)})

    done = _run(git_repo.path, "--all", "--shard", "2/2", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    # It says that and nothing else: not that the files hold no function, which is another
    # part's doing, and would send whoever reads it looking in the wrong place.
    assert done.stdout == "", done.stdout
    assert done.stderr.strip() == ("mutation: ratchet: part 2 of 2 has nothing to mutate"), (
        done.stderr
    )


def test_a_part_of_the_nightly_run_with_no_file_to_mutate_fails_rather_than_pass(
    git_repo: GitRepo,
) -> None:
    # As one whose files hold no function: with no Python file under src/ at all, the part is
    # no verdict on the files it should have had, and is not to pass as if it had killed them.
    git_repo.commit(
        {
            "src/README.txt": "no python files\n",
            "tests/test_calc.py": _STRONG_TEST,
            _BASELINE: _baseline({_OTHER: 2}, parts=2),
        }
    )

    done = _run(git_repo.path, "--all", "--shard", "1/2", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout == "", done.stdout
    assert done.stderr.strip() == ("mutation: ratchet: part 1 of 2 has nothing to mutate"), (
        done.stderr
    )


def test_a_baseline_that_cannot_be_read_fails_the_run_and_says_which(git_repo: GitRepo) -> None:
    _project(git_repo, test=_STRONG_TEST, other=None)

    done = _run(git_repo.path, "--all", "--shard", "1/1", "--baseline", "no-such-baseline.json")

    assert done.returncode == 1, done.stdout + done.stderr
    # It says that and nothing else, and mutates nothing: the run ends there, and is not to
    # go on, to crash on a baseline it has not.
    assert done.stdout == "", done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot read the baseline 'no-such-baseline.json': "
        "[Errno 2] No such file or directory: 'no-such-baseline.json'"
    ), done.stderr


def test_a_result_whose_directory_is_not_there_is_refused_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # A part of the nightly run is hours of work. Where its result is to go is to be
    # asked of the disk at the start, and not found unwritable when the work is over.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2})})

    done = _run(
        git_repo.path,
        "--all",
        "--shard",
        "1/1",
        "--baseline",
        _BASELINE,
        "--result",
        "no-such-dir/result.json",
    )

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot write the result 'no-such-dir/result.json': no directory 'no-such-dir'"
    ), done.stderr


def test_a_result_that_is_a_directory_is_refused_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # The same question, asked at the same time: a directory is there, and nothing can be
    # written into it as a file. Found at the end, it would cost the part its whole run.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2})})

    done = _run(git_repo.path, "--all", "--shard", "1/1", "--baseline", _BASELINE, "--result", ".")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip() == ("mutation: cannot write the result '.': it is a directory"), (
        done.stderr
    )


def test_a_result_in_a_directory_nothing_can_be_written_into_is_refused_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # The same question a third way: the directory is there and is not a file's place, and
    # the run has no leave to write in it.
    if os.geteuid() == 0:  # root writes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2})})
    kept = git_repo.path / "kept"
    kept.mkdir()
    kept.chmod(0o555)
    try:
        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            "1/1",
            "--baseline",
            _BASELINE,
            "--result",
            "kept/result.json",
        )
    finally:
        kept.chmod(0o755)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot write the result 'kept/result.json': no permission"
    ), done.stderr


def test_a_result_file_nothing_can_be_written_over_is_refused_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # A result of the night before is there, and is to be written over. Its directory lets
    # that be written; the file does not.
    if os.geteuid() == 0:  # root writes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2})})
    result = git_repo.path / "mutation-result-1.json"
    result.write_text("{}", encoding="utf-8")
    result.chmod(0o444)
    try:
        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            "1/1",
            "--baseline",
            _BASELINE,
            "--result",
            result.name,
        )
    finally:
        result.chmod(0o644)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot write the result 'mutation-result-1.json': no permission"
    ), done.stderr
    assert result.read_text(encoding="utf-8") == "{}"


def test_a_result_in_a_directory_that_cannot_be_looked_in_is_refused_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # A directory with no leave to look inside it: the question itself is refused, and the
    # answer is to be the same.
    if os.geteuid() == 0:  # root goes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2})})
    kept = git_repo.path / "kept"
    kept.mkdir()
    kept.chmod(0o000)
    try:
        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            "1/1",
            "--baseline",
            _BASELINE,
            "--result",
            "kept/result.json",
        )
    finally:
        kept.chmod(0o755)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip().startswith(
        "mutation: cannot write the result 'kept/result.json': no permission ("
    ), done.stderr


# --- The whole nightly run, read against the baseline ---


def _result(
    part: int, parts: int, *, files: Sequence[str], mutants: int, killed: int, survived: int
) -> mutation.ShardResult:
    """What one part wrote, as if it had run on ``files``."""
    return mutation.ShardResult(part, parts, mutants, killed, survived, (), tuple(files))


_FIRST_FILE = "src/first.py"
_SECOND_FILE = "src/second.py"
_TWO_PARTS = _baseline({_FIRST_FILE: 1136, _SECOND_FILE: 764}, parts=2)
_FIRST: dict[str, Any] = dict(files=[_FIRST_FILE], mutants=4949, killed=3616, survived=1136)
_SECOND: dict[str, Any] = dict(files=[_SECOND_FILE], mutants=4615, killed=3836, survived=764)


def test_a_part_that_reported_nothing_fails_the_check_and_is_named() -> None:
    # A part's job is cancelled, or runs out of its time, or fails before the driver writes
    # a result: the run has no verdict for the part, and is not to pass as if it had.
    baseline = mutation.read_baseline(_TWO_PARTS)
    first = _result(1, 2, **_FIRST)
    said = (
        "part 2 of 2 reported nothing: it was cancelled, ran out of time, or failed before "
        "it wrote a result"
    )

    assert mutation.check(baseline, [first]) == [said]
    assert mutation.check(baseline, []) == [
        "part 1 of 2 reported nothing: it was cancelled, ran out of time, or failed before "
        "it wrote a result",
        said,
    ]
    assert mutation.check(baseline, [first, _result(2, 2, **_SECOND)]) == []


def test_the_check_fails_a_part_past_its_baseline_and_margin() -> None:
    # The part's own run said so, and the whole run says it again: the table is read by
    # whoever looks at the night, and is not to disagree with the verdict.
    baseline = mutation.read_baseline(_TWO_PARTS)
    first = _result(1, 2, **_FIRST)

    def night(second: int) -> list[str]:
        return mutation.check(baseline, [first, _result(2, 2, **{**_SECOND, "survived": second})])

    # 764 is held for the second part, and 16 over it: two per cent, rounded up.
    assert night(762) == []
    assert night(765) == []
    assert night(780) == []
    assert night(781) == [
        "part 2 of 2: 781 survived, 17 more than its baseline of 764, over its margin of 16"
    ]


def test_a_result_from_a_run_of_another_number_of_parts_fails_the_check() -> None:
    baseline = mutation.read_baseline(_TWO_PARTS)

    problems = mutation.check(
        baseline,
        [
            _result(1, 2, **_FIRST),
            _result(2, 5, files=[_SECOND_FILE], mutants=1, killed=0, survived=0),
        ],
    )

    assert problems == ["part 2 of 2 reported as part 2 of 5: the baseline is of 2 parts"]


def test_a_result_for_a_part_the_baseline_does_not_hold_fails_the_check() -> None:
    # A result that says it is the seventh of seven sits beside a night of two parts. It is
    # of another run, and is not to lie there unremarked while the run passes.
    baseline = mutation.read_baseline(_TWO_PARTS)
    night = [_result(1, 2, **_FIRST), _result(2, 2, **_SECOND)]

    stray = mutation.check(
        baseline, [*night, _result(7, 7, files=["src/seventh.py"], mutants=1, killed=0, survived=0)]
    )

    assert stray == ["part 7 of 7 reported, and the baseline is of 2 parts"]


def test_two_results_for_one_part_fail_the_check_and_neither_is_the_part_s_verdict() -> None:
    # Which of the two is the night's is not for the check to guess, by name or by order:
    # the second says fewer survivors than the baseline, and would let the part pass.
    baseline = mutation.read_baseline(_TWO_PARTS)
    twice = [
        _result(1, 2, **_FIRST),
        _result(2, 2, **_SECOND),
        _result(2, 2, **{**_SECOND, "survived": 1}),
    ]

    assert mutation.check(baseline, twice) == [
        "part 2 of 2 reported twice: one result is to say what it found"
    ]
    # And the table sums neither: the part has a row that says it has no verdict.
    assert mutation.table(baseline, twice) == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |\n"
        "| 2 of 2 | - | - | - | - | - | no result |\n"
        "| the 1 of 2 parts that reported | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |"
    )


def test_a_part_that_reported_three_times_is_not_said_to_have_reported_twice() -> None:
    # The count is in the message, and is to be the count.
    baseline = mutation.read_baseline(_TWO_PARTS)
    thrice = [
        _result(1, 2, **_FIRST),
        _result(2, 2, **_SECOND),
        _result(2, 2, **{**_SECOND, "survived": 1}),
        _result(2, 2, **{**_SECOND, "survived": 765}),
    ]

    assert mutation.check(baseline, thrice) == [
        "part 2 of 2 reported 3 times: one result is to say what it found"
    ]


def test_the_table_says_of_each_part_what_it_found_and_how_far_it_is_from_its_baseline() -> None:
    baseline = mutation.read_baseline(_TWO_PARTS)
    first = _result(1, 2, **_FIRST)
    second = _result(2, 2, **{**_SECOND, "survived": 761})

    assert mutation.table(baseline, [first, second]) == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |\n"
        "| 2 of 2 | 4615 | 3836 | 761 | 764 | 780 | -3 |\n"
        "| all | 9564 | 7452 | 1897 | 1900 | 1939 | -3 |"
    )
    # A part that reported nothing is a row of its own, and the last row is of what did.
    assert mutation.table(baseline, [first]) == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |\n"
        "| 2 of 2 | - | - | - | - | - | no result |\n"
        "| the 1 of 2 parts that reported | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |"
    )
    # A result from a run of another number of parts says nothing of a part here, and is
    # shown as no result, not summed as if it were one.
    assert mutation.table(
        baseline,
        [first, _result(2, 5, files=[_SECOND_FILE], mutants=1, killed=0, survived=0)],
    ) == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |\n"
        "| 2 of 2 | - | - | - | - | - | no result |\n"
        "| the 1 of 2 parts that reported | 4949 | 3616 | 1136 | 1136 | 1159 | 0 |"
    )


def _written(
    part: int,
    parts: int,
    files: Sequence[str],
    *,
    mutants: int,
    killed: int,
    names: Sequence[str] = (),
) -> str:
    """What a part wrote to its result, as text: the files it mutated and the survivors it
    counts."""
    found = {
        "part": part,
        "parts": parts,
        "mutants": mutants,
        "killed": killed,
        "survived": len(names),
        "names": list(names),
        "files": list(files),
    }
    return json.dumps(found)


_TWICE_1 = "calc.other.x_twice__mutmut_1"
_TWICE_2 = "calc.other.x_twice__mutmut_2"
_TWICE_3 = "calc.other.x_twice__mutmut_3"
_ADD_1 = "calc.calc.x_add__mutmut_1"
_SUB_1 = "calc.calc.x_sub__mutmut_1"
_MORE_1 = "calc.more.x_f__mutmut_1"
_MORE_2 = "calc.more.x_f__mutmut_2"
_NAMED = _baseline(
    {_CALC: 2, _OTHER: 1, _MORE: 1},
    parts=2,
    names={_CALC: [_ADD_1, _SUB_1], _OTHER: [_TWICE_1], _MORE: [_MORE_1]},
)


def _night_naming_its_mutants(git_repo: GitRepo) -> Path:
    """A project with a baseline that names its survivors and two results that name theirs,
    not in order. In the first part one survivor of the baseline's run is gone and two are
    new; in the second one is gone and one is new."""
    git_repo.commit({_BASELINE: _NAMED})
    (git_repo.path / "results").mkdir()
    for part, (files, names) in _MOVED.items():
        text = _written(part, 2, files, mutants=len(names) + 1, killed=1, names=names)
        (git_repo.path / "results" / f"part-{part}.json").write_text(text, encoding="utf-8")
    return git_repo.path


# What the two parts of the night above mutated and found: the first both files whose
# survivors the baseline names out of, the second a third file.
_MOVED = {
    1: ([_CALC, _OTHER], [_TWICE_3, _ADD_1, _SUB_1, _TWICE_2]),
    2: ([_MORE], [_MORE_2]),
}


def test_the_check_names_the_mutants_whose_verdict_is_not_the_baseline_run_s(
    git_repo: GitRepo,
) -> None:
    # A part's count of survivors is not the same from one run to the next. The table says by
    # how many it moved. The names say which mutants did: those that survived this run and
    # not the one the baseline was cut from, and those the other way round. The names are in
    # code spans: a name has two underscores in a row, which Markdown would read as emphasis.
    a_night = _night_naming_its_mutants(git_repo)

    whole = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 5 | 1 | 4 | 3 | 4 | 1 |\n"
        "| 2 of 2 | 2 | 1 | 1 | 1 | 2 | 0 |\n"
        "| all | 7 | 2 | 5 | 4 | 6 | 1 |\n"
        "\n"
        + _HOW_READ.format(in_all=5)
        + "\n"
        + f"- Part 1 of 2, this run only: `{_TWICE_2}`, `{_TWICE_3}`\n"
        + f"- Part 1 of 2, the baseline's run only: `{_TWICE_1}`\n"
        + f"- Part 2 of 2, this run only: `{_MORE_2}`\n"
        + f"- Part 2 of 2, the baseline's run only: `{_MORE_1}`\n"
    )


def test_a_part_where_no_verdict_moved_names_nothing(git_repo: GitRepo) -> None:
    # The same count can hide a move: one survivor gone and another new. Where none moved,
    # no name is under the paragraph, and the count in all says none did.
    git_repo.commit({_BASELINE: _baseline({_CALC: 1}, names={_CALC: [_ADD_1]})})
    (git_repo.path / "results").mkdir()
    (git_repo.path / "results" / "part-1.json").write_text(
        _written(1, 1, [_CALC], mutants=1, killed=0, names=[_ADD_1]), encoding="utf-8"
    )

    whole = _run(git_repo.path, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout.endswith(_HOW_READ.format(in_all=0)), whole.stdout


def test_the_list_goes_by_part_however_the_results_are_given() -> None:
    # The check hands the results to the list in the order of their files' names. The list
    # goes by part all the same.
    baseline = mutation.read_baseline(_NAMED)
    last_first = [
        mutation.read_result(
            _written(part, 2, files, mutants=len(names) + 1, killed=1, names=names)
        )
        for part, (files, names) in reversed(list(_MOVED.items()))
    ]

    listed = mutation.moved(baseline, last_first)

    assert listed == mutation.moved(baseline, last_first[::-1])
    assert listed.index("- Part 1 of 2,") < listed.index("- Part 2 of 2,")


@pytest.mark.parametrize("how", ["reported nothing", "reported twice", "is of another run"])
def test_a_part_with_no_verdict_of_its_own_is_not_compared(git_repo: GitRepo, how: str) -> None:
    # What the table gives no verdict is not compared, whatever its file says of its names.
    git_repo.commit({_BASELINE: _NAMED})
    (git_repo.path / "results").mkdir()
    if how != "reported nothing":
        (git_repo.path / "results" / "part-1.json").write_text(
            _written(
                1,
                1 if how == "is of another run" else 2,
                [_CALC, _OTHER],
                mutants=2,
                killed=1,
                names=[_SUB_1],
            ),
            encoding="utf-8",
        )
    if how == "reported twice":
        (git_repo.path / "results" / "again-1.json").write_text(
            _written(1, 2, [_CALC, _OTHER], mutants=2, killed=1, names=[_SUB_1]),
            encoding="utf-8",
        )
    (git_repo.path / "results" / "part-2.json").write_text(
        _written(2, 2, [_MORE], mutants=1, killed=0, names=[_MORE_1]), encoding="utf-8"
    )

    whole = _run(git_repo.path, "--check", "results", "--baseline", _BASELINE)

    assert whole.stdout.endswith(_HOW_READ.format(in_all=0)), whole.stdout


def test_a_result_that_names_no_survivors_is_not_compared_and_says_so(git_repo: GitRepo) -> None:
    # A result may say how many survived and no more. Its verdicts cannot be set against
    # the baseline's run, and the part says so.
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, names={_OTHER: [_TWICE_1, _TWICE_2]})})
    (git_repo.path / "results").mkdir()
    (git_repo.path / "results" / "part-1.json").write_text(
        '{"part": 1, "parts": 1, "mutants": 3, "killed": 1, "survived": 2, '
        f'"files": ["{_OTHER}"]}}',
        encoding="utf-8",
    )

    whole = _run(git_repo.path, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout.endswith(
        _HOW_READ.format(in_all=0)
        + "\n"
        + "- Part 1 of 1 named no survivors, so its verdicts are not compared.\n"
    ), whole.stdout


def test_a_part_that_names_no_survivors_does_not_end_the_list(git_repo: GitRepo) -> None:
    # Such a part has its line where it comes, and the parts after it keep theirs.
    git_repo.commit({_BASELINE: _NAMED})
    (git_repo.path / "results").mkdir()
    (git_repo.path / "results" / "part-1.json").write_text(
        f'{{"part": 1, "parts": 2, "mutants": 3, "killed": 1, "survived": 2, "files": '
        f'["{_CALC}", "{_OTHER}"]}}',
        encoding="utf-8",
    )
    (git_repo.path / "results" / "part-2.json").write_text(
        _written(2, 2, [_MORE], mutants=1, killed=0, names=[_MORE_2]), encoding="utf-8"
    )

    whole = _run(git_repo.path, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout.endswith(
        _HOW_READ.format(in_all=2)
        + "\n"
        + "- Part 1 of 2 named no survivors, so its verdicts are not compared.\n"
        + f"- Part 2 of 2, this run only: `{_MORE_2}`\n"
        + f"- Part 2 of 2, the baseline's run only: `{_MORE_1}`\n"
    ), whole.stdout


@pytest.mark.parametrize(
    ("names", "wrong"),
    [
        (["a"], "names: 1 where 2 survived"),
        (["a", "b", "c"], "names: 3 where 2 survived"),
        (["a", "a"], "names: 'a' is named twice"),
        ([1, 2], "names: 1 is not a name"),
        ("ab", "names: 'ab' is not a list of names"),
    ],
)
def test_a_result_that_names_other_than_its_survivors_is_refused(
    git_repo: GitRepo, names: object, wrong: str
) -> None:
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, names={_OTHER: [_TWICE_1, _TWICE_2]})})
    (git_repo.path / "results").mkdir()
    (git_repo.path / "results" / "part-1.json").write_text(
        json.dumps(
            {
                "part": 1,
                "parts": 1,
                "mutants": 3,
                "killed": 1,
                "survived": 2,
                "names": names,
                "files": [_OTHER],
            }
        ),
        encoding="utf-8",
    )

    done = _run(git_repo.path, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert f"mutation: results/part-1.json: {wrong}" in done.stderr, done.stderr
    assert "| 1 of 1 | - | - | - | - | - | no result |" in done.stdout, done.stdout


_GOOD_RESULT = (
    '{"part": 2, "parts": 2, "mutants": 4615, "killed": 3836, "survived": 764, '
    '"files": ["src/second.py"]}'
)


def test_a_result_that_is_not_one_is_refused_and_says_what_is_wrong_with_it() -> None:
    # What a part wrote is read once more by the whole run's check, and is to be refused
    # there if it is not a result: a file that says nothing is not a pass either.
    assert mutation.read_result(_GOOD_RESULT) == _result(2, 2, **_SECOND)
    good = json.loads(_GOOD_RESULT)
    for broken, said in (
        ("", "not JSON"),
        ("[]", "not an object"),
        (
            json.dumps({key: value for key, value in good.items() if key != "survived"}),
            "no survived",
        ),
        (json.dumps({**good, "survived": "764"}), "survived: '764' is not a count"),
        (json.dumps({**good, "survived": -1}), "survived: -1 is not a count"),
        (json.dumps({**good, "survived": False}), "survived: False is not a count"),
        (json.dumps({**good, "part": 0}), "part 0 of 2 is not one of them"),
        (json.dumps({**good, "part": 3}), "part 3 of 2 is not one of them"),
        (json.dumps({**good, "extra": 1}), "extra"),
    ):
        with pytest.raises(mutation.MutationError, match=said):
            mutation.read_result(broken)


_HOW_READ = (
    "**Mutants whose verdict is not the baseline run's: {in_all} in all.** *This run only* is a "
    "mutant that survived this run and not the run the baseline was cut from; *the baseline's "
    "run only*, one that survived there and not here.\n"
)
# Said by a baseline that names no survivors, as one written before it could: no verdict of
# the night can be set against the run the baseline was cut from.
_NOT_NAMED = (
    "**Mutants whose verdict is not the baseline run's.** The baseline names no survivors, so "
    "the verdicts of this run are not compared with the run it was cut from.\n"
)


_HEADER = (
    "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
    "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
)
_STRONG_ROW = "| {} of 2 | 1 | 1 | 0 | 0 | 0 | 0 |\n"
_WEAK_ROW = "| {} of 2 | 2 | 0 | 2 | 2 | 3 | 0 |\n"


def _weak_part(a_night: Path) -> int:
    """The part of a night of two that mutated the module whose test is weak."""
    found = json.loads((a_night / "results" / "part-1.json").read_text(encoding="utf-8"))
    return 1 if _OTHER in found["files"] else 2


def _rows(a_night: Path) -> str:
    """The table of a night of two, whichever of its parts has the weak module."""
    weak = _weak_part(a_night)
    return (
        (_WEAK_ROW if weak == 1 else _STRONG_ROW).format(1)
        + (_WEAK_ROW if weak == 2 else _STRONG_ROW).format(2)
        + "| all | 3 | 1 | 2 | 2 | 3 | 0 |\n"
    )


@pytest.fixture
def a_night(git_repo: GitRepo) -> Path:
    """A project after a nightly run of two parts that both passed: what each found is in
    ``results/``, as the run's jobs keep it. The second module's test is weak, so whichever
    part has it is the one with survivors."""
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_CALC: 0, _OTHER: 2}, parts=2)})
    (git_repo.path / "results").mkdir()
    for index in (1, 2):
        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            f"{index}/2",
            "--baseline",
            _BASELINE,
            "--result",
            f"results/part-{index}.json",
        )
        assert done.returncode == 0, done.stdout + done.stderr
    return git_repo.path


def test_the_check_reads_what_the_parts_wrote_and_shows_the_night(a_night: Path) -> None:
    # The parts run as jobs of their own and keep what they found; one last job reads them
    # all and says of the night what they found.
    whole = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout == _HEADER + _rows(a_night) + "\n" + _NOT_NAMED


def test_the_check_fails_on_a_part_whose_result_is_missing(a_night: Path) -> None:
    # A part that was cancelled, or timed out, or lost its result on the way, is not to
    # pass for a part that killed everything.
    (a_night / "results" / "part-2.json").unlink()

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: part 2 of 2 reported nothing" in done.stderr
    assert "| 2 of 2 | - | - | - | - | - | no result |" in done.stdout


def test_the_check_fails_on_a_night_whose_parts_did_not_all_end_well(a_night: Path) -> None:
    # A part fails on more than its survivors: on an entry of the allowlist it refused, for
    # one, which is said in its log and in no result. The parts' job ends failure then, and
    # the check is told how it ended: the night is not to pass on what the parts wrote alone.
    done = _run(a_night, "--check", "results", "--baseline", _BASELINE, "--ended", "failure")

    assert done.returncode == 1, done.stdout + done.stderr
    assert _rows(a_night) in done.stdout  # what the parts found is shown all the same
    assert "mutation: the parts' job ended failure: what a part said is in its log" in done.stderr


def test_the_check_passes_a_night_whose_parts_ended_well_when_told_how(a_night: Path) -> None:
    done = _run(a_night, "--check", "results", "--baseline", _BASELINE, "--ended", "success")

    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stderr == "", done.stderr


def test_the_check_refuses_an_end_it_cannot_read(a_night: Path) -> None:
    done = _run(a_night, "--check", "results", "--baseline", _BASELINE, "--ended", "fine")

    assert done.returncode == 2, done.stdout + done.stderr
    assert "--ended takes how the parts' job ended" in done.stderr


def test_the_check_fails_on_a_result_that_is_not_one_and_names_the_file(a_night: Path) -> None:
    lost = a_night / "results" / "part-1.json"
    lost.write_text("{", encoding="utf-8")

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: results/part-1.json: not JSON" in done.stderr, done.stderr


def test_the_check_fails_on_a_result_that_is_not_text_and_names_the_file(a_night: Path) -> None:
    # As one that is not JSON: a file that is not text says nothing of its part. The check is
    # to name the file and show the night's table, with the part as one that reported
    # nothing, and not to end the job in a traceback.
    weak = _weak_part(a_night)
    (a_night / "results" / "part-1.json").write_bytes(b"\xff\xfe\x00")

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: results/part-1.json: not text" in done.stderr, done.stderr
    assert "Traceback" not in done.stderr, done.stderr
    assert "| 1 of 2 | - | - | - | - | - | no result |" in done.stdout, done.stdout
    assert (_WEAK_ROW if weak == 2 else _STRONG_ROW).format(2) in done.stdout, done.stdout


def test_the_check_passes_over_what_is_no_json_file(a_night: Path) -> None:
    # Each part keeps a result of its own name. Anything else in the directory was put there
    # by something else, and is not read as a result. A `.json` file that is not one is.
    (a_night / "results" / "notes.txt").write_text("kept by hand", encoding="utf-8")

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout == _HEADER + _rows(a_night) + "\n" + _NOT_NAMED


def test_a_check_that_cannot_read_the_baseline_fails_and_checks_nothing(a_night: Path) -> None:
    # Held by no baseline, it has nothing to read the parts against, and is to say only that.
    done = _run(a_night, "--check", "results", "--baseline", "no-such-baseline.json")

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout == "", done.stdout
    assert done.stderr.strip() == (
        "mutation: cannot read the baseline 'no-such-baseline.json': "
        "[Errno 2] No such file or directory: 'no-such-baseline.json'"
    )


def test_a_check_whose_baseline_is_not_text_fails_and_checks_nothing(a_night: Path) -> None:
    # As one that cannot be read. A file that is not text holds no counts, and is not to
    # stand for a baseline of any size.
    (a_night / _BASELINE).write_bytes(b"\xff\xfe\x00")

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout == "", done.stdout
    assert done.stderr.startswith(
        f"mutation: cannot read the baseline '{_BASELINE}': not text ("
    ), done.stderr
    assert "Traceback" not in done.stderr, done.stderr


def test_the_arguments_are_refused_that_would_say_one_thing_and_do_another(
    git_repo: GitRepo,
) -> None:
    # A usage error says what was wrong and runs nothing. Each of these would have the run
    # stand for something other than what it was asked.
    _project(git_repo)
    for argv, said in (
        (("--check", "results"), "--check needs --baseline"),
        (
            ("--check", "results", "--baseline", _BASELINE, "--result", "r.json"),
            "--result is for --shard",
        ),
        (
            ("--all", "--baseline", _BASELINE),
            "--baseline is for --all with --shard, or for --check",
        ),
        (("--all", "--result", "r.json"), "--result is for --shard"),
        (("--all", "--shard", "3/2"), "--shard takes I/N"),
    ):
        done = _run(git_repo.path, *argv)

        assert done.returncode == 2, (argv, done.stdout, done.stderr)
        assert said in done.stderr, (argv, done.stderr)
        assert "mutation: mutating" not in done.stdout, (argv, done.stdout)


def test_the_help_says_what_the_check_fails_a_part_for(git_repo: GitRepo) -> None:
    # The help is where whoever runs the check by hand reads the rule. It is the rule the
    # check applies: a part fails past its baseline and the margin on that. The help folds
    # its lines to the terminal's width, so the words are read with the breaks out.
    done = _run(git_repo.path, "--help")
    said = " ".join(done.stdout.split())

    assert done.returncode == 0, done.stdout + done.stderr
    assert "fail on a part over its baseline and margin, or without a result" in said, said


def test_the_help_says_the_parts_are_cut_by_mutants(git_repo: GitRepo) -> None:
    # The help is where whoever cuts the parts differently, or by hand, reads the rule.
    done = _run(git_repo.path, "--help")
    said = " ".join(done.stdout.split())

    assert done.returncode == 0, done.stdout + done.stderr
    assert (
        "mutate the part I of N that the files are cut into, each about as many mutants as "
        "the others"
    ) in said, said
    assert "--shard I/N" in said, said


def test_the_help_says_what_the_check_names_and_what_the_baseline_holds(git_repo: GitRepo) -> None:
    # The help of --check says that the names of the mutants whose verdict moved are printed,
    # and the help of --baseline that the file holds the survivors of each file, and those
    # names.
    done = _run(git_repo.path, "--help")
    said = " ".join(done.stdout.split())

    assert done.returncode == 0, done.stdout + done.stderr
    assert (
        "show the night, name the mutants whose verdict is not the baseline run's, and fail" in said
    ), said
    assert "--check DIR" in said, said
    assert (
        "how many mutants of each file under src/ survived the run it was cut from, and their names"
    ) in said, said
    assert "Nothing writes it: to lower a count is a pull request" in said, said
    assert "--baseline FILE" in said, said


def test_a_base_that_cannot_be_read_fails_the_run_and_says_which(git_repo: GitRepo) -> None:
    _project(git_repo)

    done = _run(git_repo.path, "--base", "origin/no-such-branch")

    assert done.returncode == 1
    assert "origin/no-such-branch" in done.stdout + done.stderr


def test_a_source_file_that_cannot_be_read_fails_the_run_and_names_the_file(
    git_repo: GitRepo,
) -> None:
    # Each file to be mutated is read first, to see whether anything in it can be. One that
    # does not parse is named; one the disk refuses to give is named the same way.
    if os.geteuid() == 0:  # root reads anything, whatever the mode bits say
        pytest.skip("running as root")
    _project(git_repo)
    source = git_repo.path / "src" / "calc" / "calc.py"
    source.chmod(0o000)
    try:
        done = _run(git_repo.path, "--all")
    finally:
        source.chmod(0o644)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert done.stderr.strip().startswith("mutation: src/calc/calc.py: cannot be read ("), (
        done.stderr
    )


def test_a_source_file_that_is_not_text_fails_the_run_and_names_the_file(
    git_repo: GitRepo,
) -> None:
    # One whose bytes are not text is named as one the disk refuses to give is, and is not
    # shown in a traceback.
    _project(git_repo)
    (git_repo.path / "src" / "calc" / "consts.py").write_bytes(b"\xff\xfe\x00\x00")

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
    assert "Traceback" not in done.stderr, done.stderr
    assert done.stderr.strip().startswith("mutation: src/calc/consts.py: not text ("), done.stderr


def test_a_change_that_touches_no_source_file_mutates_nothing_and_passes(git_repo: GitRepo) -> None:
    _project(git_repo)
    base = git_repo.git("rev-parse", "HEAD").strip()
    git_repo.commit({"README.md": "words\n", "tests/test_calc.py": _WEAK_TEST + "\n"})

    done = _run(git_repo.path, "--base", base)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "nothing to mutate" in done.stdout, done.stdout


def _add_fingerprint() -> str:
    """The fingerprint the driver gives the one mutant of ``add``."""
    return mutation.fingerprint(mutation.read_change(_ADD_DIFF))


def test_an_allowlist_entry_needs_a_fingerprint_and_a_reason() -> None:
    # The name alone says which mutant; the fingerprint says which change, so that the name
    # cannot be carried over to another mutant of the same function once it is edited; and
    # the reason is for whoever reads the file a year from now.
    good = "calc.calc.x_add__mutmut_1@1a2b3c4d: why no test can tell it from the original"
    for text in ("# a comment and a blank line are fine\n\n" + good + "\n",):
        (entry,) = mutation.read_allowlist(text).values()
        assert (entry.name, entry.fingerprint, entry.reason, entry.line) == (
            "calc.calc.x_add__mutmut_1",
            "1a2b3c4d",
            "why no test can tell it from the original",
            3,
        )
    for bad in (
        "calc.calc.x_add__mutmut_1@1a2b3c4d\n",
        "calc.calc.x_add__mutmut_1@1a2b3c4d:   \n",
        "calc.calc.x_add__mutmut_1: the reason\n",
        "calc.calc.x_add__mutmut_1@not-hex: the reason\n",
    ):
        with pytest.raises(mutation.MutationError, match=r"mutmut-allowlist.txt:1: expected"):
            mutation.read_allowlist(bad)
    with pytest.raises(mutation.MutationError, match="listed twice"):
        mutation.read_allowlist(good + "\n" + good + "\n")


def test_an_allowlist_that_is_not_text_fails_the_run_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # The allowlist is what the run is held to, and is read at the start, as a part's result
    # path is asked for: a run of an hour or two is not to end in finding it cannot be read.
    _project(git_repo)
    (git_repo.path / mutation.ALLOWLIST).write_bytes(b"\xff\xfe\x00")

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stderr.startswith(f"mutation: {mutation.ALLOWLIST}: not text ("), done.stderr
    assert "Traceback" not in done.stderr, done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout


def test_an_allowlist_with_a_line_that_is_no_entry_fails_the_run_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # The same, for an allowlist that is text and is not one: the line is named, and the
    # run is over before it began.
    _project(git_repo)
    (git_repo.path / mutation.ALLOWLIST).write_text(
        "calc.calc.x_add__mutmut_1: a reason\n", encoding="utf-8"
    )

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stderr.startswith(
        f"mutation: {mutation.ALLOWLIST}:1: expected `<mutant>@<fingerprint>: <reason>`, not "
    ), done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout


def test_an_allowlist_that_cannot_be_read_fails_the_run_before_anything_is_mutated(
    git_repo: GitRepo,
) -> None:
    # The disk can refuse a file that is text and is an allowlist. The refusal is named as
    # the others are.
    if os.geteuid() == 0:  # root reads anything, whatever the mode bits say
        pytest.skip("running as root")
    _project(git_repo)
    allowlist = git_repo.path / mutation.ALLOWLIST
    allowlist.write_text("", encoding="utf-8")
    allowlist.chmod(0o000)
    try:
        done = _run(git_repo.path, "--all")
    finally:
        allowlist.chmod(0o644)

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stderr.startswith(f"mutation: {mutation.ALLOWLIST}: cannot be read ("), done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout


def test_an_entry_that_names_no_mutant_made_in_the_run_is_refused() -> None:
    entry = mutation.Entry("calc.calc.x_add__mutmut_9", "1a2b3c4d", "why", 3)
    made = [mutation.Mutant("calc.calc.x_add__mutmut_1", "survived")]

    assert mutation.allowlist_problems([entry], made, {}) == {
        "calc.calc.x_add__mutmut_9": "no mutant of that name was made; the entry is stale"
    }


def test_an_entry_whose_mutant_changed_since_it_was_written_is_refused() -> None:
    # The same name, another change: as when a line was added above and the mutants of the
    # function were numbered again.
    entry = mutation.Entry("calc.calc.x_add__mutmut_1", "00000000", "why", 1)
    made = [mutation.Mutant("calc.calc.x_add__mutmut_1", "survived")]
    changes = {"calc.calc.x_add__mutmut_1": _ADD_DIFF}

    stale = f"it changes other lines now (00000000, not {_add_fingerprint()})"
    assert mutation.allowlist_problems([entry], made, changes) == {
        "calc.calc.x_add__mutmut_1": stale
    }
    right = mutation.Entry("calc.calc.x_add__mutmut_1", _add_fingerprint(), "why", 1)
    assert mutation.allowlist_problems([right], made, changes) == {}


def test_an_entry_for_a_mutant_that_is_killed_now_is_refused() -> None:
    # The tests were strengthened since: the entry is not needed, and the file is to say so.
    entry = mutation.Entry("calc.calc.x_add__mutmut_1", _add_fingerprint(), "why", 1)
    made = [mutation.Mutant("calc.calc.x_add__mutmut_1", "killed")]

    assert mutation.allowlist_problems([entry], made, {"calc.calc.x_add__mutmut_1": _ADD_DIFF}) == {
        "calc.calc.x_add__mutmut_1": "it is killed now, so the entry is not needed"
    }


def test_an_entry_for_a_file_this_run_did_not_mutate_is_another_run_s_to_judge() -> None:
    # A pull request's run mutates the files it changed alone. Nothing in it says whether an
    # entry for any other file is still right, so it is left alone there, and judged by the
    # nightly run, which mutates everything.
    entry = mutation.Entry("calc.other.x_twice__mutmut_1", "deadbeef", "why", 1)
    made = [mutation.Mutant("calc.calc.x_add__mutmut_1", "survived")]

    assert mutation.allowlist_problems([entry], made, {}) == {}


def test_an_equivalent_mutant_on_the_allowlist_passes_the_run_only_as_it_was_entered(
    git_repo: GitRepo,
) -> None:
    _project(git_repo, test=_WEAK_TEST, other=None)
    failing = _run(git_repo.path, "--all")
    # The run hands over the line to write, up to the reason, which is the author's to give.
    (line,) = [text for text in failing.stdout.splitlines() if text.startswith("calc.calc.x_add")]
    assert line == f"calc.calc.x_add__mutmut_1@{_add_fingerprint()}: ", failing.stdout
    git_repo.commit({_ALLOWLIST: line + "0 - 0 is 0 too, so this input cannot tell them apart\n"})

    passed = _run(git_repo.path, "--all")

    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert "1 survived, 1 on the allowlist" in passed.stdout, passed.stdout
    # Not any line with the name in it will do. One whose fingerprint is not eight hex digits
    # is no entry; one with another fingerprint is an entry for another change.
    git_repo.commit({_ALLOWLIST: line.replace("@", "@0", 1) + "the reason\n"})
    malformed = _run(git_repo.path, "--all")
    assert malformed.returncode == 1 and "expected" in malformed.stderr, malformed.stderr
    git_repo.commit({_ALLOWLIST: line.replace(_add_fingerprint(), "00000000") + "the reason\n"})
    changed = _run(git_repo.path, "--all")
    assert changed.returncode == 1, changed.stdout + changed.stderr
    assert "it changes other lines now" in changed.stdout, changed.stdout


def test_an_entry_does_not_carry_over_to_another_mutant_of_the_same_name(
    git_repo: GitRepo,
) -> None:
    # The function is edited (`b - a` is now the first mutant made of it, where `a - b` was),
    # and the name an entry was written for is another mutant's: one that survives. Without
    # the fingerprint the entry would let it through.
    _project(git_repo, test=_WEAK_TEST, other=None)
    failing = _run(git_repo.path, "--all")
    (line,) = [text for text in failing.stdout.splitlines() if text.startswith("calc.calc.x_add")]
    git_repo.commit({_ALLOWLIST: line + "0 - 0 is 0 too\n"})
    git_repo.commit({"src/calc/calc.py": "def add(a, b):\n    return b + a\n"})

    renumbered = _run(git_repo.path, "--all")

    assert renumbered.returncode == 1, renumbered.stdout + renumbered.stderr
    assert "calc.calc.x_add__mutmut_1: it changes other lines now" in renumbered.stdout
    assert "survived  calc.calc.x_add__mutmut_1" in renumbered.stdout, renumbered.stdout


def test_the_fingerprint_is_of_the_lines_a_mutant_changes() -> None:
    other = mutation.fingerprint(mutation.read_change("-    return a + b\n+    return a * b"))

    assert _add_fingerprint() != other
    assert _add_fingerprint() == mutation.fingerprint(mutation.read_change(_ADD_DIFF))


# --- The baseline by file ---


def _found(part: int, name: str) -> str:
    """What the part of the small project that mutated ``name`` alone wrote: the weak module's
    two mutants survive it, the strong module's one is killed."""
    if name == _OTHER:
        return _written(part, 2, [name], mutants=2, killed=0, names=[_TWICE_1, _TWICE_2])
    return _written(part, 2, [name], mutants=1, killed=1)


def _kept(git_repo: GitRepo, results: Mapping[str, str]) -> Path:
    """A project with what the parts of a nightly run kept, by the file each kept it in."""
    (git_repo.path / "results").mkdir(exist_ok=True)
    for name, text in results.items():
        (git_repo.path / "results" / name).write_text(text, encoding="utf-8")
    return git_repo.path


def test_a_part_is_held_to_the_survivors_of_the_files_in_it_whichever_part_they_are_in(
    git_repo: GitRepo,
) -> None:
    # The parts are cut to share the work between jobs, and a change to one file moves others
    # from one part to another. So what a part is held to is what the baseline holds for the
    # files in it, and not a number kept for the part's own number: the two cuts of the same
    # two files are read the same way.
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, parts=2)})
    header = (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
    )
    for first, second, rows in (
        (
            _OTHER,
            _CALC,
            (
                "| 1 of 2 | 2 | 0 | 2 | 2 | 3 | 0 |",
                "| 2 of 2 | 1 | 1 | 0 | 0 | 0 | 0 |",
            ),
        ),
        (
            _CALC,
            _OTHER,
            (
                "| 1 of 2 | 1 | 1 | 0 | 0 | 0 | 0 |",
                "| 2 of 2 | 2 | 0 | 2 | 2 | 3 | 0 |",
            ),
        ),
    ):
        found = {"part-1.json": _found(1, first), "part-2.json": _found(2, second)}

        whole = _run(_kept(git_repo, found), "--check", "results", "--baseline", _BASELINE)

        assert whole.returncode == 0, whole.stdout + whole.stderr
        assert whole.stdout == (
            header
            + rows[0]
            + "\n"
            + rows[1]
            + "\n"
            + "| all | 3 | 1 | 2 | 2 | 3 | 0 |\n"
            + "\n"
            + _NOT_NAMED
        ), whole.stdout


def test_the_verdicts_that_moved_are_named_by_the_files_of_each_part(git_repo: GitRepo) -> None:
    # A survivor is the file's it is in. The mutants a night's verdicts moved from are set
    # against the names the baseline holds for the files of the part that found them, and a
    # file the baseline holds nothing for is nothing to set against.
    git_repo.commit(
        {
            _BASELINE: _baseline(
                {_CALC: 1, _OTHER: 1}, parts=2, names={_CALC: [_ADD_1], _OTHER: [_TWICE_1]}
            )
        }
    )
    a_night = _kept(
        git_repo,
        {
            "part-1.json": _written(1, 2, [_CALC], mutants=2, killed=1, names=[_ADD_1]),
            "part-2.json": _written(
                2, 2, [_OTHER, "src/calc/third.py"], mutants=2, killed=0, names=[_TWICE_2]
            ),
        },
    )

    whole = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert whole.stdout == (
        "| Part | Mutants | Killed | Survivors | Baseline | Allowed | Delta |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        "| 1 of 2 | 2 | 1 | 1 | 1 | 2 | 0 |\n"
        "| 2 of 2 | 2 | 0 | 1 | 1 | 2 | 0 |\n"
        "| all | 4 | 1 | 2 | 2 | 4 | 0 |\n"
        "\n"
        + _HOW_READ.format(in_all=2)
        + "\n"
        + f"- Part 2 of 2, this run only: `{_TWICE_2}`\n"
        + f"- Part 2 of 2, the baseline's run only: `{_TWICE_1}`\n"
    ), whole.stdout


def test_a_part_writes_which_files_it_mutated_with_what_it_found(git_repo: GitRepo) -> None:
    # The job that reads the parts together knows a part by what it kept. The files it mutated
    # are kept with the rest, so that what it is held to can be read off them.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_CALC: 0, _OTHER: 2}, parts=1)})
    result = "mutation-result-1.json"

    done = _run(
        git_repo.path,
        "--all",
        "--shard",
        "1/1",
        "--baseline",
        _BASELINE,
        "--result",
        result,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads((git_repo.path / result).read_text(encoding="utf-8")) == {
        "part": 1,
        "parts": 1,
        "mutants": 3,
        "killed": 1,
        "survived": 2,
        "names": [_TWICE_1, _TWICE_2],
        "files": [_CALC, _OTHER],
    }, done.stdout


def test_each_part_is_held_to_its_own_files_alone(git_repo: GitRepo) -> None:
    # The same run, cut in two: a part's verdict is read against the files it has alone, and
    # its margin is on what the baseline holds for them. The weak module's two survivors are
    # one over what is held for its file, and inside the margin on that, whichever part has
    # the file; the other part is held to nothing, and leaves nothing.
    _project(git_repo)
    git_repo.commit({_BASELINE: _baseline({_OTHER: 1}, parts=2)})
    (git_repo.path / "results").mkdir()

    runs = {}
    for index in (1, 2):
        kept = git_repo.path / "results" / f"part-{index}.json"
        done = _run(
            git_repo.path,
            "--all",
            "--shard",
            f"{index}/2",
            "--baseline",
            _BASELINE,
            "--result",
            f"results/part-{index}.json",
        )

        assert kept.is_file(), done.stdout + done.stderr
        files = json.loads(kept.read_text(encoding="utf-8"))["files"]
        runs[tuple(files)] = (index, done)

    assert sorted(runs) == [(_CALC,), (_OTHER,)], sorted(runs)
    weak, strong = runs[(_OTHER,)], runs[(_CALC,)]
    assert weak[1].returncode == 0, weak[1].stdout + weak[1].stderr
    assert (
        f"mutation: ratchet: part {weak[0]} of 2: 2 survived, 1 more than the baseline of 1, "
        "inside its margin of 1"
    ) in weak[1].stdout, weak[1].stdout
    assert strong[1].returncode == 0, strong[1].stdout + strong[1].stderr
    assert (
        f"mutation: ratchet: part {strong[0]} of 2: 0 survived, as many as the baseline of 0"
    ) in strong[1].stdout, strong[1].stdout


def test_a_baseline_by_file_is_read_with_its_files_and_names() -> None:
    # What the file holds for a file is a count of its mutants' survivors and their names; a
    # file it says nothing of has none.
    named = {_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_2]}
    try:
        bare = mutation.read_baseline(_baseline({_OTHER: 2}, parts=2))
        read = mutation.read_baseline(_baseline({_CALC: 1, _OTHER: 2}, parts=2, names=named))
    except mutation.MutationError as error:
        pytest.fail(f"a baseline by file was refused: {error}")

    assert (bare.run, bare.parts, bare.survived, bare.names) == (
        "https://example.com/runs/1",
        2,
        {_OTHER: 2},
        {},
    )
    assert (read.survived, read.names) == (
        {_CALC: 1, _OTHER: 2},
        {_CALC: (_ADD_1,), _OTHER: (_TWICE_1, _TWICE_2)},
    )


@pytest.mark.parametrize(
    ("broken", "wrong"),
    [
        # A baseline by a part's number, as this file was cut before it was cut by file.
        (
            {"survived": {"1": 1136, "2": 764}},
            "survived: '1' is not a file under src/",
        ),
        (
            {"survived": "src/calc/other.py: 2"},
            "survived: 'src/calc/other.py: 2' is not an object",
        ),
        ({"survived": {_CALC: 1, _OTHER: -1}}, f"{_OTHER}: -1 is not a count"),
        ({"survived": {_CALC: 1, _OTHER: "2"}}, f"{_OTHER}: '2' is not a count"),
        ({"survived": {_CALC: 1, _OTHER: True}}, f"{_OTHER}: True is not a count"),
        # The names are read to say which verdicts moved. Names filed under a file the file
        # holds no count for, a file it counts and does not name, more names than a count and
        # fewer, and one named twice are each refused. Of those named twice, it names the
        # first, and passes over one named once even where that one comes first of all. Of
        # files it names and holds no count for, it names the first.
        (
            {"names": {_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_2], "src/calc/gone.py": []}},
            "it names survivors for 'src/calc/gone.py', where it holds no count",
        ),
        ({"names": {_CALC: [_ADD_1]}}, f"it names no survivors for {_OTHER}"),
        (
            {"names": {_CALC: [_ADD_1], _OTHER: [_TWICE_1]}},
            f"{_OTHER}: names: 1 where 2 survived",
        ),
        (
            {"names": {_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_1]}},
            f"{_OTHER}: names: '{_TWICE_1}' is named twice",
        ),
        ({"names": {_CALC: [_ADD_1], _OTHER: [5]}}, f"{_OTHER}: names: 5 is not a name"),
        ({"names": {_CALC: [_ADD_1], _OTHER: [" "]}}, f"{_OTHER}: names: ' ' is not a name"),
        (
            {
                "survived": {_CALC: 1, _OTHER: 4},
                "names": {_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_1, _ADD_1, _ADD_1]},
            },
            f"{_OTHER}: names: '{_ADD_1}' is named twice",
        ),
        (
            {
                "survived": {_CALC: 1, _OTHER: 3},
                "names": {_CALC: [_ADD_1], _OTHER: [_ADD_1, _TWICE_1, _TWICE_1]},
            },
            f"{_OTHER}: names: '{_TWICE_1}' is named twice",
        ),
        (
            {"names": {_CALC: [_ADD_1], _OTHER: [_TWICE_1, _TWICE_2, _TWICE_3]}},
            f"{_OTHER}: names: 3 where 2 survived",
        ),
        (
            {"names": {_CALC: [_ADD_1], _OTHER: "ab"}},
            f"{_OTHER}: names: 'ab' is not a list of names",
        ),
        (
            {
                "survived": {_CALC: 1},
                "names": {_CALC: [_ADD_1], "src/calc/zz.py": [], "src/calc/gone.py": []},
            },
            "it names survivors for 'src/calc/gone.py', where it holds no count",
        ),
    ],
)
def test_a_baseline_by_file_that_is_not_one_is_refused_and_says_what_is_wrong_with_it(
    git_repo: GitRepo, broken: dict[str, object], wrong: str
) -> None:
    # The file is read once a night and by nothing else, so what is wrong with it is said
    # then, or it would pass for a baseline.
    good = json.loads(_baseline({_CALC: 1, _OTHER: 2}, parts=2, names={_CALC: [_ADD_1]}))
    git_repo.commit({_BASELINE: json.dumps({**good, **broken})})
    a_night = _kept(git_repo, {"part-1.json": _found(1, _OTHER)})

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert f"mutation: {_BASELINE}: {wrong}" in done.stderr, done.stderr
    assert done.stdout == "", done.stdout


@pytest.mark.parametrize(
    ("files", "wrong"),
    [
        (None, "it names no files"),
        ([], "it names no files"),
        (_OTHER, f"files: '{_OTHER}' is not a list of files"),
        ([5], "files: 5 is not a file"),
        ([" "], "files: ' ' is not a file"),
    ],
)
def test_a_result_that_names_no_files_is_refused_and_says_so(
    git_repo: GitRepo, files: object, wrong: str
) -> None:
    # A part is held to what the baseline holds for the files it mutated. A result that does
    # not say which files those are cannot be held to anything, and is no verdict.
    git_repo.commit({_BASELINE: _baseline({_OTHER: 2}, parts=2)})
    found: dict[str, object] = {
        "part": 1,
        "parts": 2,
        "mutants": 2,
        "killed": 0,
        "survived": 2,
        "names": [_TWICE_1, _TWICE_2],
    }
    if files is not None:
        found["files"] = files
    a_night = _kept(git_repo, {"part-1.json": json.dumps(found)})

    done = _run(a_night, "--check", "results", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert f"mutation: results/part-1.json: {wrong}" in done.stderr, done.stderr
    assert "| 1 of 2 | - | - | - | - | - | no result |" in done.stdout, done.stdout


# --- A mutant the tests did not settle ---

# What `mutmut show` says of calc.py's first mutant, `_ADD_1`, and the line that allows it.
_SHOWN = (
    f"# {_ADD_1}: survived\n"
    "--- a/src/calc/calc.py\n"
    "+++ b/src/calc/calc.py\n"
    "@@ -2 +2 @@\n"
    "-    return a + b\n"
    "+    return a - b\n"
)
_ENTRY = f"{_ADD_1}@{mutation.fingerprint(mutation.read_change(_SHOWN))}: equivalent\n"


def _results_of(*said: str) -> str:
    """What ``mutmut results --all true`` prints for mutants of the statuses given, each as
    ``<name>: <status>``."""
    return "".join(f"    {line}\n" for line in said)


def _mutmut_saying(
    monkeypatch: pytest.MonkeyPatch,
    readings: Sequence[str],
    *,
    again_ends: int = 0,
) -> list[tuple[str, ...]]:
    """mutmut as the driver asks of it, in place of the real one. Asked to read the results,
    it answers with the next of ``readings``; asked to show a mutant, it says ``_SHOWN``; asked
    to run, it ends with 0, or with ``again_ends`` when asked for mutants by name, and what
    the configuration said then is kept with the call. What it was asked, call by call, each
    with the configuration the driver had written."""
    asked: list[tuple[str, ...]] = []
    answers = iter(readings)

    def answer(
        root: Path, *args: str, stream: bool = False, skip_allowlisted: bool = False
    ) -> subprocess.CompletedProcess[str]:
        written = ""
        if args[0] == "run":
            written = (root / mutation.CONFIG).read_text(encoding="utf-8")
        asked.append((*args, written))
        if args[0] == "results":
            return subprocess.CompletedProcess(args, 0, next(answers), "")
        if args[0] == "show":
            return subprocess.CompletedProcess(args, 0, _SHOWN, "")
        code = again_ends if len(args) > 1 else 0
        return subprocess.CompletedProcess(args, code, "", "")

    monkeypatch.setattr(mutation, "_mutmut_in", answer)
    return asked


def _a_part(*files: str) -> mutation.Ratchet:
    """A nightly run's part of ``files``: the first of one, under a baseline that holds one
    survivor of each file's. A run given it is one that judges an entry; the gate on a change
    runs no mutant the allowlist names."""
    held = _baseline({name: 1 for name in files}, parts=1)
    return mutation.Ratchet(mutation.read_baseline(held), 1, 1, None, files)


def _runs(asked: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
    """The calls that asked mutmut to run, without the configuration kept with each."""
    return [call[:-1] for call in asked if call[0] == "run"]


def test_a_mutant_no_entry_allows_whose_tests_ran_out_of_time_counts_as_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A time-out is not a kill and not a survival: with no entry at stake, the run is not to
    # spend the mutant's time limit once more to find out which it is. It counts as killed,
    # is said as a time-out, and fails the run nothing.
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: timeout")] * 2)

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert "1 mutants: 0 killed, 0 survived, 1 timeout" in out, out
    assert "inconclusive" not in out, out
    assert "survived" not in out.replace("0 survived", ""), out


@pytest.mark.parametrize("status", ["suspicious", "segfault"])
def test_a_mutant_no_entry_allows_that_came_to_no_verdict_is_asked_for_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    # With no entry at stake nothing is to be settled by asking again: the mutant is left as
    # it came, reported as inconclusive, and fails the run nothing.
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: {status}")] * 2)

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert f"inconclusive  {_ADD_1}  {status}" in out, out
    assert "-    return a + b\n+    return a - b" in out, out
    assert "1 mutants: 0 killed, 0 survived, 1 inconclusive" in out, out


def test_a_mutant_on_the_allowlist_whose_tests_ran_out_of_time_is_reported_and_refuses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A time-out is no verdict on a mutant an entry allows, and so refuses nothing. It is not a
    # kill either: the entry is not at stake, and the mutant is asked for no more. It is
    # reported as inconclusive, its entry stays, and the run passes.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: timeout")] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert "killed now" not in out, out
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: its tests did not settle it (timeout); "
        "the entry stays"
    ) in out, out
    assert f"inconclusive  {_ADD_1}  timeout" in out, out
    assert "-    return a + b\n+    return a - b" in out, out
    # It is no survivor that was let through: the summary does not count it among them.
    assert "1 mutants: 0 killed, 0 survived, 1 inconclusive" in out, out
    assert "::warning::" in out, out


def test_a_mutant_an_entry_allows_is_asked_again_once_and_with_the_same_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same time limit as the first run: the configuration is written as it was.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: killed")] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 1

    runs = [call for call in asked if call[0] == "run"]
    assert len(runs) == 2, asked
    assert "timeout_multiplier" not in runs[0][-1] and "timeout_multiplier" not in runs[1][-1]
    assert runs[0][-1] == runs[1][-1]


def test_a_mutant_still_unsettled_is_told_of_in_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: timeout")] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",)], asked
    written = summary.read_text(encoding="utf-8")
    assert f"{_ADD_1}" in written and "timeout" in written, written
    assert "-    return a + b\n+    return a - b" in written, written
    assert "::warning::" in capsys.readouterr().out


def test_with_no_step_summary_to_write_to_the_report_goes_to_the_log_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: suspicious")] * 2)

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    assert _runs(asked) == [("run",)], asked
    assert list(tmp_path.iterdir()) == [], list(tmp_path.iterdir())
    assert f"inconclusive  {_ADD_1}  suspicious" in capsys.readouterr().out


def _with_no_verdict(count: int, of: int, name: str = "calc.calc.x_f__mutmut_{}") -> str:
    """What ``mutmut results`` says of ``of`` mutants of which the first ``count`` came to no
    verdict and the rest were killed."""
    return _results_of(
        *(f"{name.format(number)}: suspicious" for number in range(1, count + 1)),
        *(f"{name.format(number)}: killed" for number in range(count + 1, of + 1)),
    )


def test_three_mutants_with_no_verdict_fail_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A few mutants the tests did not settle are the tests' own silence, on a loaded machine.
    asked = _mutmut_saying(monkeypatch, [_with_no_verdict(3, 9)] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False) == 0

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert (
        "mutation: 3 mutant(s) the tests gave no verdict on: inconclusive, and not failed on"
        in (out)
    ), out
    assert "9 mutants: 6 killed, 0 survived, 3 inconclusive" in out, out


def test_more_than_three_mutants_with_no_verdict_fail_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # More than three is not silence: something of the run is broken, and a gate that passed
    # with every mutant unsettled would pass having judged nothing.
    asked = _mutmut_saying(monkeypatch, [_with_no_verdict(4, 9)] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False) == 1

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert (
        "mutation: 4 mutant(s) the tests gave no verdict on: more than the 3 a run of 9 mutants "
        "may leave: the run fails"
    ) in out, out
    for number in range(1, 5):
        assert f"inconclusive  calc.calc.x_f__mutmut_{number}  suspicious" in out, out
    assert "not failed on" not in out, out


@pytest.mark.parametrize(("of", "count", "code"), [(10_000, 10, 0), (10_000, 11, 1)])
def test_above_three_a_thousandth_of_a_run_may_come_to_no_verdict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    of: int,
    count: int,
    code: int,
) -> None:
    # A run of ten thousand mutants may leave ten with no verdict, and not eleven.
    asked = _mutmut_saying(monkeypatch, [_with_no_verdict(count, of)] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False) == code

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    if code:
        assert (
            "mutation: 11 mutant(s) the tests gave no verdict on: more than the 10 a run of "
            "10,000 mutants may leave: the run fails"
        ) in out, out
    else:
        assert "the run fails" not in out, out


def test_a_nightly_part_is_not_failed_on_mutants_with_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A nightly run's part leaves a few with no verdict on a loaded machine: the ceiling of the
    # gate on a change is not a part's. The part is told of them, as it was.
    asked = _mutmut_saying(monkeypatch, [_with_no_verdict(4, 9)] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",)], asked
    out = capsys.readouterr().out
    assert (
        "mutation: 4 mutant(s) the tests gave no verdict on: inconclusive, and not failed on" in out
    ), out
    assert "the run fails" not in out, out


def test_the_step_summary_says_that_a_run_fails_on_so_many_with_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _mutmut_saying(monkeypatch, [_with_no_verdict(4, 9)] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False) == 1

    written = summary.read_text(encoding="utf-8")
    assert "## Mutants the tests did not settle: 4" in written, written
    assert "More of them than the run may leave: it fails." in written, written
    assert "Not failed on" not in written, written


def test_no_mutant_is_asked_again_whose_tests_settled_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: killed")])

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    assert _runs(asked) == [("run",)], asked


# --- A mutant an entry allows that a test is said to have killed ---


def test_an_entry_whose_mutant_a_test_killed_once_is_asked_for_again_and_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # On a loaded machine a test fails now and then under a mutant it cannot tell from the
    # original, and mutmut counts the mutant with the killed. One kill is no verdict on an
    # entry: the run asks for the mutant again, with the same time, and it survives there. The
    # entry stays, the run passes, and what came of the first time is told as a warning.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    readings = [_results_of(f"{_ADD_1}: killed"), _results_of(f"{_ADD_1}: survived")]
    asked = _mutmut_saying(monkeypatch, readings)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert "killed now" not in out, out
    stays = f"mutation: {_ALLOWLIST}:1: {_ADD_1}: a test killed it once"
    assert any(
        line.startswith(stays) and line.endswith(": the entry stays") for line in out.splitlines()
    ), out
    assert "::warning::" in out, out
    assert "1 mutants: 0 killed, 1 survived, 1 on the allowlist" in out, out


def test_an_entry_whose_mutant_is_killed_again_when_asked_for_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Killed twice is killed: the tests were strengthened since the entry was written.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    asked = _mutmut_saying(monkeypatch, [_results_of(f"{_ADD_1}: killed")] * 2)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 1

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: it is killed now, so the entry is not needed" in out
    ), out
    assert "the entry stays" not in out, out


def test_of_a_mutant_an_entry_allows_and_one_the_tests_did_not_settle_only_the_first_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The second has no entry: its time-out counts as killed, and it is left there.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    readings = [
        _results_of(f"{_ADD_1}: killed", f"{_TWICE_1}: timeout"),
        _results_of(f"{_ADD_1}: survived", f"{_TWICE_1}: timeout"),
    ]
    asked = _mutmut_saying(monkeypatch, readings)

    assert (
        mutation.run(tmp_path, [_CALC, _OTHER], everything=False, ratchet=_a_part(_CALC, _OTHER))
        == 0
    )

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    assert "2 mutants: 0 killed, 1 survived, 1 on the allowlist, 1 timeout" in (
        capsys.readouterr().out
    )


def test_an_entry_whose_mutant_a_test_killed_once_stays_when_the_run_cannot_ask_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The second run died before it asked, and mutmut had thrown the first verdict away: the
    # one kill is no verdict, and nothing is refused.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    readings = [_results_of(f"{_ADD_1}: killed"), _results_of(f"{_ADD_1}: not checked")]
    asked = _mutmut_saying(monkeypatch, readings, again_ends=1)

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert "killed now" not in out, out
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: its tests did not settle it (killed once); "
        "the entry stays"
    ) in out, out
    # `not checked` is no verdict either, and not a mutant the run never thought to check.
    assert f"inconclusive  {_ADD_1}  killed once" in out, out
    assert f"not checked  {_ADD_1}" not in out, out
    assert "::warning::" in out, out


@pytest.mark.parametrize(("test", "status"), [(_STRONG_TEST, "killed"), (_WEAK_TEST, "survived")])
def test_asking_again_runs_the_named_mutant_with_the_real_mutmut_and_reads_what_came_of_it(
    git_repo: GitRepo, test: str, status: str
) -> None:
    # What the driver asks of mutmut when it asks again, with the real mutmut: the mutant by
    # its name, under the configuration of the first run, and what came of it read as after any
    # run. The mutant here was settled the first time, and is given as killed under an entry.
    _project(git_repo, test=test, other=None)
    assert _run(git_repo.path, "--all").returncode == (0 if status == "killed" else 1)
    root = git_repo.path
    (settled,) = mutation.read_results(root)

    after, still = mutation._ask_again(
        root, ["src/calc/calc.py"], [mutation.Mutant(settled.name, "killed")], (), {settled.name}
    )

    assert after == [settled], (after, settled)
    assert still == {}
    assert not (root / mutation.CONFIG).exists()


def test_asking_again_runs_a_killed_mutant_again_with_the_real_mutmut(git_repo: GitRepo) -> None:
    # What the driver asks of mutmut when it asks again for a mutant an entry allows that a
    # test killed, with the real mutmut: the mutant is run again, by its name, and not left at
    # the verdict it had. The test here kills it while the environment says so, and not after.
    _project(
        git_repo,
        test=(
            "import os\n\nfrom calc.calc import add\n\n\n"
            "def test_add():\n"
            "    assert add(2, 3) == 5 or os.environ.get('KILL') != '1'\n"
        ),
        other=None,
    )
    killed = _run(git_repo.path, "--all", env={"KILL": "1"})
    assert killed.returncode == 0, killed.stdout + killed.stderr
    root = git_repo.path
    (settled,) = mutation.read_results(root)
    assert settled.status == "killed", settled

    after, still = mutation._ask_again(root, ["src/calc/calc.py"], [settled], (), {settled.name})

    assert [(mutant.name, mutant.status) for mutant in after] == [(settled.name, "survived")], after
    assert still == {}, still


def _mutmut_noting(
    monkeypatch: pytest.MonkeyPatch,
    readings: Sequence[str],
    noted: Mapping[int, str],
) -> list[tuple[str, ...]]:
    """``_mutmut_saying``, with the sessions of each run noting what failed under the mutant:
    ``noted`` says, by the number of the run, what they wrote into the run's file (the first
    run is 1, the asking again 2)."""
    asked = _mutmut_saying(monkeypatch, readings)
    answer = mutation._mutmut_in
    runs = 0

    def noting(
        root: Path, *args: str, stream: bool = False, skip_allowlisted: bool = False
    ) -> subprocess.CompletedProcess[str]:
        nonlocal runs
        if args[0] == "run":
            runs += 1
            if runs in noted:
                where = mutation._notes_dir()
                where.mkdir(exist_ok=True)
                (where / mutation.FAILED).write_text(noted[runs], encoding="utf-8")
        return answer(root, *args, stream=stream, skip_allowlisted=skip_allowlisted)

    monkeypatch.setattr(mutation, "_mutmut_in", noting)
    return asked


_ADD_FAILED = json.dumps([_ADD_1, "call", "tests/test_calc.py::test_add", ""]) + "\n"


def test_the_entry_refused_names_the_tests_that_failed_under_its_mutant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # mutmut keeps of a kill that it was one. The sessions note which test failed, and the
    # refusal says so: the test is what is to be looked into before the entry goes.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    temps = tmp_path / "temps"
    temps.mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(temps))
    asked = _mutmut_noting(monkeypatch, [_results_of(f"{_ADD_1}: killed")] * 2, {2: _ADD_FAILED})

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 1

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: it is killed now, so the entry is not needed; "
        "the tests that failed under it: tests/test_calc.py::test_add"
    ) in out, out
    # Nothing of the run is left in the temporary directory.
    assert list(temps.iterdir()) == [], list(temps.iterdir())


def test_a_kill_that_does_not_come_again_is_told_with_the_test_that_failed_the_first_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    readings = [_results_of(f"{_ADD_1}: killed"), _results_of(f"{_ADD_1}: survived")]
    asked = _mutmut_noting(monkeypatch, readings, {1: _ADD_FAILED})

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    assert _runs(asked) == [("run",), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: a test killed it once "
        "(tests/test_calc.py::test_add), and not when asked for again: the entry stays"
    ) in out, out
    assert "::warning::" in out, out


# How a nightly run's part of the project is run: the whole of it, as the first of one part,
# under a baseline.
_A_NIGHTLY_PART = ("--all", "--shard", "1/1", "--baseline", _BASELINE)


def _a_nightly_part(allowlist: str) -> dict[str, str]:
    """What to commit to run the project as a nightly run's part (``_A_NIGHTLY_PART``) with
    ``allowlist``: it, and a baseline that holds one survivor of calc.py's."""
    return {_ALLOWLIST: allowlist, _BASELINE: _baseline({_CALC: 1}, parts=1)}


def test_an_entry_a_test_made_unneeded_is_refused_once_asked_again_and_names_the_test(
    git_repo: GitRepo,
) -> None:
    # The tests were strengthened since the entry was written. In a nightly run's part, with the
    # real mutmut, the mutant is asked for again by its name, killed again, and the entry is
    # refused with the test that failed under it.
    _project(git_repo, other=None)
    git_repo.commit(
        _a_nightly_part(
            f"{_ADD_1}@{_add_fingerprint()}: written when no test could tell them apart\n"
        )
    )

    done = _run(git_repo.path, *_A_NIGHTLY_PART)

    assert done.returncode == 1, done.stdout + done.stderr
    assert (
        "mutation: asking again for 1 mutant(s) an entry allows that a test killed" in done.stdout
    ), done.stdout
    assert (
        f"mutation: {_ALLOWLIST}:1: {_ADD_1}: it is killed now, so the entry is not needed; "
        "the tests that failed under it: tests/test_calc.py::test_add"
    ) in done.stdout, done.stdout


# --- What a failing test printed, under a mutant an entry allows or one asked for again ---

_TEST_ADD = "tests/test_calc.py::test_add"
_TEST_OTHER = "tests/test_other.py::test_twice"
# What `test_add` printed under calc.py's first mutant, the first time and when asked for
# again, as a session notes it.
_TRACE = (
    "tests/test_calc.py:5: in test_add\n"
    "    assert add(2, 3) == 5\n"
    "E   assert -1 == 5\n"
    "E    +  where -1 = add(2, 3)\n"
)
_AGAIN = _TRACE.replace("assert -1 == 5", "assert -2 == 5")
_ALLOWED = "which an entry allows"
_ASKED = "asked for again"


def _noted(trace: str, *, test: str = _TEST_ADD) -> str:
    """What a session notes for a test that failed under ``_ADD_1``, with ``trace`` printed."""
    return json.dumps([_ADD_1, "call", test, trace]) + "\n"


def _told(why: str, trace: str, *, test: str = _TEST_ADD) -> str:
    """What the run says of a test that failed under ``_ADD_1``: the line that names them both,
    and what the test printed, in from the margin."""
    return f"mutation: {test} failed under {_ADD_1}, {why}:\n" + textwrap.indent(trace, "    ")


def test_a_test_that_killed_a_mutant_an_entry_allows_is_told_with_what_it_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A test's name says nothing of why it failed under the mutant: what it printed does. Each
    # test that failed under the mutant is told with it, before the mutant is asked for again.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    readings = [_results_of(f"{_ADD_1}: killed"), _results_of(f"{_ADD_1}: survived")]
    _mutmut_noting(monkeypatch, readings, {1: _noted(_TRACE) + _noted(_AGAIN, test=_TEST_OTHER)})

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 0

    out = capsys.readouterr().out
    assert _told(_ALLOWED, _TRACE) in out, out
    assert _told(_ALLOWED, _AGAIN, test=_TEST_OTHER) in out, out
    assert ", asked for again:" not in out, out


def test_a_test_that_fails_under_a_mutant_asked_for_again_is_told_with_what_it_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # What comes of asking again is told the same way: whether the kill came again is one
    # question, and whether it was the same failure another.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    _mutmut_noting(
        monkeypatch,
        [_results_of(f"{_ADD_1}: killed")] * 2,
        {1: _noted(_TRACE), 2: _noted(_AGAIN)},
    )

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 1

    out = capsys.readouterr().out
    assert _told(_ALLOWED, _TRACE) in out, out
    assert _told(_ASKED, _AGAIN) in out, out


# What a test prints in mutmut's own check that the tests can fail, which it runs under the name
# `fail` before it runs any mutant.
_MUTMUT_S_CHECK = (
    "tests/test_calc.py:5: in test_add\n"
    "    assert add(2, 3) == 5\n"
    "        ^^^^^^^^^\n"
    "E   mutmut.core.MutmutProgrammaticFailException: Verifying setup. At least one test should "
    "fail if mutations cause errors.\n"
)


# For the real mutmut: two tests that each take a fifth of a second, and the second of them
# notes each session of the statistics it runs in, in the file the environment names by
# `_WHERE_STATISTICS_ARE_NOTED`. How often mutmut prints `Running stats` says nothing of how
# many sessions made the statistics: it prints the line again on each write of the session, at
# most once a tenth of a second, and a session of these tests writes its dots a fifth of a
# second apart. What a session runs under, mutmut names in the environment; the statistics are
# made under `stats`.
_WHERE_STATISTICS_ARE_NOTED = "WHERE_STATISTICS_ARE_NOTED"
_SLOW_TWICE = f"""


def test_slow():
    import time

    time.sleep(0.2)


def test_slow_again():
    import os
    import time

    time.sleep(0.2)
    if os.environ.get("MUTANT_UNDER_TEST") == "stats":
        with open(os.environ["{_WHERE_STATISTICS_ARE_NOTED}"], "a") as statistics:
            statistics.write("made\\n")
"""


def test_asking_again_with_the_real_mutmut_makes_the_statistics_once(
    git_repo: GitRepo, tmp_path: Path
) -> None:
    # In a nightly run's part, the second run is given the configuration of the first, the same
    # time limit. mutmut makes the statistics once, as the tree's tests note, and goes on to the
    # mutant it is asked for by name. It warns of the file all the same: it goes by the file's
    # time, and not by what the file holds.
    _project(git_repo, test=_STRONG_TEST + _SLOW_TWICE, other=None)
    git_repo.commit(
        _a_nightly_part(
            f"{_ADD_1}@{_add_fingerprint()}: written when no test could tell them apart\n"
        )
    )
    noted = tmp_path / "statistics"

    done = _run(git_repo.path, *_A_NIGHTLY_PART, env={_WHERE_STATISTICS_ARE_NOTED: str(noted)})

    assert done.returncode == 1, done.stdout + done.stderr
    assert noted.read_text() == "made\n", done.stdout
    assert done.stdout.count("Running mutation testing") == 2, done.stdout
    assert done.stdout.count(f"failed under {_ADD_1}, ") == 2, done.stdout


def test_mutmut_s_own_check_that_the_tests_can_fail_is_not_told_as_a_mutant_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # That a test failed in that check says nothing of any mutant. It is told of no more than
    # it is judged.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    check = json.dumps(["fail", "call", _TEST_ADD, _MUTMUT_S_CHECK]) + "\n"
    _mutmut_noting(
        monkeypatch,
        [_results_of(f"{_ADD_1}: killed")] * 2,
        {1: check + _noted(_TRACE), 2: check + _noted(_AGAIN)},
    )

    assert mutation.run(tmp_path, [_CALC], everything=False, ratchet=_a_part(_CALC)) == 1

    out = capsys.readouterr().out
    assert _told(_ALLOWED, _TRACE) in out, out
    assert _told(_ASKED, _AGAIN) in out, out
    assert "failed under fail" not in out, out
    assert "Verifying setup" not in out, out


def test_nothing_is_told_of_a_mutant_no_entry_allows_that_the_tests_did_not_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # It is asked for again no more, so nothing of it is told as of a mutant asked for again:
    # what its tests printed the first time is not the log's to hold.
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    readings = [_results_of(f"{_ADD_1}: timeout"), _results_of(f"{_ADD_1}: killed")]
    _mutmut_noting(monkeypatch, readings, {2: _noted(_TRACE)})

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    out = capsys.readouterr().out
    assert "failed under" not in out, out
    assert "AssertionError" not in out, out


def test_nothing_is_told_of_a_test_that_killed_a_mutant_no_entry_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Killed once is all that is asked of the others, and they are most of a run: what they
    # print is not the log's to hold.
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    _mutmut_noting(monkeypatch, [_results_of(f"{_ADD_1}: killed")], {1: _noted(_TRACE)})

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    out = capsys.readouterr().out
    assert "failed under" not in out, out
    assert "AssertionError" not in out, out


def test_what_was_told_of_the_tests_is_kept_with_what_the_shard_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A shard's log is not where the verdict is read: the job that reads the shards is to be
    # able to say it too, and takes it from what the shard kept.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))
    _mutmut_noting(
        monkeypatch,
        [_results_of(f"{_ADD_1}: killed")] * 2,
        {1: _noted(_TRACE), 2: _noted(_AGAIN)},
    )
    path = tmp_path / "kept.json"

    assert (
        mutation.run(
            tmp_path, ["src/calc/calc.py"], everything=False, gate=mutation.Gate(2, 4, path)
        )
        == 1
    )

    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept.get("failures") == [
        [_ADD_1, _ALLOWED, _TEST_ADD, _TRACE],
        [_ADD_1, _ASKED, _TEST_ADD, _AGAIN],
    ], kept


def test_the_reading_tells_what_the_tests_printed_as_the_shard_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    where = tmp_path / "mutation-results"
    _kept_result(
        where,
        1,
        1,
        refused=[[7, _ADD_1, "it is killed now, so the entry is not needed"]],
        failures=[[_ADD_1, _ALLOWED, _TEST_ADD, _TRACE], [_ADD_1, _ASKED, _TEST_ADD, _AGAIN]],
        exit=1,
    )

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,failure"]) == 1

    out = capsys.readouterr().out
    assert _told(_ALLOWED, _TRACE) in out, out
    assert _told(_ASKED, _AGAIN) in out, out


def test_with_the_real_mutmut_what_the_test_printed_is_told(git_repo: GitRepo) -> None:
    # From a session of the real mutmut to the run's own output, in a nightly run's part: a
    # test kills a mutant an entry allows, and the run says which and what the test printed.
    _project(git_repo, other=None)
    git_repo.commit(
        _a_nightly_part(
            f"{_ADD_1}@{_add_fingerprint()}: written when no test could tell them apart\n"
        )
    )

    done = _run(git_repo.path, *_A_NIGHTLY_PART)

    assert done.returncode == 1, done.stdout + done.stderr
    heading = f"mutation: {_TEST_ADD} failed under {_ADD_1}, {_ALLOWED}:"
    assert done.stdout.count(heading) == 1, done.stdout
    told = done.stdout.partition(heading)[2]
    assert told.startswith("\n" + textwrap.indent(_TRACE, "    ")), told
    # Told as pytest tells a failure in the short style, and of pytest's own running of the
    # test and of mutmut's trampoline nothing.
    for machinery in ("/_pytest/", "/pluggy/", "/mutmut/", "Verifying setup", "failed under fail"):
        assert machinery not in done.stdout, (machinery, done.stdout)


# --- A mutant on the allowlist is not run in the gate on a change ---

# The name by which the run tells a session that the gate on a change skips what the allowlist
# names.
_SKIP = "ASSAY_MUTATION_SKIP_ALLOWLISTED"

# What the script that stands in for mutmut does: it keeps what it was told through the
# environment, by what it was asked. `RESULTS` and `SHOWN` are put in by the helper that
# writes it.
_TELLING = """
import json, os, sys

with open(os.environ["TOLD_WHERE"], "a") as told:
    said = [
        sys.argv[1],
        os.environ.get("ASSAY_MUTATION_SKIP_ALLOWLISTED"),
        os.environ.get("ASSAY_MUTATION_FAILED_TESTS"),
    ]
    told.write(json.dumps(said) + "\\n")
if sys.argv[1] == "results":
    print(RESULTS)
elif sys.argv[1] == "show":
    print(SHOWN)
"""


def _mutmut_telling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[list[str | None]]]:
    """mutmut in place of the real one, as a script: it keeps what it was told through the
    environment, by what it was asked; it answers that the one mutant survived, which the
    allowlist holds, and shows ``_SHOWN``. What it kept, read each time what is given back is
    called."""
    kept = tmp_path / "told.jsonl"
    script = tmp_path / "mutmut"
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    answers = {
        "RESULTS": _results_of(f"{_ADD_1}: survived"),
        "SHOWN": _SHOWN,
    }
    script.write_text(
        f"#!{sys.executable}\n"
        + _TELLING.replace("RESULTS", repr(answers["RESULTS"])).replace(
            "SHOWN", repr(answers["SHOWN"])
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(mutation, "_mutmut", lambda: str(script))
    monkeypatch.setenv("TOLD_WHERE", str(kept))
    (tmp_path / "temps").mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "temps"))

    def told() -> list[list[str | None]]:
        text = kept.read_text(encoding="utf-8") if kept.exists() else ""
        return [json.loads(line) for line in text.splitlines()]

    return told


def test_the_gate_on_a_change_tells_mutmut_and_its_sessions_to_skip_the_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sessions mutmut starts are told through the environment, as they are told where to
    # note what fails. A run given no baseline is the gate on a change.
    told = _mutmut_telling(tmp_path, monkeypatch)

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False) == 0

    # Asked to run, to read the results and to show a mutant, and told the same each time.
    where = str(mutation._notes_dir() / mutation.FAILED)
    assert told() == [["run", "1", where], ["results", "1", where], ["show", "1", where]], told()


def test_the_nightly_run_tells_its_sessions_nothing_of_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The nightly run judges the entries, and so runs the mutants they are for.
    told = _mutmut_telling(tmp_path, monkeypatch)
    baseline = mutation.read_baseline(_baseline({"src/calc/calc.py": 1}, parts=1))
    ratchet = mutation.Ratchet(baseline, 1, 1, None, ("src/calc/calc.py",))

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False, ratchet=ratchet) == 0

    where = str(mutation._notes_dir() / mutation.FAILED)
    assert told() == [
        ["run", None, where],
        ["results", None, where],
        ["show", None, where],
    ], told()


def test_a_nightly_run_tells_its_sessions_nothing_of_skipping_whatever_it_was_started_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gate's own run starts the suite in sessions told to skip, and a nightly part started
    # from inside one of them is the nightly run's still: what it was started in is not passed on.
    monkeypatch.setenv(mutation_temps.SKIP_ALLOWLISTED, "1")
    told = _mutmut_telling(tmp_path, monkeypatch)
    baseline = mutation.read_baseline(_baseline({"src/calc/calc.py": 1}, parts=1))
    ratchet = mutation.Ratchet(baseline, 1, 1, None, ("src/calc/calc.py",))

    assert mutation.run(tmp_path, ["src/calc/calc.py"], everything=False, ratchet=ratchet) == 0

    where = str(mutation._notes_dir() / mutation.FAILED)
    assert told() == [
        ["run", None, where],
        ["results", None, where],
        ["show", None, where],
    ], told()


_ENTRY_FOR_ADD = f"{_ADD_1}@{_add_fingerprint()}: written when no test could tell them apart\n"


def test_in_the_gate_on_a_change_a_mutant_the_tests_would_kill_is_not_run_and_its_entry_holds(
    git_repo: GitRepo,
) -> None:
    # The tests can kill this mutant, so its entry is one the tests have made unneeded. The
    # gate on a change is not the run to see that: it does not run the mutant, counts it among
    # the survivors the allowlist holds, and passes.
    _project(git_repo, other=None)
    git_repo.commit({_ALLOWLIST: _ENTRY_FOR_ADD})

    done = _run(git_repo.path, "--all")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "mutation: 1 mutant(s) on the allowlist were not run" in done.stdout, done.stdout
    assert "1 mutants: 0 killed, 1 survived, 1 on the allowlist" in done.stdout, done.stdout
    assert "asking again" not in done.stdout, done.stdout
    assert mutation.read_results(git_repo.path) == [mutation.Mutant(_ADD_1, "survived")]


def test_in_a_nightly_part_the_same_mutant_is_run_and_its_entry_refused(git_repo: GitRepo) -> None:
    # The nightly run runs it: the test kills it, the run asks for it again, kills it again,
    # and refuses the entry. What the gate on a change left alone is caught there.
    _project(git_repo, other=None)
    git_repo.commit(
        {_ALLOWLIST: _ENTRY_FOR_ADD, _BASELINE: _baseline({"src/calc/calc.py": 1}, parts=1)}
    )

    done = _run(git_repo.path, "--all", "--shard", "1/1", "--baseline", _BASELINE)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: asking again for 1 mutant(s) an entry allows that a test killed" in (
        done.stdout
    ), done.stdout
    assert f"mutation: {_ALLOWLIST}:1: {_ADD_1}: it is killed now" in done.stdout, done.stdout
    assert "were not run" not in done.stdout, done.stdout


def test_a_survivor_no_entry_allows_still_fails_the_gate_on_a_change(git_repo: GitRepo) -> None:
    # Skipping what the allowlist names lets nothing else through: beside the one not run, a
    # mutant no entry allows survives and fails the run.
    _project(git_repo, other=_WEAK_TOO)
    git_repo.commit({_ALLOWLIST: _ENTRY_FOR_ADD})

    done = _run(git_repo.path, "--all")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "survived  calc.other.x_twice__mutmut_1" in done.stdout, done.stdout
    assert "survived  calc.other.x_twice__mutmut_2" in done.stdout, done.stdout
    assert "survived  calc.calc.x_add__mutmut_1" not in done.stdout, done.stdout
    assert "mutation: 1 mutant(s) on the allowlist were not run" in done.stdout, done.stdout
    assert "3 mutants: 0 killed, 3 survived, 1 on the allowlist" in done.stdout, done.stdout


@pytest.mark.parametrize("status", ["timeout", "suspicious", "segfault", "inconclusive"])
def test_a_mutant_the_tests_did_not_settle_fails_no_run(status: str) -> None:
    assert not mutation.fails_the_run(mutation.Mutant("a", status)), status


# --- The functions a change touched ---


# A file of many functions. A test of the project kills the mutants of each but of `twice`,
# whose test cannot tell any of them from the original: a run over the whole file fails, and
# one over the function a change touched passes. `third` and `fourth` have no line between
# them, so a change to the last line of one and the first of the other is one hunk.
_MANY_FILE = "src/calc/many.py"
_MANY = '''"""Sums."""

import functools

TOTAL = 0


def add(a, b):
    # The sum.
    return a + b


@functools.cache
def cached(n):
    # kept
    return n


# Twice.
def twice(x):
    return x * 2


def untested():
    return "never called"


class Math:
    size = 3

    def tri(self, a, b, c):
        # three
        return a + b + c

    def less(self, a, b, c):
        # minus
        return a - b - c

    def outer(self):
        def inner():
            # one
            return 1
        return inner


def first():
    return 1


def second():
    return 2


def third(flag=False):
    return 3
def fourth(flag=False):
    return 4
'''
_MANY_TESTS = (
    "from calc.many import Math, add, first, fourth, second, third, twice\n\n\n"
    "def test_add():\n"
    "    assert add(2, 3) == 5\n"
    "    assert add(-1, 1) == 0\n\n\n"
    "def test_twice():\n"
    "    assert twice(0) == 0\n\n\n"
    "def test_math():\n"
    "    math = Math()\n"
    "    assert math.tri(1, 2, 3) == 6\n"
    "    assert math.tri(1, -1, 3) == 3\n"
    "    assert math.less(5, 1, 2) == 2\n"
    "    assert math.less(5, 1, -2) == 6\n"
    "    assert math.outer()() == 1\n\n\n"
    "def test_the_rest():\n"
    "    assert first() == 1\n"
    "    assert second() == 2\n"
    "    assert third() == 3\n"
    "    assert fourth() == 4\n"
)
_WHOLE_FILE = [("run", "calc.many.x_*", "calc.many.xǁ*")]


def _many(git_repo: GitRepo) -> str:
    """The project of the file of many functions. The commit it is all in, for a base."""
    git_repo.commit(
        {
            "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-p no:cacheprovider"\n',
            "src/calc/__init__.py": "",
            _MANY_FILE: _MANY,
            "tests/test_many.py": _MANY_TESTS,
        }
    )
    return git_repo.git("rev-parse", "HEAD").strip()


def _gate(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, base: str, *args: str
) -> tuple[int, list[tuple[str, ...]]]:
    """The driver in the process, in the project's directory: its exit, and what it asked the
    real mutmut to run. A command line it refuses is its exit 2."""
    asked: list[tuple[str, ...]] = []
    real = mutation._mutmut_in

    def asking(
        root: Path, *calls: str, stream: bool = False, skip_allowlisted: bool = False
    ) -> subprocess.CompletedProcess[str]:
        asked.append(calls)
        return real(root, *calls, stream=stream, skip_allowlisted=skip_allowlisted)

    monkeypatch.setattr(mutation, "_mutmut_in", asking)
    monkeypatch.chdir(git_repo.path)
    try:
        code = mutation.main(["--base", base, *args])
    except SystemExit as stopped:
        code = int(stopped.code or 0)
    return code, [call for call in asked if call[0] == "run"]


def _changed(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, was: str, now: str
) -> tuple[int, list[tuple[str, ...]]]:
    """The gate over a change that puts ``now`` in place of the first ``was`` in the file of
    many functions: its exit, and what it asked mutmut to run."""
    base = _many(git_repo)
    git_repo.commit({_MANY_FILE: _MANY.replace(was, now, 1)})
    return _gate(monkeypatch, git_repo, base, "--functions")


def test_a_change_inside_one_function_has_that_function_s_mutants_run_alone(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # The gate mutates the whole of every file a change touches, and a file holds functions
    # the change did not go near, with mutants no test of the project kills. A change put
    # inside one function is judged on that function's mutants alone; the rest are not
    # judged at all, and are not taken for mutants the run forgot to check.
    code, asked = _changed(monkeypatch, git_repo, "    return a + b\n", "    return b + a\n")

    assert asked == [("run", "calc.many.x_add__mutmut_*")], asked
    assert code == 0, capsys.readouterr().out
    assert "1 mutants: 1 killed, 0 survived" in capsys.readouterr().out


def test_a_survivor_in_a_function_the_change_touched_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # A function's mutants judged alone are judged: one that no test kills fails the run as it
    # does over the whole file, and is shown with what it changes.
    code, asked = _changed(monkeypatch, git_repo, "    return x * 2\n", "    return 2 * x\n")

    assert asked == [("run", "calc.many.x_twice__mutmut_*")], asked
    assert code == 1, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "survived  calc.many.x_twice__mutmut_" in out, out
    assert "-    return 2 * x\n+    return 3 * x" in out, out
    assert "mutation: 2 mutants: 1 killed, 1 survived" in out, out


def test_without_the_functions_a_change_touched_whole_files_are_mutated_as_before(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _many(git_repo)
    git_repo.commit({_MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n")})

    code, asked = _gate(monkeypatch, git_repo, base)

    assert asked == [("run",)], asked
    assert code == 1, capsys.readouterr().out
    assert "survived  calc.many.x_twice__mutmut_1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("was", "now"),
    [
        pytest.param('"""Sums."""\n', '"""Sums and differences."""\n', id="the-module-docstring"),
        pytest.param("TOTAL = 0\n", "TOTAL = 1\n", id="a-module-constant"),
        pytest.param("TOTAL = 0\n\n", "", id="a-module-constant-deleted"),
        pytest.param('"""Sums."""\n', '"""Sums."""\nimport os\n', id="an-import-added"),
        pytest.param("    size = 3\n", "    size = 4\n", id="a-class-attribute"),
        pytest.param("# Twice.\n", "# Twice over.\n", id="a-comment-between-functions"),
        pytest.param("# Twice.\n", "", id="a-comment-between-functions-deleted"),
        pytest.param(
            'def untested():\n    return "never called"\n\n\n', "", id="a-function-deleted-whole"
        ),
        pytest.param("def untested():\n", "def untested_again():\n", id="a-function-renamed"),
        pytest.param(
            "    return 3\ndef fourth(flag=False):\n",
            "    value = 3\n    return value\ndef fourth(flag=True):\n",
            id="one-hunk-over-two-functions",
        ),
    ],
)
def test_a_change_that_cannot_be_put_inside_functions_is_the_whole_file(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    was: str,
    now: str,
) -> None:
    # Module-level code, a class attribute, a hunk over two functions, a function deleted
    # whole or renamed: any function of the file may be changed in what it sees, so every
    # mutant of the file runs. A comment between functions is no function's, and a change
    # that touches no function at all is not one to judge nothing on.
    code, asked = _changed(monkeypatch, git_repo, was, now)

    assert asked == _WHOLE_FILE, (asked, capsys.readouterr().out)
    assert code == 1, capsys.readouterr().out
    assert "survived  calc.many.x_twice__mutmut_1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("was", "now", "function"),
    [
        pytest.param("        # three\n", "        # three!\n", "xǁMathǁtri", id="a-method"),
        pytest.param("            # one\n", "            # one!\n", "xǁMathǁouter", id="a-nested"),
        pytest.param(
            "    def less(self, a, b, c):\n        # minus\n        return a - b - c\n",
            "    def less(self, a, b, total):\n        # minus\n        return a - b - total\n",
            "xǁMathǁless",
            id="a-signature",
        ),
        pytest.param("    # The sum.\n", "", "x_add", id="a-line-deleted-inside"),
    ],
)
def test_a_method_a_nested_function_and_a_signature_are_the_function_they_are_in(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    was: str,
    now: str,
    function: str,
) -> None:
    code, asked = _changed(monkeypatch, git_repo, was, now)

    assert asked == [("run", f"calc.many.{function}__mutmut_*")], (asked, capsys.readouterr().out)
    assert code == 0, capsys.readouterr().out


def test_a_change_in_two_functions_has_both_run(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("        # three\n", "        # three!\n").replace(
                "        # minus\n", "        # minus!\n"
            )
        }
    )

    code, asked = _gate(monkeypatch, git_repo, base, "--functions")

    assert asked == [("run", "calc.many.xǁMathǁless__mutmut_*", "calc.many.xǁMathǁtri__mutmut_*")]
    assert code == 0, capsys.readouterr().out


def test_a_definition_added_between_definitions_is_the_one_it_defines(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # A method added at the end of its class comes with the blank lines around it, which are
    # no function's. They are no module-level code either.
    added = "\n\n    def more(self):\n        # seven\n        return 7\n\n"
    code, asked = _changed(
        monkeypatch, git_repo, "        return inner\n", f"        return inner{added}"
    )

    assert asked == [("run", "calc.many.xǁMathǁmore__mutmut_*")], (asked, capsys.readouterr().out)
    assert code == 0, capsys.readouterr().out


@pytest.mark.parametrize("how", ["new", "renamed"])
def test_a_new_file_and_a_renamed_one_are_mutated_whole(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    how: str,
) -> None:
    base = _many(git_repo)
    if how == "new":
        # A test with it: mutmut stops when no test covers any mutant.
        git_repo.commit(
            {
                "src/calc/fresh.py": "def fresh():\n    # one\n    return 1\n",
                "tests/test_fresh.py": (
                    "from calc.fresh import fresh\n\n\ndef test_fresh():\n    assert fresh() == 1\n"
                ),
            }
        )
        whole = [("run", "calc.fresh.x_*", "calc.fresh.xǁ*")]
    else:
        git_repo.git("mv", _MANY_FILE, "src/calc/renamed.py")
        git_repo.commit(
            {
                "src/calc/renamed.py": _MANY.replace("    # The sum.\n", "    # The sum!\n"),
                "tests/test_many.py": _MANY_TESTS.replace("calc.many", "calc.renamed"),
            }
        )
        whole = [("run", "calc.renamed.x_*", "calc.renamed.xǁ*")]

    code, asked = _gate(monkeypatch, git_repo, base, "--functions")

    assert asked == whole, (asked, capsys.readouterr().out)
    assert code == (0 if how == "new" else 1), capsys.readouterr().out


def test_an_entry_for_a_function_the_run_was_not_asked_for_is_another_run_s_to_judge(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # As an entry for a file the run did not mutate is: this run mutated the file, and was
    # asked for one function in it. The entry's fingerprint is not held against a mutant the
    # run never came to.
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n"),
            _ALLOWLIST: "calc.many.x_twice__mutmut_1@00000000: the test cannot tell\n",
        }
    )

    code, asked = _gate(monkeypatch, git_repo, base, "--functions")

    assert asked == [("run", "calc.many.x_add__mutmut_*")], asked
    assert code == 0, capsys.readouterr().out


def test_a_function_mutmut_makes_no_mutant_of_is_not_asked_for(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # mutmut makes no mutant of a decorated function. Asked for one by name it stops, so the
    # run asks for nothing, says why, and passes: there is nothing it could have judged.
    code, asked = _changed(monkeypatch, git_repo, "    # kept\n", "    # kept!\n")

    assert asked == []
    assert code == 0, capsys.readouterr().out
    assert "no function the change touched under src/ that mutmut makes a mutant of" in (
        capsys.readouterr().out
    )


def test_of_two_functions_touched_the_one_mutmut_makes_no_mutant_of_is_left_out(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    # kept\n", "    # kept!\n").replace(
                "    # The sum.\n", "    # The sum!\n"
            )
        }
    )

    code, asked = _gate(monkeypatch, git_repo, base, "--functions")

    assert asked == [("run", "calc.many.x_add__mutmut_*")], asked
    assert code == 0, capsys.readouterr().out


@pytest.mark.parametrize(
    ("was", "now", "selected"),
    [
        pytest.param("    return a + b\n", "    return b + a\n", ("x_add",), id="a-function"),
        pytest.param("        # three\n", "        # three!\n", ("xǁMathǁtri",), id="a-method"),
        pytest.param(
            "        # three\n        return a + b + c\n",
            "        # three!\n        return a + b + c\n",
            ("xǁMathǁtri",),
            id="a-docstring-line-and-a-body-line",
        ),
        pytest.param("TOTAL = 0\n", "TOTAL = 1\n", None, id="a-module-constant"),
        pytest.param("    # kept\n", "    # kept!\n", "left out", id="a-decorated-function"),
    ],
)
def test_what_the_rule_selects_is_what_it_says_of_each_file(
    git_repo: GitRepo, was: str, now: str, selected: tuple[str, ...] | None | str
) -> None:
    # The rule itself, by the names mutmut gives: the functions touched, the whole file, or
    # the file left out where mutmut makes no mutant of what was touched.
    base = _many(git_repo)
    git_repo.commit({_MANY_FILE: _MANY.replace(was, now, 1)})

    selected_by_the_rule = mutation.changed_functions(git_repo.path, base)

    if selected == "left out":
        assert selected_by_the_rule == {}, selected_by_the_rule
    else:
        assert selected_by_the_rule == {_MANY_FILE: selected}, selected_by_the_rule


def test_an_entry_for_a_mutant_the_function_asked_for_no_longer_has_is_still_stale(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n"),
            _ALLOWLIST: "calc.many.x_add__mutmut_9@00000000: nothing makes this mutant\n",
        }
    )

    code, asked = _gate(monkeypatch, git_repo, base, "--functions")

    assert asked == [("run", "calc.many.x_add__mutmut_*")], asked
    assert code == 1, capsys.readouterr().out
    assert "mutation: mutmut-allowlist.txt:1: calc.many.x_add__mutmut_9: no mutant" in (
        capsys.readouterr().out
    )


def test_asking_again_still_judges_the_functions_asked_for_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # mutmut keeps the verdicts of the mutants a run was not asked for as it found them, and a
    # run that asks again re-reads the results with the rest. Those mutants are not this run's
    # to judge: read again, they are left out as they were the first time.
    (tmp_path / _ALLOWLIST).write_text(_ENTRY, encoding="utf-8")
    asked = _mutmut_saying(
        monkeypatch,
        [_results_of(f"{_ADD_1}: killed", "calc.calc.x_twice__mutmut_1: not checked")] * 2,
    )

    assert (
        mutation.run(
            tmp_path,
            ["src/calc/calc.py"],
            everything=False,
            ratchet=_a_part(_CALC),
            functions={"src/calc/calc.py": ("x_add",)},
        )
        == 1
    )

    assert _runs(asked) == [("run", "calc.calc.x_add__mutmut_*"), ("run", _ADD_1)], asked
    out = capsys.readouterr().out
    assert f"mutation: {_ALLOWLIST}:1: {_ADD_1}: it is killed now" in out, out
    assert "not checked" not in out, out


# --- The gate in shards ---


# What a shard writes, as a thing to write: a shard of two that passed.
_A_RESULT = {
    "shard": 1,
    "of": 2,
    "files": ["src/calc/calc.py"],
    "allowlisted": 0,
    "found": {"killed": 10},
    "survivors": [],
    "refused": [],
    "unsettled": [],
    "failures": [],
    "exit": 0,
}


def _exit_of(args: list[str]) -> int:
    """What the driver ends with for ``args``, in this process: its exit, or the 2 of a
    command line it refuses."""
    try:
        return mutation.main(args)
    except SystemExit as stopped:
        return int(stopped.code or 0)


def _many_mutants(blocks: int) -> str:
    """A function of ``blocks`` blocks of two lines, of which mutmut makes five mutants: the
    comparison, the zero, the sum and the one, twice told."""
    return "def f(x):\n" + "    if x > 0:\n        x = x + 1\n" * blocks + "    return x\n"


def _kept_result(where: Path, part: int, attempt: int, **said: Any) -> Path:
    """A shard's result where ``actions/download-artifact`` puts each artifact: a directory
    named as the upload was, holding the file the shard wrote. ``said`` goes over the shard's
    own account of a shard that passed."""
    directory = where / f"mutation-result-{part}-attempt-{attempt}"
    directory.mkdir(parents=True)
    path = directory / f"mutation-result-{part}.json"
    path.write_text(json.dumps({**_A_RESULT, "shard": part, **said}), encoding="utf-8")
    return path


def _both_changed(git_repo: GitRepo) -> str:
    """The project of the file of many functions, with a line changed in `add` and one in
    `Math.tri`: two functions for the gate to judge. The commit before, for a base."""
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n").replace(
                "        # three\n", "        # three!\n"
            )
        }
    )
    return base


def _shard(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, base: str, part: int, of: int, path: Path
) -> tuple[int, list[str]]:
    """Shard ``part`` of ``of`` of the gate over the change since ``base``, with the functions
    the change touched: its exit, and the globs it asked mutmut to run."""
    code, asked = _gate(
        monkeypatch,
        git_repo,
        base,
        "--functions",
        "--shard",
        f"{part}/{of}",
        "--result",
        str(path),
    )
    return code, list(asked[0][1:])


def test_the_plan_says_how_many_shards_there_are_and_which_the_workflow_is_to_run(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # The workflow reads a step's output as lines of `name=value`, and from those starts as
    # many shard jobs as the plan cut. So the plan says what it found on stderr, and on stdout
    # the number of shards and the matrix of them.
    base = _both_changed(git_repo)
    monkeypatch.chdir(git_repo.path)

    assert _exit_of(["--base", base, "--functions", "--plan"]) == 0

    out, err = capsys.readouterr()
    # The matrix is an object with a key, as GitHub starts jobs for it: given as an array of
    # objects, it starts none and ends the job in failure (measured: run 48924357672).
    assert out == 'shards=1\nmatrix={"part":[1]}\n', (out, err)
    assert "in 2 unit(s), on 1 shard(s)" in err, err
    assert "calc.many.xǁMathǁtri" in err and "calc.many.x_add" in err, err


def test_the_plan_of_a_change_with_nothing_to_mutate_says_no_shards(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # An empty change passes fast: no shard runs, and the job that reads the shards is told
    # there were none. A matrix with an empty list starts no job either, and GitHub ends that
    # job in failure (measured: run 48924467916): the reading goes by the plan.
    base = _many(git_repo)
    monkeypatch.chdir(git_repo.path)

    assert _exit_of(["--base", base, "--plan"]) == 0

    out, err = capsys.readouterr()
    assert out == (
        f'shards=0\nmatrix={{"part":[]}}\nwhy=no file under src/ changed since {base}\n'
    ), (out, err)
    assert "mutation: nothing to mutate: no file under src/ changed since" in err, err


@pytest.mark.parametrize(
    ("now", "why"),
    [
        pytest.param(None, "no file under src/ changed since {base}", id="no-file-under-src"),
        pytest.param(
            "    # kept!\n",
            "no function the change touched under src/ that mutmut makes a mutant of",
            id="a-file-under-src-with-no-function-to-mutate",
        ),
    ],
)
def test_the_plan_of_a_change_with_nothing_to_mutate_tells_the_workflow_why(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    now: str | None,
    why: str,
) -> None:
    # The workflow says in the run's summary why nothing was mutated, in the plan's words: a
    # change may touch nothing under src/, and may touch a file under it and no function
    # mutmut makes a mutant of. It reads them from the plan's output, as it reads the matrix.
    base = _many(git_repo)
    if now is not None:
        git_repo.commit({_MANY_FILE: _MANY.replace("    # kept\n", now, 1)})
    monkeypatch.chdir(git_repo.path)

    assert _exit_of(["--base", base, "--functions", "--plan"]) == 0

    out, err = capsys.readouterr()
    assert out.splitlines()[:2] == ["shards=0", 'matrix={"part":[]}'], (out, err)
    assert out.splitlines()[2:] == ["why=" + why.format(base=base)], (out, err)
    assert f"mutation: nothing to mutate: {why.format(base=base)}" in err, err


@pytest.mark.parametrize(
    ("files", "blocks", "shards"),
    [
        pytest.param(1, 1, 1, id="a-small-change-is-one-shard"),
        pytest.param(1, 3, 3, id="one-function-of-three-shards-worth-is-three-shards"),
        pytest.param(2, 1, 2, id="two-files-of-a-shard-each-are-two-shards"),
        pytest.param(9, 2, 8, id="no-more-than-eight"),
    ],
)
def test_a_change_is_cut_by_its_mutants_into_shards_of_about_a_shard_and_into_no_more_than_eight(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    files: int,
    blocks: int,
    shards: int,
) -> None:
    # Measured on CI (run 49288254763): about eight minutes of a shard holding the largest
    # functions go before its first mutant runs, and mutmut then runs its mutants on four
    # workers at 1.2 to 2.8 seconds of wall time each, so 150 mutants are three to seven
    # minutes more. The rule's own figures are test_how_many_shards_a_change_is_cut_into's;
    # here a shard is cut for five mutants, that the counting be real and quick. A function
    # with more mutants than a shard's share is cut across shards, so one function of
    # fifteen mutants is three shards; and no more than eight shards run at once.
    monkeypatch.setattr(mutation, "MUTANTS_A_SHARD", 5)
    git_repo.commit(
        {
            "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-p no:cacheprovider"\n',
            "src/calc/__init__.py": "",
        }
    )
    base = git_repo.git("rev-parse", "HEAD").strip()
    names = [f"src/calc/big{n}.py" for n in range(files)]
    git_repo.commit({name: _many_mutants(blocks) for name in names})
    made = sum(mutation.mutants_in(git_repo.path, name) for name in names)
    assert made == 5 * blocks * files, made
    monkeypatch.chdir(git_repo.path)

    assert _exit_of(["--base", base, "--plan"]) == 0

    out, err = capsys.readouterr()
    matrix = json.dumps({"part": list(range(1, shards + 1))}, separators=(",", ":"))
    assert out == f"shards={shards}\nmatrix={matrix}\n", (out, err)


def test_the_units_with_the_most_mutants_go_to_the_emptiest_shard(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # Three functions changed, each a unit with its own mutants, in two shards: the unit with
    # the most mutants goes to the emptiest shard, then the next, so no shard has more than
    # the other and one unit.
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n")
            .replace("    return x * 2\n", "    return 2 * x\n")
            .replace("        # three\n", "        # three!\n")
        }
    )
    asked, codes = [], {}
    for part in (1, 2):
        code, globs = _shard(monkeypatch, git_repo, base, part, 2, git_repo.path / "r.json")
        asked.append(sorted(globs))
        codes[part] = code

    # `twice` and `Math.tri` have two mutants each and `add` one: the first two fill a shard
    # each, and `add` goes to the first of the two, which are even.
    assert asked == [
        ["calc.many.x_add__mutmut_*", "calc.many.x_twice__mutmut_*"],
        ["calc.many.xǁMathǁtri__mutmut_*"],
    ], asked
    assert codes == {1: 1, 2: 0}, codes


def test_a_shard_runs_its_units_alone_and_writes_what_it_found(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # Two functions changed and two shards: each is asked for the mutants of its function
    # alone, and each writes what it found for the job that reads them together.
    base = _both_changed(git_repo)
    asked, written = [], []
    for part in (1, 2):
        path = tmp_path / f"mutation-result-{part}.json"
        code, globs = _shard(monkeypatch, git_repo, base, part, 2, path)

        assert code == 0, capsys.readouterr().out
        assert len(globs) == 1, globs
        asked += globs
        written.append(json.loads(path.read_text(encoding="utf-8")))

    assert sorted(asked) == [
        "calc.many.x_add__mutmut_*",
        "calc.many.xǁMathǁtri__mutmut_*",
    ], asked
    assert sorted(result["shard"] for result in written) == [1, 2], written
    for result in written:
        assert result["of"] == 2 and result["files"] == [_MANY_FILE], result
        assert result["exit"] == 0 and result["survivors"] == [], result
        assert result["allowlisted"] == 0, result
        assert 0 < sum(result["found"].values()) == result["found"]["killed"], result


def test_a_survivor_in_a_shard_fails_the_reading_of_the_shards_together(
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # `add`'s test kills its mutant and `twice`'s does not: one shard for each. The reading
    # shows the survivor with what it changes, and fails.
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n").replace(
                "    return x * 2\n", "    return 2 * x\n"
            )
        }
    )
    where = tmp_path / "mutation-results"
    codes = {}
    for part in (1, 2):
        path = tmp_path / f"mutation-result-{part}.json"
        code, globs = _shard(monkeypatch, git_repo, base, part, 2, path)
        codes[globs[0]] = code
        directory = where / f"mutation-result-{part}-attempt-1"
        directory.mkdir(parents=True)
        path.rename(directory / path.name)

    assert codes == {"calc.many.x_twice__mutmut_*": 1, "calc.many.x_add__mutmut_*": 0}, codes

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,failure"]) == 1

    out, err = capsys.readouterr()
    assert "survived  calc.many.x_twice__mutmut_" in out, out
    assert "-    return 2 * x\n+    return 3 * x" in out, out
    assert "mutation: shard 1 of 2: " in out and "mutation: shard 2 of 2: " in out, out


def test_the_reading_says_what_each_shard_found_and_fails_if_one_did(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A shard's log is not where the verdict is read. The job that reads the shards shows
    # every survivor with what it changes and the line that would allow it, every entry
    # refused and every mutant that came to no verdict, and fails if a shard did.
    where = tmp_path / "mutation-results"
    offered = f"{_ADD_1}@{mutation.fingerprint(mutation.read_change(_SHOWN))}: "
    _kept_result(
        where,
        1,
        1,
        found={"survived": 1, "inconclusive": 1},
        survivors=[_SHOWN],
        unsettled=[_SHOWN.replace(": survived", ": timeout")],
        exit=1,
    )
    _kept_result(
        where,
        2,
        1,
        found={"killed": 10},
        refused=[[7, _ADD_1, "it is killed now, so the entry is not needed"]],
        exit=1,
    )

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,failure"]) == 1

    out, err = capsys.readouterr()
    assert "mutation: shard 1 of 2: 2 mutants: 0 killed, 1 survived, 1 inconclusive" in out, out
    assert f"survived  {_ADD_1}  src/calc/calc.py:2" in out, out
    assert _ADD_DIFF in out, out
    assert offered in out, out
    assert (
        f"mutation: mutmut-allowlist.txt:7: {_ADD_1}: it is killed now, so the entry is not needed"
    ) in out, out
    assert f"inconclusive  {_ADD_1}  timeout  src/calc/calc.py:2" in out, out
    assert f"::warning::mutation: {_ADD_1} is inconclusive (timeout), src/calc/calc.py:2" in (
        out
    ), out
    assert "mutation: 12 mutants: 10 killed, 1 survived, 1 inconclusive" in out, out


def test_the_reading_says_that_those_on_the_allowlist_were_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The verdict's own log is where the gate is read: it is to say that the count on the
    # allowlist is of mutants no test was run under.
    where = tmp_path / "mutation-results"
    _kept_result(where, 1, 1, of=1, found={"killed": 997, "survived": 3}, allowlisted=3)

    assert _exit_of(["--join", str(where), "--shards", "1", "--ended", "success,success"]) == 0

    out = capsys.readouterr().out
    assert "1000 mutants: 997 killed, 3 survived, 3 on the allowlist" in out, out
    assert (
        "mutation: those on the allowlist were not run: the nightly run judges them and "
        "their entries"
    ) in out, out


def _a_shard_with_no_verdict(where: Path, part: int, of: int, count: int) -> None:
    """A shard's kept result: ``count`` of its ten mutants came to no verdict, each its own
    mutant."""
    _kept_result(
        where,
        part,
        1,
        of=of,
        found={"killed": 10 - count, "inconclusive": count},
        unsettled=[
            _SHOWN.replace(": survived", ": suspicious").replace(_ADD_1, f"{_ADD_1}{number}")
            for number in range(count)
        ],
    )


_NO_VERDICT_IN_ALL = (
    "mutation: {} mutant(s) in all the tests gave no verdict on: more than the 3 the {} "
    "mutants of the shards may leave"
)


@pytest.mark.parametrize(
    ("counts", "code", "said"),
    [
        (1, 0, _NO_VERDICT_IN_ALL.format(3, 30)),
        (2, 1, _NO_VERDICT_IN_ALL.format(6, 30)),
    ],
    ids=["three-in-all", "six-in-all"],
)
def test_the_reading_fails_on_more_mutants_with_no_verdict_than_the_shards_may_leave(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    counts: int,
    code: int,
    said: str,
) -> None:
    # What each shard leaves with no verdict is read together, and each may leave three of its
    # own: two in each of three shards are past what the whole run may leave.
    where = tmp_path / "mutation-results"
    for part in range(1, 4):
        _a_shard_with_no_verdict(where, part, 3, counts)

    ended = "success,success"

    assert _exit_of(["--join", str(where), "--shards", "3", "--ended", ended]) == code

    out, err = capsys.readouterr()
    assert (said in err) is bool(code), (said, out, err)
    assert "more than" not in out, out


def test_the_reading_passes_when_every_shard_passed_and_counts_what_they_found_together(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    where = tmp_path / "mutation-results"
    _kept_result(where, 1, 1, found={"killed": 997, "survived": 3}, allowlisted=3)
    _kept_result(where, 2, 1, found={"killed": 996, "survived": 4}, allowlisted=4)

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,success"]) == 0

    out, err = capsys.readouterr()
    assert "mutation: 2000 mutants: 1993 killed, 7 survived, 7 on the allowlist" in out, out
    assert err == "", err


@pytest.mark.parametrize(
    ("plan", "shards", "kept", "code", "said"),
    [
        pytest.param("success", "success", (1, 2), 0, "", id="the-plan-and-every-shard-ended-well"),
        pytest.param(
            "success",
            "failure",
            (1, 2),
            1,
            "mutation: the shards' job ended failure",
            id="a-shard-failed",
        ),
        pytest.param(
            "success",
            "cancelled",
            (),
            1,
            "mutation: the shards' job ended cancelled",
            id="a-shard-was-cancelled",
        ),
        pytest.param(
            "failure",
            "skipped",
            (),
            1,
            "mutation: the plan's job ended failure",
            id="the-plan-failed",
        ),
        pytest.param(
            "success",
            "skipped",
            (),
            1,
            "mutation: the shards' job ended skipped",
            id="no-shard-ran-though-the-plan-cut-some",
        ),
    ],
)
def test_the_gate_fails_unless_the_plan_and_every_shard_ended_well(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    plan: str,
    shards: str,
    kept: tuple[int, ...],
    code: int,
    said: str,
) -> None:
    # What came of the jobs is GitHub's to say, and the reading is told of it: a shard that
    # failed before it wrote its result, was cancelled, or never ran, fails the gate though
    # nothing of it is there to be read.
    where = tmp_path / "mutation-results"
    for part in kept:
        _kept_result(where, part, 1)

    ended = _exit_of(["--join", str(where), "--shards", "2", "--ended", f"{plan},{shards}"])

    out, err = capsys.readouterr()
    assert ended == code, out + err
    assert said in err, err
    assert (err != "") == bool(code), err


def test_a_change_with_nothing_to_mutate_passes_the_reading_with_no_shard_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The plan cut no shard, and GitHub then skips the job that would run them: that is no
    # shard that failed. Nothing was kept, and nothing is there to be read.
    ended = _exit_of(
        [
            "--join",
            str(tmp_path / "mutation-results"),
            "--shards",
            "0",
            "--ended",
            "success,skipped",
        ]
    )

    out, err = capsys.readouterr()
    assert ended == 0, out + err
    assert "mutation: nothing to mutate: the plan cut no shard" in out, out
    assert err == "", err


@pytest.mark.parametrize(
    ("kept", "said"),
    [
        pytest.param(None, "mutation: shard 2 of 2 kept no result", id="kept-nothing"),
        pytest.param(
            "not json",
            "mutation-results/mutation-result-2-attempt-1/mutation-result-2.json: not JSON",
            id="not-json",
        ),
        pytest.param(
            json.dumps({**_A_RESULT, "shard": 1}),
            "mutation-results/mutation-result-2-attempt-1/mutation-result-2.json: says it is "
            "shard 1 of 2",
            id="the-result-of-another-shard",
        ),
        pytest.param(
            json.dumps({**_A_RESULT, "shard": 2, "of": 3}),
            "mutation-results/mutation-result-2-attempt-1/mutation-result-2.json: says it is "
            "shard 2 of 3",
            id="the-result-of-another-cut",
        ),
    ],
)
def test_the_reading_fails_on_a_shard_whose_result_is_missing_or_not_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kept: str | None, said: str
) -> None:
    # A shard that passed writes its result before it ends, so one that kept nothing, or kept
    # what is not its result, did not pass.
    where = tmp_path / "mutation-results"
    _kept_result(where, 1, 1)
    if kept is not None:
        _kept_result(where, 2, 1, exit=1).write_text(kept, encoding="utf-8")

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,success"]) == 1

    assert said in capsys.readouterr().err


def test_of_two_attempts_the_reading_goes_by_the_newest_of_each_shard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A re-run of the failed shards alone keeps what the others wrote before. A shard is
    # read by the last attempt that kept something of it, and by nothing earlier.
    where = tmp_path / "mutation-results"
    _kept_result(where, 1, 1, found={"killed": 9, "survived": 1}, survivors=[_SHOWN], exit=1)
    _kept_result(where, 2, 1)
    _kept_result(where, 1, 2)

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,success"]) == 0
    assert f"survived  {_ADD_1}" not in capsys.readouterr().out

    _kept_result(where, 1, 3, found={"killed": 9, "survived": 1}, survivors=[_SHOWN], exit=1)

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,failure"]) == 1
    assert f"survived  {_ADD_1}" in capsys.readouterr().out


def test_the_reading_writes_the_shards_and_what_came_to_no_verdict_to_the_step_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = tmp_path / "step-summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    where = tmp_path / "mutation-results"
    _kept_result(
        where,
        1,
        1,
        found={"killed": 9, "inconclusive": 1},
        unsettled=[_SHOWN.replace(": survived", ": timeout")],
    )
    _kept_result(where, 2, 1, found={"killed": 10})

    assert _exit_of(["--join", str(where), "--shards", "2", "--ended", "success,success"]) == 0
    capsys.readouterr()

    written = summary.read_text(encoding="utf-8")
    assert "| 1 of 2 | 10 | 9 | 0 | 0 | 1 | passed |" in written, written
    assert "| 2 of 2 | 10 | 10 | 0 | 0 | 0 | passed |" in written, written
    assert "## Mutants the tests did not settle: 1" in written, written
    assert _ADD_DIFF in written, written


def _units(*said: tuple[str, str | None, int]) -> list[mutation.Unit]:
    """Units as the plan cuts them: a file with no function, or one function of it, each with
    its mutants."""
    return [mutation.Unit(file, function, mutants) for file, function, mutants in said]


def _named(file: str, function: str, mutants: int) -> mutation.Unit:
    """A unit as the driver makes it once it knows its mutants by name: of the function
    ``function``, with the ``mutants`` mutants mutmut makes of it, numbered as it numbers
    them."""
    return mutation.Unit(
        file,
        function,
        mutants,
        tuple(f"pkg.{function}__mutmut_{n}" for n in range(1, mutants + 1)),
    )


def test_a_function_with_more_than_a_shard_s_share_is_cut_across_shards_as_even_as_may_be() -> None:
    # Measured on CI: a shard runs its mutants on four workers at 1.2 to 2.8 seconds of wall
    # time each, and its slowest function is the whole run's time, for the shards run at once.
    # A function with more mutants than a shard's share is cut into as many shares as keep
    # each within it, as even as may be: 577 mutants in four shares of 145, 145, 145 and 142,
    # in the order the generator numbers them; a function that fits is cut in no shard.
    big = _named("a", "x_f", 577)
    small = _named("b", "x_g", 30)
    units = [big, small]

    parts = mutation.cut(units, 4)

    assert [[unit.names for unit in part] for part in parts] == [
        [big.names[0:145]],
        [big.names[145:290]],
        [big.names[290:435]],
        [big.names[435:577], small.names],
    ]
    # Each share knows the function it is a share of and how many mutants the function has.
    assert {(unit.file, unit.function, unit.of) for unit in parts[0]} == {("a", "x_f", 577)}
    assert {(unit.file, unit.function, unit.of) for unit in parts[3]} == {
        ("a", "x_f", 577),
        ("b", "x_g", None),
    }
    # Cut into three: three shares of 193, 193 and 191. A unit the driver has no names for,
    # as one of a nightly run's parts, is never cut.
    assert sorted(unit.mutants for part in mutation.cut(units, 3) for unit in part) == [
        30,
        191,
        193,
        193,
    ]
    unnamed = mutation.Unit("c", "x_h", 900)
    assert [unit for part in mutation.cut([unnamed], 2) for unit in part] == [unnamed]


def test_a_unit_is_in_one_shard_whole_and_nothing_is_in_two_shards() -> None:
    # The unit with the most mutants goes to the emptiest shard, then the next. None is put
    # in two shards, and cut into more shards than a change has mutants for, the rest are
    # left empty.
    units = _units(("a", None, 500), ("b", "x_f", 400), ("b", "x_g", 300), ("c", "x_h", 1))

    assert [[(unit.file, unit.function) for unit in part] for part in mutation.cut(units, 2)] == [
        [("a", None), ("c", "x_h")],
        [("b", "x_f"), ("b", "x_g")],
    ]
    assert mutation.cut(units, 6) == [
        [units[0]],
        [units[1]],
        [units[2]],
        [units[3]],
        [],
        [],
    ]

    named = [
        _named(file, function, mutants)
        for file, function, mutants in (
            ("a", "x_a", 2),
            ("b", "x_f", 1),
            ("b", "x_g", 1),
            ("c", "x_h", 1),
        )
    ]
    for count in (1, 2, 3, 4, 6):
        every = [
            name for part in mutation.cut(named, count) for unit in part for name in unit.names
        ]
        assert sorted(every) == sorted(name for unit in named for name in unit.names), count
    # Five mutants in six shards: the function of two is cut in two, and the sixth is left
    # empty.
    assert [sum(unit.mutants for unit in part) for part in mutation.cut(named, 6)] == [
        1,
        1,
        1,
        1,
        1,
        0,
    ]


def test_how_many_shards_a_change_is_cut_into() -> None:
    # About 150 mutants a shard and eight at most. A function with more mutants than that is
    # cut across shards, so one function alone is as many shards as its mutants call for;
    # nothing for nothing.
    assert mutation.shards_for([]) == 0
    assert mutation.shards_for(_units(("a", None, 1))) == 1
    assert mutation.shards_for(_units(("a", None, 150))) == 1
    assert mutation.shards_for(_units(("a", None, 151), ("b", None, 1))) == 2
    assert mutation.shards_for(_units(("a", "x_f", 151))) == 2
    assert mutation.shards_for(_units(("a", "x_f", 5000))) == 8
    assert mutation.shards_for(_units(*[(f"f{n}", None, 1000) for n in range(12)])) == 8


def test_what_a_shard_wrote_is_what_the_reading_reads(tmp_path: Path) -> None:
    written = mutation.GateResult(
        shard=2,
        of=4,
        files=("src/calc/calc.py",),
        allowlisted=1,
        found={"killed": 9, "survived": 2},
        survivors=(_SHOWN,),
        refused=((7, _ADD_1, "it is killed now, so the entry is not needed"),),
        unsettled=(_SHOWN.replace(": survived", ": timeout"),),
        failures=((_ADD_1, _ALLOWED, _TEST_ADD, _TRACE),),
        exit=1,
    )
    path = tmp_path / "kept.json"

    mutation.write_gate(written, path)

    assert mutation.read_gate(path.read_text(encoding="utf-8"), "kept.json") == written


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("not json", id="not-json"),
        pytest.param("[]", id="not-an-object"),
        pytest.param(json.dumps({**_A_RESULT, "exit": "0"}), id="a-count-in-words"),
        pytest.param(json.dumps({**_A_RESULT, "exit": False}), id="a-count-that-is-true"),
        pytest.param(json.dumps({**_A_RESULT, "found": []}), id="no-count-by-status"),
        pytest.param(
            json.dumps({**_A_RESULT, "found": {"killed": "10"}}), id="a-status-count-in-words"
        ),
        pytest.param(
            json.dumps({**_A_RESULT, "refused": [["7", _ADD_1, "why"]]}),
            id="an-entry-s-line-in-words",
        ),
        pytest.param(json.dumps({**_A_RESULT, "survivors": [5]}), id="a-mutant-that-is-not-text"),
        pytest.param(
            json.dumps({**_A_RESULT, "failures": "nothing"}), id="what-the-tests-printed-in-words"
        ),
        pytest.param(
            json.dumps({**_A_RESULT, "failures": [[_ADD_1, _ALLOWED, _TEST_ADD]]}),
            id="a-test-that-failed-without-what-it-printed",
        ),
        pytest.param(json.dumps({k: v for k, v in _A_RESULT.items() if k != "exit"}), id="no-exit"),
        pytest.param(json.dumps({**_A_RESULT, "said": "nothing"}), id="a-field-of-another-kind"),
    ],
)
def test_what_is_not_a_shard_s_result_is_refused_and_where_it_is_named(text: str) -> None:
    with pytest.raises(mutation.MutationError) as refused:
        mutation.read_gate(text, "kept/mutation-result-1.json")

    assert str(refused.value).startswith("kept/mutation-result-1.json: "), refused.value


def test_arguments_that_would_say_one_thing_and_do_another_are_refused_by_the_gate_in_shards(
    git_repo: GitRepo,
) -> None:
    # As by the rest of the driver: a usage error says what was wrong, and runs nothing.
    _project(git_repo)
    for argv, said in (
        (("--base", "HEAD", "--plan", "--shard", "1/2"), "--plan is for --base alone"),
        (("--all", "--plan"), "--plan is for --base alone"),
        (("--base", "HEAD", "--result", "r.json"), "--result is for --shard"),
        (("--join", "results"), "--join needs --shards and --ended"),
        (("--join", "results", "--shards", "2"), "--join needs --shards and --ended"),
        (("--join", "results", "--ended", "success,success"), "--join needs --shards and --ended"),
        (("--join", "results", "--shards", "2", "--ended", "success"), "--ended takes how"),
        (("--join", "results", "--shards", "2", "--ended", "success,well"), "--ended takes how"),
        (
            ("--base", "HEAD", "--shards", "2"),
            "--shards and --ended are for --join",
        ),
        (
            ("--base", "HEAD", "--ended", "success,success"),
            "--shards and --ended are for --join",
        ),
        (
            (
                "--join",
                "results",
                "--shards",
                "2",
                "--ended",
                "success,success",
                "--baseline",
                _BASELINE,
            ),
            "--join is given no --functions and no --baseline",
        ),
    ):
        done = _run(git_repo.path, *argv)

        assert done.returncode == 2, (argv, done.stdout, done.stderr)
        assert said in done.stderr, (argv, done.stderr)
        assert "mutation: mutating" not in done.stdout, (argv, done.stdout)


def test_a_shard_of_more_shards_than_the_change_has_mutants_for_mutates_nothing_and_fails(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # The workflow runs the shards the plan cut, and the plan never cuts more than the change
    # has mutants for. Asked for one beyond them by hand, the run mutates nothing, says why,
    # and fails. Three mutants fill three shards at the most, a function's cut as it is: the
    # fourth has nothing.
    base = _both_changed(git_repo)

    code, asked = _gate(
        monkeypatch, git_repo, base, "--functions", "--shard", "4/4", "--result", "r.json"
    )

    assert asked == [], asked
    assert code == 1, capsys.readouterr().out
    assert "mutation: shard 4 of 4 has nothing to mutate" in capsys.readouterr().err


def test_each_shard_of_a_function_cut_across_shards_is_asked_for_its_share_by_name(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # A function of fifteen mutants, a function of one, and five mutants to a shard: four
    # shards. Each is asked for its share of the large function's mutants by name, the first
    # mutant's to the last's in the order the generator numbers them, so that each mutant is
    # run in one shard alone; and each says what it was asked for. The small function fits a
    # shard, and is asked for as it always was, by a pattern, in the shard with the smallest
    # share.
    monkeypatch.setattr(mutation, "MUTANTS_A_SHARD", 5)
    base = _many(git_repo)
    git_repo.commit(
        {
            _MANY_FILE: _MANY.replace("    return a + b\n", "    return b + a\n"),
            "src/calc/big.py": _many_mutants(3),
            "tests/test_big.py": (
                "from calc.big import f\n\n\ndef test_f():\n    assert f(1) == 4\n"
            ),
        }
    )
    monkeypatch.chdir(git_repo.path)

    asked, said = [], []
    for part in (1, 2, 3, 4):
        calls = _gate(
            monkeypatch, git_repo, base, "--functions", "--shard", f"{part}/4", "--result", "r.json"
        )[1]
        asked.append(list(calls[0][1:]))
        said.append(capsys.readouterr().out)

    big = [f"calc.big.x_f__mutmut_{n}" for n in range(1, 16)]
    assert asked == [big[0:4], big[4:8], big[8:12], ["calc.many.x_add__mutmut_*", *big[12:15]]], (
        asked
    )
    for out, (first, last) in zip(said[:3], ((1, 4), (5, 8), (9, 12)), strict=True):
        assert (
            f"mutation: src/calc/big.py: mutants {first} to {last} of its 15, by name: "
            "the function is cut across shards\n"
        ) in out, out
        assert "the functions the change touched" not in out, out
    assert (
        "mutation: src/calc/many.py: the functions the change touched: x_add\n"
        "mutation: src/calc/big.py: mutants 13 to 15 of its 15, by name: "
        "the function is cut across shards\n"
    ) in said[3], said[3]

    # The plan says of each share which function it is of and how many of its mutants it holds.
    assert _exit_of(["--base", base, "--functions", "--plan"]) == 0

    out, err = capsys.readouterr()
    assert out.splitlines()[:2] == ["shards=4", 'matrix={"part":[1,2,3,4]}'], (out, err)
    assert "mutation: 16 mutants in 5 unit(s), on 4 shard(s)" in err, err
    assert (
        "mutation: shard 4 of 4: 4 mutants: calc.big.x_f (3 of its 15 mutants), calc.many.x_add"
        in err
    ), err


def _survivors(said: str) -> list[str]:
    """The mutants a run's output names as having survived."""
    return sorted(line.split()[1] for line in said.splitlines() if line.startswith("survived  "))


def test_a_file_mutated_whole_is_cut_into_shards_by_its_functions(
    monkeypatch: pytest.MonkeyPatch, git_repo: GitRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without `--functions` every changed file is mutated whole. In shards that is not one
    # unit the size of the file, or the cut would be as lopsided as the files are: the shards
    # share its functions out, and between them run every one of them, and find what one run
    # over the whole file finds.
    base = _many(git_repo)
    git_repo.commit({_MANY_FILE: _MANY.replace("    # The sum.\n", "    # The sum!\n")})
    asked, found = [], []
    for part in (1, 2):
        code, calls = _gate(monkeypatch, git_repo, base, "--shard", f"{part}/2")
        asked.append(sorted(glob for call in calls if call[0] == "run" for glob in call[1:]))
        found += _survivors(capsys.readouterr().out)
        assert code == 1, asked
    whole, _ = _gate(monkeypatch, git_repo, base)
    assert whole == 1, capsys.readouterr().out

    made = sorted(
        {
            mutant.rsplit("__mutmut_", 1)[0]
            for mutant in mutation._mutant_names(git_repo.path, _MANY_FILE)
        }
    )
    assert asked[0] and asked[1], asked
    assert sorted(asked[0] + asked[1]) == [
        f"calc.many.{function}__mutmut_*" for function in made
    ], asked
    assert not set(asked[0]) & set(asked[1]), asked
    assert found and sorted(found) == _survivors(capsys.readouterr().out), found


# --- The gate by hand on named files ---


def test_the_files_named_are_mutated_whole_whatever_the_change(git_repo: GitRepo) -> None:
    # A check by hand needs no branch to diff against: name the files. Each is mutated whole,
    # and the run ends as the gate would over a change of them.
    _project(git_repo)

    killed = _run(git_repo.path, "--files", "src/calc/calc.py")
    survived = _run(git_repo.path, "--files", "src/calc/other.py")

    assert killed.returncode == 0, killed.stdout + killed.stderr
    assert "mutation: 1 mutants: 1 killed, 0 survived" in killed.stdout, killed.stdout
    assert survived.returncode == 1, survived.stdout + survived.stderr
    assert "survived  calc.other.x_twice__mutmut_1" in survived.stdout, survived.stdout


def test_two_files_named_run_as_one_run_and_are_judged_together(git_repo: GitRepo) -> None:
    _project(git_repo)

    done = _run(git_repo.path, "--files", "src/calc/other.py", "src/calc/calc.py")

    assert done.returncode == 1, done.stdout + done.stderr
    assert "mutation: mutating 2 file(s): src/calc/calc.py src/calc/other.py" in done.stdout, (
        done.stdout
    )
    assert "mutation: 3 mutants: 1 killed, 2 survived" in done.stdout, done.stdout


@pytest.mark.parametrize(
    ("named", "said"),
    [
        pytest.param("src/calc/gone.py", "src/calc/gone.py: cannot be read", id="not-there"),
        pytest.param(
            "tests/test_calc.py", "tests/test_calc.py: not under src/", id="not-under-src"
        ),
        pytest.param("src/calc/__init__.py", "src/calc/__init__.py: no function", id="no-function"),
        pytest.param("src/calc", "src/calc: cannot be read", id="a-directory"),
    ],
)
def test_a_file_named_that_cannot_be_mutated_fails_the_run_and_is_named(
    git_repo: GitRepo, named: str, said: str
) -> None:
    # What is named is held to the gate, and is not passed over as if it had passed.
    _project(git_repo)

    done = _run(git_repo.path, "--files", named)

    assert done.returncode == 1, done.stdout + done.stderr
    assert f"mutation: {said}" in done.stderr, done.stdout + done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(("--functions",), id="with --functions"),
        pytest.param(("--plan",), id="with --plan"),
        pytest.param(("--shard", "1/2"), id="with --shard"),
        pytest.param(("--baseline", "mutmut-baseline.json"), id="with --baseline"),
    ],
)
def test_named_files_are_given_nothing_that_needs_a_change_to_diff_against(
    git_repo: GitRepo, argv: tuple[str, ...]
) -> None:
    _project(git_repo)

    done = _run(git_repo.path, "--files", "src/calc/calc.py", *argv)

    assert done.returncode == 2, done.stdout + done.stderr
    assert (
        "mutation: error: --files is for a check by hand: it is given no --functions, --plan, "
        "--shard or --baseline"
    ) in " ".join(done.stderr.split()), done.stderr
    assert "mutation: mutating" not in done.stdout, done.stdout
