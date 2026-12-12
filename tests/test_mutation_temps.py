"""The temporary files of the gate's pytest sessions. mutmut runs as many sessions at once as
the machine has processors, each in a child of one fork server, and the plugin the driver's
configuration names gives each session a root of its own, named with its own process number
and taken away when the session ends. The sessions are started as the gate starts them: with
the arguments the driver's configuration gives them."""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path

from tools import mutation

_ROOT = Path(__file__).resolve().parents[1]
_PREFIX = "pytest-mutmut-"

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

# A test that keeps a file of its own and says where, on a line of its own: a progress dot
# may stand before it with no newline after it.
_PROBE = """def test_a_file_of_its_own(tmp_path) -> None:
    kept = tmp_path / "kept"
    kept.write_text("yes", encoding="utf-8")
    print("\\nKEPT=" + str(kept))
"""

# One parent and the sessions it forks a child for each, as mutmut's fork server has them:
# the tests are collected once in the parent, which is where the plugin the configuration
# names is loaded a first time, and every session after that is a child of it. The children
# print what their sessions print. Of each child, when it has ended, the parent says its
# role, its process number and how it ended, each on a line of its own.
_FORKED = '''import os
import sys
import time
from pathlib import Path

import pytest

passed = [arg for arg in os.environ["ASSAY_PASSED"].split("\\n") if arg]
probe, seen = sys.argv[1], Path(sys.argv[2])


def in_a_child(role: str) -> int:
    """Run a session in a child of this process, and say the child's process number."""
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        os.environ["ASSAY_PROBE_ROLE"] = role
        code = int(
            pytest.main(
                ["-q", "-s", "-p", "no:cacheprovider", "-p", "no:randomly", "-p", "no:random-order",
                 "-p", "meet", *passed, probe]
            )
        )
        # Not `os._exit`: the looker's end is what the maker waits for, and a hook at exit says it.
        sys.exit(code)
    return pid


# As the fork server collects the tests once before it forks any child.
pytest.main(["--collect-only", "-qqq", *passed, probe])
looker = in_a_child("looker")
deadline = time.monotonic() + 60
while not seen.exists():
    if time.monotonic() > deadline:
        os.kill(looker, 9)
        sys.exit("the looker never came to the link")
    time.sleep(0.01)
maker = in_a_child("maker")
for role, pid in (("looker", looker), ("maker", maker)):
    print(f"\\nCHILD={role} {pid} {os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])}")
    sys.stdout.flush()
'''

# Two sessions, one after the other in one process, as mutmut's fork server runs the
# statistics, the clean tests and a forced failure. The second keeps a file after the first
# session has ended. The script says which process it is.
_TWICE = """import os
import sys

import pytest

print("PID=" + str(os.getpid()))
sys.stdout.flush()
passed = [arg for arg in os.environ["ASSAY_PASSED"].split("\\n") if arg]
for path in sys.argv[1:]:
    print("EXIT", int(pytest.main(["-q", "-s", "-p", "no:cacheprovider", *passed, path])))
    sys.stdout.flush()
"""

# The tests of a run in which every test is to run pytest again in the process of the run. The
# second keeps a file after the first's session has ended.
_NESTED = """import os

import pytest

passed = [arg for arg in os.environ["ASSAY_PASSED"].split("\\n") if arg]


def test_one_nested_in_this_process(pytester):
    # Started with what the gate starts a session with, as one that loads the gate's plugin too.
    pytester.makepyfile(test_one="def test_one(): ...\\n")
    assert pytester.runpytest_inprocess(*passed).ret == 0
    print("\\nORDER=nested")


def test_one_after_it(tmp_path):
    kept = tmp_path / "kept"
    kept.write_text("yes", encoding="utf-8")
    print("\\nKEPT=" + str(kept) + "\\nORDER=after")
"""


def _passed_by_the_config(where: Path) -> list[str]:
    """The pytest arguments mutmut is given by the configuration the driver writes: what each
    session the gate runs is started with."""
    config = mutation.write_config(where, None)
    try:
        read = configparser.ConfigParser()
        read.read_string(config.read_text(encoding="utf-8"))
    finally:
        config.unlink()
    return [arg for arg in read["mutmut"].get("pytest_add_cli_args", "").split("\n") if arg]


def _a_tree_like_mutants(tmp_path: Path, probe: str) -> Path:
    """A tree named as mutmut names the copy it runs the tests in, with a test written by
    ``probe``. The test's path."""
    (tmp_path / "mutants" / "tests").mkdir(parents=True)
    path = tmp_path / "mutants" / "tests" / "test_probe.py"
    path.write_text(probe, encoding="utf-8")
    return path


def _said(out: str, word: str) -> list[str]:
    """What the session's output says after ``word=``: one line each."""
    prefix = word + "="
    return [text.removeprefix(prefix) for text in out.splitlines() if text.startswith(prefix)]


def _process_of(root: str) -> int:
    """The process number a temporary root's name holds: ``pytest-mutmut-<number>-<rest>``."""
    return int(root.removeprefix(_PREFIX).split("-", 1)[0])


def _kept_under_a_root_named_with(kept: str, shared: Path, pid: int) -> None:
    """The file the session kept was under a temporary root of its own: named with its process
    number, directly under the one pytest was given."""
    root = Path(kept).relative_to(shared).parts[0]
    assert root.startswith(f"{_PREFIX}{pid}-"), kept


def test_two_sessions_of_one_fork_server_do_not_meet_on_the_current_link(tmp_path: Path) -> None:
    # mutmut runs as many sessions at once as the machine has processors, each in a child of
    # one fork server, and each, as it starts, re-makes the link `pytest-current` in the
    # temporary root they all share; at its end it takes the link away if what it points at is
    # gone. A session that looks for what the link points at in the moment another has taken
    # the link away and not made it again takes it away itself, and ends on `FileNotFoundError`
    # before its verdict. So a root is named with the number of the session's own process: one
    # named with the fork server's would be one they all share again.
    probe = _a_tree_like_mutants(tmp_path, _PROBE)
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "meet.py").write_text(_MEET, encoding="utf-8")
    seen = plugins / "seen"
    forked = tmp_path / "forked.py"
    forked.write_text(_FORKED, encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    written = tmp_path / "written"
    written.mkdir()
    done = subprocess.run(
        [sys.executable, str(forked), str(probe), str(seen)],
        cwd=tmp_path / "mutants",
        env={
            **os.environ,
            "ASSAY_PASSED": "\n".join(_passed_by_the_config(written)),
            "PYTHONPATH": f"{plugins}{os.pathsep}{_ROOT}",
            "PYTEST_DEBUG_TEMPROOT": str(shared),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    # Both sessions ended as they should, and neither on the link.
    ended = [line.split() for line in _said(done.stdout, "CHILD")]
    children = {role: (int(number), int(code)) for role, number, code in ended}
    assert {role: code for role, (_, code) in children.items()} == {"looker": 0, "maker": 0}, (
        done.stdout + done.stderr
    )
    # Each kept its file under a root named with its own process number, and so with neither
    # the fork server's nor the other's; and took the root away when it ended, as the fork
    # server took the one of the session it ran before it forked.
    kept = _said(done.stdout, "KEPT")
    assert len(kept) == 2, done.stdout
    roots = {Path(text).relative_to(shared).parts[0] for text in kept}
    assert {_process_of(root) for root in roots} == {number for number, _ in children.values()}, (
        roots
    )
    assert list(shared.iterdir()) == [], list(shared.iterdir())


def test_a_session_that_follows_another_in_one_process_keeps_a_root_of_its_own(
    tmp_path: Path,
) -> None:
    # Sessions follow one another in a process when mutmut's fork server collects the tests
    # once in the process that then forks a worker for each mutant. A session leaves the
    # process as it found it: the next is given a root of its own, under the root pytest was
    # given, and takes nothing of the first with it.
    probe = _a_tree_like_mutants(tmp_path, _PROBE)
    twice = tmp_path / "twice.py"
    twice.write_text(_TWICE, encoding="utf-8")
    shared = tmp_path / "shared"
    shared.mkdir()
    written = tmp_path / "written"
    written.mkdir()
    done = subprocess.run(
        [sys.executable, str(twice), str(probe), str(probe)],
        cwd=tmp_path / "mutants",
        env={
            **os.environ,
            "ASSAY_PASSED": "\n".join(_passed_by_the_config(written)),
            "PYTHONPATH": str(_ROOT),
            "PYTEST_DEBUG_TEMPROOT": str(shared),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.stdout.count("EXIT 0") == 2, done.stdout + done.stderr
    (pid,) = _said(done.stdout, "PID")
    kept = _said(done.stdout, "KEPT")
    # Two files, under two roots: the second session's root is not the first's, which ended.
    assert len(kept) == 2, done.stdout
    for text in kept:
        _kept_under_a_root_named_with(text, shared, int(pid))
    assert len({Path(text).relative_to(shared).parts[0] for text in kept}) == 2, kept
    # Nothing is left of either.
    assert list(shared.iterdir()) == [], list(shared.iterdir())


def test_a_session_nested_in_another_leaves_the_outer_session_its_root(tmp_path: Path) -> None:
    # Some tests run pytest again in the process of the run, with the gate's arguments as the
    # tests of a run in which every test is to run do. The inner session's end is not the
    # outer's: the root the outer made for itself stays until the outer ends, and a test after
    # the inner session keeps its files under it.
    probe = _a_tree_like_mutants(tmp_path, _NESTED)
    shared = tmp_path / "shared"
    shared.mkdir()
    written = tmp_path / "written"
    written.mkdir()
    passed = _passed_by_the_config(written)
    session = subprocess.Popen(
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
            "pytester",
            *passed,
            str(probe),
        ],
        cwd=tmp_path / "mutants",
        env={
            **os.environ,
            "ASSAY_PASSED": "\n".join(passed),
            "PYTHONPATH": str(_ROOT),
            "PYTEST_DEBUG_TEMPROOT": str(shared),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = session.communicate(timeout=120)

    assert session.returncode == 0, out + err
    assert out.index("ORDER=nested") < out.index("ORDER=after"), out
    (kept,) = _said(out, "KEPT")
    _kept_under_a_root_named_with(kept, shared, session.pid)
    assert list(shared.iterdir()) == [], list(shared.iterdir())
