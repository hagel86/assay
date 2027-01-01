"""Trackers (COLLECTOR 4): the linking rules, the hints boundary, the ``github_issues``
adapter and the wiring that asks a tracker at the gate and resolves its ticket."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from test_transport import ScriptedBackend

from assay.config.schema import RetryConfig
from assay.trackers.base import Candidate, Ticket, TicketComment
from assay.trackers.github_issues import GitHubIssues
from assay.trackers.linking import (
    CLOSING_KEYWORDS,
    CLOSING_SOURCE,
    REGEX_SOURCE,
    LinkAmbiguous,
    hints_before,
    link,
    link_keys,
)
from assay.transport import HttpClient, RateLimiters, Response
from assay.transport.http import AuthError, HttpStatusError, RetriesExhausted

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


def test_a_closing_keyword_may_carry_a_colon() -> None:
    # GitHub: a keyword may be followed by a colon — `Closes: #10` links, in this
    # repository and across `owner/repo#N` alike.
    assert keys_of(cand(body="Fixes: #7")) == ("7",)
    assert keys_of(cand(body="Closes: #10")) == ("10",)
    assert keys_of(cand(body="fixes: acme/payments-core#7")) == ("7",)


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


def test_a_bare_cross_repository_reference_is_no_link_even_for_this_repository() -> None:
    # GitHub requires the keyword for `owner/repo#N` too: a bare same-repository
    # reference is a mention, not a closing reference.
    assert keys_of(cand(body="acme/payments-core#5")) == ()
    assert keys_of(cand(body="ACME/Payments-Core#5")) == ()
    assert keys_of(cand(body="closes acme/payments-core#5")) == ("5",)


def test_a_keyword_reference_wins_over_a_later_cross_repository_one() -> None:
    assert keys_of(cand(body="closes #1, then other/project#2")) == ("1",)


def test_a_closing_reference_ends_at_its_number() -> None:
    # `#5abc` is a mention of something else: the number must end where the reference
    # ends, same-repository and cross-repository alike.
    assert keys_of(cand(body="Fixed #5abc")) == ()
    assert keys_of(cand(body="closes acme/other#5abc")) == ()


def test_a_number_with_leading_zeroes_names_the_same_ticket() -> None:
    # `#005` and `#5` are one ticket on the host: the number is normalised, in the
    # key the same-repository form yields and in the cross-repository form's.
    assert keys_of(cand(body="fixes #005")) == ("5",)
    assert keys_of(cand(body="closes acme/payments-core#007")) == ("7",)


def test_a_very_long_closing_number_still_links() -> None:
    # A number longer than sys.int_max_str_digits (4300) makes int() raise ValueError,
    # which aborts the source on every run. The key is a digit string, normalised the
    # same way as #005 → 5, and must still link — same-repository and cross-repository.
    long = "7" * 5000
    assert keys_of(cand(body=f"closes #{long}")) == (long,)
    assert keys_of(cand(body=f"closes acme/payments-core#{long}")) == (long,)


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


def test_a_closing_reference_beside_a_pattern_s_key_still_wins_for_github_issues() -> None:
    # Step 1 is the github_issues tracker's own: `Closes #12` names one of its issues,
    # so it wins over a key a pattern finds, in the gate's pure step and in resolve.
    both = cand(body="Closes #12\n\nAlso tracks PAY-12.")

    configured = tracker(ScriptedBackend(), link_patterns=(r"\b(PAY-\d+)\b",))
    assert configured.link_keys(both) == ("12",)
    backend = ScriptedBackend(page(issue_payload()), page([]))
    resolved = tracker(backend, link_patterns=(r"\b(PAY-\d+)\b",)).resolve(both)

    assert resolved is not None
    assert resolved.ticket.key == "12"
    assert resolved.link_sources == (CLOSING_SOURCE,)
    assert backend.calls[0][1] == ISSUE_URL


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


def test_project_keys_match_the_project_not_any_string_with_the_prefix() -> None:
    # The prefix names a project: PAY admits PAY-9, never PAYROLL-9, whose project is
    # PAYROLL — while a configured prefix that already ends in the separator keeps
    # matching by it.
    assert keys_of(
        cand(body="PAY-9"), project_keys=("PAY",), link_patterns=(r"\b([A-Z]+-\d+)\b",)
    ) == ("PAY-9",)
    assert (
        keys_of(cand(body="PAYROLL-9"), project_keys=("PAY",), link_patterns=(r"\b([A-Z]+-\d+)\b",))
        == ()
    )
    assert keys_of(
        cand(body="PAY-9"), project_keys=("PAY-",), link_patterns=(r"\b([A-Z]+-\d+)\b",)
    ) == ("PAY-9",)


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


def test_an_edited_comment_counts_at_its_update_time() -> None:
    # The body is the comment's current text: an edit after the first commit is
    # post-commit text, whatever the comment said when written. A comment counts at
    # the later of its created and updated times — and one whose update time is not
    # past the boundary stays out even when its creation time is past it.
    edited_later = TicketComment("1", "worker", at(0), at(120), "edited after the commit")
    written_late = TicketComment("2", "worker", at(59), at(59), "written before the commit")
    moved_back = TicketComment("3", "worker", at(70), at(10), "updated earlier than written")

    assert hints_before([edited_later, written_late, moved_back], at(60)) == (written_late,)


def test_no_first_commit_time_means_no_hints() -> None:
    assert hints_before([comment(0)], None) == ()


# --- the github_issues adapter: the issue, its comments, and what is no ticket ----

TOKEN = "tok-9f3Qx7LmZ2"  # made up: no real credential has this shape
ROOT = "https://api.github.com"
REPO_URL = f"{ROOT}/repos/{REPO}"
ISSUE_URL = f"{REPO_URL}/issues/12"
COMMENTS_URL = f"{ISSUE_URL}/comments?per_page=100"


def tracker(backend: ScriptedBackend, **overrides: Any) -> GitHubIssues:
    """The adapter over the scripted backend; the token rides the client, not URLs."""
    client = HttpClient(
        backend,
        limiters=RateLimiters(),
        token=TOKEN,
        token_name="TRACKER_TOKEN",
        retry=RetryConfig(max_attempts=2),
        clock=overrides.pop("clock", time.time),
        sleep=overrides.pop("sleep", lambda seconds: None),
        rng=lambda: 0.5,
    )
    return GitHubIssues(REPO, client, **overrides)


def page(body: Any, *, link: str | None = None) -> Response:
    headers = {} if link is None else {"Link": f'<{link}>; rel="next"'}
    return Response(200, headers, json.dumps(body).encode("utf-8"))


def issue_payload(number: int = 12, **extra: Any) -> dict[str, Any]:
    return {
        "number": number,
        "title": "Refund lag after a timed-out charge",
        "body": "Steps to reproduce:\n1. charge\n2. wait",
        "state": "open",
        "created_at": "2026-11-01T10:00:00Z",
        "updated_at": "2026-11-02T10:00:00Z",
        **extra,
    }


def comment_payload(number: int, created_at: str) -> dict[str, Any]:
    return {
        "id": 100 + number,
        "user": {"login": f"worker{number}"},
        "created_at": created_at,
        "updated_at": created_at,
        "body": f"comment {number}",
    }


def candidate(first_commit_at: datetime | None = None, **kw: Any) -> Candidate:
    return Candidate(
        repo=REPO,
        pull_number=5,
        title="Fix refund lag",
        body="closes #12",
        commit_messages=("fix refund lag",),
        first_commit_at=first_commit_at,
        **kw,
    )


def test_resolve_returns_the_linked_ticket_and_its_text() -> None:
    backend = ScriptedBackend(
        page(issue_payload()), page([comment_payload(1, "2026-11-02T09:00:00Z")])
    )

    resolved = tracker(backend).resolve(candidate())

    assert resolved is not None, "a closing reference to a live issue must resolve"
    assert resolved.ticket.key == "12"
    assert resolved.ticket.title == "Refund lag after a timed-out charge"
    assert resolved.ticket.state == "open"
    assert resolved.ticket.created_at == datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    assert resolved.ticket.body.startswith("Steps to reproduce")
    assert resolved.link_sources == (CLOSING_SOURCE,)


def test_resolve_reads_both_pages_of_comments() -> None:
    first = page([comment_payload(1, "2026-11-02T09:00:00Z")], link=f"{COMMENTS_URL}&page=2")
    second = page([comment_payload(2, "2026-11-02T11:00:00Z")])
    backend = ScriptedBackend(page(issue_payload()), first, second)

    resolved = tracker(backend).resolve(candidate())

    assert resolved is not None
    requested = [call[1] for call in backend.calls]
    assert requested == [ISSUE_URL, COMMENTS_URL, f"{COMMENTS_URL}&page=2"]


def test_hints_are_the_comments_written_before_the_first_commit() -> None:
    early = comment_payload(1, "2026-11-01T09:00:00Z")
    at_boundary = comment_payload(2, "2026-11-01T10:00:00Z")  # equal: excluded
    later = comment_payload(3, "2026-11-01T10:00:01Z")  # one second later: excluded
    backend = ScriptedBackend(page(issue_payload()), page([early, at_boundary, later]))

    resolved = tracker(backend).resolve(
        candidate(first_commit_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC))
    )

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == [str(100 + 1)]


def test_a_404_issue_is_no_ticket_past_a_good_probe() -> None:
    # A ticket that is gone is no ticket: the run's repo probe has already vouched for
    # the repo, so the pull skips as `no_linked_ticket` instead of stalling the source.
    backend = ScriptedBackend(page({"id": 1, "full_name": REPO}), Response(404, {}, b"{}"))

    reader = tracker(backend)
    reader.probe()

    assert [call[1] for call in backend.calls][:1] == [REPO_URL]
    assert reader.resolve(candidate()) is None


def test_the_probe_reads_the_tracker_repo_endpoint_once() -> None:
    # The run's one probe: a GET on the repo the issues are read from — the tracker's
    # own root, the tracker's credential in the Authorization header only.
    backend = ScriptedBackend(page({"id": 1, "full_name": REPO}))

    tracker(backend).probe()

    assert [(method, url) for method, url, _ in backend.calls] == [("GET", REPO_URL)]
    headers = backend.calls[0][2]
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in backend.calls[0][1]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_refused_probe_raises(status: int) -> None:
    # A tracker repo that is gone, forbidden or unauthorized is the source's error —
    # the same transient family a refused ticket read is — before any candidate links.
    backend = ScriptedBackend(Response(status, {}, b'{"message": "refused"}'))

    with pytest.raises(HttpStatusError) as raised:
        tracker(backend).probe()

    assert str(status) in str(raised.value)


def test_a_403_on_the_issue_read_still_raises() -> None:
    # The probe vouches for the repo, not for the credential's reach on a ticket: a
    # forbidden issue read stays the source's error, only a 404 is no ticket.
    backend = ScriptedBackend(page({"id": 1, "full_name": REPO}), Response(403, {}, b"{}"))

    reader = tracker(backend)
    reader.probe()

    assert [call[1] for call in backend.calls][:1] == [REPO_URL]
    with pytest.raises(HttpStatusError) as raised:
        reader.resolve(candidate())

    assert "403" in str(raised.value)


def test_an_issue_endpoint_answering_a_pull_request_is_no_ticket() -> None:
    payload = issue_payload(pull_request={"merged_at": None})
    backend = ScriptedBackend(page(payload))

    assert tracker(backend).resolve(candidate()) is None


def test_no_key_at_all_never_reaches_the_host() -> None:
    backend = ScriptedBackend()

    assert (
        tracker(backend).resolve(
            Candidate(repo=REPO, pull_number=5, title="nothing linked", body="")
        )
        is None
    )
    assert backend.calls == []


def test_a_comment_whose_user_is_null_reads_as_the_ghost() -> None:
    # The host answers `user: null` for a comment whose author has since been deleted:
    # the comment itself is real, so it reads with the host's ghost author instead of
    # aborting the whole source's read.
    gone = comment_payload(1, "2026-11-02T09:00:00Z") | {"user": None}
    backend = ScriptedBackend(page(issue_payload()), page([gone]))

    try:
        resolved = tracker(backend).resolve(
            candidate(first_commit_at=datetime(2026, 11, 2, 12, 0, tzinfo=UTC))
        )
    except Exception as error:  # noqa: BLE001 - any abort here is the bug, not the assertion
        pytest.fail(f"a null comment user must not abort the ticket read: {error!r}")

    assert resolved is not None
    assert [comment.author for comment in resolved.hints] == ["ghost"]


def test_the_registrator_reads_patterns_from_the_tracker_configuration() -> None:
    body_tracker = tracker(ScriptedBackend(), link_patterns=(r"\b(PAY-\d+)\b",))

    assert body_tracker.link_keys(
        Candidate(repo=REPO, pull_number=5, title="lag", body="See PAY-7")
    ) == ("PAY-7",)


@pytest.mark.parametrize(
    ("host", "api_base", "expected"),
    [
        ("", "", f"{ROOT}/repos/{REPO}/issues/12"),
        (
            "ghe.example.com",
            "",
            "https://ghe.example.com/api/v3/repos/acme/payments-core/issues/12",
        ),
        (
            "ghe.example.com",
            "https://ghe.example.com/api/v3",
            f"https://ghe.example.com/api/v3/repos/{REPO}/issues/12",
        ),
    ],
    ids=["cloud default", "enterprise host", "a base on its own host"],
)
def test_the_api_root_follows_the_host_rule_the_provider_uses(
    host: str, api_base: str, expected: str
) -> None:
    backend = ScriptedBackend(page(issue_payload()), page([]))

    resolved = tracker(backend, host=host, api_base=api_base).resolve(candidate())

    assert resolved is not None
    assert backend.calls[0][1] == expected


def test_the_token_rides_only_the_authorization_header() -> None:
    backend = ScriptedBackend(page(issue_payload()), page([]))

    resolved = tracker(backend).resolve(candidate())

    assert resolved is not None
    sent = [call[2] for call in backend.calls]
    assert [headers["Authorization"] for headers in sent] == [f"Bearer {TOKEN}"] * len(sent)
    assert all(TOKEN not in call[1] for call in backend.calls)


def test_an_error_other_than_a_missing_ticket_propagates_without_the_token() -> None:
    # A 401 is refused, not retried: the credential is wrong, waiting cannot help.
    backend = ScriptedBackend(Response(401, {}, b'{"message": "Bad credentials"}'))

    with pytest.raises(AuthError) as raised:
        tracker(backend).resolve(candidate())

    assert TOKEN not in str(raised.value)
    assert "401" in str(raised.value)


def test_a_server_error_exhausts_its_retries_and_names_no_token() -> None:
    backend = ScriptedBackend(Response(500, {}, b"nope"), Response(500, {}, b"nope"))

    with pytest.raises(RetriesExhausted) as raised:
        tracker(backend).resolve(candidate())

    assert TOKEN not in str(raised.value)


# --- pins: the mutants the first pass let through ---------------------------------


def test_the_closing_keyword_set_is_exactly_the_nine_host_keywords() -> None:
    # Pinned literally: the parametrized tests take this tuple from the module, so a
    # quietly narrowed set would otherwise shrink its own coverage with it.
    assert CLOSING_KEYWORDS == (
        "close",
        "closes",
        "closed",
        "fix",
        "fixes",
        "fixed",
        "resolve",
        "resolves",
        "resolved",
    )


def test_a_capture_group_is_the_key_its_surroundings_are_not() -> None:
    # The key is the group: `PAY-(\d+)` names ticket 7, not "PAY-7".
    assert keys_of(cand(body="PAY-7"), link_patterns=(r"\bPAY-(\d+)\b",)) == ("7",)


def test_comments_from_every_page_reach_the_hints() -> None:
    # Reading page two's URL is not the point; its comments are.
    first = page([comment_payload(1, "2026-11-02T09:00:00Z")], link=f"{COMMENTS_URL}&page=2")
    second = page([comment_payload(2, "2026-11-02T11:00:00Z")])
    backend = ScriptedBackend(page(issue_payload()), first, second)

    resolved = tracker(backend).resolve(
        candidate(first_commit_at=datetime(2026, 11, 2, 12, 0, tzinfo=UTC))
    )

    assert resolved is not None
    assert [comment.id for comment in resolved.hints] == ["101", "102"]


# --- the interface's validation names the field -----------------------------------


def a_naive_minute() -> datetime:
    return datetime(2026, 12, 1, 12, 0)  # no offset: naive


def test_a_candidate_names_the_field_of_a_value_that_is_not_a_string() -> None:
    with pytest.raises(ValueError, match=r"^Candidate\.repo must be a non-empty string"):
        Candidate(repo=cast(Any, 7), pull_number=1, title="", body="")


def test_a_candidate_names_the_first_commit_time_that_is_not_aware() -> None:
    with pytest.raises(ValueError, match=r"^Candidate\.first_commit_at must be timezone-aware"):
        Candidate(
            repo=REPO,
            pull_number=1,
            title="",
            body="",
            first_commit_at=a_naive_minute(),
        )


def test_a_ticket_names_its_key_and_its_created_time_when_either_is_wrong() -> None:
    with pytest.raises(ValueError, match=r"^Ticket\.key must be a non-empty string"):
        Ticket(cast(Any, 7), "t", "b", "open", at(0))
    with pytest.raises(ValueError, match=r"^Ticket\.created_at must be timezone-aware"):
        Ticket("PAY-1", "t", "b", "open", a_naive_minute())


def test_a_ticket_comment_names_the_time_that_is_not_aware() -> None:
    with pytest.raises(ValueError, match=r"^TicketComment\.created_at must be timezone-aware"):
        TicketComment("1", "worker", a_naive_minute(), at(0), "body")
    with pytest.raises(ValueError, match=r"^TicketComment\.updated_at must be timezone-aware"):
        TicketComment("1", "worker", at(0), a_naive_minute(), "body")


# --- the closing references' scan and the ambiguity's message ---------------------


def test_a_number_of_all_zeroes_names_ticket_zero() -> None:
    # `#000` is ticket zero: the leading zeroes drop away entirely, and what is left
    # is the host's spelling of the ticket.
    assert keys_of(cand(body="closes #000")) == ("0",)
    assert keys_of(cand(body="closes acme/payments-core#000")) == ("0",)


def test_a_cross_repository_reference_does_not_stop_the_scan() -> None:
    # Another repository's reference is skipped, not the end of the text: one that
    # comes later, in this repository, still links.
    assert keys_of(cand(body="closes other/project#5, then closes acme/payments-core#7")) == (
        ("7",)
    )


def test_the_ambiguous_message_names_the_keys_that_count() -> None:
    with pytest.raises(LinkAmbiguous, match=r"^several ticket keys match: PAY-7, DOC-2$"):
        link_keys(
            cand(body="PAY-7 and DOC-2"),
            link_patterns=(r"\b(PAY-\d+)\b", r"\b(DOC-\d+)\b"),
        )
