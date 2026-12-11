"""A rewriter command: what it is given, what it writes, and when it is refused (COLLECTOR
section 7).

Every rewriter here is the interpreter running a few lines, so each call is a real process:
one that keeps what it was given, one that prints nothing, one that fails, one that runs
past its time box.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from assay.catalog.records import StatementRewriter
from assay.collect.statement import _KILL_WAIT, RewriteFailed, _kill, _run, rewrite_statement

REWRITE = "The limiter rejects a burst over its limit."
TITLE = "Add a limiter"
BODY = "It caps a burst."
TEST = "+def test_over_the_limit(): ...\n"


def lines(*code: str) -> str:
    return "\n".join(code) + "\n"


# Answers ``--version`` with two lines, keeps what it was given in the file named after
# it, prints progress of its own on stderr, and prints the statement.
KEEPING = lines(
    "import sys",
    'if "--version" in sys.argv:',
    '    print("fake-rewriter 2.1.0")',
    '    print("built for the tests")',
    "    sys.exit(0)",
    'with open(sys.argv[1], "w") as kept:',
    "    kept.write(sys.stdin.read())",
    'sys.stderr.write("progress: half way\\n")',
    f"print({REWRITE!r})",
)
SILENT = lines("pass")
BLANK = lines('print("  \\n\\n")')
FAILING = lines("import sys", 'sys.stderr.write("no model answered\\n")', "sys.exit(3)")
NOT_UTF8 = lines("import sys", 'sys.stdout.buffer.write(b"\\xff\\xfe")')
SLEEPING = lines("import time", "time.sleep(60)")
# Starts a child of its own and sleeps: what it started must not outlive its time box.
SPAWNING = lines(
    "import subprocess, sys, time",
    'child = subprocess.Popen(["sleep", "60"])',
    'with open(sys.argv[1], "w") as kept:',
    "    kept.write(str(child.pid))",
    "time.sleep(60)",
)
# Notes every call's arguments in the file named after it, and prints nothing.
NOTED = lines(
    "import sys",
    'with open(sys.argv[1], "a") as noted:',
    '    noted.write(" ".join(sys.argv[2:]) + "\\n")',
)
NOTING = NOTED + f"print({REWRITE!r})\n"
HANGING_ON_VERSION = lines(
    "import sys, time",
    'if "--version" in sys.argv:',
    "    time.sleep(60)",
    f"print({REWRITE!r})",
)
READING_VERSION = lines(
    "import sys",
    'if "--version" in sys.argv:',
    "    print(repr(sys.stdin.read()))",
    "    sys.exit(0)",
    f"print({REWRITE!r})",
)
VERSION_SILENT = lines(
    "import sys", 'if "--version" in sys.argv:', "    sys.exit(0)", f"print({REWRITE!r})"
)
VERSION_FAILING = lines(
    "import sys", 'if "--version" in sys.argv:', "    sys.exit(3)", f"print({REWRITE!r})"
)
VERSION_NOT_UTF8 = lines(
    "import sys",
    'if "--version" in sys.argv:',
    '    sys.stdout.buffer.write(b"\\xff\\xfe")',
    "    sys.exit(0)",
    f"print({REWRITE!r})",
)
FROM_ENVIRONMENT = lines(
    "import os", 'print("the rewriter was given " + os.environ["REWRITER_TOKEN"])'
)


def rewriter(tmp_path: Path, script: str) -> tuple[list[str], Path]:
    """The command that runs ``script``, and the file it keeps its notes in."""
    path = tmp_path / "rewriter.py"
    path.write_text(script, encoding="utf-8")
    kept = tmp_path / "kept.txt"
    return [sys.executable, str(path), str(kept)], kept


def kept_text(kept: Path) -> str:
    """What the rewriter kept, once it has run."""
    assert kept.exists(), "the rewriter was not run"
    return kept.read_text(encoding="utf-8")


def rewrite(command: list[str], **overrides: object) -> tuple[str, StatementRewriter]:
    given: dict[str, object] = {
        "title": TITLE,
        "body": BODY,
        "test_patch": TEST,
        "language": "go",
    }
    return rewrite_statement(command, **{**given, **overrides})  # type: ignore[arg-type]


# --- what the rewriter is given and what becomes of what it writes ---------------------------


def test_the_rewriter_s_output_is_the_statement_and_it_is_named_with_its_version(
    tmp_path: Path,
) -> None:
    command, _ = rewriter(tmp_path, KEEPING)

    assert rewrite(command) == (
        REWRITE,
        StatementRewriter(" ".join(command), "fake-rewriter 2.1.0"),
    )


def test_the_rewriter_is_given_the_title_the_body_the_test_patch_and_the_language(
    tmp_path: Path,
) -> None:
    command, kept = rewriter(tmp_path, KEEPING)
    title = "Ajouter un limiteur – café"

    rewrite(command, title=title)

    assert json.loads(kept_text(kept)) == {
        "pr_title": title,
        "pr_body": BODY,
        "test_patch": TEST,
        "language": "go",
    }


def test_a_source_that_names_no_language_gives_none(tmp_path: Path) -> None:
    command, kept = rewriter(tmp_path, KEEPING)

    rewrite(command, language=None)

    assert json.loads(kept_text(kept))["language"] is None


def test_what_the_rewriter_prints_of_its_own_is_no_part_of_the_statement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command, _ = rewriter(tmp_path, KEEPING)

    text, _ = rewrite(command)

    assert text == REWRITE
    assert capsys.readouterr() == ("", "")


def test_the_rewriter_runs_in_the_caller_s_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, _ = rewriter(tmp_path, FROM_ENVIRONMENT)
    monkeypatch.setenv("REWRITER_TOKEN", "from-the-caller")

    assert rewrite(command)[0] == "the rewriter was given from-the-caller"


# --- no statement came ------------------------------------------------------------------------


@pytest.mark.parametrize("script", [SILENT, BLANK, FAILING, NOT_UTF8], ids=list("sbfn"))
def test_a_rewriter_that_fails_or_wrote_nothing_wrote_no_statement(
    tmp_path: Path, script: str
) -> None:
    command, _ = rewriter(tmp_path, script)

    with pytest.raises(RewriteFailed):
        rewrite(command)


def test_a_command_that_cannot_start_wrote_no_statement(tmp_path: Path) -> None:
    with pytest.raises(RewriteFailed):
        rewrite([str(tmp_path / "no-such-rewriter")])


def test_a_rewriter_past_its_time_box_wrote_no_statement(tmp_path: Path) -> None:
    command, _ = rewriter(tmp_path, SLEEPING)
    started = time.monotonic()

    with pytest.raises(RewriteFailed):
        rewrite(command, timeout=timedelta(seconds=0.5))

    assert time.monotonic() - started < 20


def test_a_rewriter_past_its_time_box_takes_what_it_started_with_it(tmp_path: Path) -> None:
    command, kept = rewriter(tmp_path, SPAWNING)

    with pytest.raises(RewriteFailed):
        rewrite(command, timeout=timedelta(seconds=0.5))

    pid = int(kept_text(kept))
    for _ in range(100):  # the child is reaped a moment after its parent is gone
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail(f"the rewriter's child {pid} outlived its time box")


# --- the rewriter's version -------------------------------------------------------------------


def test_the_version_is_the_first_line_the_rewriter_answers_version_with(
    tmp_path: Path,
) -> None:
    command, _ = rewriter(tmp_path, KEEPING)

    assert rewrite(command)[1].version == "fake-rewriter 2.1.0"


def test_the_version_is_asked_for_only_after_a_statement_came(tmp_path: Path) -> None:
    command, kept = rewriter(tmp_path, NOTING)

    rewrite(command)
    assert kept_text(kept) == "\n--version\n"  # the statement, then the version

    kept.unlink()
    command, _ = rewriter(tmp_path, NOTED)
    with pytest.raises(RewriteFailed):
        rewrite(command)
    assert kept_text(kept) == "\n"  # one call: no version was asked for


@pytest.mark.parametrize(
    ("script", "answer"), [(VERSION_SILENT, "nothing"), (VERSION_FAILING, "a failure")]
)
def test_a_rewriter_that_answers_version_with_nothing_or_a_failure_is_of_an_unknown_version(
    tmp_path: Path, script: str, answer: str
) -> None:
    command, _ = rewriter(tmp_path, script)

    assert rewrite(command) == (REWRITE, StatementRewriter(" ".join(command), "unknown")), answer


def test_a_version_that_prints_nothing_that_is_text_is_of_an_unknown_version(
    tmp_path: Path,
) -> None:
    command, _ = rewriter(tmp_path, VERSION_NOT_UTF8)

    assert rewrite(command)[1].version == "unknown"


def test_a_rewriter_that_hangs_on_its_version_is_kept_at_an_unknown_version(
    tmp_path: Path,
) -> None:
    command, _ = rewriter(tmp_path, HANGING_ON_VERSION)

    assert rewrite(command, timeout=timedelta(seconds=0.5)) == (
        REWRITE,
        StatementRewriter(" ".join(command), "unknown"),
    )


def test_the_version_is_asked_for_with_nothing_to_read(tmp_path: Path) -> None:
    command, _ = rewriter(tmp_path, READING_VERSION)

    assert rewrite(command)[1].version == "''"


# --- the collector's own process handling -----------------------------------------------------


def test_what_the_rewriter_prints_on_standard_error_stays_out_of_the_caller_s(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    command, _ = rewriter(tmp_path, KEEPING)

    subprocess.run(  # the rewriter on its own: its progress line does reach a stderr
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False
    )
    assert "progress: half way" in capfd.readouterr().err

    capfd.readouterr()  # empty the capture: what follows is the call under test
    rewrite(command)

    assert "progress: half way" not in capfd.readouterr().err


class InterruptedWait:
    """A process stand-in whose wait is interrupted, as one hit by Ctrl-C."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.pid = 42424
        self.waits: list[float | None] = []

    def communicate(
        self, given: bytes | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        self.waits.append(timeout)
        if len(self.waits) == 1:
            raise KeyboardInterrupt
        return "", ""

    def __enter__(self) -> InterruptedWait:
        return self

    def __exit__(self, *exception: object) -> None:
        pass


def test_an_interrupt_while_waiting_kills_the_rewriter_s_session_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[tuple[int, signal.Signals]] = []

    def quiet_killpg(pid: int, sig: signal.Signals) -> None:
        killed.append((pid, sig))

    waiting = InterruptedWait()
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: waiting)
    monkeypatch.setattr(os, "killpg", quiet_killpg)

    with pytest.raises(KeyboardInterrupt):
        _run(["fake-rewriter"], b"given", timedelta(seconds=5))

    assert killed == [(waiting.pid, signal.SIGKILL)]


def test_the_kill_of_a_session_that_is_gone_and_a_wait_past_its_box_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(pid: int, sig: signal.Signals) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", missing)

    class SlowToReap:
        pid = 42424

        def communicate(
            self, given: bytes | None = None, timeout: float | None = None
        ) -> tuple[str, str]:
            raise subprocess.TimeoutExpired("fake-rewriter", timeout or 0.0)

    # a stand-in: a pid and a communicate are all the kill reads
    _kill(cast("subprocess.Popen[bytes]", SlowToReap()))  # nothing the kill raises may escape


def test_the_kill_waits_a_bounded_time_for_what_the_process_printed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float | None] = []

    def quiet_killpg(pid: int, sig: signal.Signals) -> None:
        pass

    monkeypatch.setattr(os, "killpg", quiet_killpg)

    class Reaped:
        pid = 42424

        def communicate(
            self, given: bytes | None = None, timeout: float | None = None
        ) -> tuple[str, str]:
            waits.append(timeout)
            return "", ""

    _kill(cast("subprocess.Popen[bytes]", Reaped()))

    assert waits == [_KILL_WAIT.total_seconds()]
