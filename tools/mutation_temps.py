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
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

PREFIX = "pytest-mutmut-"
_GIVEN = "PYTEST_DEBUG_TEMPROOT"


def _where() -> Path:
    """Where a session makes its root: under the root pytest was given, or else under the
    machine's temporary directory, as pytest takes its own."""
    return Path(os.environ.get(_GIVEN) or tempfile.gettempdir())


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

