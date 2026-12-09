"""Reading one ``diff --git`` header, in every spelling git writes it and some it does not.

Before an agent's patch is graded, a ``diff --git`` header names every file section of it,
and the grader reads that header to learn the paths the section touches. The header is plain
text, and git quotes a path the moment it holds a character a patch line cannot carry raw —
so one and the same name arrives plain, C-quoted, octal-escaped, holding spaces or `` b/``
of its own, renamed, or without the ``a/`` and ``b/`` prefixes at all. These tests pin what
the reader answers for each spelling, with the exact paths and the exact index it hands
back, so no change to the reading can pass silently.
"""

from __future__ import annotations

from assay.eval.grader import (
    _parse_diff_header,
    _plain_header_candidates,
    _strip_prefix,
    _unquote_git_path,
)


def test_a_quoted_path_is_read_from_its_quote_and_says_where_it_ended() -> None:
    # The reading starts at the first character when no start is given, and the index
    # returned is the one after the closing quote, so the caller can read the header's
    # second path there next.
    assert _unquote_git_path('"a/x.py"') == ("a/x.py", 8), '"a/x.py"'


def test_no_path_when_the_token_does_not_start_at_a_quote_or_runs_out_of_text() -> None:
    # An escaped quote does not close the token: text that runs out after one is no path,
    # from a start anywhere before the escape.
    assert _unquote_git_path('x"' + "\\" + '"', 1) is None, "an escaped quote, then no more"
    assert _unquote_git_path("a/x.py", 0) is None, "no quote at the start"
    assert _unquote_git_path('"x"', 3) is None, "a start at the very end"
    assert _unquote_git_path('"x"', 5) is None, "a start past the end"
    assert _unquote_git_path('"abc') is None, "no closing quote"
    assert _unquote_git_path('"') is None, "a lone quote"
    assert _unquote_git_path('"a\\') is None, "a trailing backslash"


def test_the_escapes_of_the_c_quoting_are_decoded() -> None:
    assert _unquote_git_path('"a\\tb\\nz"') == ("a\tb\nz", 9), "the tab and newline escapes"
    assert _unquote_git_path('"a\\"b"') == ('a"b', 6), "an escaped quote"
    # A start of the caller's choosing points at the opening quote, and the index after
    # the closing one is what comes back.
    assert _unquote_git_path('x"\\t"', 1) == ("\t", 5), 'x"\\t"'


def test_an_escape_the_quoting_does_not_know_is_taken_as_itself() -> None:
    assert _unquote_git_path('"a\\qz"') == ("aqz", 6), "\\q"


def test_octal_escapes_are_read_byte_by_byte() -> None:
    # One, two and three digits are all read, and a digit no octal escape can start with
    # is not read as one.
    assert _unquote_git_path('"a\\303\\251z"') == ("aéz", 12), "two three-digit bytes"
    assert _unquote_git_path('"a\\7x"') == ("a\x07x", 6), "one digit"
    assert _unquote_git_path('"a\\25z"') == ("a\x15z", 7), "two digits"
    assert _unquote_git_path('"a\\8q"') == ("a8q", 6), "\\8 is no octal escape"
    assert _unquote_git_path('"a\\38z"') == ("a\x038z", 7), "an 8 ends the escape"


def test_three_octal_digits_and_no_more_and_an_undecodable_byte_is_replaced() -> None:
    # A fourth digit in a row is no longer part of the escape; digits running to the end
    # of the line stay in the escape; and the bytes an escape made are decoded as text
    # with an unreadable byte replaced, never raised.
    assert _unquote_git_path('"\\1777z"') == ("\x7f7z", 8), "the fourth digit stays plain"
    assert _unquote_git_path('"\\17') is None, "digits to the end, no closing quote"
    assert _unquote_git_path('"a\\377z"') == ("a\ufffdz", 8), "an undecodable byte"


def test_a_plain_header_is_cut_at_its_single_separator() -> None:
    assert _parse_diff_header("diff --git a/old.txt b/new.txt") == (
        ("old.txt", "new.txt"),
        False,
    ), "a rename is read exactly"
    assert _parse_diff_header("diff --git a/app.py b/app.py") == (
        ("app.py", "app.py"),
        False,
    ), "the ordinary edit"


def test_a_path_holding_a_b_slash_is_cut_where_the_two_halves_agree() -> None:
    assert _parse_diff_header("diff --git a/src b/mod.py b/src b/mod.py") == (
        ("src b/mod.py", "src b/mod.py"),
        False,
    ), "an edit to src b/mod.py"


def test_a_header_that_could_be_cut_more_ways_than_one_is_ambiguous() -> None:
    assert _parse_diff_header("diff --git a/x b/y.py b/other.py") == (None, True), (
        "no cut gives the same path on both sides"
    )


def test_a_line_that_is_no_header_is_nothing_and_not_ambiguous() -> None:
    assert _parse_diff_header("--- a/app.py") == (None, False), "--- line"
    assert _parse_diff_header("diff --git x.py y.py") == (
        None,
        False,
    ), "no a/ and b/ prefixes"


def test_a_header_with_no_b_side_at_all_is_no_header() -> None:
    assert _parse_diff_header("diff --git a/x.py") == (None, False), "one path only"


def test_a_quoted_header_is_read_quote_to_quote() -> None:
    assert _parse_diff_header('diff --git "a/app.py" "b/tests/test_x.py"') == (
        ("app.py", "tests/test_x.py"),
        False,
    ), "both sides quoted"
    # An octal escape at the very end of a quoted path is read as its byte, and a byte
    # that cannot end a utf-8 character is replaced, not raised.
    assert _parse_diff_header('diff --git a/x.py "b/y\\303"') == (
        ("x.py", "y\ufffd"),
        False,
    ), "an octal escape at the very end"


def test_a_quoted_header_that_never_closes_its_quote_is_no_header() -> None:
    assert _parse_diff_header('diff --git "a/x.py b/x.py') == (
        None,
        False,
    ), "an unterminated quote"


def test_a_quoted_old_path_with_a_new_one_without_the_b_prefix_is_no_header() -> None:
    assert _parse_diff_header('diff --git "a/x.py" y.py') == (
        None,
        False,
    ), "an unquoted new path without b/"
    assert _parse_diff_header('diff --git "a/x.py" "c/y.py"') == (
        None,
        False,
    ), "a quoted new path with a c/ prefix"


def test_a_plain_old_path_with_a_quoted_new_one_without_the_b_prefix_is_no_header() -> None:
    assert _parse_diff_header('diff --git a/x.py "c/y.py"') == (
        None,
        False,
    ), "a quoted new path with a c/ prefix"


def test_an_old_path_without_the_a_prefix_is_no_header() -> None:
    assert _parse_diff_header('diff --git "x.py" b/y.py') == (
        None,
        False,
    ), "no a/ on the old path"


def test_text_after_a_quoted_new_path_leaves_no_header() -> None:
    assert _parse_diff_header('diff --git "a/x.py" "b/y.py" junk') == (
        None,
        False,
    ), "both sides quoted, then text"
    # A plain old path and a quoted new one whose quote closes before the line ends:
    # the quoted new path must take the whole rest of the line, so this is no header.
    assert _parse_diff_header('diff --git a/x.py "b/y.py" "z"') == (
        None,
        False,
    ), "a plain old path, a quoted new one, then quoted text"


def test_a_plain_old_path_with_a_quoted_new_one_is_cut_at_the_last_b_slash() -> None:
    # Of every ' "b/ the line holds, the last one is the separator: the new path ends at
    # its closing quote, so nothing after it can be mistaken for a second side.
    assert _parse_diff_header('diff --git a/old.txt "b/new "b/x.py"') == (
        ('old.txt "b/new', "x.py"),
        False,
    ), "the old path holds ' \"b/' itself"


def test_every_path_an_ambiguous_header_could_name_is_said() -> None:
    assert _plain_header_candidates("diff --git a/x b/y.py b/other.py") == (
        "x",
        "y.py b/other.py",
        "x b/y.py",
        "other.py",
    ), "both halves of every cut"


def test_the_cuts_walk_the_whole_header() -> None:
    assert _plain_header_candidates("diff --git a/x b/y b/z b/w") == (
        "x",
        "y b/z b/w",
        "x b/y",
        "z b/w",
        "x b/y b/z",
        "w",
    ), "both halves of each of three cuts"


def test_a_candidate_is_never_empty_and_never_said_twice() -> None:
    assert _plain_header_candidates("diff --git a/ b/x.py") == ("x.py",), "an empty old half"
    assert _plain_header_candidates("diff --git a/x b/x b/x") == ("x", "x b/x"), (
        "the same path once"
    )


def test_the_prefix_is_taken_off_what_starts_with_it_and_nothing_else() -> None:
    assert _strip_prefix("a/src/app.py", "a/") == "src/app.py", "stripped"
    assert _strip_prefix("app.py", "a/") is None, "no prefix"
