"""The sign-off queue's rules, word for word (E8): what a refusal says, what the item
view names, what `review list` and `review show` print, and what a verdict stores.

Where tests/test_review.py drives the happy paths and the guards' types, these tests
pin the exact strings and values a reviewer or a gate reads: the ReviewError messages,
the severity a record earns, the item view's keys, the printed lines, and the fields of
the stored verdict rows.
"""

from __future__ import annotations

import json
import locale
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from conftest import COLLECTED, CREATED, MERGED
from test_catalog_store import make_record
from test_collect_cli import source_entry
from test_review import (
    BRIEF,
    DECIDED,
    F2P_A,
    F2P_B,
    F2P_C,
    NOTE,
    PRUNE_REASON,
    REASON,
    REVIEWER,
    pending_id,
    record_with_leaks,
    store_pending,
    three_f2p,
    write_config,
)

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    GateResults,
    StatementLeak,
    StatementRewriter,
    TrackerInfo,
)
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.config import load_config
from assay.review import queue
from assay.review.errors import ApprovalRequirements, PruneNotAllowed, ReviewError

# The buckets spelled as the refusal names them, in the order the refusal lists them.
BUCKETS = "under_15_min, 15_min_1_h, 1_4_h, over_4_h"
CANARY = "ghp_CANARYcanaryCANARYcanary9876543210"
FLAKY = "tests/test_n1.py::test_flaky"
STALE = "tests/test_util.py::test_stale"
OUTSIDE_A = "tests/test_refund.py::test_not_stated"
OUTSIDE_B = "tests/test_other.py::test_never_existed"
# A record whose statement the pull's own text stood for (COLLECTOR section 7), as the
# pipeline writes it: checked, unrewritten, showing the fix in two places.
CHECKED = TrackerInfo("github_issues", "", None, None, "pull_request", (), True)
REWRITER = StatementRewriter("fake-rewriter rewrite", "fake-rewriter 2.1.0")
ORIGINAL_REF = "sha256:" + "a1" * 32
LEAKS = (StatementLeak("gold_line", "x" * 30), StatementLeak("new_identifier", "_refill_queue"))


# --- what a refusal says -------------------------------------------------------------------------


def test_a_verdict_on_a_malformed_task_id_is_refused_with_the_validator_s_words(
    tmp_path: Path,
) -> None:
    """An id that is no task id is refused before anything is read or written, with
    the one message the validator builds — not a bare "None" and not another
    field's name in its place."""
    with FileCatalog(tmp_path) as catalog:
        with pytest.raises(ReviewError) as excinfo:
            queue.reject(catalog, "garbage", reviewer=REVIEWER, reason=REASON)
        message = str(excinfo.value)
        assert message == (
            "task_id must be a '{provider}:{owner}/{repo}:{pull_number}' task id, got 'garbage'"
        ), message
        assert catalog.review_verdicts("garbage") == ()


def test_a_blank_reviewer_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    """The audit row must name who signed: a blank reviewer is refused with the one
    sentence that says so, and no verdict row appears."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ReviewError) as excinfo:
            queue.reject(catalog, task_id, reviewer="", reason=REASON)
        message = str(excinfo.value)
        assert message == "a verdict needs a non-blank reviewer id", message
        assert catalog.review_verdicts(task_id) == ()
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW


def test_a_blank_rejection_reason_is_refused_naming_the_verdict_and_the_task(
    tmp_path: Path,
) -> None:
    """A reject without a reason is refused with the exact sentence: which verdict,
    on which item, and what is missing ("reason")."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ReviewError) as excinfo:
            queue.reject(catalog, task_id, reviewer=REVIEWER, reason="   ")
        message = str(excinfo.value)
        assert message == (
            f"cannot record a reject for {task_id}: say why, in one non-blank reason"
        ), message
        assert catalog.review_verdicts(task_id) == ()


def test_a_blank_change_note_is_refused_naming_the_verdict_and_the_task(
    tmp_path: Path,
) -> None:
    """A request_changes without a note is refused with the exact sentence: which
    verdict, on which item, and what is missing ("note")."""
    task_id = pending_id(1)
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)
        with pytest.raises(ReviewError) as excinfo:
            queue.request_changes(catalog, task_id, reviewer=REVIEWER, note="")
        message = str(excinfo.value)
        assert message == (
            f"cannot record a request_changes for {task_id}: say why, in one non-blank note"
        ), message
        assert catalog.review_verdicts(task_id) == ()


# --- what a pruning refusal says -----------------------------------------------------------------


def test_a_prune_without_a_reason_refuses_saying_how_many_tests(tmp_path: Path) -> None:
    """An approve that prunes must say why: the refusal names the count of tests it
    was asked to prune, before the store sees the verdict."""
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)
        with pytest.raises(PruneNotAllowed) as excinfo:
            queue.approve(
                catalog, task_id, reviewer=REVIEWER, prune_f2p=(F2P_A,), decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == f"cannot approve {task_id}: pruning 1 test(s) needs a reason", message
        assert catalog.review_verdicts(task_id) == ()
        item = catalog.get_record(task_id)
        assert item is not None and item.fail_to_pass == (F2P_A, F2P_B, F2P_C)


def test_a_prune_of_tests_outside_the_record_refuses_naming_each_one(
    tmp_path: Path,
) -> None:
    """Pruning ids the record's fail-to-pass list does not hold is refused, with the
    outside ids named, in the order they were given, joined the way the message
    reads."""
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)
        with pytest.raises(PruneNotAllowed) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(OUTSIDE_A, OUTSIDE_B),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot approve {task_id}: {OUTSIDE_A}, {OUTSIDE_B} is not one of the"
            " record's fail-to-pass tests"
        ), message
        assert catalog.review_verdicts(task_id) == ()


def test_a_prune_of_every_fail_to_pass_test_refuses_and_points_at_reject(
    tmp_path: Path,
) -> None:
    """A task with no fail-to-pass test is no task: the never-all refusal says to
    reject the item instead."""
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)
        with pytest.raises(PruneNotAllowed) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(F2P_A, F2P_B, F2P_C),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot approve {task_id}: pruning every fail-to-pass test would"
            " leave no task; reject the item instead"
        ), message
        item = catalog.get_record(task_id)
        assert item is not None and item.fail_to_pass == (F2P_A, F2P_B, F2P_C)
        assert catalog.review_verdicts(task_id) == ()


# --- what the approval requirements say ----------------------------------------------------------


def test_an_unknown_bucket_is_refused_naming_the_four_buckets(tmp_path: Path) -> None:
    """A bucket outside the four time buckets is refused even on a severity 0 item,
    and the refusal names the bucket as given and the whole closed list."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)
        with pytest.raises(ApprovalRequirements) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                bucket="hours",
                brief=BRIEF,
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == (f"cannot approve {task_id}: bucket 'hours' is not one of {BUCKETS}"), (
            message
        )
        assert catalog.review_verdicts(task_id) == ()


def test_a_severity_above_zero_approve_without_a_bucket_names_the_buckets(
    tmp_path: Path,
) -> None:
    """A leak-flagged item approved without a bucket is refused at its severity,
    with the closed list of buckets named."""
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))
        with pytest.raises(ApprovalRequirements) as excinfo:
            queue.approve(
                catalog, pending_id(1), reviewer=REVIEWER, brief=BRIEF, decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot approve {pending_id(1)} at severity 1: pick a bucket from {BUCKETS}"
        ), message
        assert catalog.review_verdicts(pending_id(1)) == ()


def test_a_blank_brief_is_refused_saying_how_short_it_is(tmp_path: Path) -> None:
    """A brief of only whitespace is refused by the guardrail, which says how short it is."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)
        with pytest.raises(ApprovalRequirements) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                bucket="1_4_h",
                brief=" \n\t",
                decided_at=DECIDED,
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot approve {task_id}: the brief is 0 characters, under the 40 of "
            "review.min_brief_chars; write more, or pass --force to approve it as it is"
        ), message
        assert catalog.review_verdicts(task_id) == ()


def test_a_severity_above_zero_approve_without_a_brief_asks_for_the_brief(
    tmp_path: Path,
) -> None:
    """A leak-flagged item approved with a bucket but no brief is refused at its
    severity, asked to write the requirements brief."""
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))
        with pytest.raises(ApprovalRequirements) as excinfo:
            queue.approve(
                catalog, pending_id(1), reviewer=REVIEWER, bucket="1_4_h", decided_at=DECIDED
            )
        message = str(excinfo.value)
        assert message == (
            f"cannot approve {pending_id(1)} at severity 1: write a requirements brief"
        ), message
        assert catalog.review_verdicts(pending_id(1)) == ()


def test_an_approve_clears_a_rejection_code_a_stale_round_left_behind(
    tmp_path: Path,
) -> None:
    """An admitted record is not a rejected one: the approve writes rejection_code
    away, whatever an earlier gate round had left on the waiting record."""
    with FileCatalog(tmp_path) as catalog:
        record = make_record(
            pending_id(1),
            "payments-core",
            status=AdmissionStatus.PENDING_REVIEW,
            collected_at=COLLECTED,
            rejection_code="gate_failed",
        )
        catalog.upsert_record(record)
        task_id = record.task_id
        waiting = catalog.get_record(task_id)
        assert waiting is not None and waiting.rejection_code == "gate_failed"

        admitted = queue.approve(catalog, task_id, reviewer=REVIEWER, decided_at=DECIDED)

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.rejection_code is None


# --- the scrubbing walks every reference of a source ---------------------------------------------


def test_a_credential_is_scrubbed_even_when_another_of_the_source_is_unresolved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One source may name two credentials (basic auth's user and token); when the
    first cannot be resolved from the environment, the walk goes on and the second
    still scrubs the reviewer's text — a skipped reference ends only itself."""
    monkeypatch.setenv("ASSAY_REVIEW_TOKEN", CANARY)
    monkeypatch.delenv("ASSAY_REVIEW_USER", raising=False)
    config = load_config(
        write_config(
            tmp_path,
            sources=[
                source_entry(
                    "a",
                    "acme/payments-core",
                    auth={
                        "method": "basic",
                        "username_env": "ASSAY_REVIEW_USER",
                        "token_env": "ASSAY_REVIEW_TOKEN",
                    },
                )
            ],
        )
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

    assert (
        queue.run_approve(
            config,
            task_id,
            reviewer=REVIEWER,
            bucket=None,
            brief=f"retries then {CANARY} surfaces",
            brief_file=None,
            prune_f2p=(),
            reason=None,
        )
        == 0
    )
    capsys.readouterr()
    with FileCatalog(tmp_path / "catalog") as catalog:
        admitted = catalog.get_record(task_id)
        assert admitted is not None
        assert admitted.requirements_brief == "retries then *** surfaces"


# --- the queue item view names every field -------------------------------------------------------


def test_the_queue_item_view_names_every_field_of_the_record(tmp_path: Path) -> None:
    """`review show --json` is read by scripts and gates: every key carries the
    record's own value, spelled exactly as the view spells it."""
    task_id = pending_id(1)
    record = make_record(
        task_id,
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        rejection_code=None,
        difficulty=Difficulty(
            size="m", human_bucket="15_min_1_h", human_minutes=30, human_origin="measured"
        ),
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=False,
            g3_flake_runs=5,
            g4_exploit="pass",
            leak_flags=("html_comment", "unclosed_html_comment"),
            redactions=2,
        ),
        flake_pruned=True,
        flake_pruned_tests=(FLAKY,),
        review_pruned_tests=(STALE,),
        fail_to_pass=(F2P_A, F2P_B),
        requirements_brief=BRIEF,
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record)
        kept = queue.request_changes(
            catalog, task_id, reviewer=REVIEWER, note=NOTE, decided_at=DECIDED
        )
        view = queue.item_view(kept, catalog.review_verdicts(task_id))

    assert view["task_id"] == task_id, view
    assert view["tenant"] == "payments", view
    assert view["source_id"] == "payments-core", view
    assert view["pull_id"] == 4821, view
    assert view["created_at"] == CREATED.isoformat(), view
    assert view["merged_at"] == MERGED.isoformat(), view
    assert view["admission_status"] == "pending_review", view
    assert view["severity"] == 2, view
    assert view["leak_flags"] == ["html_comment", "unclosed_html_comment"], view
    assert view["flake_pruned"] is True, view
    assert view["flake_pruned_tests"] == [FLAKY], view
    assert view["review_pruned_tests"] == [STALE], view
    assert view["fail_to_pass"] == [F2P_A, F2P_B], view
    assert view["pass_to_pass"] == ["tests/test_refund.py::test_success"], view
    gates = cast(dict[str, object], view["gates"])
    assert gates["g1_oracle"] is True, gates
    assert gates["g2_pre_fix_failure"] is False, gates
    assert gates["g3_flake_runs"] == 5, gates
    assert gates["g4_exploit"] == "pass", gates
    assert gates["redactions"] == 2, gates
    difficulty = cast(dict[str, object], view["difficulty"])
    assert difficulty["size"] == "m", difficulty
    assert difficulty["human_bucket"] == "15_min_1_h", difficulty
    assert difficulty["human_minutes"] == 30, difficulty
    assert difficulty["human_origin"] == "measured", difficulty
    assert view["verification_tier"] is None, view
    assert view["requirements_brief"] == BRIEF, view
    assert view["verdicts"] == [
        {
            "reviewer": REVIEWER,
            "verdict": "request_changes",
            "reasons": [NOTE],
            "pruned_tests": [],
            "decided_at": DECIDED.isoformat(),
        }
    ], view


def test_the_queue_item_view_names_the_statement_s_leaks_and_its_rewriter(
    tmp_path: Path,
) -> None:
    """A record whose statement was read for the fix keeps where its statement shows
    the fix and what rewrote it: the view spells each leak as kind and detail, and the
    rewriter as command and version."""
    record = make_record(
        pending_id(1),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        tracker=CHECKED,
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=("gold_line", "new_identifier"),
            redactions=0,
        ),
        statement_leaks=LEAKS,
        statement_rewriter=REWRITER,
        original_statement_ref=ORIGINAL_REF,
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record)
        stored = catalog.get_record(record.task_id)
        assert stored is not None
        view = queue.item_view(stored, catalog.review_verdicts(record.task_id))

    assert view["statement_leaks"] == [
        {"kind": "gold_line", "detail": "x" * 30},
        {"kind": "new_identifier", "detail": "_refill_queue"},
    ], view
    assert view["statement_rewriter"] == {
        "command": "fake-rewriter rewrite",
        "version": "fake-rewriter 2.1.0",
    }, view


def test_the_queue_item_view_of_a_checked_record_without_a_rewriter_keeps_none(
    tmp_path: Path,
) -> None:
    """A checked record whose statement the pull's own text stood for, unrewritten and
    showing nothing of the fix, keeps neither leak nor rewriter in its view."""
    record = make_record(
        pending_id(1),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        tracker=CHECKED,
    )
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record)
        stored = catalog.get_record(record.task_id)
        assert stored is not None
        view = queue.item_view(stored, catalog.review_verdicts(record.task_id))

    assert view["statement_leaks"] == [], view
    assert view["statement_rewriter"] is None, view


# --- the lines `review list` prints --------------------------------------------------------------


def test_an_empty_queue_prints_one_line_saying_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review list` over an empty catalog prints the one quiet line, as text —
    that is the default, without a flag."""
    config = load_config(write_config(tmp_path))

    assert queue.run_list(config) == 0

    assert capsys.readouterr().out == "no pending items\n"


def test_the_queue_listing_prints_each_item_with_its_severity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review list` over a waiting queue prints one line per pending item — the id,
    two spaces, the severity — and never the empty line among them."""
    config = load_config(write_config(tmp_path))
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 2)
        catalog.upsert_record(record_with_leaks("unclosed_html_comment"))

    assert queue.run_list(config) == 0

    out = capsys.readouterr().out
    assert f"{pending_id(1)}  severity 2\n" in out, out
    assert f"{pending_id(2)}  severity 0\n" in out, out
    assert "no pending items" not in out, out


def test_the_queue_listing_json_sorts_its_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review list --json` prints one stable line: count before items, keys
    sorted, whatever dictionary order the builder used."""
    config = load_config(write_config(tmp_path))

    assert queue.run_list(config, as_json=True) == 0

    assert capsys.readouterr().out == '{"count": 0, "items": []}\n'


def test_the_queue_listing_json_carries_the_verdicts_of_each_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review list --json` reads each item's verdicts from the store for that
    item's id: a recorded note is listed in the item's own view."""
    config = load_config(write_config(tmp_path))
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
        queue.request_changes(catalog, task_id, reviewer=REVIEWER, note=NOTE, decided_at=DECIDED)

    assert queue.run_list(config, as_json=True) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 1, report
    item = report["items"][0]
    assert item["task_id"] == task_id, item
    assert item["severity"] == 0, item
    assert item["verdicts"] == [
        {
            "reviewer": REVIEWER,
            "verdict": "request_changes",
            "reasons": [NOTE],
            "pruned_tests": [],
            "decided_at": DECIDED.isoformat(),
        }
    ], item


# --- the lines `review show` prints --------------------------------------------------------------


def test_the_item_page_prints_the_lines_a_reviewer_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review show TASK_ID` as text prints the page a reviewer reads: the item's
    id with its status and severity, the leak flags, the pruned tests of both
    kinds, and the counts of the two test lists."""
    config = load_config(write_config(tmp_path))
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(
            catalog,
            1,
            fail_to_pass=(F2P_A, F2P_B, F2P_C),
            difficulty=Difficulty(size="s"),
            gates=GateResults(
                g1_oracle=True,
                g2_pre_fix_failure=True,
                g3_flake_runs=3,
                g4_exploit="not_run",
                leak_flags=("html_comment", "unclosed_html_comment"),
                redactions=0,
            ),
            flake_pruned=True,
            flake_pruned_tests=(FLAKY,),
        )
        queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            bucket="1_4_h",
            brief=BRIEF,
            prune_f2p=(F2P_B,),
            prune_reason=PRUNE_REASON,
            decided_at=DECIDED,
        )

    assert queue.run_show(config, task_id) == 0

    out = capsys.readouterr().out
    assert f"{task_id}: admitted, severity 2" in out, out
    assert "leak flags: html_comment, unclosed_html_comment" in out, out
    assert f"pruned tests: {FLAKY}, {F2P_B}" in out, out
    assert "fail_to_pass: 2 test(s)" in out, out
    assert "pass_to_pass: 1 test(s)" in out, out


def test_the_item_page_of_a_clean_item_prints_dashes_for_what_is_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An item with no leak flags and no prunes prints a bare `-` in those lines —
    not nothing, and not some other placeholder."""
    config = load_config(write_config(tmp_path))
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

    assert queue.run_show(config, task_id) == 0

    out = capsys.readouterr().out
    assert f"{task_id}: pending_review, severity 0" in out, out
    assert "leak flags: -" in out, out
    assert "pruned tests: -" in out, out
    assert "fail_to_pass: 1 test(s)" in out, out
    assert "pass_to_pass: 1 test(s)" in out, out


def test_the_item_page_json_sorts_its_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review show --json` prints the item view with its keys sorted, so the same
    item always serializes to the same bytes."""
    config = load_config(write_config(tmp_path))
    record = record_with_leaks("html_comment")
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record)

    assert queue.run_show(config, record.task_id, as_json=True) == 0

    raw = capsys.readouterr().out
    assert raw.index('"admission_status"') < raw.index('"task_id"'), raw
    view = json.loads(raw)
    assert view["severity"] == 1, view
    assert view["task_id"] == record.task_id, view


def test_the_item_page_names_where_the_statement_leaked_and_its_own_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review show` as text names each place a read statement shows the fix, joined
    into the one line a reviewer reads, and says when the pull's own text stood for
    the statement."""
    config = write_config(tmp_path)
    record = make_record(
        pending_id(1),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        tracker=CHECKED,
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=("gold_line", "new_identifier"),
            redactions=0,
        ),
        statement_leaks=LEAKS,
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record)

    assert main(["review", "show", record.task_id, "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert f"{record.task_id}: pending_review, severity 2" in out, out
    leaked = f"leaked from the fix: gold_line ({'x' * 30}), new_identifier (_refill_queue)"
    assert leaked in out, out
    assert "statement: the pull's own text" in out, out


def test_the_item_page_names_the_rewriter_of_a_rewritten_statement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record whose statement a rewriter rewrote names it: the command as the config
    gave it and the version the rewriter itself reported, and no leaked-from line."""
    config = write_config(tmp_path)
    record = make_record(
        pending_id(1),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        tracker=CHECKED,
        statement_rewriter=REWRITER,
        original_statement_ref=ORIGINAL_REF,
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record)

    assert main(["review", "show", record.task_id, "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert f"{record.task_id}: pending_review, severity 1" in out, out
    assert "statement: rewritten by fake-rewriter rewrite (fake-rewriter 2.1.0)" in out, out
    assert "leaked from the fix" not in out, out


# --- the lines a verdict command prints ----------------------------------------------------------


def test_a_recorded_note_is_announced_as_keeping_the_item_pending(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`review request-changes TASK_ID` announces the note was recorded and the item
    still waits, in the one line that names both."""
    config = load_config(write_config(tmp_path))
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

    assert queue.run_request_changes(config, task_id, reviewer=REVIEWER, note=NOTE) == 0

    out = capsys.readouterr().out
    assert out == f"{task_id}: request_changes recorded, still pending_review\n"


# --- the brief file's encoding -------------------------------------------------------------------

ACCENTED_BRIEF = (  # long enough to be a brief
    "Le relevé dit EXPIRÉ : une carte cadeau expirée est refusée sans remboursement"
)


def test_the_brief_file_is_decoded_as_utf_8_even_where_the_locale_is_not(
    tmp_path: Path,
) -> None:
    """`--brief-file` names UTF-8 explicitly: a brief with non-ASCII text reads the
    same on a machine whose locale is C, instead of dying on the first accented
    letter or reading the bytes as the locale's codec."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
    brief_path = tmp_path / "brief.txt"
    brief_path.write_text(ACCENTED_BRIEF, encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if name != "PYTHONUTF8"}
    env.update({"PYTHONUTF8": "0", "LC_ALL": "C", "LANG": "C"})
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\nfrom assay.cli import main\nraise SystemExit(main(sys.argv[1:]))",
            "review",
            "approve",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--brief-file",
            str(brief_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        check=False,
        timeout=60,
    )

    assert done.returncode == 0, (done.returncode, done.stdout, done.stderr)
    assert "approved" in done.stdout, done.stdout
    with FileCatalog(tmp_path / "catalog") as catalog:
        admitted = catalog.get_record(task_id)
        assert admitted is not None
        assert admitted.requirements_brief == ACCENTED_BRIEF


def test_the_brief_file_is_read_as_utf_8_by_this_process_too_when_its_locale_is_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same, called in this process: a mutation gate changes only the code a test
    runs in the process, so a child process's run cannot stand for this one."""
    config = load_config(str(write_config(tmp_path)))
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
    brief_path = tmp_path / "brief.txt"
    brief_path.write_text(ACCENTED_BRIEF, encoding="utf-8")
    own = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        rc = queue.run_approve(
            config,
            task_id,
            reviewer=REVIEWER,
            bucket=None,
            brief=None,
            brief_file=str(brief_path),
            prune_f2p=(),
            reason=None,
        )
    finally:
        locale.setlocale(locale.LC_CTYPE, own)

    assert rc == 0, capsys.readouterr().err
    with FileCatalog(tmp_path / "catalog") as catalog:
        admitted = catalog.get_record(task_id)
        assert admitted is not None
        assert admitted.requirements_brief == ACCENTED_BRIEF
