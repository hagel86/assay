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

The plugin also notes, for the run alone, each test that fails under a mutant: mutmut keeps of
a kill that it was one and not which test failed, and the run asks for a mutant an entry allows
again before it refuses the entry on a kill. The run names the file to note in through
``FAILED_TESTS`` in the environment, in a directory of its own (``notes_of``) that is named as
a session's root, so that the sweep of a later run takes it away if the run is killed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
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


def pytest_configure(config: pytest.Config) -> None:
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


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport | None, pytest.TestReport | None]:
    """A test that fails under a mutant is noted for the run as its report is made: the
    mutant, when in the test it failed, and the test. A note that cannot be written changes
    nothing of the test."""
    report = yield
    where = os.environ.get(FAILED_TESTS)
    if report is not None and report.failed and where and _UNDER in os.environ:
        note = (json.dumps([os.environ[_UNDER], report.when, item.nodeid]) + "\n").encode()
        try:
            with open(where, "ab") as noted:
                noted.write(note)
        except OSError:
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
