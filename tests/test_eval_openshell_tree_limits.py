"""The archive the OpenShell backend takes of a trial's work tree: how much of it the CLI is
let to capture and for how long, and what is said when the sandbox cannot hand the tree back or
hands back more than that — each said exactly."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_eval_openshell_backend import _Docker, _spec

from assay.eval.sandbox.base import SandboxError, SandboxLimits
from assay.eval.sandbox.openshell_backend import CliResult, OpenShellBackend
from assay.eval.sandbox.openshell_inside import HELPER_MARK
from assay.testing.fake_openshell import FakeOpenShell

_DELIVERED = "Error: exec output could not be delivered intact"
_LIMITS = SandboxLimits(cpus=1.0, memory_mb=512, pids=128, tmp_mb=64, max_tree_mb=7)
# For each bound of the tree in MiB, what the CLI is let to capture: four times the bound and
# 64 MiB more, for the headers of many small files.
_CAPTURES = {7: 96_468_992, 50: 276_824_064, 1: 71_303_168}
# How long the CLI is given: ten minutes of wait, and half a minute more for it to come back.
_SECONDS = 630.0


class _Asking(FakeOpenShell):
    """The CLI's double, keeping of each of the backend's own commands its name, the time it was
    given and the most it was let to answer. A ``tree`` command is answered with ``tree`` when
    one is given, and as the double answers otherwise."""

    def __init__(self, tree: CliResult | None = None, **what: Any) -> None:
        super().__init__(**what)
        self.tree_answer = tree
        self.asked: list[tuple[str, float, int]] = []

    def __call__(
        self, argv: Sequence[str], *, stdin: bytes | None, timeout: float, max_output_bytes: int
    ) -> CliResult:
        command = argv[argv.index("--") + 1 :] if "--" in argv else []
        if command[:2] == ["sh", "-c"] and command[2].startswith(HELPER_MARK):
            self.asked.append(
                (command[2].splitlines()[0][len(HELPER_MARK) :].strip(), timeout, max_output_bytes)
            )
        return super().__call__(
            argv, stdin=stdin, timeout=timeout, max_output_bytes=max_output_bytes
        )

    def _helper(self, sandbox: Any, script: str, args: list[str]) -> CliResult:
        what = script.splitlines()[0][len(HELPER_MARK) :].strip()
        if what == "tree" and self.tree_answer is not None:
            return self.tree_answer
        return super()._helper(sandbox, script, args)


def _taken(tmp_path: Path, cli: _Asking, bound: int = 7) -> None:
    backend = OpenShellBackend(cli=cli, docker=_Docker())
    limits = replace(_LIMITS, max_tree_mb=bound)
    backend.copy_out(backend.create(_spec(tmp_path / "w", limits=limits)), tmp_path / "out")


def _tree_ask(cli: _Asking) -> tuple[float, int]:
    ((_, seconds, capture),) = [one for one in cli.asked if one[0] == "tree"]
    return seconds, capture


@pytest.mark.parametrize(("bound", "capture"), sorted(_CAPTURES.items()))
def test_the_cli_is_let_to_capture_four_times_the_tree_s_bound_and_more(
    tmp_path: Path, bound: int, capture: int
) -> None:
    cli = _Asking()

    _taken(tmp_path, cli, bound)

    assert _tree_ask(cli) == (_SECONDS, capture)
    assert (tmp_path / "out").is_dir()


def test_a_sandbox_that_cannot_hand_the_tree_back_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    cli = _Asking(tree=CliResult(74, b"", _DELIVERED.encode(), False))

    with pytest.raises(SandboxError) as raised:
        _taken(tmp_path, cli)

    assert str(raised.value) == f"cannot take the trial's tree out of the sandbox: {_DELIVERED}"
    assert not (tmp_path / "out").exists()


def test_an_archive_cut_off_before_it_was_all_taken_is_refused_in_these_words(
    tmp_path: Path,
) -> None:
    # Not unpacked: half a tree would read as one where the rest had been deleted.
    cli = _Asking(tree=CliResult(0, b"half of an archive", b"", True))

    with pytest.raises(SandboxError) as raised:
        _taken(tmp_path, cli)

    assert str(raised.value) == (
        "the trial's tree came back as more than 96468992 bytes of archive: too much to take back"
    )
    assert not (tmp_path / "out").exists()


def test_an_answer_of_no_archive_that_says_why_is_the_sandbox_s_refusal(tmp_path: Path) -> None:
    # The CLI answers 124 for a wait that ran out; what it said is kept with the refusal.
    cli = _Asking(tree=CliResult(124, b"", b"timed out", False))

    with pytest.raises(SandboxError) as raised:
        _taken(tmp_path, cli)

    assert str(raised.value) == "cannot take the trial's tree out of the sandbox: timed out"
