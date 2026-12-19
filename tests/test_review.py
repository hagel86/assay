"""The sign-off queue (E8): the pending list, the only-pending guard, and the verdicts.

The store tests build records through ``test_catalog_store.make_record``; the CLI tests
run ``assay.cli.main`` the way a user does, over a tmp catalog named by a collector YAML.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import COLLECTED, GitRepo
from test_catalog_store import make_record, sha256
from test_collect_cli import fake_providers, source_entry
from test_collect_pipeline import History, flaky_module_script

import assay.collect.registry as registry
from assay.catalog.errors import CatalogError
from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    GateResults,
    TaskRecord,
    VerificationTier,
)
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.review import queue
from assay.review.errors import (
    ApprovalRequirements,
    NotPendingReview,
    PruneNotAllowed,
    ReviewError,
)
from assay.testing.fake_testrunner import FakeTestRunner

REVIEWER = "hana"
REASON = "the fix is not the change the statement asks for"
STAMP = ("1.0.0", "sha256:" + sha256(b"review config")[len("sha256:") :])


def pending_id(number: int) -> str:
    return f"github:acme/payments-core:{number}"


def store_pending(catalog: FileCatalog, number: int, **overrides: Any) -> str:
    """Store one pending_review record under ``github:acme/payments-core:<number>``."""
    record = make_record(
        pending_id(number),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        **overrides,
    )
    catalog.upsert_record(record)
    return record.task_id


def stored(catalog: FileCatalog, number: int) -> TaskRecord:
    """The record stored under ``github:acme/payments-core:<number>``, never None."""
    record = catalog.get_record(pending_id(number))
    assert record is not None
    return record


# --- the queue: the pending list and the only-pending guard --------------------------------------


def test_the_queue_lists_pending_records_sorted_and_only_those(tmp_path: Path) -> None:
    """`review list` sees every pending_review record, in task-id order, and no other."""
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 2)
        store_pending(catalog, 1)
        catalog.upsert_record(
            make_record(pending_id(3), "payments-core", collected_at=COLLECTED)
        )  # admitted: decided, not the queue's
        catalog.record_decision(
            pending_id(4),
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version=STAMP[0],
            config_hash=STAMP[1],
        )

        assert tuple(record.task_id for record in queue.pending(catalog)) == (
            pending_id(1),
            pending_id(2),
        )


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_a_verdict_on_a_missing_id_is_refused_and_writes_nothing(tmp_path: Path, verb: str) -> None:
    """An id with no record and no decision is nobody's item: refused, nothing written."""
    with FileCatalog(tmp_path) as catalog:
        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            _decide(catalog, verb, pending_id(99), "whatever the reason is")
        assert isinstance(excinfo.value, NotPendingReview)
        assert catalog.review_verdicts(pending_id(99)) == ()
        assert catalog.get_record(pending_id(99)) is None


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_a_verdict_on_an_already_decided_item_is_refused_and_writes_nothing(
    tmp_path: Path, verb: str
) -> None:
    """A verdict on an admitted record is refused: the item is not the queue's any more."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)
        moved = make_record(
            task_id,
            "payments-core",
            status=AdmissionStatus.ADMITTED,
            collected_at=COLLECTED,
            rejection_code=None,
        )
        # The move itself stamps updated_at: the stored row is the upsert's return value.
        decided = catalog.upsert_record(moved)
        assert decided.admission_status is AdmissionStatus.ADMITTED

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            _decide(catalog, verb, task_id, REASON)
        assert isinstance(excinfo.value, NotPendingReview)
        assert catalog.get_record(task_id) == decided
        assert catalog.review_verdicts(task_id) == ()


def test_a_verdict_on_a_candidate_item_is_refused_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """A record still being validated takes no verdict: only pending_review does."""
    with FileCatalog(tmp_path) as catalog:
        candidate = make_record(
            pending_id(1),
            "payments-core",
            status=AdmissionStatus.CANDIDATE,
            collected_at=COLLECTED,
            rejection_code=None,
        )
        catalog.upsert_record(candidate)

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            queue.reject(catalog, pending_id(1), reviewer=REVIEWER, reason=REASON)
        assert isinstance(excinfo.value, NotPendingReview)
        assert catalog.get_record(pending_id(1)) == candidate
        assert catalog.review_verdicts(pending_id(1)) == ()


def test_a_verdict_on_a_decision_row_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    """A task id is a record or a decision, never both: a decision id takes no verdict."""
    with FileCatalog(tmp_path) as catalog:
        task_id = pending_id(5)
        catalog.record_decision(
            task_id,
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version=STAMP[0],
            config_hash=STAMP[1],
        )

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            queue.approve(catalog, task_id, reviewer=REVIEWER, bucket="1_4_h", brief=BRIEF)
        assert isinstance(excinfo.value, NotPendingReview)
        assert catalog.get_record(task_id) is None
        assert catalog.get_decision(task_id) is not None
        assert catalog.review_verdicts(task_id) == ()


def _decide(catalog: FileCatalog, verb: str, task_id: str, text: str) -> object:
    """Call the one verdict verb by name, with the arguments that verb carries."""
    if verb == "approve":
        return queue.approve(
            catalog, task_id, reviewer=REVIEWER, bucket="1_4_h", brief=BRIEF, prune_reason=None
        )
    if verb == "request_changes":
        return queue.request_changes(catalog, task_id, reviewer=REVIEWER, note=text)
    return queue.reject(catalog, task_id, reviewer=REVIEWER, reason=text)


# --- the CLI -------------------------------------------------------------------------------------


def write_config(
    tmp_path: Path, sources: list[dict[str, object]] | None = None, **extra: object
) -> Path:
    """A collector YAML whose catalog is the tmp directory (the review commands' --config).

    The review defaults apply: `review.required` is true, so a collected record lands
    in the queue unless it was flake-pruned into it by an explicit `flake_policy`.
    """
    document: dict[str, object] = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{tmp_path / 'catalog'}",
        "sources": sources or [],
    }
    document.update(extra)
    path = tmp_path / "collector.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def test_review_list_reports_the_pending_items(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 7)

    rc = main(["review", "list", "--config", str(config)])

    assert rc == 0
    out = capsys.readouterr().out
    assert pending_id(7) in out
    assert "severity" in out


# --- severity ------------------------------------------------------------------------------------


def record_with_leaks(*flags: str) -> TaskRecord:
    """A pending record whose gates carry the named leak flags."""
    return make_record(
        pending_id(1),
        "payments-core",
        status=AdmissionStatus.PENDING_REVIEW,
        collected_at=COLLECTED,
        rejection_code=None,
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=tuple(flags),
            redactions=0,
        ),
    )


def test_an_item_without_a_leak_or_a_prune_has_severity_zero(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1)

        assert queue.item_severity(stored(catalog, 1)) == 0


def test_a_stripped_comment_rates_severity_1(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))

        assert queue.item_severity(stored(catalog, 1)) == 1


def test_an_unclosed_comment_rates_severity_2(tmp_path: Path) -> None:
    # The unclosed form is the worse leak: stripping it dropped the rest of the text.
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("unclosed_html_comment"))

        assert queue.item_severity(stored(catalog, 1)) == 2


def test_the_severity_is_the_highest_signal_an_item_carries(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        both = record_with_leaks("html_comment", "unclosed_html_comment")
        catalog.upsert_record(both)

        assert queue.item_severity(stored(catalog, 1)) == 2


def test_a_flake_pruned_item_rates_severity_1(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        store_pending(
            catalog,
            1,
            flake_pruned=True,
            flake_pruned_tests=("tests/test_n1.py::test_flaky",),
        )

        assert queue.item_severity(stored(catalog, 1)) == 1


def test_an_unknown_leak_flag_rates_nothing_by_itself(tmp_path: Path) -> None:
    # Severity reads the flags the MVP defines; an unknown future flag adds no severity
    # until this table names it, rather than guessing one.
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("statement_leak"))

        assert queue.item_severity(stored(catalog, 1)) == 0


def test_an_item_whose_gold_patch_holds_a_test_rates_severity_1(tmp_path: Path) -> None:
    # COLLECTOR 12: the test the grader runs may be the agent's to write.
    with FileCatalog(tmp_path) as catalog:
        store_pending(catalog, 1, inline_tests=("src/mod.py",))

        assert queue.item_severity(stored(catalog, 1)) == 1


def test_the_cli_reports_the_severity_of_the_queue_and_one_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record_with_leaks("unclosed_html_comment"))

    assert main(["review", "list", "--config", str(config)]) == 0
    assert "severity 2" in capsys.readouterr().out

    capsys.readouterr()
    assert main(["review", "show", pending_id(1), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["severity"] == 2


def test_review_show_names_the_tests_inside_the_gold_patch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 1, inline_tests=("src/refund.py", "src/gateway.py"))

    assert main(["review", "show", pending_id(1), "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "tests inside the gold patch: src/refund.py, src/gateway.py" in out

    capsys.readouterr()
    assert main(["review", "show", pending_id(1), "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view.get("inline_tests") == ["src/refund.py", "src/gateway.py"]


def test_review_show_says_the_gold_patch_holds_no_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 1)

    assert main(["review", "show", pending_id(1), "--config", str(config)]) == 0
    assert "tests inside the gold patch: -" in capsys.readouterr().out


def test_an_item_whose_gold_patch_holds_a_test_needs_a_bucket_and_a_brief(tmp_path: Path) -> None:
    # Severity 1 approves only with a bucket and a brief, as for any flag above zero.
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1, inline_tests=("src/mod.py",))

        with pytest.raises(ApprovalRequirements) as excinfo:
            queue.approve(catalog, task_id, reviewer=REVIEWER, decided_at=DECIDED)
        assert "severity 1" in str(excinfo.value)

        admitted = queue.approve(
            catalog, task_id, reviewer=REVIEWER, bucket="1_4_h", brief=BRIEF, decided_at=DECIDED
        )
        assert admitted.admission_status is AdmissionStatus.ADMITTED


# --- reject and request-changes: verdicts and their audit rows -----------------------------------

DECIDED = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
NOTE = "the statement never says the refund window is measured in days"


def test_a_reject_moves_the_item_to_rejected_as_review_rejected(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        rejected = queue.reject(
            catalog, task_id, reviewer=REVIEWER, reason=REASON, decided_at=DECIDED
        )

        assert rejected.admission_status is AdmissionStatus.REJECTED
        assert rejected.rejection_code == "review_rejected"
        assert rejected.collected_at == COLLECTED  # the first collection is the record's
        assert rejected.updated_at > COLLECTED


def test_a_reject_writes_one_audit_row_with_the_reviewer_and_the_reason(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        queue.reject(catalog, task_id, reviewer=REVIEWER, reason=REASON, decided_at=DECIDED)

        verdicts = catalog.review_verdicts(task_id)
        assert len(verdicts) == 1
        verdict = verdicts[0]
        assert (verdict.reviewer, verdict.verdict) == (REVIEWER, "reject")
        assert verdict.reasons == (REASON,)
        assert verdict.pruned_tests == ()
        assert verdict.decided_at == DECIDED  # the aware instant the reviewer decided at


@pytest.mark.parametrize("verb", ["reject", "request_changes"])
def test_a_blank_verdict_text_is_refused_and_writes_nothing(tmp_path: Path, verb: str) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ReviewError):
            _decide(catalog, verb, task_id, "   ")

        item = stored(catalog, 1)
        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert item.rejection_code is None
        assert catalog.review_verdicts(task_id) == ()


def test_a_request_changes_keeps_the_item_pending_and_records_the_note(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        item = queue.request_changes(
            catalog, task_id, reviewer=REVIEWER, note=NOTE, decided_at=DECIDED
        )

        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        verdicts = catalog.review_verdicts(task_id)
        assert len(verdicts) == 1
        assert verdicts[0].verdict == "request_changes"
        assert (verdicts[0].reviewer, verdicts[0].reasons) == (REVIEWER, (NOTE,))
        assert verdicts[0].decided_at == DECIDED


def test_a_verdict_is_listed_in_the_items_json_view(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
        queue.reject(catalog, task_id, reviewer=REVIEWER, reason=REASON, decided_at=DECIDED)

    assert main(["review", "show", task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["admission_status"] == "rejected"
    assert view["verdicts"] == [
        {
            "reviewer": REVIEWER,
            "verdict": "reject",
            "reasons": [REASON],
            "pruned_tests": [],
            "decided_at": DECIDED.isoformat(),
        }
    ]


def test_the_cli_rejects_a_pending_item_and_refuses_a_blank_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        assert (
            main(
                [
                    "review",
                    "reject",
                    task_id,
                    "--config",
                    str(config),
                    "--reviewer",
                    REVIEWER,
                    "--reason",
                    REASON,
                ]
            )
            == 0
        )
        assert f"{task_id}: rejected (review_rejected)" in capsys.readouterr().out
        with FileCatalog(tmp_path / "catalog") as again:
            item = again.get_record(task_id)
            assert item is not None and item.admission_status is AdmissionStatus.REJECTED
            assert item is not None and item.rejection_code == "review_rejected"

        # a blank note on a still-pending item is a refused verdict, not a usage error
        other = store_pending(catalog, 2)
        capsys.readouterr()
        assert (
            main(
                [
                    "review",
                    "request-changes",
                    other,
                    "--config",
                    str(config),
                    "--reviewer",
                    REVIEWER,
                    "--note",
                    "  ",
                ]
            )
            == 2
        )
        err = capsys.readouterr().err
        assert "assay:" in err and "request_changes" in err
        with FileCatalog(tmp_path / "catalog") as again:
            assert again.get_record(other) is not None
            assert again.review_verdicts(other) == ()


# --- approve: severity decides what the reviewer must carry --------------------------------------

BRIEF = "Expected behaviour: the refund retries twice, then surfaces the gateway error."


def test_a_severity_zero_item_is_admitted_without_a_bucket_or_a_brief(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        # As assemble builds it: no human label until a reviewer sets one.
        task_id = store_pending(catalog, 1, difficulty=Difficulty(size="s"))

        admitted = queue.approve(catalog, task_id, reviewer=REVIEWER, decided_at=DECIDED)

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.rejection_code is None
        assert admitted.difficulty.human_bucket is None  # nothing was labelled
        assert admitted.difficulty.human_origin is None
        assert admitted.requirements_brief is None
        assert admitted.verification_tier is VerificationTier.REVIEWED
        verdicts = catalog.review_verdicts(task_id)
        assert len(verdicts) == 1
        assert (verdicts[0].verdict, verdicts[0].reviewer, verdicts[0].reasons) == (
            "approve",
            REVIEWER,
            (),
        )
        assert verdicts[0].decided_at == DECIDED


def test_a_severity_zero_item_still_stores_a_bucket_and_brief_when_given(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        admitted = queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            bucket="15_min_1_h",
            brief=f"  {BRIEF}\n",
            decided_at=DECIDED,
        )

        assert admitted.difficulty.human_bucket == "15_min_1_h"
        assert admitted.difficulty.human_origin == "estimated"
        assert admitted.difficulty.human_minutes == 30  # the bucket's representative minutes
        assert admitted.requirements_brief == BRIEF  # stripped
        assert admitted.verification_tier is VerificationTier.REVIEWED


def test_an_unknown_bucket_is_refused_even_on_a_severity_zero_item(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            queue.approve(
                catalog, task_id, reviewer=REVIEWER, bucket="hours", brief=BRIEF, decided_at=DECIDED
            )
        assert isinstance(excinfo.value, ApprovalRequirements)
        item = stored(catalog, 1)
        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_a_blank_brief_is_refused(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                bucket="1_4_h",
                brief=" \n\t",
                decided_at=DECIDED,
            )
        assert isinstance(excinfo.value, ApprovalRequirements)
        assert stored(catalog, 1).admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(task_id) == ()


def test_a_severity_above_zero_needs_a_bucket_and_a_brief(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))

        with pytest.raises((ReviewError, CatalogError)) as missing_bucket:
            queue.approve(
                catalog, pending_id(1), reviewer=REVIEWER, brief=BRIEF, decided_at=DECIDED
            )
        assert isinstance(missing_bucket.value, ApprovalRequirements)

        with pytest.raises((ReviewError, CatalogError)) as missing_brief:
            queue.approve(
                catalog, pending_id(1), reviewer=REVIEWER, bucket="1_4_h", decided_at=DECIDED
            )
        assert isinstance(missing_brief.value, ApprovalRequirements)

        item = stored(catalog, 1)
        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(pending_id(1)) == ()


def test_a_severity_above_zero_admits_with_the_bucket_and_the_brief(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_record(record_with_leaks("unclosed_html_comment"))

        admitted = queue.approve(
            catalog,
            pending_id(1),
            reviewer=REVIEWER,
            bucket="over_4_h",
            brief=BRIEF,
            decided_at=DECIDED,
        )

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.difficulty.human_bucket == "over_4_h"
        assert admitted.difficulty.human_origin == "estimated"
        assert admitted.difficulty.human_minutes == 300  # this bucket's representative
        assert admitted.requirements_brief == BRIEF
        assert admitted.verification_tier is VerificationTier.REVIEWED


def test_the_under_15_min_bucket_records_ten_minutes(tmp_path: Path) -> None:
    """Pin (bucket table): an `under_15_min` approve records its representative 10
    minutes — the one bucket value no test asserted, so a 10 -> 11 typo would ship."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(catalog, 1)

        admitted = queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            bucket="under_15_min",
            brief=BRIEF,
            decided_at=DECIDED,
        )

        assert admitted.difficulty.human_bucket == "under_15_min"
        assert admitted.difficulty.human_minutes == 10
        assert admitted.requirements_brief == BRIEF


# --- pruning fail-to-pass tests on an approve -----------------------------------------------------

PRUNE_REASON = "the test asserts an unstated retry count; the statement never mentions it"
F2P_A = "tests/test_refund.py::test_retry_twice"
F2P_B = "tests/test_refund.py::test_retry_reports"
F2P_C = "tests/test_refund.py::test_retry_gives_up"


def three_f2p(catalog: FileCatalog) -> str:
    """A pending item whose fail-to-pass list holds three tests, pruned nowhere yet."""
    return store_pending(
        catalog,
        1,
        fail_to_pass=(F2P_A, F2P_B, F2P_C),
        difficulty=Difficulty(size="s"),
    )


def test_a_prune_without_a_reason_is_refused(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)

        with pytest.raises((ReviewError, CatalogError)) as no_reason:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(F2P_A,),
                decided_at=DECIDED,
            )
        assert isinstance(no_reason.value, PruneNotAllowed)

        with pytest.raises((ReviewError, CatalogError)) as blank_reason:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(F2P_A,),
                prune_reason="  ",
                decided_at=DECIDED,
            )
        assert isinstance(blank_reason.value, PruneNotAllowed)

        item = stored(catalog, 1)
        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert item.fail_to_pass == (F2P_A, F2P_B, F2P_C)
        assert catalog.review_verdicts(task_id) == ()


def test_a_prune_of_a_test_outside_the_fail_to_pass_list_is_refused(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)

        with pytest.raises((ReviewError, CatalogError)) as pass_to_pass:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=("tests/test_refund.py::test_success",),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        assert isinstance(pass_to_pass.value, PruneNotAllowed)

        with pytest.raises((ReviewError, CatalogError)) as unknown:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=("tests/test_refund.py::test_never_existed",),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        assert isinstance(unknown.value, PruneNotAllowed)

        assert stored(catalog, 1).fail_to_pass == (F2P_A, F2P_B, F2P_C)
        assert catalog.review_verdicts(task_id) == ()


def test_pruning_every_fail_to_pass_test_is_refused(tmp_path: Path) -> None:
    # A task with no fail-to-pass test is no task: the reviewer rejects instead.
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)

        with pytest.raises((ReviewError, CatalogError)) as excinfo:
            queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(F2P_A, F2P_B, F2P_C),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        assert isinstance(excinfo.value, PruneNotAllowed)

        item = stored(catalog, 1)
        assert item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert item.fail_to_pass == (F2P_A, F2P_B, F2P_C)
        assert catalog.review_verdicts(task_id) == ()


def test_a_prune_list_that_repeats_every_test_is_still_a_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Repeating every F2P id through `--prune-f2p` prunes everything: the duplicate
    must not carry the count past the never-all guard (and must not traceback)."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = three_f2p(catalog)

    rc = _exit_code(
        [
            "review",
            "approve",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--prune-f2p",
            F2P_A,
            "--prune-f2p",
            F2P_B,
            "--prune-f2p",
            F2P_C,
            "--prune-f2p",
            F2P_C,
            "--reason",
            PRUNE_REASON,
        ]
    )

    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("assay:") and err.count("\n") == 1
    with FileCatalog(tmp_path / "catalog") as catalog:
        item = catalog.get_record(task_id)
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert item is not None and item.fail_to_pass == (F2P_A, F2P_B, F2P_C)
        assert catalog.review_verdicts(task_id) == ()


def test_a_duplicated_prune_id_is_deduped_before_the_guards_and_the_audit_row(
    tmp_path: Path,
) -> None:
    """(a, a) against an F2P list of (a, b) prunes a once and keeps b: the duplicate
    is dropped, order-preserving, before the never-all guard counts and before the
    audit row is written."""
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(
            catalog, 1, fail_to_pass=(F2P_A, F2P_B), difficulty=Difficulty(size="s")
        )
        try:
            admitted = queue.approve(
                catalog,
                task_id,
                reviewer=REVIEWER,
                prune_f2p=(F2P_A, F2P_A),
                prune_reason=PRUNE_REASON,
                decided_at=DECIDED,
            )
        except ReviewError as error:
            pytest.fail(f"the duplicated prune of one test was refused, not accepted: {error}")

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.fail_to_pass == (F2P_B,)
        assert admitted.review_pruned_tests == (F2P_A,)
        (verdict,) = catalog.review_verdicts(task_id)
        assert verdict.pruned_tests == (F2P_A,)  # the id once, not twice


def test_an_approve_with_a_prune_updates_the_record_and_the_audit_row(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as catalog:
        task_id = three_f2p(catalog)

        admitted = queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            prune_f2p=(F2P_B,),
            prune_reason=PRUNE_REASON,
            decided_at=DECIDED,
        )

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.fail_to_pass == (F2P_A, F2P_C)  # the order of the rest is kept
        assert admitted.review_pruned_tests == (F2P_B,)
        assert admitted.verification_tier is VerificationTier.REVIEWED_PRUNED
        (verdict,) = catalog.review_verdicts(task_id)
        assert verdict.pruned_tests == (F2P_B,)
        assert verdict.reasons == (PRUNE_REASON,)


def test_a_flake_pruned_item_is_admitted_as_reviewed_pruned(tmp_path: Path) -> None:
    # E7's routing: a flake-pruned record waits in the queue; its severity is 1, so
    # the approve carries the bucket and the brief, and the tier says it was pruned.
    with FileCatalog(tmp_path) as catalog:
        task_id = store_pending(
            catalog,
            1,
            flake_pruned=True,
            flake_pruned_tests=("tests/test_n1.py::test_flaky",),
            difficulty=Difficulty(size="s"),
        )

        admitted = queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            bucket="1_4_h",
            brief=BRIEF,
            decided_at=DECIDED,
        )

        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.verification_tier is VerificationTier.REVIEWED_PRUNED
        assert admitted.review_pruned_tests == ()


def test_a_pruned_admission_shows_in_the_items_json_view(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = three_f2p(catalog)
        queue.approve(
            catalog,
            task_id,
            reviewer=REVIEWER,
            prune_f2p=(F2P_B,),
            prune_reason=PRUNE_REASON,
            decided_at=DECIDED,
        )

    assert main(["review", "show", task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["verification_tier"] == "reviewed_pruned"
    assert view["review_pruned_tests"] == [F2P_B]
    assert view["fail_to_pass"] == [F2P_A, F2P_C]
    assert view["difficulty"]["human_bucket"] is None  # no bucket was required or given


# --- the CLI: dispatch and exit codes ------------------------------------------------------------


def test_the_review_commands_are_listed_in_the_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as top:
        main(["--help"])
    assert top.value.code == 0
    assert "review" in capsys.readouterr().out

    with pytest.raises(SystemExit) as sub:
        main(["review", "--help"])
    assert sub.value.code == 0
    out = capsys.readouterr().out
    for name in (
        "list",
        "show",
        "approve",
        "reject",
        "request-changes",
        "edit-statement",
        "show-statement",
    ):
        assert name in out


def test_review_without_a_subcommand_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["review"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "usage" in out.err.lower()


def test_review_without_a_config_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["review", "list"])
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "--config" in out.err


def test_a_verdict_without_a_reviewer_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "review",
                "reject",
                pending_id(1),
                "--config",
                str(config),
                "--reason",
                REASON,
            ]
        )
    out = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "--reviewer" in out.err


def test_review_list_json_lists_the_queue_with_stable_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 2)
        store_pending(catalog, 1)

    assert main(["review", "list", "--config", str(config), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["count"] == 2
    assert [item["task_id"] for item in report["items"]] == [pending_id(1), pending_id(2)]
    assert "severity" in report["items"][0]
    assert "verdicts" in report["items"][0]


def test_review_show_of_an_unknown_id_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)

    rc = main(["review", "show", pending_id(1), "--config", str(config)])

    assert rc == 1
    assert pending_id(1) in capsys.readouterr().err


def test_an_approve_reads_the_brief_from_a_file_and_refuses_a_double_brief(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))
    brief_path = tmp_path / "brief.txt"
    brief_path.write_text(f"{BRIEF}\n", encoding="utf-8")

    assert (
        main(
            [
                "review",
                "approve",
                pending_id(1),
                "--config",
                str(config),
                "--reviewer",
                REVIEWER,
                "--bucket",
                "1_4_h",
                "--brief-file",
                str(brief_path),
            ]
        )
        == 0
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        admitted = catalog.get_record(pending_id(1))
        assert admitted is not None
        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.requirements_brief == BRIEF  # the file's trailing newline is gone
        assert admitted.difficulty.human_bucket == "1_4_h"
    assert "reviewed" in capsys.readouterr().out

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "review",
                "approve",
                pending_id(1),
                "--config",
                str(config),
                "--reviewer",
                REVIEWER,
                "--brief",
                BRIEF,
                "--brief-file",
                str(brief_path),
            ]
        )
    assert excinfo.value.code == 1


def test_a_refused_verdict_exits_2_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        catalog.upsert_record(record_with_leaks("html_comment"))

        # severity 1 with neither bucket nor brief: refused, nothing written
        assert (
            main(
                [
                    "review",
                    "approve",
                    pending_id(1),
                    "--config",
                    str(config),
                    "--reviewer",
                    REVIEWER,
                ]
            )
            == 2
        )
        # The refusal names the first missing requirement: the bucket.
        err = capsys.readouterr().err
        assert "bucket" in err
        item = catalog.get_record(pending_id(1))
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(pending_id(1)) == ()

        # a decided item takes no second verdict
        assert (
            main(
                [
                    "review",
                    "approve",
                    pending_id(1),
                    "--config",
                    str(config),
                    "--reviewer",
                    REVIEWER,
                    "--bucket",
                    "1_4_h",
                    "--brief",
                    BRIEF,
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert (
            main(
                [
                    "review",
                    "approve",
                    pending_id(1),
                    "--config",
                    str(config),
                    "--reviewer",
                    "another-reviewer",
                    "--bucket",
                    "1_4_h",
                    "--brief",
                    BRIEF,
                ]
            )
            == 2
        )
        with FileCatalog(tmp_path / "catalog") as again:
            assert again.get_record(pending_id(1)) is not None
            assert len(again.review_verdicts(pending_id(1))) == 1


# --- the CLI refuses bad input instead of tracebacking (E8-fix) -----------------------------------


def _exit_code(args: list[str]) -> int:
    """`main`'s exit code. An escaping exception is not a CLI exit code, so it fails
    here, as the assertion it is: a refused input must be a one-line message."""
    try:
        return main(args)
    except Exception as error:  # noqa: BLE001 - the message names what escaped
        pytest.fail(f"the CLI raised {type(error).__name__}: {error}")


@pytest.mark.parametrize(
    ("verb", "task_id", "extra"),
    [
        pytest.param(
            "reject", pending_id(1), ["--reviewer", REVIEWER, "--reason", ""], id="empty-reason"
        ),
        pytest.param(
            "request-changes",
            pending_id(1),
            ["--reviewer", REVIEWER, "--note", ""],
            id="empty-note",
        ),
        pytest.param("approve", pending_id(1), ["--reviewer", ""], id="empty-reviewer"),
        pytest.param(
            "reject", pending_id(1), ["--reviewer", "   ", "--reason", REASON], id="blank-reviewer"
        ),
        pytest.param("approve", "", ["--reviewer", REVIEWER], id="empty-task-id"),
        pytest.param(
            "request-changes",
            "../../etc/passwd",
            ["--reviewer", REVIEWER, "--note", NOTE],
            id="path-like-task-id",
        ),
    ],
)
def test_a_bad_verdict_input_exits_2_and_writes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    verb: str,
    task_id: str,
    extra: list[str],
) -> None:
    """A verdict the review layer cannot record - blank reviewer, blank reason or
    note, or an id that is no task id - exits 2 with one line and writes nothing:
    no status move, no audit row."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 1)

    rc = _exit_code(["review", verb, task_id, "--config", str(config), *extra])

    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("assay:") and err.count("\n") == 1
    with FileCatalog(tmp_path / "catalog") as catalog:
        item = catalog.get_record(pending_id(1))
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(pending_id(1)) == ()
        assert catalog.review_verdicts(task_id) == ()


def test_an_undecodable_brief_file_is_a_refusal_naming_the_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--brief-file` that is not UTF-8 is refused with one line naming the file,
    not a UnicodeDecodeError traceback."""
    config = write_config(tmp_path)
    bad = tmp_path / "brief.bin"
    bad.write_bytes(b"\xff\xfe not utf-8 \x80")
    with FileCatalog(tmp_path / "catalog") as catalog:
        store_pending(catalog, 1)

    rc = _exit_code(
        [
            "review",
            "approve",
            pending_id(1),
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--brief-file",
            str(bad),
        ]
    )

    err = capsys.readouterr().err
    assert rc == 2
    assert err.startswith("assay:") and err.count("\n") == 1
    assert str(bad) in err
    with FileCatalog(tmp_path / "catalog") as catalog:
        item = catalog.get_record(pending_id(1))
        assert item is not None and item.admission_status is AdmissionStatus.PENDING_REVIEW
        assert catalog.review_verdicts(pending_id(1)) == ()


# --- reviewer free text is scrubbed of credential values (E8-fix) ---------------------------------

FAKE_TOKEN = "ghp_CANARYcanaryCANARYcanary0123456789"


def _token_config(tmp_path: Path) -> Path:
    """A collector YAML whose one source resolves ASSAY_REVIEW_TOKEN: the variable a
    review run scrubs free text against, the way a collect run carries its journal."""
    return write_config(
        tmp_path,
        sources=[
            source_entry(
                "a",
                "acme/payments-core",
                auth={"method": "token", "token_env": "ASSAY_REVIEW_TOKEN"},
            )
        ],
    )


@pytest.mark.parametrize("field", ["brief", "brief-file", "reason", "prune-reason", "note"])
def test_a_credential_in_reviewer_text_is_stored_scrubbed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    """The reviewer's free text runs through the E4 scrubber before it is stored: a
    credential value pasted into a brief, a brief file, a reason or a note reaches
    the record, the audit row and `review show --json` only scrubbed."""
    monkeypatch.setenv("ASSAY_REVIEW_TOKEN", FAKE_TOKEN)
    config = _token_config(tmp_path)
    brief_file = tmp_path / "brief.txt"
    brief_file.write_text(f"expected: retries; {FAKE_TOKEN}\n", encoding="utf-8")
    with FileCatalog(tmp_path / "catalog") as catalog:
        if field == "prune-reason":
            task_id = store_pending(
                catalog, 1, fail_to_pass=(F2P_A, F2P_B), difficulty=Difficulty(size="s")
            )
        else:
            task_id = store_pending(catalog, 1)

    if field == "brief":
        args = [
            "review",
            "approve",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--brief",
            f"retries then {FAKE_TOKEN} surfaces",
        ]
    elif field == "brief-file":
        args = [
            "review",
            "approve",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--brief-file",
            str(brief_file),
        ]
    elif field == "reason":
        args = [
            "review",
            "reject",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--reason",
            f"the statement leaks {FAKE_TOKEN}",
        ]
    elif field == "prune-reason":
        args = [
            "review",
            "approve",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--prune-f2p",
            F2P_A,
            "--reason",
            f"unstable across runs: {FAKE_TOKEN}",
        ]
    else:
        args = [
            "review",
            "request-changes",
            task_id,
            "--config",
            str(config),
            "--reviewer",
            REVIEWER,
            "--note",
            f"see {FAKE_TOKEN} in the statement",
        ]

    assert main(args) == 0

    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(task_id)
        assert record is not None
        (verdict,) = catalog.review_verdicts(task_id)
        if field in ("brief", "brief-file"):
            brief = record.requirements_brief
            assert brief is not None and FAKE_TOKEN not in brief and "***" in brief
        else:
            assert record.requirements_brief is None
            assert len(verdict.reasons) == 1
            assert FAKE_TOKEN not in verdict.reasons[0] and "***" in verdict.reasons[0]

    capsys.readouterr()
    assert main(["review", "show", task_id, "--config", str(config), "--json"]) == 0
    assert FAKE_TOKEN not in capsys.readouterr().out

    blob = b"".join(p.read_bytes() for p in (tmp_path / "catalog").rglob("*") if p.is_file())
    assert FAKE_TOKEN.encode("utf-8") not in blob


# --- end to end: a flake-pruned collect run through the queue -------------------------------------


def test_a_flake_pruned_record_from_a_collect_run_is_approved_as_reviewed_pruned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Collect routes a flake-pruned candidate to the queue; the reviewer's approve
    admits it with the bucket and the brief, and the tier says it was pruned."""
    history = History(git_repo)
    history.land(
        1,
        files={
            "tests/test_n1.py": (
                "def test_gated(): ...\n\ndef test_stays(): ...\n\ndef test_flaky(): ...\n"
            ),
            "src/mod1.py": "N = 1\n",
        },
    )
    config = write_config(
        tmp_path,
        sources=[source_entry("a", "acme/payments-core")],
        flake_policy="test",
    )
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(flaky_module_script(1)))

    assert main(["collect", "--config", str(config)]) == 0
    task_id = "github:acme/payments-core:1"
    with FileCatalog(tmp_path / "catalog") as catalog:
        pended = catalog.get_record(task_id)
        assert pended is not None
        assert pended.admission_status is AdmissionStatus.PENDING_REVIEW
        assert pended.flake_pruned is True
        assert pended.verification_tier is None

    capsys.readouterr()
    assert (
        main(
            [
                "review",
                "approve",
                task_id,
                "--config",
                str(config),
                "--reviewer",
                REVIEWER,
                "--bucket",
                "1_4_h",
                "--brief",
                BRIEF,
            ]
        )
        == 0
    )
    with FileCatalog(tmp_path / "catalog") as catalog:
        admitted = catalog.get_record(task_id)
        assert admitted is not None
        assert admitted.admission_status is AdmissionStatus.ADMITTED
        assert admitted.verification_tier is VerificationTier.REVIEWED_PRUNED
        assert admitted.difficulty.human_bucket == "1_4_h"
        assert admitted.difficulty.human_origin == "estimated"
        assert admitted.requirements_brief == BRIEF
        assert admitted.flake_pruned_tests == ("tests/test_n1.py::test_flaky",)
        assert admitted.review_pruned_tests == ()
    assert "reviewed_pruned" in capsys.readouterr().out


def test_a_broken_config_is_a_config_error_for_the_review_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A YAML the loader refuses exits 1 for review, as it does for collect."""
    # An inline credential is refused at load, before the catalog is opened.
    config = tmp_path / "collector.yaml"
    config.write_text(
        "schema_version: 1\n"
        "collector_version: 0.1.0\n"
        f"catalog: file://{tmp_path / 'catalog'}\n"
        "sources: [{id: a, provider: github, repo: acme/a, visibility: public, tenant: t,"
        " default_branch: main, issue_tracker: {type: none},"
        " auth: {method: token, token_env: sk-live-0123456789},"
        " environment: {image: img:1, test_cmd: [pytest]}}]\n",
        encoding="utf-8",
    )

    rc = main(["review", "list", "--config", str(config)])

    assert rc == 1
    assert "token_env" in capsys.readouterr().err


# --- pins from the mutation round -----------------------------------------------------------------


def test_a_refusal_names_why_the_item_took_no_verdict(tmp_path: Path) -> None:
    """Pin (store guard): the three refusal shapes stay distinguishable — a decision
    row, a missing id and a decided record each say which one it was; collapsing the
    guards makes every refusal read like a missing item."""
    with FileCatalog(tmp_path) as catalog:
        decided = store_pending(catalog, 1)
        decided_row = make_record(decided, "payments-core", collected_at=COLLECTED)
        catalog.upsert_record(decided_row)
        catalog.record_decision(
            pending_id(2),
            source_id="payments-core",
            outcome="skipped",
            code="not_merged",
            stage="gate",
            collector_version=STAMP[0],
            config_hash=STAMP[1],
        )

        with pytest.raises(NotPendingReview, match="decision row"):
            queue.approve(catalog, pending_id(2), reviewer=REVIEWER, bucket="1_4_h", brief=BRIEF)
        with pytest.raises(NotPendingReview, match="no such item"):
            queue.reject(catalog, pending_id(3), reviewer=REVIEWER, reason=REASON)
        with pytest.raises(NotPendingReview, match="not pending_review"):
            queue.reject(catalog, decided, reviewer=REVIEWER, reason=REASON)


def test_two_verdicts_on_one_item_are_listed_oldest_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pin (store reader): two request-changes notes are legal and come back oldest
    first, in the store's rows and in the item's JSON view alike."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
        queue.request_changes(
            catalog, task_id, reviewer="first-reviewer", note=NOTE, decided_at=DECIDED
        )
        queue.request_changes(
            catalog,
            task_id,
            reviewer="second-reviewer",
            note="and the tests assert an unstated retry count",
            decided_at=DECIDED + timedelta(hours=1),
        )

        verdicts = catalog.review_verdicts(task_id)
        assert [v.reviewer for v in verdicts] == ["first-reviewer", "second-reviewer"]
        assert verdicts[1].verdict == "request_changes"

    assert main(["review", "show", task_id, "--config", str(config), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert [v["reviewer"] for v in view["verdicts"]] == ["first-reviewer", "second-reviewer"]
