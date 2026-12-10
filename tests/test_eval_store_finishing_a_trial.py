"""What a finished trial keeps, and what ``trials`` reads back of a run and its arms.

A finished trial's row holds its outcome, its score, its error, when it finished, the
seconds and tokens it spent, the counts its grading gave, the refs of its patch and its
logs, the flags and the signal its harness raised, and the ref of the statement it was
planned against. Finishing a trial that is done keeps the result it has and refuses
another by name; a finish of a retried trial replaces what the former finish kept of the
sandbox's refusals. ``trials`` reads the rows back, a run's in the order they were
planned and one arm's in that same order, and only that arm's.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_edit_statement import TASK_ID, open_catalog, stored
from test_eval_store import _seed_run

from assay.catalog.store import FileCatalog
from assay.eval.sandbox.base import EgressDenial, EgressDenials
from assay.eval.store import EvalStore, EvalStoreError
from assay.types import Outcome


def test_a_finished_trial_keeps_every_field_its_sandbox_reported(tmp_path: Path) -> None:
    # The row a finish writes holds the whole result: the outcome and its score, the
    # error, the seconds and tokens it spent, the counts its grading gave, the refs of
    # its patch and its logs, the flags and the signal its harness raised. What finishing
    # returns is the row as it is stored, and the run's other trials are untouched by it.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        trial, other = store.plan_trials("run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0)])

        done = store.finish_trial(
            trial.trial_id,
            "timeout",
            error_code="agent_timeout",
            agent_wall_seconds=41.5,
            agent_exit_code=None,
            f2p_passed=3,
            f2p_total=4,
            p2p_passed=7,
            p2p_total=7,
            input_tokens=120_000,
            output_tokens=8_400,
            patch_ref="sha256:" + "ee07" * 16,
            agent_log_ref="sha256:" + "cafe" * 16,
            grade_log_ref="sha256:" + "beef" * 16,
            flags=("egress_denied", "provider_limit_seen"),
            provider_signal="provider_limit",
        )

        assert done.status == "done"
        assert (done.outcome, done.score, done.error_code) == ("timeout", 0, "agent_timeout")
        assert done.agent_wall_seconds == 41.5
        assert done.agent_exit_code is None
        assert (done.f2p_passed, done.f2p_total, done.p2p_passed, done.p2p_total) == (3, 4, 7, 7)
        assert (done.input_tokens, done.output_tokens) == (120_000, 8_400)
        assert done.egress_denied == 0
        assert done.patch_ref == "sha256:" + "ee07" * 16
        assert done.agent_log_ref == "sha256:" + "cafe" * 16
        assert done.grade_log_ref == "sha256:" + "beef" * 16
        assert done.flags == ("egress_denied", "provider_limit_seen")
        assert done.provider_signal == "provider_limit"
        assert done.finished_at is not None

        rows = store.trials("run-1")
        assert [row.trial_id for row in rows] == [trial.trial_id, other.trial_id], rows
        assert rows[0] == done, (rows[0], done)
        untouched = rows[1]
        assert (untouched.status, untouched.outcome, untouched.score) == ("pending", None, None)


def test_finishing_an_unknown_trial_is_refused_and_names_it(tmp_path: Path) -> None:
    # A caller that finishes a trial the store never planned is refused, and the refusal
    # names the trial id it was asked for: a resume then knows which of its rows was lost.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)

        with pytest.raises(EvalStoreError) as exc_info:
            store.finish_trial("no-such-trial", Outcome.PASSED)

        assert str(exc_info.value) == "unknown trial: 'no-such-trial'", str(exc_info.value)


def test_a_trial_already_finished_keeps_its_result_and_refuses_another_outcome_by_name(
    tmp_path: Path,
) -> None:
    # A trial that is done is finished once: a second finish with another outcome would
    # erase a recorded result, so it is refused, and the refusal names the trial, the
    # outcome it was finished as and the one it was asked to change to. Refused means the
    # stored result is exactly the first finish's.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])
        done = store.finish_trial(trial.trial_id, Outcome.PASSED, f2p_passed=1, f2p_total=1)

        with pytest.raises(EvalStoreError) as exc_info:
            store.finish_trial(trial.trial_id, Outcome.FAILED_TESTS, f2p_passed=0, f2p_total=1)

        assert str(exc_info.value) == (
            f"trial {trial.trial_id!r} already finished as 'passed';"
            f" cannot change to 'failed_tests'"
        ), str(exc_info.value)
        (row,) = store.trials("run-1")
        assert row == done, (row, done)


def test_a_finished_trial_still_keeps_the_ref_of_the_statement_it_planned_against(
    tmp_path: Path,
) -> None:
    # Finishing rewrites the row's result, never the statement the trial was planned
    # against: a run stays reproducible from what it recorded, whatever the task holds now.
    with open_catalog(tmp_path) as catalog:
        planned = stored(catalog).problem_statement_ref
        store = EvalStore(catalog)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", TASK_ID, 0)])

        done = store.finish_trial(trial.trial_id, "passed", f2p_passed=1, f2p_total=1)

        assert done.statement_ref == planned, (done.statement_ref, planned)
        assert [(one.task_id, one.epoch, one.statement_ref) for one in store.trials("run-1")] == [
            (TASK_ID, 0, planned)
        ]


def test_a_finish_replaces_what_a_former_finish_kept_of_the_sandbox_s_refusals(
    tmp_path: Path,
) -> None:
    # A retried trial's refusals belong to the result they came with: finishing again
    # keeps what this finish brings and nothing of the former one. The trial's count is
    # of every refusal, the ones the sandbox counted beyond those it kept included; the
    # rows they stand for carry their count and no host, port or binary to be named by.
    at = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    refused = EgressDenial(at, "example.com", 443, "transparent_tcp_policy_denied", "/bin/a")
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "t1", 0)])

        first = store.finish_trial(
            trial.trial_id, "infra_error", error_code="sandbox_infra", denials=(refused,)
        )
        assert first.egress_denied == 1, first.egress_denied
        (row,) = store.denials("run-1")
        assert (row.trial_id, row.arm_id, row.task_id, row.epoch) == (
            trial.trial_id,
            "arm-a",
            "t1",
            0,
        )
        assert row.denial == refused, (row.denial, refused)

        store.requeue_trial(trial.trial_id)
        assert store.denials("run-1") == ()
        kept = (EgressDenial(at, "httpbin.org", 0, "policy_dns_ineligible"),)
        counted = EgressDenials(kept, (("policy_dns_ineligible", 4),))
        again = store.finish_trial(trial.trial_id, "failed_tests", denials=counted)
        assert again.egress_denied == 4, again.egress_denied
        rows = store.denials("run-1")
        # The one kept is kept as it is; the three it counted beyond it stand in one row
        # that names no host, port or binary, and says how many they are.
        assert [
            (one.denial.host, one.denial.port, one.denial.reason, one.denial.count) for one in rows
        ] == [
            ("httpbin.org", 0, "policy_dns_ineligible", 1),
            ("", 0, "policy_dns_ineligible", 3),
        ]


def test_an_arm_s_trials_come_back_in_the_order_planned_and_no_other_arm_s(
    tmp_path: Path,
) -> None:
    # Every trial of a run is read back in the order it was planned; an arm's trials in
    # that same order and only that arm's: a report reads an arm's trials by position.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (arm_a,) = store.arms("run-1")
        store.add_arm(replace(arm_a, arm_id="arm-b", model="m2"))
        planned = store.plan_trials(
            "run-1",
            [("arm-a", "t1", 0), ("arm-b", "t2", 0), ("arm-a", "t3", 0), ("arm-b", "t2", 1)],
        )

        assert [one.task_id for one in store.trials("run-1")] == ["t1", "t2", "t3", "t2"]
        assert store.trials("run-1", "arm-a") == tuple(
            one for one in planned if one.arm_id == "arm-a"
        )
        assert [(one.task_id, one.epoch) for one in store.trials("run-1", "arm-b")] == [
            ("t2", 0),
            ("t2", 1),
        ]
