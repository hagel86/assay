"""A report of a run with two arms: each arm is reported over its own trials, its own refusals
and its own kept setup, and none of another arm's."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from assay.catalog.store import FileCatalog
from assay.eval.report import ArmReport, build_report, render_text
from assay.eval.sandbox.base import EgressDenial
from assay.eval.store import EvalArm, EvalStore, SetupRecord

_HELD = "sha256:" + "e" * 64
_REFUSED = EgressDenial(
    datetime(2026, 12, 5, 6, 44, 41, tzinfo=UTC),
    "example.com",
    443,
    "transparent_tcp_policy_denied",
)


def _reported(tmp_path: Path) -> tuple[str, list[ArmReport]]:
    """The report of a finished run of two arms, each with one trial of one task: the first
    arm's trial passed in five seconds and was refused once, with a setup command kept for it;
    the second's failed in seven, with no refusal and no setup kept."""
    with FileCatalog(tmp_path) as cat:
        store = EvalStore(cat)
        store.create_run(
            run_id="one",
            config_hash=_HELD,
            config_blob="{}",
            task_set_hash=_HELD,
            prompt_hash=_HELD,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            status="finished",
            setup_hash=_HELD,
        )
        for arm in ("a", "b"):
            store.add_arm(EvalArm("one", arm, _HELD, "fake", "1.0", None, None, "m", "{}"))
        (a, b) = store.plan_trials("one", [("a", "t1", 0), ("b", "t1", 0)])
        store.finish_trial(a.trial_id, "passed", agent_wall_seconds=5.0, denials=[_REFUSED])
        store.finish_trial(b.trial_id, "failed_tests", agent_wall_seconds=7.0)
        store.note_setup(SetupRecord(a.trial_id, 0.5, ("deps", "lock.json")))
        report = build_report(store, "one")
        arms = list(report.arms)
        text = render_text(report)
    return text, arms


def test_each_arm_is_reported_over_its_own_trials(tmp_path: Path) -> None:
    _, (a, b) = _reported(tmp_path)

    assert (a.arm_id, a.pass_at_1, a.mean_wall_seconds) == ("a", 1.0, 5.0)
    assert (b.arm_id, b.pass_at_1, b.mean_wall_seconds) == ("b", 0.0, 7.0)


def test_each_arm_s_refusals_are_its_own(tmp_path: Path) -> None:
    _, (a, b) = _reported(tmp_path)

    assert [one.host for one in a.egress_denials] == ["example.com"]
    assert a.egress_denied == 1
    assert b.egress_denials == () and b.egress_denied == 0


def test_the_setup_kept_for_one_arm_s_trials_is_not_said_of_another(tmp_path: Path) -> None:
    text, (a, b) = _reported(tmp_path)

    assert (a.setup_seconds_total, a.setup_trials, a.setup_held) == (0.5, 1, ("deps", "lock.json"))
    assert (b.setup_seconds_total, b.setup_trials, b.setup_held) == (None, 0, ())
    # The paths a trial's setup left out are named as they are, one after another.
    assert "  setup left out of the patch: deps, lock.json" in text.splitlines()
    assert [one for one in text.splitlines() if one.startswith("  setup:")] == [
        "  setup: 0.50s total  per trial 0.50s  n=1",
        "  setup: none kept",
    ]
