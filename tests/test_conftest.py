"""What conftest does for the test session itself, beyond the builders and the fixtures."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import conftest
import pytest

import assay

_TESTS = Path(__file__).resolve().parent
_MEET = '''"""Two sessions made to meet where they can collide. Each keeps its files beside itself.

The maker stops in the middle of re-making the link ``pytest-current``: taken away and not
made again until the other session has ended. The looker, in pytest's cleanup of the
temporary root, stops after it has seen the link and before it asks whether what the link
points at is still there, until the maker has taken the link away.
"""
import atexit
import os
import sys
import time
from pathlib import Path

import _pytest.pathlib

HERE = Path(__file__).parent


def _wait_for(name: str) -> None:
    deadline = time.monotonic() + 60
    while not (HERE / name).exists():
        if time.monotonic() > deadline:
            sys.exit(f"never saw {name}")
        time.sleep(0.01)


if os.environ["ASSAY_PROBE_ROLE"] == "maker":
    def _force_symlink(root, target, link_to):
        link = root / target
        try:
            link.unlink()
        except OSError:
            pass
        (HERE / "taken-away").touch()
        _wait_for("ended")
        link.symlink_to(link_to)

    _pytest.pathlib._force_symlink = _force_symlink
else:
    _resolve = Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == "pytest-current":
            (HERE / "seen").touch()
            _wait_for("taken-away")
        return _resolve(self, *args, **kwargs)

    Path.resolve = resolve
    atexit.register(lambda: (HERE / "ended").touch())
'''


def _laid_out_like_mutmut(root: Path) -> tuple[Path, Path]:
    """A source tree, and a copy of it under ``mutants/`` as mutmut makes one. The two
    ``assay/__init__.py`` files, the copy first."""
    files = []
    for tree in ("mutants/src", "src"):
        path = root / tree / "assay" / "__init__.py"
        path.parent.mkdir(parents=True)
        path.write_text("", encoding="utf-8")
        files.append(path)
    return files[0], files[1]


def test_under_mutmut_the_package_is_the_one_that_was_not_mutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # mutmut runs the tests from mutants/, a copy of the tree whose every function is
    # wrapped, and whose files import mutmut. The gateway's entry point is run by a bare
    # `python -S` out of a copy of the package staged beside `assay.__file__`, and there is
    # no mutmut to import there. So under mutmut the package is the one mutmut did not touch.
    mutated, unmutated = _laid_out_like_mutmut(tmp_path)
    monkeypatch.chdir(tmp_path / "mutants")
    monkeypatch.setattr(assay, "__file__", str(mutated))

    conftest.serve_the_unmutated_package()

    assert Path(assay.__file__) == unmutated


def test_anywhere_else_the_package_is_left_where_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutated, unmutated = _laid_out_like_mutmut(tmp_path)
    # In the repository itself, not in a copy of it.
    monkeypatch.chdir(tmp_path / "src")
    monkeypatch.setattr(assay, "__file__", str(unmutated))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == unmutated
    # In a copy with no original beside it, which is nothing to point at.
    monkeypatch.chdir(tmp_path / "mutants")
    monkeypatch.setattr(assay, "__file__", str(tmp_path / "mutants" / "pkg" / "__init__.py"))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == tmp_path / "mutants" / "pkg" / "__init__.py"
    # In a tree of another name that has the same layout beside it, as a worktree nested in
    # its repository has: the directory's name is what says it is mutmut's copy.
    nested = tmp_path / "nested" / "src" / "assay" / "__init__.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "nested")
    monkeypatch.setattr(assay, "__file__", str(nested))
    conftest.serve_the_unmutated_package()
    assert Path(assay.__file__) == nested


def test_pytest_configure_is_what_points_it_there(tmp_path: Path) -> None:
    # Asked of a pytest of its own, started where mutmut starts one, with this conftest as
    # its plugin: the package is put right before the first test is collected.
    _laid_out_like_mutmut(tmp_path)
    (tmp_path / "mutants" / "tests").mkdir()
    probe = tmp_path / "mutants" / "tests" / "test_probe.py"
    probe.write_text(
        "from pathlib import Path\n\nimport assay\n\n\n"
        "def test_where_the_package_is() -> None:\n"
        '    print("ASSAY_FILE=" + str(Path(assay.__file__).resolve()))\n',
        encoding="utf-8",
    )
    site = tmp_path / "site"
    site.mkdir()
    # What a process started by mutmut finds: the package already imported from the copy.
    (site / "sitecustomize.py").write_text(
        "import assay\n"
        f"assay.__file__ = {str(tmp_path / 'mutants' / 'src' / 'assay' / '__init__.py')!r}\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-s",
            "-p",
            "no:cacheprovider",
            "-p",
            "conftest",
            str(probe),
        ],
        cwd=tmp_path / "mutants",
        env={**os.environ, "PYTHONPATH": f"{site}{os.pathsep}{_TESTS}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert f"ASSAY_FILE={tmp_path / 'src' / 'assay' / '__init__.py'}" in done.stdout, done.stdout


def _mutants_copy(tmp_path: Path) -> Path:
    """A tree named as mutmut names the copy it runs the tests in, with a test that keeps a
    file of its own and says where. The test's path."""
    (tmp_path / "mutants" / "tests").mkdir(parents=True)
    probe = tmp_path / "mutants" / "tests" / "test_probe.py"
    probe.write_text(
        "def test_a_file_of_its_own(tmp_path) -> None:\n"
        '    kept = tmp_path / "kept"\n'
        '    kept.write_text("yes", encoding="utf-8")\n'
        '    print("KEPT=" + str(kept))\n',
        encoding="utf-8",
    )
    return probe


def _wait_for(path: Path) -> bool:
    """Up to a minute: whether the file appeared that says a session stopped where it was
    made to."""
    deadline = time.monotonic() + 60
    while not path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_two_sessions_of_a_mutation_run_do_not_meet_on_the_current_link(tmp_path: Path) -> None:
    # mutmut runs as many sessions at once as the machine has processors, and each, as it
    # starts, re-makes the link `pytest-current` in the temporary root they all share; at
    # its end it takes the link away if what it points at is gone. A session that looks for
    # what the link points at in the moment another has taken the link away and not made it
    # again takes it away itself, and ends on `FileNotFoundError` before its verdict.
    probe = _mutants_copy(tmp_path)
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "meet.py").write_text(_MEET, encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    # Asked of two pytests of their own, started where mutmut starts one, with this conftest
    # as their plugin, keeping their files under the one root the machine would give them.
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "conftest",
        "-p",
        "meet",
        str(probe),
    ]
    env = {
        **os.environ,
        "ASSAY_PROBE_ROLE": "looker",
        "PYTHONPATH": f"{plugins}{os.pathsep}{_TESTS}",
        "PYTEST_DEBUG_TEMPROOT": str(shared),
    }
    looker = subprocess.Popen(
        command,
        cwd=tmp_path / "mutants",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if not _wait_for(plugins / "seen"):
        looker.kill()
        pytest.fail(
            "the looker never came to the link:\n" + "".join(looker.communicate(timeout=120)),
            pytrace=False,
        )
    maker = subprocess.run(
        command,
        cwd=tmp_path / "mutants",
        env={**env, "ASSAY_PROBE_ROLE": "maker"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    looked, looked_at = looker.communicate(timeout=120)

    assert looker.returncode == 0, looked + looked_at
    assert maker.returncode == 0, maker.stdout + maker.stderr
    # Each session's files were kept under a root of its own, taken away when it ended.
    assert list(shared.iterdir()) == [], list(shared.iterdir())


_TWICE = """
import sys

import pytest

for path in sys.argv[1:]:
    print("EXIT", int(pytest.main(["-q", "-s", "-p", "no:cacheprovider", "-p", "conftest", path])))
"""


def test_a_session_that_follows_another_in_one_process_keeps_a_root_of_its_own(
    tmp_path: Path,
) -> None:
    # Sessions follow one another in a process when mutmut's fork server collects the tests
    # once in the process that then forks a worker for each mutant. A session leaves the
    # process as it found it: the next is given a root of its own, under the root pytest was
    # given, and takes nothing of the first with it.
    probe = _mutants_copy(tmp_path)
    twice = tmp_path / "twice.py"
    twice.write_text(_TWICE, encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    done = subprocess.run(
        [sys.executable, str(twice), str(probe), str(probe)],
        cwd=tmp_path / "mutants",
        env={**os.environ, "PYTHONPATH": str(_TESTS), "PYTEST_DEBUG_TEMPROOT": str(shared)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    kept = [
        Path(text.removeprefix("KEPT="))
        for text in done.stdout.splitlines()
        if text.startswith("KEPT=")
    ]

    assert done.stdout.count("EXIT 0") == 2, done.stdout + done.stderr
    assert len(kept) == 2 and all(path.is_relative_to(shared) for path in kept), kept
    assert list(shared.iterdir()) == [], list(shared.iterdir())


_NESTED = """
import conftest


def test_one_nested_in_this_process(pytester):
    # As the tests of a run in which every test is to run do: pytest again in this process,
    # with the repository's conftest as its plugin.
    pytester.makepyfile(test_one="def test_one(): ...\\n")
    assert pytester.runpytest_inprocess(plugins=[conftest]).ret == 0
    print("\\nORDER=nested")


def test_one_after_it(tmp_path):
    # On a line of its own: a progress dot may stand before it with no newline after it.
    kept = tmp_path / "kept"
    kept.write_text("yes", encoding="utf-8")
    print("\\nKEPT=" + str(kept) + "\\nORDER=after")
"""


def test_a_session_nested_in_another_leaves_the_outer_session_its_root(tmp_path: Path) -> None:
    # Some tests run pytest again in the process of the run, with the repository's conftest as
    # its plugin. The inner session's end is not the outer's: the root the outer made for
    # itself stays until the outer ends, and a test after the inner session keeps its files
    # under it.
    probe = _mutants_copy(tmp_path)
    probe.write_text(_NESTED.lstrip(), encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    # With no random order, as the gate's sessions are run: the test after the inner session
    # is run after it whatever the seed.
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-s",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "-p",
            "no:random-order",
            "-p",
            "conftest",
            str(probe),
        ],
        cwd=tmp_path / "mutants",
        env={**os.environ, "PYTHONPATH": str(_TESTS), "PYTEST_DEBUG_TEMPROOT": str(shared)},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    kept = [
        Path(text.removeprefix("KEPT="))
        for text in done.stdout.splitlines()
        if text.startswith("KEPT=")
    ]

    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.index("ORDER=nested") < done.stdout.index("ORDER=after"), done.stdout
    assert len(kept) == 1 and kept[0].is_relative_to(shared), (kept, done.stdout)
    assert list(shared.iterdir()) == [], list(shared.iterdir())
