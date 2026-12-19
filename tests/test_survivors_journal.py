"""Pins for the run journal (COLLECTOR 2, 10): the behaviours the mutation gate named
in ``src/assay/collect/journal.py`` that no existing test told apart.

Every test drives the journal's public functions the way ``assay collect status`` and
``assay collect resume`` do — a written journal read back, funnel events in, the
report out — and its docstring names the mutants it kills. No test reaches the
network or a docker daemon.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from assay.collect.journal import (
    JournalError,
    RunJournal,
    counts_line,
    find_journal,
    funnel,
    page_cursor,
    read_events,
)

# --- the file a run wrote, and how the latest one is found ---------------------------------------


def test_the_latest_run_is_chosen_by_its_recorded_start(tmp_path: Path) -> None:
    """A journal whose first line records no readable start falls back to the file's
    mtime as an aware UTC instant — the fallback enters the same latest-run search as
    a journal that records its start, and never crashes it.
    Kills assay.collect.journal.x__started_at__mutmut_12, _13, _14 and _15."""
    state = tmp_path / "catalog" / "state"
    state.mkdir(parents=True)
    (state / "assay-pinned.jsonl").write_text('{"ts": "2020-01-01T00:00:00+00:00"}\n', "utf-8")
    (state / "assay-mtime.jsonl").write_text("not json\n", "utf-8")

    latest = find_journal(tmp_path / "catalog", None)

    assert latest.name == "assay-mtime.jsonl"  # the mtime (today) beats the 2020 start


def test_an_unreadable_journal_is_refused_with_a_named_error(tmp_path: Path) -> None:
    """A journal that cannot be read is refused with the file named, not a bare
    error.
    Kills assay.collect.journal.x_read_events__mutmut_2."""
    with pytest.raises(JournalError) as refused:
        read_events(tmp_path / "absent.jsonl")

    assert "absent.jsonl" in str(refused.value)
    assert "cannot be read" in str(refused.value)


def test_a_line_that_is_not_json_is_refused_named_by_its_number(tmp_path: Path) -> None:
    """A line json cannot read stops the read with the line's one-based number named.
    Kills assay.collect.journal.x_read_events__mutmut_10, _11 and _14."""
    path = tmp_path / "assay-bad.jsonl"
    path.write_bytes(b'{"kind": "a"}\nnot json\n')

    with pytest.raises(JournalError) as refused:
        read_events(path)

    assert "line 2" in str(refused.value)
    assert "not readable JSON" in str(refused.value)


def test_a_line_that_is_not_an_object_is_refused_named_by_its_number(tmp_path: Path) -> None:
    """A line that parses but is not a JSON object is refused the same way.
    Kills assay.collect.journal.x_read_events__mutmut_16."""
    path = tmp_path / "assay-list.jsonl"
    path.write_bytes(b'{"kind": "a"}\n[1, 2]\n')

    with pytest.raises(JournalError) as refused:
        read_events(path)

    assert "line 2" in str(refused.value)
    assert "not an object" in str(refused.value)


# --- the writer: what one appended line looks like -----------------------------------------------


def test_lines_are_written_with_sorted_keys(tmp_path: Path) -> None:
    """A written line carries its event's keys in sorted order, whatever order the
    caller built the dict in.
    Kills assay.collect.journal.xǁRunJournalǁappend__mutmut_19, _21 and _26."""
    journal = RunJournal(tmp_path / "catalog", "assay-sort")
    journal.append({"kind": "candidate_started", "zebra": 1, "apple": 2})
    journal.close()

    first = journal.path.read_text(encoding="utf-8").splitlines()[0]
    assert first == '{"apple": 2, "kind": "candidate_started", "zebra": 1}'


def test_a_closed_journal_is_reopened_by_the_next_append(tmp_path: Path) -> None:
    """After close(), the next append opens the journal again and both lines stand.
    Kills assay.collect.journal.xǁRunJournalǁclose__mutmut_2."""
    journal = RunJournal(tmp_path / "catalog", "assay-close")
    journal.append({"kind": "one", "n": 1})
    journal.close()
    journal.append({"kind": "two", "n": 2})
    journal.close()

    assert [str(event["kind"]) for event in read_events(journal.path)] == ["one", "two"]


def test_an_aborted_source_records_an_aware_timestamp(tmp_path: Path) -> None:
    """A source that died mid-run is journaled under the ``ts`` key with an aware
    instant — the field status reads back as the run's end.
    Kills assay.collect.journal.xǁRunJournalǁsource_aborted__mutmut_6, _7 and _8."""
    journal = RunJournal(tmp_path / "catalog", "assay-abort")
    journal.source_aborted("a", "GitError")
    journal.close()

    event = read_events(journal.path)[0]
    assert (str(event["kind"]), event["source"], event["class"]) == (
        "source_aborted",
        "a",
        "GitError",
    )
    ts = datetime.fromisoformat(str(event["ts"]))
    assert ts.tzinfo is not None


def test_image_events_carry_their_source_digest_and_lock(tmp_path: Path) -> None:
    """Each image event names the source and the digest — and the overlay's lock
    digest — it happened to.
    Kills assay.collect.journal.xǁRunJournalǁimage_reused__mutmut_2, _3, _5, _6;
    xǁRunJournalǁimage_built__mutmut_2, _3, _5, _6;
    xǁRunJournalǁimage_overlaid__mutmut_2, _3, _4, _6, _7, _8; and
    xǁRunJournalǁimage_rebuilt__mutmut_2, _3, _5, _6."""
    journal = RunJournal(tmp_path / "catalog", "assay-images")
    journal.image_reused("a", "sha256:reused")
    journal.image_built("a", "sha256:built")
    journal.image_overlaid("a", "sha256:overlaid", "poetry.lock")
    journal.image_rebuilt("a", "sha256:rebuilt")
    journal.close()

    by_kind = {str(event["kind"]): event for event in read_events(journal.path)}
    reused, built = by_kind["image_reused"], by_kind["image_built"]
    overlaid, rebuilt = by_kind["image_overlaid"], by_kind["image_rebuilt"]
    assert (reused["source"], reused["digest"]) == ("a", "sha256:reused")
    assert (built["source"], built["digest"]) == ("a", "sha256:built")
    assert (overlaid["source"], overlaid["digest"], overlaid["lock"]) == (
        "a",
        "sha256:overlaid",
        "poetry.lock",
    )
    assert (rebuilt["source"], rebuilt["digest"]) == ("a", "sha256:rebuilt")


def test_a_page_without_a_cursor_journals_null(tmp_path: Path) -> None:
    """A finished page journaled with no cursor carries JSON null, and a cursor whose
    merged-at is null keeps that null in the written pair.
    Kills assay.collect.journal.xǁRunJournalǁpage__mutmut_1 and _5."""
    journal = RunJournal(tmp_path / "catalog", "assay-page")
    journal.page("a", 0, 2, None)
    journal.page("a", 1, 3, (None, 7))
    journal.close()

    events = read_events(journal.path)
    assert [event["cursor"] for event in events] == [None, [None, 7]]


def test_the_escaped_form_of_a_secret_is_scrubbed_off_the_encoded_line(tmp_path: Path) -> None:
    """The writer scrubs the encoded line for the secrets' JSON-escaped forms too, so
    a secret only its escaped form could match never reaches the file: a plain
    secret mangles no look-alike text, a detail that merely spells a secret's escape
    round-trips, and a secret whose escape forms inside a doubled backslash is
    scrubbed where it stands.
    Kills assay.collect.journal.xǁRunJournalǁ__init____mutmut_11, _12, _13 and _14."""
    journal = RunJournal(
        tmp_path / "catalog", "assay-escaped", secrets=("unit-secret-value-42", "x\n", "\nx")
    )
    journal.append({"kind": "candidate_started", "detail": "pull value"})
    journal.append({"kind": "candidate_finished", "detail": "x\\n"})
    journal.append({"kind": "page", "detail": "a\\nxb"})
    journal.close()

    lines = journal.path.read_text(encoding="utf-8").splitlines()
    assert '"detail": "pull value"' in lines[0]
    assert '"detail": "x\\\\n"' in lines[1]
    assert '"a\\***b"' in lines[2]


# --- the writer repairs the tail a crash left ----------------------------------------------------


def test_a_torn_tail_without_a_newline_is_truncated_away(tmp_path: Path) -> None:
    """A crash left a partial line with no newline at all: the first append truncates
    it away, and the fresh line is all the file holds.
    Kills assay.collect.journal.xǁRunJournalǁ_drop_torn_tail__mutmut_12, _22, _36 and _46."""
    journal = RunJournal(tmp_path / "catalog", "assay-torn")
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.path.write_bytes(b'{"kind": "run_start", "n": 1')

    journal.append({"kind": "fresh", "n": 1})
    journal.close()

    assert [str(event["kind"]) for event in read_events(journal.path)] == ["fresh"]


def test_the_truncation_keeps_everything_before_the_last_newline(tmp_path: Path) -> None:
    """A file whose only newline is its first byte and whose torn tail spans the
    reader's whole window keeps that newline: the writer truncates after the last
    newline, never the complete lines before it. (65537 bytes lands the backward
    scan on the exact boundary the window arithmetic moves.)
    Kills assay.collect.journal.xǁRunJournalǁ_drop_torn_tail__mutmut_13."""
    journal = RunJournal(tmp_path / "catalog", "assay-prefix")
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.path.write_bytes(b"\n" + b"x" * 65536)

    journal.append({"kind": "fresh", "n": 1})
    journal.close()

    assert journal.path.read_bytes().startswith(b"\n")


def test_a_torn_tail_never_takes_its_line_with_it(tmp_path: Path) -> None:
    """The line a crash cut after — the file's first byte is that line's newline —
    stands when the writer drops the torn tail.
    Kills assay.collect.journal.xǁRunJournalǁ_drop_torn_tail__mutmut_30 and _31."""
    journal = RunJournal(tmp_path / "catalog", "assay-line")
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.path.write_bytes(b"\n" + b"x" * 10)

    journal.append({"kind": "fresh", "n": 1})
    journal.close()

    assert journal.path.read_bytes().startswith(b"\n")


# --- the reader of a page's cursor ---------------------------------------------------------------


def test_a_page_cursor_that_is_not_a_text_pair_names_no_cursor() -> None:
    """A finished page whose cursor is not a non-empty list led by a timestamp —
    null, an empty list, a list of numbers — leaves resume without a cursor instead
    of raising through the guard or the parse.
    Kills assay.collect.journal.x_page_cursor__mutmut_18 and _19."""
    events: list[dict[str, object]] = [
        {"kind": "page", "source": "none", "cursor": None},
        {"kind": "page", "source": "empty", "cursor": []},
        {"kind": "page", "source": "nums", "cursor": [123, 5]},
    ]

    assert page_cursor(events, "none") is None
    assert page_cursor(events, "empty") is None
    assert page_cursor(events, "nums") is None


# --- the funnel a status report reads ------------------------------------------------------------


def test_a_resumed_line_opens_the_run_like_a_run_start() -> None:
    """A resumed line records the run's start instant and config digest and opens a
    bucket per source it names.
    Kills assay.collect.journal.x_funnel__mutmut_13 and _14."""
    report = funnel(
        [
            {
                "kind": "resumed",
                "ts": "2026-12-01T10:00:00+00:00",
                "run_id": "assay-x",
                "config_hash": "sha256:aa",
                "sources": ["a"],
            }
        ],
        run_id="assay-x",
        live_holder=None,
    )

    assert report["started_at"] == "2026-12-01T10:00:00+00:00"
    assert report["config_hash"] == "sha256:aa"
    sources = report["sources"]
    assert isinstance(sources, dict)
    assert set(sources) == {"a"}


def test_a_page_without_a_source_counts_under_the_empty_name() -> None:
    """A page line that names no source counts under the empty name — a missing or
    non-text source never becomes a None or a sentinel key.
    Kills assay.collect.journal.x__text_of__mutmut_4 and _5."""
    report = funnel([{"kind": "page", "page": 0, "pulls": 1}], run_id="assay-x", live_holder=None)

    sources = report["sources"]
    assert isinstance(sources, dict)
    assert set(sources) == {""}


def test_a_non_integer_pull_counts_as_zero() -> None:
    """A page whose pull count is a bool or no number at all counts as nothing — the
    funnel never adds junk into a counter.
    Kills assay.collect.journal.x__int_of__mutmut_2, _3 and _5."""
    report = funnel(
        [
            {"kind": "page", "source": "a", "pulls": True},
            {"kind": "page", "source": "b", "pulls": "junk"},
        ],
        run_id="assay-x",
        live_holder=None,
    )

    sources = report["sources"]
    assert isinstance(sources, dict)
    entry_a, entry_b = sources["a"], sources["b"]
    assert isinstance(entry_a, dict)
    assert isinstance(entry_b, dict)
    assert (entry_a["listed"], entry_b["listed"]) == (0, 0)


def test_the_funnel_sums_repeated_pages_and_outcomes_for_one_source() -> None:
    """Two pages and two candidates of each outcome for one source add up — a second
    page or decision never overwrites the first.
    Kills assay.collect.journal.x_funnel__mutmut_41, _121, _127, _133 and _139."""
    events: list[dict[str, object]] = [
        {"kind": "page", "source": "a", "page": 0, "pulls": 2},
        {"kind": "page", "source": "a", "page": 1, "pulls": 3},
    ]
    for outcome in ("review", "rejected", "duplicate"):
        for _ in range(2):
            events.append({"kind": "candidate_started", "source": "a", "task_id": "t"})
            events.append(
                {
                    "kind": "candidate_finished",
                    "source": "a",
                    "task_id": "t",
                    "outcome": outcome,
                    "code": None,
                    "stage": None,
                }
            )
    events.append({"kind": "source_aborted", "source": "a", "class": "E"})
    events.append({"kind": "source_aborted", "source": "a", "class": "E"})

    report = funnel(events, run_id="assay-x", live_holder=None)
    sources = report["sources"]
    assert isinstance(sources, dict)
    entry = sources["a"]
    assert isinstance(entry, dict)
    assert (entry["listed"], entry["review"], entry["rejected"], entry["duplicate"]) == (5, 2, 2, 2)
    assert entry["aborted"] == 2


def test_the_funnel_total_absorbs_every_source_s_counts() -> None:
    """The total sums each counter over the sources — two sources with review and
    abort counts land in the total as their sum, not the last source's.
    Kills assay.collect.journal.xǁ_Countsǁabsorb__mutmut_14 and _20."""
    events: list[dict[str, object]] = []
    for source, count in (("a", 2), ("b", 1)):
        for _ in range(count):
            events.append({"kind": "candidate_finished", "source": source, "outcome": "review"})
            events.append({"kind": "source_aborted", "source": source, "class": "E"})

    report = funnel(events, run_id="assay-x", live_holder=None)
    total = report["total"]
    assert isinstance(total, dict)
    assert (total["review"], total["aborted"]) == (3, 3)


# --- the funnel entry as a human line ------------------------------------------------------------


def test_a_counts_line_renders_every_counter_and_joins_two_reasons() -> None:
    """One funnel entry as a human line: every counter read from its own key, skip
    reasons sorted and joined with commas, aborts last.
    Kills assay.collect.journal.x_counts_line__mutmut_26, _27, _28, _29, _34, _35,
    _36, _37 and _44."""
    line = counts_line(
        {
            "listed": 4,
            "candidates": 3,
            "skipped": {"zr": 1, "ar": 2},
            "admitted": 1,
            "review": 3,
            "rejected": 5,
            "duplicate": 2,
            "aborted": 6,
        }
    )

    assert line == (
        "listed 4, candidates 3, admitted 1, review 3, rejected 5, duplicate 2,"
        " skipped 3 (ar 2, zr 1), aborted 6"
    )


def test_a_counts_line_of_a_value_that_is_not_a_dict_counts_nothing() -> None:
    """A funnel entry that is not a dict renders as all zeros instead of raising.
    Kills assay.collect.journal.x_counts_line__mutmut_3."""
    assert counts_line(None) == (
        "listed 0, candidates 0, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 0, aborted 0"
    )


def test_a_counts_line_without_a_skipped_map_names_no_reasons() -> None:
    """An entry with no ``skipped`` mapping renders with skipped 0 and no reason
    list.
    Kills assay.collect.journal.x_counts_line__mutmut_10."""
    assert counts_line({"listed": 2}) == (
        "listed 2, candidates 0, admitted 0, review 0, rejected 0, duplicate 0,"
        " skipped 0, aborted 0"
    )
