"""The temporary files of the gate's pytest sessions. mutmut runs as many sessions at once as
the machine has processors, each in a child of one fork server, and the plugin the driver's
configuration names gives each session a root of its own, named with its own process number
and taken away when the session ends. The sessions are started as the gate starts them: with
the arguments the driver's configuration gives them."""

from __future__ import annotations

import ast
import builtins
import configparser
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tools import mutation, mutation_temps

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


# --- What fails under a mutant ---

# A session that loads the gate's plugin, started with the arguments the gate gives its
# sessions; it says how it ended.
_NOTED = """import sys

import pytest

sys.stdout.flush()
print("EXIT", int(pytest.main(["-q", *sys.argv[1:]])))
sys.stdout.flush()
"""

_FAILS_TWICE = """import pytest


@pytest.fixture
def broken():
    raise RuntimeError("the fixture fails")


def test_in_setup(broken):
    ...


def test_fails():
    assert 0


def test_passes():
    ...
"""

# A session as the one above, held before it starts to an allowance of so many bytes, the first
# of what it is given, in place of the plugin's own.
_HELD = """import sys

import pytest

import tools.mutation_temps

sys.stdout.flush()
tools.mutation_temps.MEMORY_ALLOWANCE = int(sys.argv[1])
print("EXIT", int(pytest.main(["-q", *sys.argv[2:]])))
sys.stdout.flush()
"""

_MUTANT = "calc.calc.x_add__mutmut_1"
# How many calls deep the failing test of `_DEEP` is.
_LEVELS = 60
# How many lines of what a failing test printed are noted: about forty.
_LINES_KEPT = 40


# A test at the top of a chain of calls, each one deeper, that fails at the bottom: what it
# prints when it fails is long.
_DEEP = "\n\n\n".join(
    [*(f"def level{n}():\n    return level{n + 1}()" for n in range(_LEVELS))]
    + [f"def level{_LEVELS}():\n    assert 0, 'at the bottom'", "def test_deeper():\n    level0()"]
)


def _a_session_noting(
    tmp_path: Path,
    given: dict[str, str],
    probe: str = _FAILS_TWICE,
    allowance: int | None = None,
) -> str:
    """A session of ``probe``'s tests with the plugin loaded, under the environment the gate's
    sessions are started in and ``given`` over it; what the session printed. What this session
    itself was started with of the three is not passed on. Given an ``allowance``, the session is
    one held before it starts to that many bytes of memory more than it has then, in place of
    the plugin's own."""
    tests = _a_tree_like_mutants(tmp_path, probe)
    script = tmp_path / "noted.py"
    held = [] if allowance is None else [str(allowance)]
    script.write_text(_NOTED if allowance is None else _HELD, encoding="utf-8")
    config = tmp_path / "written"
    config.mkdir()
    kept_back = (
        mutation_temps.FAILED_TESTS,
        mutation_temps.SKIP_ALLOWLISTED,
        "MUTANT_UNDER_TEST",
    )
    started = {name: value for name, value in os.environ.items() if name not in kept_back}
    done = subprocess.run(
        [sys.executable, str(script), *held, *_passed_by_the_config(config), str(tests)],
        cwd=tmp_path / "mutants",
        env={**started, "PYTHONPATH": str(_ROOT), **given},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _noted_in(tmp_path: Path) -> list[list[str]]:
    """What was noted in the run's file: the mutant, when in the test it failed, the test, and
    what the test printed when it failed."""
    path = tmp_path / "noted"
    assert path.exists(), "nothing was noted"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_test_that_fails_under_a_mutant_is_noted_for_the_run(tmp_path: Path) -> None:
    # mutmut keeps of a kill that it was one, and not which test failed. Asked by the run, by
    # the file it names, the plugin notes each test that fails under a mutant as its report is
    # made: the mutant, when in the test it failed, and the test. One that passes is not noted.
    out = _a_session_noting(
        tmp_path,
        {mutation_temps.FAILED_TESTS: str(tmp_path / "noted"), "MUTANT_UNDER_TEST": _MUTANT},
    )

    assert "EXIT 1" in out, out
    # In the order they were noted: sessions at once note into the one file.
    assert sorted(note[:3] for note in _noted_in(tmp_path)) == sorted(
        [
            [_MUTANT, "setup", "tests/test_probe.py::test_in_setup"],
            [_MUTANT, "call", "tests/test_probe.py::test_fails"],
        ]
    )


# What pytest tells of a failure in the short style, as a session under the real mutmut meets
# it: the running of the test by pytest and by the hook machinery it is built on comes before
# the test, and every function mutmut mutates is called through its trampoline.
_PACKAGES = "/venv/lib/python3.12/site-packages"
_KILL = "\n".join(
    [
        f"{_PACKAGES}/_pytest/runner.py:361: in from_call",
        "    result: TResult | None = func()",
        f"{_PACKAGES}/pluggy/_manager.py:183: in _inner_hookexec",
        "    return self._inner_hookexec(hook_name, methods, kwargs, firstresult)",
        "tests/test_calc.py:5: in test_add",
        "    assert add(2, 3) == 5",
        f"{_PACKAGES}/mutmut/mutation/trampoline.py:203: in _trampoline_wrapper",
        "    return trampoline(*args, **kwargs)",
        f"{_PACKAGES}/mutmut/mutation/trampoline.py:117: in trampoline",
        "    raise MutmutProgrammaticFailException(",
        "E   assert -1 == 5",
        "E    +  where -1 = add(2, 3)",
    ]
)
_KILL_TOLD = (
    "tests/test_calc.py:5: in test_add\n    assert add(2, 3) == 5\n"
    "E   assert -1 == 5\nE    +  where -1 = add(2, 3)"
)


def test_the_frames_of_pytest_and_of_mutmut_are_left_out_of_what_a_test_printed() -> None:
    # What is left is the test's own frame and what the exception says.
    assert mutation_temps._trimmed(_KILL) == _KILL_TOLD


def test_what_is_no_longer_than_the_lines_kept_is_left_as_it_is() -> None:
    printed = "\n".join(f"line {number}" for number in range(mutation_temps.TRACEBACK_LINES))

    assert mutation_temps._trimmed(printed) == printed


def test_what_is_longer_is_kept_by_its_first_lines_and_its_last() -> None:
    printed = "\n".join(f"line {number}" for number in range(100))

    assert mutation_temps._trimmed(printed) == "\n".join(
        [*(f"line {number}" for number in range(20)), "… 60 more lines …"]
        + [*(f"line {number}" for number in range(80, 100))]
    )


def test_what_a_failing_test_printed_is_noted_with_it(tmp_path: Path) -> None:
    # A test's name says nothing of why it failed under the mutant: what it printed does. The
    # note holds it as pytest tells a failure in the short style: where in the test, its line,
    # and what the exception says.
    _noting = {mutation_temps.FAILED_TESTS: str(tmp_path / "noted"), "MUTANT_UNDER_TEST": _MUTANT}
    out = _a_session_noting(tmp_path, _noting)

    assert "EXIT 1" in out, out
    printed = {note[2]: (note[3] if len(note) > 3 else "") for note in _noted_in(tmp_path)}
    in_setup = printed["tests/test_probe.py::test_in_setup"]
    assert "tests/test_probe.py:6: in broken" in in_setup, in_setup
    assert 'raise RuntimeError("the fixture fails")' in in_setup, in_setup
    assert "E   RuntimeError: the fixture fails" in in_setup, in_setup
    fails = printed["tests/test_probe.py::test_fails"]
    assert "tests/test_probe.py:14: in test_fails" in fails, fails
    assert "    assert 0" in fails and "E   assert 0" in fails, fails


def _fails() -> None:
    raise RuntimeError("the code under the test fails")


def test_what_a_failing_test_printed_is_read_without_parsing_the_file_of_a_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under mutmut a file holds every mutant of each of its functions, and is megabytes. pytest
    # reads a frame's line by parsing the whole of the file the frame lies in: a note of one
    # failure then costs more than the session that failed, and under a memory allowance it is
    # not made at all. So the note reads the line as the file lies, and is made all the same.
    monkeypatch.setenv(mutation_temps.FAILED_TESTS, str(tmp_path / "noted"))
    monkeypatch.setenv("MUTANT_UNDER_TEST", _MUTANT)
    parsed: list[str] = []
    parse = ast.parse

    def counting(source: str, *args: Any, **kwargs: Any) -> ast.AST:
        parsed.append(source)
        return cast(ast.AST, parse(source, *args, **kwargs))

    monkeypatch.setattr(ast, "parse", counting)
    try:
        _fails()
    except RuntimeError as failure:
        excinfo = pytest.ExceptionInfo[BaseException].from_exception(failure)
        # The line of this test the failure came back to, and the one it was raised on.
        back = failure.__traceback__
        assert back is not None and back.tb_next is not None
        called, raised = back.tb_lineno, back.tb_next.tb_lineno
    call = cast(pytest.CallInfo[None], SimpleNamespace(excinfo=excinfo))
    report = SimpleNamespace(failed=True, when="call", longreprtext="")
    item = cast(pytest.Item, SimpleNamespace(nodeid="tests/test_probe.py::test_fails"))
    told = mutation_temps.pytest_runtest_makereport(item, call)
    assert next(told) is None
    with pytest.raises(StopIteration) as stopped:
        told.send(cast(pytest.TestReport, report))
    assert stopped.value.value is report

    (note,) = _noted_in(tmp_path)
    here = os.path.relpath(_fails.__code__.co_filename)
    test = sys._getframe().f_code.co_name
    assert note == [
        _MUTANT,
        "call",
        "tests/test_probe.py::test_fails",
        f"{here}:{called}: in {test}\n"
        "    _fails()\n"
        f"{here}:{raised}: in _fails\n"
        '    raise RuntimeError("the code under the test fails")\n'
        "E   RuntimeError: the code under the test fails",
    ], note
    assert parsed == [], parsed


def _noted_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> list[Any]:
    """What the plugin notes for the run as the report of ``failure`` is made: the hook is run by
    hand, as it is for a test that failed in its call."""
    monkeypatch.setenv(mutation_temps.FAILED_TESTS, str(tmp_path / "noted"))
    monkeypatch.setenv("MUTANT_UNDER_TEST", _MUTANT)
    excinfo = pytest.ExceptionInfo[BaseException].from_exception(failure)
    call = cast(pytest.CallInfo[None], SimpleNamespace(excinfo=excinfo))
    report = SimpleNamespace(failed=True, when="call", longreprtext="")
    item = cast(pytest.Item, SimpleNamespace(nodeid="tests/test_probe.py::test_fails"))
    told = mutation_temps.pytest_runtest_makereport(item, call)
    assert next(told) is None
    with pytest.raises(StopIteration) as stopped:
        told.send(cast(pytest.TestReport, report))
    assert stopped.value.value is report
    (note,) = _noted_in(tmp_path)
    return note


def _raised_from_a_first() -> None:
    try:
        _fails()
    except RuntimeError as first:
        raise ValueError("the second") from first


def _raised_while_handling() -> None:
    try:
        _fails()
    except RuntimeError:
        raise ValueError("the second")  # noqa: B904


def _raised_from_nothing() -> None:
    try:
        _fails()
    except RuntimeError:
        raise ValueError("the second") from None


# ``said`` is the line the probe raised on, as the line lies in this file.
@pytest.mark.parametrize(
    "probe,between,said",
    [
        (
            _raised_from_a_first,
            "The above exception was the direct cause of the following exception:",
            'raise ValueError("the second") from first',
        ),
        (
            _raised_while_handling,
            "During handling of the above exception, another exception occurred:",
            'raise ValueError("the second")  # noqa: B904',
        ),
        (_raised_from_nothing, "", 'raise ValueError("the second") from None'),
    ],
    ids=["raised from a first", "raised while handling a first", "raised from nothing"],
)
def test_what_a_failing_test_printed_is_told_with_what_the_failure_was_raised_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe: Callable[[], None],
    between: str,
    said: str,
) -> None:
    # A failure raised from another, or while another was being handled, says half of what went
    # wrong on its own. Each is told, the first raised first, and between them how the next was
    # raised. One raised from nothing tells nothing of what was being handled.
    try:
        probe()
    except ValueError as failure:
        # The lines: of this test where the failure came back, and in the probe, where it
        # raised it, where it called the first, and where the first raised. The first never
        # came back to this test: its frames are the probe's and those of what it called.
        back = failure.__traceback__
        assert back is not None and back.tb_next is not None
        called, second = back.tb_lineno, back.tb_next.tb_lineno
        first = failure.__context__
        assert first is not None and first.__traceback__ is not None
        assert first.__traceback__.tb_next is not None
        caught, first_raised = first.__traceback__.tb_lineno, first.__traceback__.tb_next.tb_lineno
        note = _noted_of(tmp_path, monkeypatch, failure)

    here = os.path.relpath(_fails.__code__.co_filename)
    test = sys._getframe().f_code.co_name
    the_frame = f"{here}:{called}: in {test}"
    the_call = "    probe()"
    the_first = [
        f"{here}:{caught}: in {probe.__name__}",
        "    _fails()",
        f"{here}:{first_raised}: in _fails",
        '    raise RuntimeError("the code under the test fails")',
        "E   RuntimeError: the code under the test fails",
    ]
    the_second = [
        the_frame,
        the_call,
        f"{here}:{second}: in {probe.__name__}",
        f"    {said}",
        "E   ValueError: the second",
    ]
    assert note == [
        _MUTANT,
        "call",
        "tests/test_probe.py::test_fails",
        "\n".join([*the_first, "", between, "", *the_second] if between else the_second),
    ], note


# How many calls deep the failure of `_down` is: a note of it whole, shorter than what is kept.
_DEPTH = 12


def _down(depth: int) -> None:
    # A chain of calls, each one deeper, that fails at the bottom.
    if depth:
        _down(depth - 1)
        return
    _fails()


def test_a_file_is_read_once_for_all_the_frames_the_note_takes_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A line deep in a file is reached by reading all that lies before it, and under mutmut a
    # file is megabytes. A failure deep in a chain of calls takes a line from the file of each
    # call: the file is read once for the note, and not once for each frame.
    opened: list[str] = []
    open_as_it_is: Callable[..., Any] = open

    def counting(where: object, *args: Any, **kwargs: Any) -> Any:
        if str(where) == _fails.__code__.co_filename:
            opened.append(str(where))
        return open_as_it_is(where, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting)
    try:
        _down(_DEPTH)
    except RuntimeError as failure:
        note = _noted_of(tmp_path, monkeypatch, failure)

    assert note[3].count(": in _down") == _DEPTH + 1, note[3]
    assert len(opened) == 1, len(opened)


def test_a_long_output_is_noted_by_its_first_lines_and_its_last(tmp_path: Path) -> None:
    # A failure deep in a chain of calls prints a line or more for each call. The run is to see
    # where in the test it began and how it ended: the first lines and the last, and how many
    # are between. The session's own output is not trimmed.
    _noting = {mutation_temps.FAILED_TESTS: str(tmp_path / "noted"), "MUTANT_UNDER_TEST": _MUTANT}
    out = _a_session_noting(tmp_path, _noting, probe=_DEEP)

    assert "EXIT 1" in out, out
    # One frame of the chain after another, each told where it is.
    assert out.count(": in level") > _LINES_KEPT, out
    (note,) = _noted_in(tmp_path)
    assert note[:3] == [_MUTANT, "call", "tests/test_probe.py::test_deeper"], note
    lines = (note[3] if len(note) > 3 else "").splitlines()
    assert len(lines) <= _LINES_KEPT + 1, note
    # The first lines are the test's own, and the last the failure's.
    assert lines[:2] == ["tests/test_probe.py:246: in test_deeper", "    level0()"], lines[:3]
    assert lines[-4:] == [
        "tests/test_probe.py:242: in level60",
        "    assert 0, 'at the bottom'",
        "E   AssertionError: at the bottom",
        "E   assert 0",
    ], lines[-4:]
    (between,) = [line for line in lines if " more lines " in line]
    cut = lines.index(between)
    # A frame is told in two lines, where it is and its line. What is left out is in the middle:
    # the calls after the first few and before the last few.
    assert lines[cut - 2].endswith(": in level8"), lines[cut - 3 :]
    assert lines[cut + 3].endswith(": in level53"), lines[cut : cut + 4]


def test_a_note_that_cannot_be_made_changes_nothing_of_the_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The note is the run's alone: were telling the failure to raise, the test would be told
    # of as failing in a way of its own, and a mutant killed by it left unsettled.
    monkeypatch.setenv(mutation_temps.FAILED_TESTS, str(tmp_path / "noted"))
    monkeypatch.setenv("MUTANT_UNDER_TEST", _MUTANT)

    def cannot(*_: object) -> str:
        raise RuntimeError("cannot tell it")

    monkeypatch.setattr(mutation_temps, "_printed", cannot)
    report = SimpleNamespace(failed=True, when="call", longreprtext="assert 0")
    item = cast(pytest.Item, SimpleNamespace(nodeid="tests/test_probe.py::test_fails"))
    call = cast(pytest.CallInfo[None], SimpleNamespace(excinfo=None))
    told = mutation_temps.pytest_runtest_makereport(item, call)
    assert next(told) is None

    with pytest.raises(StopIteration) as stopped:
        told.send(cast(pytest.TestReport, report))

    assert stopped.value.value is report
    assert not (tmp_path / "noted").exists()


@pytest.mark.parametrize(
    "given",
    [{"MUTANT_UNDER_TEST": _MUTANT}, {mutation_temps.FAILED_TESTS: "<noted>"}],
    ids=["no file named", "under no mutant"],
)
def test_nothing_is_noted_where_the_run_named_no_file_or_under_no_mutant(
    tmp_path: Path, given: dict[str, str]
) -> None:
    # The statistics and the run of the tests clean are sessions under no mutant, and a run by
    # hand names no file: neither is to leave a note anywhere.
    given = {
        name: value.replace("<noted>", str(tmp_path / "noted")) for name, value in given.items()
    }

    out = _a_session_noting(tmp_path, given)

    assert "EXIT 1" in out, out
    assert not (tmp_path / "noted").exists()


# --- A mutant on the allowlist is not run in the gate on a change ---

# The name by which the run tells a session that the gate on a change skips what the allowlist
# names.
_SKIP = "ASSAY_MUTATION_SKIP_ALLOWLISTED"
_ALLOWED = f"# equivalent\n\n{_MUTANT}@00000000: SQLite reads a keyword whatever its case\n"
_ANOTHER = "calc.calc.x_add__mutmut_2@00000000: equivalent\n"
_RUNS_A_FAILING_TEST = """def test_fails():
    assert 0
"""


def _a_session_under(tmp_path: Path, allowlist: str | None, *, gate: bool) -> str:
    """A session under ``_MUTANT``, with ``allowlist`` as the file of that name in the session's
    directory (``None``: no such file), told by the run that it is the gate on a change
    (``gate``) or told nothing of it; what the session printed."""
    if allowlist is not None:
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "mutmut-allowlist.txt").write_text(allowlist, encoding="utf-8")
    given = {mutation_temps.FAILED_TESTS: str(tmp_path / "noted"), "MUTANT_UNDER_TEST": _MUTANT}
    if gate:
        given[_SKIP] = "1"
    return _a_session_noting(tmp_path, given, probe=_RUNS_A_FAILING_TEST)


def test_in_the_gate_on_a_change_a_session_under_a_mutant_the_allowlist_names_ends_at_once(
    tmp_path: Path,
) -> None:
    # The gate on a change does not judge an entry: the nightly run does. A mutant the allowlist
    # names is not run there. Its session ends before a test is collected, and ends well, so
    # that mutmut counts the mutant as one that survived and the entry holds.
    out = _a_session_under(tmp_path, _ALLOWED, gate=True)

    assert "EXIT 0" in out, out
    assert f"mutation: {_MUTANT} is on the allowlist: not run in the gate on a change" in out, out
    assert "test_fails" not in out, out
    assert not (tmp_path / "noted").exists()


def test_in_the_nightly_run_a_session_under_a_mutant_the_allowlist_names_runs_the_tests(
    tmp_path: Path,
) -> None:
    # The nightly run judges the entries: there the mutant's tests are run.
    out = _a_session_under(tmp_path, _ALLOWED, gate=False)

    assert "EXIT 1" in out, out
    assert (tmp_path / "noted").exists()
    assert "is on the allowlist: not run" not in out, out


def test_in_the_nightly_run_a_session_runs_the_tests_whatever_it_was_started_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A nightly run's session is started inside a gate's own now and then, as the suite's
    # tests of the plugin are: the gate's run tells its sessions to skip, and that telling
    # is not the nightly run's.
    monkeypatch.setenv(_SKIP, "1")

    out = _a_session_under(tmp_path, _ALLOWED, gate=False)

    assert "EXIT 1" in out, out
    assert (tmp_path / "noted").exists()
    assert "is on the allowlist: not run" not in out, out


@pytest.mark.parametrize(
    "allowlist", [_ANOTHER, None], ids=["the allowlist names another mutant", "no allowlist"]
)
def test_in_the_gate_on_a_change_a_session_under_a_mutant_no_entry_allows_runs_the_tests(
    tmp_path: Path, allowlist: str | None
) -> None:
    # What survives there is what the gate is for.
    out = _a_session_under(tmp_path, allowlist, gate=True)

    assert "EXIT 1" in out, out
    assert (tmp_path / "noted").exists()


# --- What a session under a mutant may take in memory ---

# A block of what a test takes, and an allowance a session is held to in its place: four blocks.
_A_BLOCK = 16 << 20
_AN_ALLOWANCE = 64 << 20


def _taking(blocks: int) -> str:
    """A test that takes ``blocks`` blocks of memory and holds them to its end."""
    return f"""import pytest


def test_takes():
    held = []
    for _ in range({blocks}):
        held.append(bytearray({_A_BLOCK}))
"""


def test_under_a_mutant_a_session_takes_what_it_needs_within_the_allowance(tmp_path: Path) -> None:
    # The session is held to an allowance over what it has as it starts, and not to the
    # allowance alone: a test that takes less than the allowance passes.
    out = _a_session_noting(
        tmp_path,
        {"MUTANT_UNDER_TEST": _MUTANT},
        _taking(_AN_ALLOWANCE // _A_BLOCK - 1),
        allowance=_AN_ALLOWANCE,
    )

    assert "EXIT 0" in out, out


def test_under_a_mutant_a_session_past_the_allowance_fails_on_linux(tmp_path: Path) -> None:
    # mutmut limits a worker in time and not in memory, and a test that runs into a loop a
    # mutant made endless takes the machine's memory until the runner is shut down. On Linux,
    # where the kernel keeps the account, the session is held to an allowance over what it has
    # as it starts: a test past it fails, and the mutant is killed as by any failing test.
    # Where no such account is kept nothing is held, and the test passes.
    out = _a_session_noting(
        tmp_path,
        {"MUTANT_UNDER_TEST": _MUTANT},
        _taking(2 * _AN_ALLOWANCE // _A_BLOCK),
        allowance=_AN_ALLOWANCE,
    )

    if sys.platform.startswith("linux"):
        assert "EXIT 1" in out and "MemoryError" in out, out
    else:
        assert "EXIT 0" in out, out


# The names mutmut gives its sessions that run no mutant: the forced fail, the statistics, the
# listing of the tests and the generation of the mutants; and no name at all, for the clean
# tests. Each runs the original's code, and the statistics collect the whole suite, which on its
# own takes more than the allowance.
_MUTMUT_S_OWN = ["", "fail", "stats", "list_all_tests", "mutant_generation"]


@pytest.mark.parametrize(
    "under",
    [None, *_MUTMUT_S_OWN],
    ids=[
        "no mutant",
        "unnamed",
        "the forced fail",
        "the statistics",
        "the listing of the tests",
        "the generation of the mutants",
    ],
)
def test_a_session_that_runs_no_mutant_is_held_to_nothing(
    tmp_path: Path, under: str | None
) -> None:
    # The code is the original's there: no loop was made endless.
    given = {} if under is None else {"MUTANT_UNDER_TEST": under}

    out = _a_session_noting(
        tmp_path, given, _taking(2 * _AN_ALLOWANCE // _A_BLOCK), allowance=_AN_ALLOWANCE
    )

    assert "EXIT 0" in out, out
