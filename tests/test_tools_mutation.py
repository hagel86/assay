"""The mutation run's driver, ``tools/mutation.py``, on a small project of its own.

mutmut makes the mutants and runs the tests on each. The driver says which files to mutate,
reads what came out, and fails the run on a mutant no test could tell from the original.
"""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import GitRepo

from tools import mutation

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


def test_a_shard_is_its_share_of_the_files_and_no_more(tmp_path: Path) -> None:
    # The nightly run is cut into parts that each fit a job. Every file is in one part,
    # and the source is spread as evenly as the files allow: 240 bytes over two parts, and
    # neither has more than half.
    sizes = {"a.py": 100, "b.py": 90, "c.py": 20, "d.py": 15, "e.py": 10, "f.py": 5}
    for name, size in sizes.items():
        (tmp_path / name).write_bytes(b" " * size)

    parts = [mutation.shard(tmp_path, sorted(sizes), index, 2) for index in (1, 2)]

    assert sorted(name for part in parts for name in part) == sorted(sizes)
    assert not set(parts[0]) & set(parts[1])
    assert [sum(sizes[name] for name in part) for part in parts] == [120, 120]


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


def test_a_shard_that_is_not_one_part_of_the_whole_is_refused(git_repo: GitRepo) -> None:
    _project(git_repo)
    for scope, shard in (
        (("--base", "HEAD"), "1/2"),
        (("--all",), "0/2"),
        (("--all",), "3/2"),
        (("--all",), "2"),
    ):
        done = _run(git_repo.path, *scope, "--shard", shard)

        assert done.returncode == 2 and "usage:" in done.stderr, done.stdout + done.stderr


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
