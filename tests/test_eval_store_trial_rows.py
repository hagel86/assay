"""How a stored eval row becomes a trial again, and the times and refusals around it.

The store's row readers are what a report, a resume and a status line see of a run: a
finished trial reads back with every value its finish was given, a moment held in any
zone is kept spelled in UTC, a refusal a sandbox counted beyond the ones it kept is one
row under its reason, and a run that is not on record is refused by name.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_catalog_store import FakeClock
from test_eval_store import _seed_run

from assay.catalog.store import FileCatalog
from assay.eval.sandbox.base import EgressDenial, EgressDenials
from assay.eval.store import EvalStore, EvalStoreError
from assay.types import Outcome


@pytest.fixture
def _local_zone_tokyo() -> Iterator[None]:
    """The process's local timezone, pinned to Tokyo for the test, so a UTC spelling cannot
    pass for a local one wherever this runs. The C library is told of the change, and told
    again when the machine's own zone is put back."""
    was = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Tokyo"
    time.tzset()
    yield
    if was is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = was
    time.tzset()


def test_a_finished_at_held_in_another_zone_is_kept_spelled_in_utc(
    tmp_path: Path, _local_zone_tokyo: None
) -> None:
    # A run's times compare across machines only if they are kept one way: the caller may
    # hold the moment in any zone, the store keeps the same instant spelled in UTC.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        store.set_run_status(
            "run-1",
            "finished",
            finished_at=datetime(2026, 3, 1, 12, 30, 45, tzinfo=timezone(timedelta(hours=-8))),
        )
        run = store.get_run("run-1")
        assert run is not None
        assert run.finished_at == "2026-03-01T20:30:45+00:00", run.finished_at


def test_finishing_a_trial_with_an_unknown_outcome_says_which_one(tmp_path: Path) -> None:
    # The refusal names the outcome it was handed, so a caller reading the log sees which
    # spelling it got wrong, not only that something was.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "github:org/repo:1", 0)])
        with pytest.raises(EvalStoreError) as caught:
            store.finish_trial(trial.trial_id, "passed_provably")
        assert str(caught.value) == "unknown outcome: 'passed_provably'", caught.value
        # Refused before anything was written: the trial is still waiting to be claimed.
        assert store.trials("run-1")[0].status == "pending"


def test_a_finished_trial_reads_back_with_every_value_its_finish_was_given(
    tmp_path: Path,
) -> None:
    # A finished row is what a report and a resume read: each value the finish was given
    # comes back from the store as it went in, not as a default.
    clock = FakeClock(datetime(2026, 12, 5, 12, 0, tzinfo=UTC))
    with FileCatalog(tmp_path, clock=clock) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (planned,) = store.plan_trials("run-1", [("arm-a", "github:org/repo:1", 0)])
        clock.advance(timedelta(minutes=1))
        claimed = store.claim_trial("run-1", trial_id=planned.trial_id)
        assert claimed is not None and claimed.status == "running"
        assert claimed.started_at == "2026-12-05T12:01:00+00:00", claimed.started_at
        clock.advance(timedelta(minutes=1))
        done = store.finish_trial(
            claimed.trial_id,
            Outcome.FAILED_TESTS,
            error_code="two_tests_failed",
            agent_wall_seconds=3.25,
            agent_exit_code=7,
            f2p_passed=2,
            f2p_total=3,
            p2p_passed=4,
            p2p_total=5,
            patch_ref="sha256:" + "b" * 64,
            agent_log_ref="sha256:" + "c" * 64,
            grade_log_ref="sha256:" + "d" * 64,
            flags=("provider_limit_seen",),
            provider_signal="provider_limit",
        )
        assert done.started_at == claimed.started_at, (done.started_at, claimed.started_at)
        assert done.finished_at == "2026-12-05T12:02:00+00:00", done.finished_at
        assert done.error_code == "two_tests_failed", done.error_code
        assert done.agent_wall_seconds == 3.25, done.agent_wall_seconds
        assert done.agent_exit_code == 7, done.agent_exit_code
        assert (done.f2p_passed, done.f2p_total) == (2, 3), (done.f2p_passed, done.f2p_total)
        assert (done.p2p_passed, done.p2p_total) == (4, 5), (done.p2p_passed, done.p2p_total)
        assert done.agent_log_ref == "sha256:" + "c" * 64, done.agent_log_ref
        assert done.grade_log_ref == "sha256:" + "d" * 64, done.grade_log_ref
        # Read back again through the table, not only from the finish's own answer.
        (row,) = store.trials("run-1")
        assert (row.started_at, row.finished_at) == (
            "2026-12-05T12:01:00+00:00",
            "2026-12-05T12:02:00+00:00",
        )
        assert (row.error_code, row.agent_exit_code) == ("two_tests_failed", 7)
        assert (row.f2p_passed, row.f2p_total) == (2, 3), (row.f2p_passed, row.f2p_total)
        assert (row.p2p_passed, row.p2p_total) == (4, 5), (row.p2p_passed, row.p2p_total)
        assert (row.agent_log_ref, row.grade_log_ref) == (
            "sha256:" + "c" * 64,
            "sha256:" + "d" * 64,
        )


def test_a_refusal_counted_beyond_the_ones_kept_is_one_row_under_its_reason(
    tmp_path: Path,
) -> None:
    # A gateway keeps the first of a trial's refusals one by one and counts the rest. What
    # it counted beyond the ones it kept comes back as one row for each reason, with no
    # host or binary to be named by; none comes back for a reason whose every counted
    # refusal was kept — the ones kept are counted per reason, so two kept under one
    # reason are its two, not its one.
    at = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        (trial,) = store.plan_trials("run-1", [("arm-a", "github:org/repo:1", 0)])
        kept = (
            EgressDenial(at, "example.com", 443, "transparent_tcp_policy_denied", "/bin/agent"),
            EgressDenial(at, "example.com", 443, "transparent_tcp_policy_denied", "/bin/agent"),
        )
        said = EgressDenials(
            kept,
            (("transparent_tcp_policy_denied", 2), ("policy_dns_ineligible", 1)),
        )
        finished = store.finish_trial(trial.trial_id, Outcome.PASSED, denials=said)
        # The count on the trial is of every refusal, the kept ones and the counted ones.
        assert finished.egress_denied == 3, finished.egress_denied
        rows = store.denials("run-1")
        assert [
            (
                row.denial.host,
                row.denial.port,
                row.denial.reason,
                row.denial.binary,
                row.denial.count,
            )
            for row in rows
        ] == [
            ("example.com", 443, "transparent_tcp_policy_denied", "/bin/agent", 1),
            ("example.com", 443, "transparent_tcp_policy_denied", "/bin/agent", 1),
            ("", 0, "policy_dns_ineligible", "", 1),
        ]


def test_a_call_that_names_an_unknown_run_is_refused_by_its_name(tmp_path: Path) -> None:
    # Every run-scoped call goes through the run's row first: a run that is not on record
    # is refused by name, not silently answered with nothing.
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        _seed_run(store)
        with pytest.raises(EvalStoreError) as caught:
            store.trials("no-such-run")
        assert str(caught.value) == "unknown eval run: 'no-such-run'", caught.value
        # The lookup itself answers None for a run that is not there.
        assert store.get_run("no-such-run") is None
