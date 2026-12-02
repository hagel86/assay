"""Trackers (COLLECTOR 4): the linking rules, the hints boundary, the ``github_issues``
adapter and the wiring that asks a tracker at the gate and resolves its ticket."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from assay.trackers.base import Candidate, TicketComment
from assay.trackers.linking import (
    CLOSING_KEYWORDS,
    CLOSING_SOURCE,
    REGEX_SOURCE,
    LinkAmbiguous,
    hints_before,
    link,
    link_keys,
)

REPO = "acme/payments-core"


def cand(
    title: str = "",
    body: str = "",
    messages: tuple[str, ...] = (),
    repo: str = REPO,
) -> Candidate:
    """A candidate with no commit time: the linking rules need none."""
    return Candidate(
        repo=repo,
        pull_number=1,
        title=title,
        body=body,
        commit_messages=messages,
    )


def keys_of(
    candidate: Candidate,
    *,
    project_keys: tuple[str, ...] = (),
    link_patterns: tuple[str, ...] = (),
) -> tuple[str, ...]:
    return link_keys(candidate, project_keys=project_keys, link_patterns=link_patterns)


# --- step 1: closing references --------------------------------------------------


@pytest.mark.parametrize("keyword", CLOSING_KEYWORDS)
def test_every_closing_keyword_links_the_number_it_names(keyword: str) -> None:
    assert keys_of(cand(body=f"{keyword} #12")) == ("12",)


@pytest.mark.parametrize("reference", ["CLOSES #12", "FiXes #12", "rESOLVED #12"])
def test_a_closing_reference_is_matched_regardless_of_case(reference: str) -> None:
    assert keys_of(cand(body=f"{reference}")) == ("12",)


def test_a_number_without_a_closing_keyword_is_no_link() -> None:
    assert keys_of(cand(body="see #12, issue #12, re #12")) == ()
    assert keys_of(cand(body="prefixfixes #12 and affixes #12")) == ()


def test_the_title_and_the_commit_messages_are_scanned_after_the_body() -> None:
    assert keys_of(cand(title="fixes #1")) == ("1",)
    assert keys_of(cand(messages=("fixes #2",))) == ("2",)
    assert keys_of(cand(body="fixes #3", messages=("fixes #4",))) == ("3",)


def test_the_first_closing_reference_wins() -> None:
    # G17: TrackerInfo.ticket_id stays singular, so several closing references pick
    # the first deterministically instead of guessing or aggregating.
    assert keys_of(cand(body="closes #4, fixes #3")) == ("4",)
    assert keys_of(cand(title="fixes #9", body="closes #4")) == ("9",)
    assert keys_of(cand(messages=("closes #8", "fixes #7"))) == ("8",)


def test_a_cross_repository_reference_is_ignored() -> None:
    assert keys_of(cand(body="closes other/project#5")) == ()
    assert keys_of(cand(body="other/project#5")) == ()


def test_a_cross_repository_reference_to_this_repository_links() -> None:
    assert keys_of(cand(body="acme/payments-core#5")) == ("5",)
    assert keys_of(cand(body="ACME/Payments-Core#5")) == ("5",)


def test_a_keyword_reference_wins_over_a_later_cross_repository_one() -> None:
    assert keys_of(cand(body="closes #1, then other/project#2")) == ("1",)


# --- html comments are stripped before any reference is read ---------------------


def test_a_reference_inside_an_html_comment_is_ignored() -> None:
    assert keys_of(cand(body="<!-- closes #8 -->\nfixes #12")) == ("12",)
    assert keys_of(cand(body="<!-- closes #8 -->")) == ()
    assert keys_of(cand(body="closes #12 <!-- (was #8) -->")) == ("12",)


def test_an_unclosed_comment_hides_everything_after_it() -> None:
    assert keys_of(cand(body="<!-- closes #8")) == ()
    assert keys_of(cand(body="closes #1 <!-- closes #2")) == ("1",)


# --- step 2: the configured regexes ----------------------------------------------


def test_a_key_from_the_configured_pattern_links_when_nothing_closes() -> None:
    found = link(cand(title="Refund lag", body="See PAY-7"), link_patterns=(r"\b(PAY-\d+)\b",))

    assert found.keys == ("PAY-7",)
    assert found.source == REGEX_SOURCE


def test_the_regex_step_scans_the_body_and_the_commit_messages() -> None:
    assert keys_of(cand(body="PAY-7"), link_patterns=(r"\b(PAY-\d+)\b",)) == ("PAY-7",)
    assert keys_of(cand(messages=("PAY-8 done",)), link_patterns=(r"\b(PAY-\d+)\b",)) == ("PAY-8",)


def test_a_pattern_without_a_capture_group_yields_the_whole_match() -> None:
    assert keys_of(cand(body="PROJ-7"), link_patterns=(r"\bPROJ-\d+\b",)) == ("PROJ-7",)


def test_a_closing_reference_beats_the_regex_step() -> None:
    found = link(
        cand(body="closes #12, see PAY-13"),
        link_patterns=(r"\b(PAY-\d+)\b",),
    )

    assert found.keys == ("12",)
    assert found.source == CLOSING_SOURCE


def test_nothing_configured_and_nothing_closing_links_nothing() -> None:
    assert keys_of(cand(body="PAY-7")) == ()


# --- ambiguity and project_keys --------------------------------------------------


def test_several_distinct_regex_keys_without_project_keys_are_ambiguous() -> None:
    with pytest.raises(LinkAmbiguous):
        link_keys(
            cand(body="PAY-7 and DOC-2"),
            link_patterns=(r"\b(PAY-\d+)\b", r"\b(DOC-\d+)\b"),
        )


def test_one_repeated_key_is_not_ambiguous() -> None:
    assert keys_of(cand(body="PAY-7, again PAY-7"), link_patterns=(r"\b(PAY-\d+)\b",)) == ("PAY-7",)


def test_project_keys_keep_foreign_keys_out_of_the_count() -> None:
    assert keys_of(
        cand(body="PAY-7 and DOC-2"),
        project_keys=("PAY",),
        link_patterns=(r"\b([A-Z]+-\d+)\b",),
    ) == ("PAY-7",)


def test_several_keys_inside_the_project_are_still_ambiguous() -> None:
    # project_keys decides which keys count; it does not pick between the ones that do.
    with pytest.raises(LinkAmbiguous):
        link_keys(
            cand(body="PAY-7 and PAY-9"),
            project_keys=("PAY",),
            link_patterns=(r"\b(PAY-\d+)\b",),
        )


def test_a_key_without_a_listed_project_prefix_is_dropped() -> None:
    assert (
        keys_of(
            cand(body="PAY-7"),
            project_keys=("PAYMENT",),
            link_patterns=(r"\b(PAY-\d+)\b",),
        )
        == ()
    )


# --- hints: the comments written strictly before the first commit ----------------


def at(second: int) -> datetime:
    return datetime(2026, 12, 1, 12, 0, tzinfo=UTC) + timedelta(seconds=second)


def comment(second: int) -> TicketComment:
    return TicketComment(str(second), "worker", at(second), at(second), f"comment {second}")


def test_a_hint_is_a_comment_written_strictly_before_the_first_commit() -> None:
    comments = [comment(0), comment(59), comment(60)]
    first_commit = at(60)

    assert hints_before(comments, first_commit) == (comments[0], comments[1])


def test_a_comment_one_second_later_is_excluded_and_so_is_an_equal_one() -> None:
    comments = [comment(60), comment(61)]

    assert hints_before(comments, at(60)) == ()
    assert hints_before(comments, at(61)) == (comments[0],)


def test_no_first_commit_time_means_no_hints() -> None:
    assert hints_before([comment(0)], None) == ()
