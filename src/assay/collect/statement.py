"""A statement the pull's own text stands for: its rewrite and its leaks (COLLECTOR section 7).

With ``issue_tracker.allow_pull_statement`` a pull with no ticket keeps its own title and
body as the statement, and a pull request describes the change it makes — often the fix
itself. The pipeline then reads the statement for the fix (:func:`find_leaks`), after a
rewriter the source names has rewritten it (:func:`rewrite_statement`).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from assay.catalog.records import IDENTIFIER, StatementLeak, StatementRewriter

# How long a rewriter may take with one statement, and with the version it is asked for.
REWRITE_TIMEOUT = timedelta(minutes=5)
_KILL_WAIT = timedelta(seconds=5)
# A line the gold patch adds is a leak from this many characters on, its spaces collapsed;
# an identifier is one from this many characters on; a leak is shown by at most this many.
_MIN_LINE = 20
_MIN_IDENTIFIER = 3
_DETAIL_LENGTH = 120

# A fence: at most three spaces, then three or more backticks or tildes, then the rest.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HUNK = re.compile(r"^\s*@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
# What of a line is no code: a string in any of the usual quotes, or a comment in one of
# the usual three ways. One left open runs to the end, of its line for a string of one
# quote or of backticks and of the whole text for the others, so that each is read once,
# from its opening to its end, however long the text is.
_NOT_CODE = re.compile(
    r'"""[\s\S]*?(?:"""|\Z)|\'\'\'[\s\S]*?(?:\'\'\'|\Z)'
    r'|"(?:\\[\s\S]|[^"\\\n])*(?:"|\n|\Z)'
    r"|'(?:\\[\s\S]|[^'\\\n])*(?:'|\n|\Z)"
    r"|`[^`\n]*(?:`|\n|\Z)"
    r"|/\*[\s\S]*?(?:\*/|\Z)|//[^\n]*|#[^\n]*"
)


class RewriteFailed(Exception):
    """The rewriter wrote no statement: it could not start, failed, ran past its time box, or
    printed nothing that is text."""


@dataclass(frozen=True)
class PullStatement:
    """What became of a statement the pull's own text stands for.

    ``text`` is what a solver reads: the rewrite when a rewriter made one, the pull's own
    text otherwise. ``rewriter`` is that rewriter and the version it reports, None when none
    ran. ``leaks`` is where ``text`` shows the fix, sorted. ``gold_paths`` and
    ``fix_identifiers`` are what only the collector could find of the fix, for reading an
    edited statement again: the paths only the gold patch changes, and the identifiers it adds
    that neither the test patch nor the base tree holds, sorted.
    """

    text: str
    rewriter: StatementRewriter | None
    leaks: tuple[StatementLeak, ...]
    gold_paths: tuple[str, ...] = ()
    fix_identifiers: tuple[str, ...] = ()


def rewrite_statement(
    command: Sequence[str],
    *,
    title: str,
    body: str,
    test_patch: str,
    language: str | None,
    timeout: timedelta = REWRITE_TIMEOUT,
) -> tuple[str, StatementRewriter]:
    """Have ``command`` rewrite a pull's title and body: the rewrite, and the rewriter.

    The command is given one JSON object on its input — ``pr_title``, ``pr_body``,
    ``test_patch`` and ``language``, and nothing else: the gold patch never reaches it —
    and what it prints, stripped, is the rewrite. The rewriter is the command as the config
    wrote it and the first line it prints for ``--version``, "unknown" when it answers with
    no line or a failure. Raises :class:`RewriteFailed` when the command cannot start,
    exits non-zero, runs past ``timeout``, or prints nothing that is text.
    """
    given = json.dumps(
        {"pr_title": title, "pr_body": body, "test_patch": test_patch, "language": language}
    ).encode("utf-8")
    code, out = _run(command, given, timeout)
    try:
        text = out.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise RewriteFailed from None
    if code != 0 or not text:
        raise RewriteFailed
    rewriter = " ".join(command)
    try:
        code, out = _run([*command, "--version"], b"", timeout)
    except RewriteFailed:
        # a rewriter that wrote a statement is kept, whatever it answers for its version
        return text, StatementRewriter(rewriter, "unknown")
    return text, StatementRewriter(rewriter, _version(code, out))


def _version(code: int, out: bytes) -> str:
    """The first line of what a rewriter printed for ``--version``, "unknown" when it
    exited non-zero, printed no line, or printed none that is text."""
    if code != 0:
        return "unknown"
    try:
        lines = out.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return "unknown"
    return next((line.strip() for line in lines if line.strip()), "unknown")


def _run(command: Sequence[str], given: bytes, timeout: timedelta) -> tuple[int, bytes]:
    """Run ``command`` on ``given`` and return its exit code and what it printed.

    The command leads a session of its own, so one that runs past ``timeout`` is killed
    together with everything it started, and the wait after that kill is bounded.
    """
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        raise RewriteFailed from None
    with process:
        # Inside the block: leaving it waits for the command, so the kill has to come first.
        try:
            out, _ = process.communicate(given, timeout=timeout.total_seconds())
        except subprocess.TimeoutExpired:
            _kill(process)
            raise RewriteFailed from None
        except BaseException:
            _kill(process)
            raise
    return process.returncode, out


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Kill the command's session and wait a bounded time for what it printed to end."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.communicate(timeout=_KILL_WAIT.total_seconds())


@dataclass(frozen=True)
class FixFacts:
    """What a statement is read against, beside its own text: the two patches, the paths only
    the gold patch changes, and the identifiers the gold patch adds that neither the test patch
    nor the base tree holds.

    The last two are the collector's alone to find, since it holds the pull's files and the
    base tree; a record keeps them, so a statement edited at review is read again without it.
    """

    gold_patch: str
    test_patch: str
    gold_paths: tuple[str, ...]
    new_identifiers: tuple[str, ...]


def fix_facts(
    gold_patch: str, test_patch: str, gold_paths: Sequence[str], base_tree: Path
) -> FixFacts:
    """The fix's facts: the patches and the paths as given, and the identifiers the gold patch
    adds — on a line it adds and on none it removes, strings and comments aside — that the test
    patch and no file of ``base_tree`` hold, sorted."""
    added = _lines(gold_patch, "+")
    new = _identifiers(added) - _identifiers(_lines(gold_patch, "- "))
    new -= set(IDENTIFIER.findall(test_patch))
    new = _named_in_tree(base_tree, {name for name in new if len(name) >= _MIN_IDENTIFIER})
    return FixFacts(gold_patch, test_patch, tuple(gold_paths), tuple(sorted(new)))


def find_leaks(statement: str, facts: FixFacts) -> tuple[StatementLeak, ...]:
    """Where ``statement`` shows the fix: every place, sorted by kind and by what is shown.

    Four rules, over the statement a solver reads. A fenced code block (``code_block``),
    shown by its first line, or a diff hunk's header line outside one (``diff_hunk``). A
    line the gold patch adds, of twenty characters or more once its spaces are collapsed,
    that the statement holds with its own spaces collapsed (``gold_line``). An identifier
    the gold patch adds that neither the test patch nor the base tree holds, which the
    statement holds as a whole word (``new_identifier``). A path only the gold patch
    changes that the statement holds (``gold_path``).
    """
    found: list[tuple[str, str]] = [("code_block", shown) for shown in _code_blocks(statement)]
    found += [("diff_hunk", line.strip()) for line in statement.split("\n") if _HUNK.match(line)]
    added = _lines(facts.gold_patch, "+")
    flat = _normalize(statement)
    found += [
        ("gold_line", text)
        for text in map(_normalize, added)
        if len(text) >= _MIN_LINE and text in flat
    ]
    words = set(IDENTIFIER.findall(statement))
    found += [("new_identifier", name) for name in facts.new_identifiers if name in words]
    found += [("gold_path", path) for path in facts.gold_paths if path in statement]
    return tuple(sorted({StatementLeak(kind, _short(text)) for kind, text in found}))


def _code_blocks(statement: str) -> list[str]:
    """Each fenced code block, shown by its first line that is not blank. An empty block is
    shown by its opening line, and one left open runs to the end of the statement."""
    blocks: list[str] = []
    opener = ""
    shown = False  # whether the open block's line has been met
    for line in statement.split("\n"):
        fence = _FENCE.match(line)
        if not opener:
            if fence is not None:
                opener, shown = fence.group(1), False
                blocks.append(line.strip())
            continue
        if fence is not None and _closes(fence, opener):
            opener = ""
        elif not shown and line.strip():
            shown = True
            blocks[-1] = line.strip()
    return blocks


def _closes(fence: re.Match[str], opener: str) -> bool:
    """Whether a fence line closes the block ``opener`` opened: the same character, at
    least as long, and nothing after it but space."""
    mark = fence.group(1)
    return mark[0] == opener[0] and len(mark) >= len(opener) and not fence.group(2).strip()


def _lines(patch: str, marks: str) -> list[str]:
    """The text of the lines of ``patch`` that begin with one of ``marks``, the ``+++`` and
    ``---`` file headers aside."""
    return [
        line[1:]
        for line in patch.split("\n")
        if line.startswith(tuple(marks)) and not line.startswith(("+++ ", "--- "))
    ]


def _normalize(text: str) -> str:
    """``text`` with every run of whitespace as one space, and none at either end."""
    return " ".join(text.split())


def _short(text: str) -> str:
    """``text`` cut to the length a leak is shown by."""
    return text if len(text) <= _DETAIL_LENGTH else text[: _DETAIL_LENGTH - 1] + "…"


def _identifiers(lines: Sequence[str]) -> set[str]:
    """The identifiers of ``lines``: what is left once strings and comments are taken out."""
    return set(IDENTIFIER.findall(_NOT_CODE.sub(" ", "\n".join(lines))))


def _named_in_tree(tree: Path, names: set[str]) -> set[str]:
    """``names`` that no file of ``tree`` holds. A file is read as text whatever it holds;
    a symbolic link is not followed, and nothing but a regular file is read."""
    for root, _directories, files in os.walk(tree):
        for name in files:
            path = Path(root, name)
            if path.is_symlink() or not path.is_file():
                continue
            names -= set(IDENTIFIER.findall(path.read_bytes().decode("utf-8", "replace")))
            if not names:
                return names
    return names
