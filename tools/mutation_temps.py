"""The temporary files of the pytest sessions a mutation run makes, each under a root of its
own.

mutmut runs as many sessions at once as the machine has processors, and pytest has them all
keep their temporary files under one directory for the user. There each session, as it starts,
re-makes the link ``pytest-current``, and at its end takes the link away if what it points at
is gone. A session that looks at what the link points at in the moment another has taken the
link away and not made it again takes it away itself, and ends on ``FileNotFoundError`` before
it has said anything of its mutant; mutmut records that mutant as ``suspicious``, which is
neither killed nor survived.

The driver (``tools/mutation.py``) has this plugin loaded by name by every session it runs,
through ``pytest_add_cli_args`` in the configuration it writes. A session makes a root of its
own before anything is collected, under the one pytest was given (``PYTEST_DEBUG_TEMPROOT``)
or else under the machine's, and keeps it with the session: when the session ends the root is
taken away, and the process has its environment back for the session that follows it in the
same process. The root's name holds the number of the session's own process, which under
mutmut is a worker's, and not the fork server's that every worker is a child of.

A session that is killed before it ends leaves its root behind. ``clean_temp`` takes such roots
away: one whose process is no more, and one a day old or older, since a process number is
used again in time.

A session under a mutant is held to a memory allowance. mutmut limits a worker in the
processor's time and in the clock's, and not in memory: a test that runs into a loop a mutant
made endless takes the machine's memory until the runner is shut down, and with it the part of
the run. On Linux, where the kernel keeps the account that a limit on data is made on, the
session is held as it starts to ``MEMORY_ALLOWANCE`` bytes more than it has then: a test past
it fails on ``MemoryError``, and the mutant is killed as by any failing test. mutmut's own
sessions, which run no mutant, are held to nothing. Elsewhere nothing is held.

The plugin also notes, for the run alone, each test that fails under a mutant: mutmut keeps of
a kill that it was one and not which test failed, and the run asks for a mutant an entry allows
again before it refuses the entry on a kill. The run names the file to note in through
``FAILED_TESTS`` in the environment, in a directory of its own (``notes_of``) that is named as
a session's root, so that the sweep of a later run takes it away if the run is killed. With the
test goes what it printed when it failed, by its first lines and its last where it is long: a
test's name says nothing of why it failed.

Last, in the gate on a change a mutant the allowlist names is not run: that gate is not the one
to judge an entry (the nightly run is). The run tells its sessions so through
``SKIP_ALLOWLISTED`` in the environment; a session under a mutant the allowlist names says so,
ends before a test is collected, and ends well, so that mutmut counts the mutant as one that
survived.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest

PREFIX = "pytest-mutmut-"
_GIVEN = "PYTEST_DEBUG_TEMPROOT"
# The variable by which the run tells its sessions the file to note in what fails under a
# mutant, and the one mutmut names the mutant under by.
FAILED_TESTS = "ASSAY_MUTATION_FAILED_TESTS"
_UNDER = "MUTANT_UNDER_TEST"
# The variable by which the run tells its sessions that no mutant the allowlist names is to be
# run: the gate on a change judges no entry, and the nightly run does.
SKIP_ALLOWLISTED = "ASSAY_MUTATION_SKIP_ALLOWLISTED"
# The allowlist, as mutmut copies it next to the code it mutates: where its sessions run.
_ALLOWLIST = "mutmut-allowlist.txt"
# The names mutmut gives the sessions of its that run no mutant: the forced fail, the
# statistics, the listing of the tests and the generation of the mutants; and no name at all,
# for the clean tests. None is held to the allowance: each runs the original's code, and the
# statistics take more than it on their own.
_MUTMUT_S_OWN = frozenset({"", "fail", "stats", "list_all_tests", "mutant_generation"})
# How much more memory than it has as it starts a session under a mutant may take. mutmut gives
# a worker none in memory to be killed for; a test that takes more than this fails instead.
MEMORY_ALLOWANCE = 2 * 1024**3
# How many lines of what a failing test printed are noted for the run: about forty.
TRACEBACK_LINES = 40
# The packages whose frames say nothing of the test or of the code under it: pytest's own
# running of the test, the hook machinery it is built on, and mutmut's trampoline, through
# which every function it mutates is called.
_MACHINERY = ("_pytest", "pluggy", "mutmut")
# A frame's first line as pytest tells a failure in the short style: the file, the line and
# the function, from the margin.
_FRAME = re.compile(r"\S.*:\d+: in .+")
_A_DAY = 24 * 60 * 60
# A root's name: the prefix, the number of the session's process, a dash, and what mkdtemp
# added to make the name its own.
_ROOT = re.compile(rf"{re.escape(PREFIX)}(\d+)-")


def _where() -> Path:
    """Where a session makes its root: under the root pytest was given, or else under the
    machine's temporary directory, as pytest takes its own."""
    return Path(os.environ.get(_GIVEN) or tempfile.gettempdir())


def notes_of(process: int) -> Path:
    """The directory the run of the process ``process`` keeps what its sessions note for it:
    named as a session's temporary root of that process, so that it is taken away by the rule
    that takes such a root away when its process is no more."""
    return _where() / f"{PREFIX}{process}-notes"


@dataclass(frozen=True)
class _OwnTemps:
    """A session's own temporary root, and the root pytest was given before it."""

    root: Path
    given: str | None

    def take_away(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        if self.given is None:
            os.environ.pop(_GIVEN, None)
        else:
            os.environ[_GIVEN] = self.given


# Where a session keeps the root it made, for it alone to take away when it ends.
_own_temps: pytest.StashKey[_OwnTemps] = pytest.StashKey()


def _allowed() -> frozenset[str]:
    """The mutants the allowlist names, as the directory of the session holds it. None where
    there is no such file or it cannot be read: then no mutant is left out."""
    try:
        held = Path(_ALLOWLIST).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(
        line.partition("@")[0]
        for line in held.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def _held_to_an_allowance(allowance: int) -> None:
    """Hold this process to ``allowance`` bytes of memory more than it has now. Where the
    kernel keeps no such account, or the limit cannot be set, nothing changes. The account is
    the kernel's own for the limit (``VmData``), in bytes, and the limit is not put past the one
    the process may not pass however it asks."""
    if not sys.platform.startswith("linux"):
        return
    import resource

    try:
        with open("/proc/self/status", encoding="ascii") as status:
            taken = next(
                int(line.split()[1]) * 1024 for line in status if line.startswith("VmData:")
            )
        _, most = resource.getrlimit(resource.RLIMIT_DATA)
        held_to = taken + allowance
        if most != resource.RLIM_INFINITY:
            held_to = min(held_to, most)
        resource.setrlimit(resource.RLIMIT_DATA, (held_to, most))
    except (OSError, StopIteration, ValueError):
        return


def pytest_configure(config: pytest.Config) -> None:
    under = os.environ.get(_UNDER, "")
    if under and os.environ.get(SKIP_ALLOWLISTED) and under in _allowed():
        # Said here: an exit says nothing of itself.
        print(f"mutation: {under} is on the allowlist: not run in the gate on a change", flush=True)
        pytest.exit(returncode=0)
    if under not in _MUTMUT_S_OWN:
        _held_to_an_allowance(MEMORY_ALLOWANCE)
    given = os.environ.get(_GIVEN)
    root = Path(tempfile.mkdtemp(prefix=f"{PREFIX}{os.getpid()}-", dir=given or None))
    config.stash[_own_temps] = _OwnTemps(root, given)
    os.environ[_GIVEN] = str(root)


# Last of the session's ends, after pytest has finished with its temporary directories.
@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    own = session.config.stash.get(_own_temps, None)
    if own is not None:
        own.take_away()
        del session.config.stash[_own_temps]


def _printed(call: pytest.CallInfo[None], report: pytest.TestReport) -> str:
    """What a failing test printed, as pytest tells a failure in the short style: a frame in a
    line and its line in its file, and then what the exception says. Not as the session itself
    printed it: mutmut has a session print every frame in the machine's own style, pytest's and
    mutmut's among them, and the test's failure comes in the middle. Where there is no exception
    to tell, what the report has.

    Told from the failure itself and from the files as they lie, and not by pytest: pytest
    reads a frame's line by parsing the whole of the file the frame lies in, and under mutmut
    that file holds every mutant of each of its functions. One note then costs more than the
    session that failed, and under a memory allowance it is not made at all."""
    if call.excinfo is None:
        return report.longreprtext
    return _told_by(call.excinfo.value, call.excinfo.exconly(tryshort=True))


def _told_by(outermost: BaseException, said: str) -> str:
    """What a failure says of itself in the short style: each exception it was raised while
    handling or from, the first raised first, each by its frames and then by ``said`` of the
    last and by its type and message for the others; and between two of them, how the next was
    raised after the one before it."""
    # Each exception by the places of its frames: the file, the line and the name.
    walked = [
        (
            failure,
            how,
            [
                (frame.f_code.co_filename, number, frame.f_code.co_name)
                for frame, number in traceback.walk_tb(failure.__traceback__)
            ],
        )
        for failure, how in _chain(outermost)
    ]
    asked: dict[str, set[int]] = {}
    for _, _, places in walked:
        for where, number, _ in places:
            asked.setdefault(where, set()).add(number)
    lines = _lines_at(asked)
    told: list[str] = []
    for failure, how, places in walked:
        for where, number, name in places:
            told.append(f"{_shown(where)}:{number}: in {name}")
            line = lines.get((where, number), "").strip()
            if line:
                told.append(f"    {line}")
        words = (
            said
            if failure is outermost
            else "".join(traceback.format_exception_only(type(failure), failure))
        )
        told += [f"E   {word}" for word in words.splitlines()]
        if how:
            told += ["", how, ""]
    return "\n".join(told)


def _chain(outermost: BaseException) -> list[tuple[BaseException, str]]:
    """``outermost`` and, before it, the exception it was raised from or that was being handled
    when it was raised, and so on: the first raised first, each with how the next after it was
    raised. An exception is told once."""
    later: list[tuple[BaseException, str]] = []
    seen: set[int] = set()
    failure: BaseException | None = outermost
    while failure is not None and id(failure) not in seen:
        seen.add(id(failure))
        if failure.__cause__ is not None:
            before: BaseException | None = failure.__cause__
            how = "The above exception was the direct cause of the following exception:"
        elif failure.__context__ is not None and not failure.__suppress_context__:
            before = failure.__context__
            how = "During handling of the above exception, another exception occurred:"
        else:
            before, how = None, ""
        later.append((failure, how))
        failure = before
    # Each one's ``how`` is how it was raised after the one before it. Told the first raised
    # first, that is said after that one, as how the next after it was raised.
    first_raised = later[::-1]
    return [
        (failure, first_raised[at + 1][1] if at + 1 < len(first_raised) else "")
        for at, (failure, _) in enumerate(first_raised)
    ]


def _shown(where: str) -> str:
    """A frame's file as pytest names it in the short style: from where the session stands when
    that is the shorter way to say it, and by its whole path otherwise."""
    try:
        from_here = os.path.relpath(where)
    except ValueError:
        return where
    return from_here if len(from_here) < len(where) else where


def _lines_at(asked: dict[str, set[int]]) -> dict[tuple[str, int], str]:
    """The line each file holds at each number asked of it. A line deep in a file is reached by
    reading all that lies before it, and under mutmut a file is megabytes: so a file is read
    once for all that is asked of it, from its beginning to its last line asked. What is not
    there to be read is left out."""
    lines: dict[tuple[str, int], str] = {}
    for where, numbers in asked.items():
        last = max(numbers)
        try:
            with open(where, encoding="utf-8", errors="replace") as source:
                for at, line in enumerate(source, start=1):
                    if at in numbers:
                        lines[(where, at)] = line
                    if at >= last:
                        break
        except OSError:
            continue
    return lines


def _trimmed(printed: str) -> str:
    """What a failing test printed, to what tells of the failure. The frames of pytest, of
    pluggy and of mutmut are left out. What is left is kept whole up to ``TRACEBACK_LINES``
    lines, and past that by its first lines and its last, with a line between saying how many
    are left out."""
    told: list[str] = []
    machinery = False
    for line in printed.splitlines():
        if _FRAME.fullmatch(line):
            machinery = any(f"/site-packages/{package}/" in line for package in _MACHINERY)
        if machinery and (line[:1].isspace() or _FRAME.fullmatch(line)):
            continue
        told.append(line)
    if len(told) <= TRACEBACK_LINES:
        return "\n".join(told)
    kept = TRACEBACK_LINES // 2
    between = f"… {len(told) - 2 * kept} more lines …"
    return "\n".join([*told[:kept], between, *told[-kept:]])


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport | None, pytest.TestReport | None]:
    """A test that fails under a mutant is noted for the run as its report is made: the
    mutant, when in the test it failed, the test, and what it printed. A note that cannot be
    made changes nothing of the test."""
    report = yield
    where = os.environ.get(FAILED_TESTS)
    if report is not None and report.failed and where and _UNDER in os.environ:
        try:
            printed = _printed(call, report)
            note = (
                json.dumps([os.environ[_UNDER], report.when, item.nodeid, _trimmed(printed)]) + "\n"
            ).encode()
            with open(where, "ab") as noted:
                noted.write(note)
        except Exception:
            pass
    return report


def _is_no_more(number: int) -> bool:
    """Whether no process has the number any more. One of another user's is taken for one that
    is alive: the question is refused, and a day settles it."""
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def clean_temp(where: Path | None = None, *, now: float | None = None) -> int:
    """Take away the temporary roots sessions left behind, and say how many went. They are
    looked for directly under ``where``, which is where a session makes its root unless it is
    given another. A root goes whose process is no more, and one that is a day old or older.
    Only a directory a session named is touched, whatever else lies there and however old.
    A ``where`` that cannot be looked into is refused as the disk refuses it."""
    where = _where() if where is None else where
    today = time.time() if now is None else now
    removed = 0
    with os.scandir(where) as entries:
        for entry in entries:
            found = _ROOT.match(entry.name)
            if found is None or not entry.is_dir(follow_symlinks=False):
                continue
            age = today - entry.stat(follow_symlinks=False).st_mtime
            if _is_no_more(int(found[1])) or age >= _A_DAY:
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += not os.path.exists(entry.path)
    return removed
