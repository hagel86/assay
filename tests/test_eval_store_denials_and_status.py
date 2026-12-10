"""What EvalStore.run_status counts of a run, and what EvalStore.denials keeps of it.

run_status is the counts a run's status is made of: its trials by status and by outcome, its
walls and its tokens summed over the trials that recorded them, what its trials' sandboxes
were refused in all, and the refusals denials() lists.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_eval_store import _seed_run

from assay.catalog.store import FileCatalog
from assay.eval.sandbox.base import EgressDenial, EgressDenials
from assay.eval.store import EvalStore, EvalStoreError


def test_run_status_sums_the_run_s_walls_and_tokens_and_counts_its_trials(tmp_path: Path) -> None:
    # Two finished trials and one still running: the totals are the sums over the trials that
    # recorded a figure, a trial with no result yet counts in by_status but not by_outcome,
    # and the same outcome twice is counted twice.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        first, second, third = store.plan_trials(
            "run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0), ("arm-a", "t3", 0)]
        )
        store.finish_trial(
            first.trial_id,
            "passed",
            agent_wall_seconds=1.5,
            input_tokens=10,
            output_tokens=20,
            egress_denied=2,
        )
        store.finish_trial(
            second.trial_id, "passed", agent_wall_seconds=2.25, input_tokens=7, output_tokens=4
        )
        claimed = store.claim_trial("run-1", trial_id=third.trial_id)
        assert claimed is not None and claimed.status == "running", claimed

        status = store.run_status("run-1")
        assert status.run.run_id == "run-1", status.run
        assert dict(status.by_status) == {"done": 2, "running": 1}, dict(status.by_status)
        assert dict(status.by_outcome) == {"passed": 2}, dict(status.by_outcome)
        assert status.total_wall_seconds == pytest.approx(3.75), status.total_wall_seconds
        assert status.total_input_tokens == 17, status.total_input_tokens
        assert status.total_output_tokens == 24, status.total_output_tokens
        assert status.total_egress_denied == 2, status.total_egress_denied


def test_a_run_with_no_trials_yet_counts_nothing(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        status = store.run_status("run-1")
        assert dict(status.by_status) == {}, dict(status.by_status)
        assert dict(status.by_outcome) == {}, dict(status.by_outcome)
        assert status.total_wall_seconds == 0.0, status.total_wall_seconds
        assert status.total_input_tokens == 0, status.total_input_tokens
        assert status.total_output_tokens == 0, status.total_output_tokens
        assert status.total_egress_denied == 0, status.total_egress_denied
        assert status.denials == (), status.denials


def test_denials_keeps_the_kept_refusals_then_the_counted_ones_of_each_trial_in_order(
    tmp_path: Path,
) -> None:
    # Two trials of one run: the rows come in the order the trials were planned, and within
    # a trial in the order its sandbox logged them, the ones it kept as they were, then one
    # row for each reason it counted beyond them, with no host, port or binary and how many
    # it counted. run_status carries the same rows.
    at = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    kept_open = EgressDenial(at, "example.com", 443, "transparent_tcp_policy_denied", "/bin/py")
    kept_dns = EgressDenial(at, "httpbin.org", 0, "policy_dns_ineligible")
    counted = EgressDenials(
        (kept_open, kept_dns),
        # The gateway counts the ones it kept among them: 4 transparent, one kept, is 3 beyond.
        (("transparent_tcp_policy_denied", 4), ("bad_credential", 7)),
    )
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        first, second = store.plan_trials("run-1", [("arm-a", "t1", 0), ("arm-a", "t2", 0)])
        store.finish_trial(first.trial_id, "blocked", denials=counted)
        store.finish_trial(second.trial_id, "failed_tests", denials=(kept_dns,))

        rows = store.denials("run-1")
        assert [
            (r.trial_id, r.arm_id, r.task_id, r.epoch, r.denial.host, r.denial.port, r.denial.count)
            for r in rows
        ] == [
            (first.trial_id, "arm-a", "t1", 0, "example.com", 443, 1),
            (first.trial_id, "arm-a", "t1", 0, "httpbin.org", 0, 1),
            (first.trial_id, "arm-a", "t1", 0, "", 0, 3),
            (first.trial_id, "arm-a", "t1", 0, "", 0, 7),
            (second.trial_id, "arm-a", "t2", 0, "httpbin.org", 0, 1),
        ], rows
        assert [(r.denial.reason, r.denial.binary) for r in rows] == [
            ("transparent_tcp_policy_denied", "/bin/py"),
            ("policy_dns_ineligible", ""),
            ("transparent_tcp_policy_denied", ""),
            ("bad_credential", ""),
            ("policy_dns_ineligible", ""),
        ], rows
        # The ones the sandbox kept are kept as it logged them, the moment included.
        assert [rows[i].denial.time for i in (0, 1, 4)] == [at, at, at], rows
        assert store.run_status("run-1").denials == rows, "run_status's denials differ"


def test_denials_and_status_of_a_run_that_does_not_exist_say_so(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        with pytest.raises(EvalStoreError) as denials_error:
            store.denials("no-such-run")
        assert "no-such-run" in str(denials_error.value), str(denials_error.value)
        with pytest.raises(EvalStoreError) as status_error:
            store.run_status("no-such-run")
        assert "no-such-run" in str(status_error.value), str(status_error.value)
