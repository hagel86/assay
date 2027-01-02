"""The Dockerfile recipe reader: splitting instructions, line mapping, exec form, and COPY sources.

Each test exercises the observable outputs of ``_instructions``, ``_Instruction.line_at``,
``_exec_form``, ``_copy_sources``, ``_args_offset``, and ``lint_dockerfile`` over
multi-line continuations, comments, CRLF endings, UTF-8 BOMs, JSON exec arrays, and
``COPY``/``ADD`` source lists.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, SupportsIndex

from assay.collect.environment import (
    _args_offset,
    _copy_sources,
    _exec_form,
    _Instruction,
    _instructions,
    lint_dockerfile,
)

PIN = "sha256:" + "ca11" * 16


class _CountedLines:
    """The lines a recipe's text splits into, counting how often the reader indexes
    them, and refusing past a budget."""

    def __init__(self, lines: list[str], budget: int) -> None:
        self.lines = lines
        self.reads = 0
        self.budget = budget

    def __len__(self) -> int:
        return len(self.lines)

    def __getitem__(self, index: int) -> str:
        self.reads += 1
        if self.reads > self.budget:
            raise AssertionError(
                f"the reader indexed its lines {self.reads} times, past {self.budget}"
            )
        return self.lines[index]


class _CountingText(str):
    """A recipe text whose ``split`` answers the counted lines."""

    counted: _CountedLines

    def split(self, sep: str | None = None, maxsplit: SupportsIndex = -1) -> Any:
        return self.counted


def test_the_reader_touches_each_line_a_bounded_number_of_times() -> None:
    """The line index moves forward only: a comment or blank line first, one second,
    two instructions after, and a continuation, each read a bounded number of times,
    the instructions coming back as they do from the plain text. Kills
    ``assay.collect.environment.x__instructions__mutmut_13``, ``_14``, ``_54`` and
    ``_55``: an index that resets or walks back never comes past the line it reads,
    and the only death such a mutant had was a hang."""
    lines = ["# a comment", "", "FROM python", "RUN echo a\\", "    b", "RUN echo ok"]
    text = _CountingText("\n".join(lines))
    text.counted = _CountedLines(lines, budget=6 * len(lines) + 10)

    parsed = _instructions(text)

    assert [(inst.word, inst.args, inst.first_line, inst.piece_lines) for inst in parsed] == [
        ("from", "python", 3, (3,)),
        ("run", "echo a\nb", 4, (4, 5)),
        ("run", "echo ok", 6, (6,)),
    ], parsed
    assert text.counted.reads <= text.counted.budget


# --- _instructions: splitting a recipe into instructions --------------------------


def test_the_reader_skips_comments_and_blank_lines_without_dropping_following_instructions() -> (
    None
):
    text = "# syntax=docker/dockerfile:1\n\n# a comment\nFROM scratch\n\nRUN echo ok\n"
    parsed = _instructions(text)
    assert [(inst.word, inst.args, inst.first_line, inst.piece_lines) for inst in parsed] == [
        ("from", "scratch", 4, (4,)),
        ("run", "echo ok", 6, (6,)),
    ], parsed


def test_the_reader_joins_continuation_lines_and_keeps_each_piece_line() -> None:
    # Trailing spaces after a lone backslash still continue; a double backslash does not.
    text = "RUN echo a\\   \n    b\\\n    c\nRUN echo literal\\\\\nRUN echo next\n"
    parsed = _instructions(text)
    assert len(parsed) == 3, parsed
    assert parsed[0] == _Instruction(
        word="run",
        args="echo a\nb\nc",
        first_line=1,
        piece_lines=(1, 2, 3),
    ), parsed[0]
    assert parsed[1] == _Instruction(
        word="run",
        args="echo literal\\\\",
        first_line=4,
        piece_lines=(4,),
    ), parsed[1]
    assert parsed[2] == _Instruction(
        word="run",
        args="echo next",
        first_line=5,
        piece_lines=(5,),
    ), parsed[2]


def test_the_reader_handles_a_trailing_continuation_at_end_of_file() -> None:
    parsed = _instructions("RUN echo a \\")
    assert parsed == [_Instruction(word="run", args="echo a ", first_line=1, piece_lines=(1,))], (
        parsed
    )


def test_the_reader_handles_crlf_and_bom_with_exact_finding_lines() -> None:
    text = f"\ufeff# header\r\nFROM python@{PIN}\r\nRUN pip install \\\r\n    requests\r\n"
    found = lint_dockerfile(text)
    assert [(f.rule, f.line) for f in found] == [("unpinned_pip", 4)], found


def test_the_reader_ends_on_a_recipe_of_comments_blanks_and_continuations(
    tmp_path: Path,
) -> None:
    """The line index walks forward only: a comment or blank line between instructions
    and a continuation each leave it past the line it read. Kills
    ``assay.collect.environment.x__instructions__mutmut_14``, ``_54`` and ``_55`` —
    an index that steps back never comes back, so the parse runs in a subprocess of
    its own under a small box: the probe hanging ends this test at once instead of
    hanging the session a mutation run gives it."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from assay.collect.environment import _instructions\n"
        "text = '# one\\n\\nFROM scratch\\nRUN echo a\\\\\\n    b\\nRUN echo ok\\n'\n"
        "print(len(_instructions(text)))\n",
        encoding="utf-8",
    )
    try:
        result = subprocess.run(
            [sys.executable, str(probe)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise AssertionError("the reader did not end on the recipe") from error
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.strip() == "3", result.stdout


# --- _Instruction.line_at: mapping an args offset back to a physical line ---------


def test_line_at_maps_every_piece_boundary_and_past_the_end() -> None:
    inst = _Instruction(
        word="run",
        args="pip install\n--no-cache-dir\nrequests",
        first_line=2,
        piece_lines=(2, 5, 9),
    )
    # Piece 0: "pip install" (len 11, offsets 0..11) -> line 2
    assert inst.line_at(0) == 2
    assert inst.line_at(1) == 2
    assert inst.line_at(11) == 2
    # Piece 1: "--no-cache-dir" (len 14, offsets 12..26) -> line 5
    assert inst.line_at(12) == 5
    assert inst.line_at(26) == 5
    # Piece 2: "requests" (len 8, offsets 27..35) -> line 9
    assert inst.line_at(27) == 9
    assert inst.line_at(35) == 9
    # Past the end falls back to the last piece line.
    assert inst.line_at(999) == 9


def test_line_at_tolerates_mismatched_piece_lines_and_falls_back_to_last() -> None:
    # Fewer piece_lines than args lines: zip(..., strict=False) must not raise.
    short = _Instruction(word="run", args="a\nb\nc", first_line=3, piece_lines=(3, 7))
    assert short.line_at(0) == 3
    assert short.line_at(2) == 7
    assert short.line_at(99) == 7


# --- _exec_form: rewriting JSON-array RUN arguments -------------------------------


def test_exec_form_rejects_non_string_json_arrays() -> None:
    inst = _Instruction(word="run", args="[1, 2]", first_line=1, piece_lines=(1,))
    assert _exec_form(inst) is None


def test_exec_form_tracks_cursor_across_repeated_and_multiline_elements() -> None:
    args = '["pip",\n"install",\n"pip"]'
    inst = _Instruction(word="run", args=args, first_line=2, piece_lines=(2, 3, 4))
    rewritten = _exec_form(inst)
    assert rewritten is not None
    assert rewritten.args == "pip\ninstall\npip"
    assert rewritten.piece_lines == (2, 3, 4), rewritten


def test_exec_form_starts_searching_at_offset_zero_and_advances_cursor() -> None:
    # An element equal to "[" matches at index 0 first, then advances cursor so later
    # occurrences on subsequent lines map to those later lines.
    args = '[\n"["]'
    inst = _Instruction(word="run", args=args, first_line=1, piece_lines=(1, 2))
    rewritten = _exec_form(inst)
    assert rewritten is not None
    assert rewritten.piece_lines == (1,), rewritten

    args_multi = '["[",\n"[",\n"["]'
    inst_multi = _Instruction(word="run", args=args_multi, first_line=1, piece_lines=(1, 2, 3))
    rewritten_multi = _exec_form(inst_multi)
    assert rewritten_multi is not None
    assert rewritten_multi.piece_lines == (1, 1, 2), rewritten_multi


def test_exec_form_assigns_escaped_elements_to_the_preceding_or_first_line() -> None:
    # Escaped first element: falls back to instruction.first_line.
    first_escaped = _Instruction(word="run", args=r'["\u0061"]', first_line=7, piece_lines=(7,))
    rewritten_first = _exec_form(first_escaped)
    assert rewritten_first is not None
    assert rewritten_first.args == "a"
    assert rewritten_first.piece_lines == (7,), rewritten_first

    # Escaped element after three elements on different lines: inherits the last seen line.
    later_escaped = _Instruction(
        word="run",
        args='["a",\n"b",\n"c",\n"\\u0064"]',
        first_line=1,
        piece_lines=(1, 4, 7, 10),
    )
    rewritten_later = _exec_form(later_escaped)
    assert rewritten_later is not None
    assert rewritten_later.args == "a\nb\nc\nd"
    assert rewritten_later.piece_lines == (1, 4, 7, 7), rewritten_later


def test_exec_form_updates_piece_lines_for_single_line_arrays() -> None:
    inst = _Instruction(word="run", args='["a", "b"]', first_line=3, piece_lines=(3,))
    rewritten = _exec_form(inst)
    assert rewritten is not None
    assert rewritten.piece_lines == (3, 3), rewritten


# --- _copy_sources: reading COPY / ADD source lists -------------------------------


def test_copy_sources_skips_flags_and_handles_empty_or_flag_only_args() -> None:
    assert _copy_sources("") == []
    assert _copy_sources("--chown=1000:1000") == []
    assert _copy_sources("--chown=1000:1000 --link src /dst") == [(25, "src")]
    assert _copy_sources("a b /dst") == [(0, "a"), (2, "b")]
    assert _copy_sources("src /dst") == [(0, "src")]
    assert _copy_sources("only") == [(0, "only")]


def test_copy_sources_parses_json_arrays_with_flags_and_repeated_names() -> None:
    # Single-element JSON array is kept as a source.
    assert _copy_sources('["only"]') == [(2, "only")]
    # Two-element and three-element JSON arrays drop only the destination.
    assert _copy_sources('["a", "/dst"]') == [(2, "a")]
    assert _copy_sources('["a", "b", "/dst"]') == [(2, "a"), (7, "b")]
    # Flags before the JSON array do not shift the decode or steal the offset of a matching name.
    assert _copy_sources('--from=src ["src", "/app/src"]') == [(13, "src")]
    # Non-string and empty-string items in the JSON array are ignored.
    assert _copy_sources('[1, "", "src", "/dst"]') == [(9, "src")]


# --- _args_offset: locating a token inside args -----------------------------------


def test_args_offset_returns_first_occurrence_or_zero_when_absent() -> None:
    assert _args_offset("foo bar foo", "foo") == 0
    assert _args_offset("foo bar", "bar") == 4
    assert _args_offset("foo bar", "missing") == 0
