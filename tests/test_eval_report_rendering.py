"""The report as a reader finds it: every line of its text, and its JSON key by key; and the
numbers an arm is read by where no trial, one trial, no passing trial or no measured one is
there. The report is read by programs and by people, so both renderings are pinned whole."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_eval_compare import _F, _P
from test_eval_report import _HASH, _cfg, _seed_tasks

from assay.catalog.store import FileCatalog
from assay.eval.report import (
    ArmReport,
    DenialCount,
    Report,
    TierSummary,
    build_report,
    count_denials,
    render_json,
    render_text,
    stats_settings,
)
from assay.eval.sandbox.base import EgressDenial
from assay.eval.store import EvalArm, EvalStore, EvalStoreError
from assay.types import Outcome

_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_TASKS = "sha256:" + "1" * 64
_PROMPT = "sha256:" + "2" * 64

# An arm where everything is measured and everything else is said: the text has a line for each.
_FULL = ArmReport(
    arm_id="sonnet",
    fingerprint="sha256:" + "f" * 64,
    harness="claude",
    harness_version="2.1.3",
    bundle_digest="sha256:" + "d" * 64,
    model="sonnet-4",
    credential="claude-sub",
    egress_hosts=("api.anthropic.com", "github.com"),
    declared_confound="provider web search on",
    n_tasks=8,
    k_epochs=1,
    planned_trials=9,
    valid_trials=8,
    finished_trials=9,
    excluded_trials=1,
    excluded_rate=1 / 9,
    unreliable=False,
    pass_at_1=0.625,
    bootstrap_ci=(0.25, 0.875),
    wilson_ci=(0.3057423946026273, 0.8631557141764027),
    crash_adjusted_pass_at_1=0.5,
    outcome_counts={"passed": 5, "failed": 3, "infra_error": 1},
    mean_wall_seconds=1234.5,
    egress_denied=3,
    egress_denials=(
        DenialCount("example.com", 443, "transparent_tcp_policy_denied", "/usr/bin/python3", 2),
        DenialCount("pypi.org", 443, "transparent_tcp_policy_denied", "", 1),
    ),
    dropped_tasks=(),
    tiers=(TierSummary("15_min_1_h", 3, 1 / 3), TierSummary("under_15_min", 5, 0.8)),
    total_wall_seconds=11110.5,
    mean_wall_seconds_passing=1000.25,
    tokens="measured",
    total_tokens=9000,
    mean_tokens=1000.0,
    mean_tokens_passing=900.0,
    measured_token_trials=9,
    usage_unknown_trials=0,
    max_tokens=100_000,
    token_cap="enforced",
    cost="measured",
    total_cost_usd=0.5,
    mean_cost_usd=0.0556,
    mean_cost_usd_passing=0.08,
    measured_cost_trials=9,
)
# An arm with nothing to say: no trial was planned, so no number is measured.
_BARE = replace(
    _FULL,
    arm_id="bare",
    bundle_digest=None,
    credential=None,
    egress_hosts=(),
    declared_confound=None,
    n_tasks=0,
    k_epochs=0,
    planned_trials=0,
    valid_trials=0,
    finished_trials=0,
    excluded_trials=0,
    excluded_rate=0.0,
    pass_at_1=None,
    bootstrap_ci=None,
    wilson_ci=None,
    crash_adjusted_pass_at_1=None,
    outcome_counts={},
    mean_wall_seconds=None,
    egress_denied=0,
    egress_denials=(),
    tiers=(),
    total_wall_seconds=None,
    mean_wall_seconds_passing=None,
    tokens="unmeasured",
    total_tokens=None,
    mean_tokens=None,
    mean_tokens_passing=None,
    measured_token_trials=0,
    max_tokens=None,
    token_cap="none",
    cost="unmeasured",
    total_cost_usd=None,
    mean_cost_usd=None,
    mean_cost_usd_passing=None,
    measured_cost_trials=0,
)
# An arm measured over some of its trials and over none that passed.
_PARTIAL = replace(
    _FULL,
    arm_id="haiku",
    model="haiku-4",
    declared_confound=None,
    wilson_ci=None,
    egress_denials=(),
    tiers=(),
    finished_trials=3,
    tokens="partial",
    total_tokens=1500,
    mean_tokens=750.0,
    mean_tokens_passing=None,
    measured_token_trials=2,
    usage_unknown_trials=1,
    max_tokens=600_000,
    token_cap="not fully enforced",
    cost="partial",
    total_cost_usd=0.1,
    mean_cost_usd=0.05,
    mean_cost_usd_passing=None,
    measured_cost_trials=2,
)


def _report(*arms: ArmReport, **fields: Any) -> Report:
    said: dict[str, Any] = {
        "run_id": "run-1",
        "status": "finished",
        "task_set_hash": _TASKS,
        "prompt_hash": _PROMPT,
        "seed": 11,
        "sandbox_backend": "docker",
        "max_excluded_share": 0.1,
        "incomplete": False,
        "unreliable": False,
    }
    return Report(**{**said, **fields, "arms": arms})


# --- the text --------------------------------------------------------------------------------


def _lines(*lines: str) -> str:
    """A report's text as its lines, each ending in one newline and the last in one alone."""
    return "\n".join(lines) + "\n"


_HEAD = (
    "run_id: run-1  status: finished",
    "sandbox_backend: docker  seed: 11",
    f"task_set_hash: {_TASKS}",
    f"prompt_hash: {_PROMPT}",
    "setup_hash: not recorded",
    "note: intervals describe this task set (1-3 repositories), not all code.",
    "",
)


def test_the_text_of_an_arm_where_all_is_measured_line_by_line() -> None:
    assert render_text(_report(_FULL)) == _lines(
        *_HEAD,
        "Arm: sonnet (model=sonnet-4, harness=claude 2.1.3)",
        f"  fingerprint: sha256:{'f' * 64}",
        f"  bundle_digest: sha256:{'d' * 64}",
        "  credential: claude-sub  egress_hosts: api.anthropic.com, github.com  egress_denied: 3",
        "  egress denials:",
        "    example.com:443 transparent_tcp_policy_denied x2 from /usr/bin/python3",
        "    pypi.org:443 transparent_tcp_policy_denied x1",
        "  declared_confound: provider web search on",
        "  pass@1: 62.5%  bootstrap_95=[25.0%, 87.5%]  wilson_95=[30.6%, 86.3%]  (n=8, k=1)",
        "  crash_adjusted: 50.0%  excluded_rate: 11.1%  mean_wall: 1234.50s",
        "  wall: 11110.50s total  per trial 1234.50s  per passing trial 1000.25s",
        "  setup: not recorded",
        "  tools: not recorded",
        "  tokens: 9000 total  per trial 1000.0  per passing trial 900.0  (measured)  "
        "token_cap: 100000 enforced",
        "  cost: 0.5000 USD total  per trial 0.0556  per passing trial 0.0800  "
        "(harness-reported list price, not a bill)",
        "  outcomes: failed=3, infra_error=1, passed=5",
        "  tiers: 15_min_1_h=33.3% (n=3), under_15_min=80.0% (n=5)",
    )


def test_the_text_of_an_arm_with_nothing_measured_says_so_line_by_line() -> None:
    # No digest, no credential and no host is "none"; no number is "NA"; with nothing to count
    # the outcomes line is empty; and the text ends there, on one newline.
    assert render_text(_report(_BARE)) == _lines(
        *_HEAD,
        "Arm: bare (model=sonnet-4, harness=claude 2.1.3)",
        f"  fingerprint: sha256:{'f' * 64}",
        "  bundle_digest: none",
        "  credential: none  egress_hosts: none  egress_denied: 0",
        "  pass@1: NA  bootstrap_95=NA  (n=0, k=0)",
        "  crash_adjusted: NA  excluded_rate: 0.0%  mean_wall: NA",
        "  wall: NA total  per trial NA  per passing trial NA",
        "  setup: not recorded",
        "  tools: not recorded",
        "  tokens: unmeasured  token_cap: none",
        "  cost: unmeasured  (no harness-reported cost in any trial's log)",
        "  outcomes:",
    )


def test_the_text_of_an_arm_measured_over_some_trials_says_over_how_many() -> None:
    # A task scored between 0 and 1 gets no Wilson interval, and the line has no place for one.
    text = render_text(_report(_PARTIAL))

    lines = text.splitlines()
    assert (
        (
            "  pass@1: 62.5%  bootstrap_95=[25.0%, 87.5%]  (n=8, k=1)",
            "  tokens: partial  1500 measured over 2 of 3 trials  per trial 750.0  "
            "per passing trial NA  token_cap: 600000 not fully enforced",
            "  cost: partial  0.1000 USD measured over 2 of 3 trials  per trial 0.0500  "
            "per passing trial NA  (harness-reported list price, not a bill)",
        )
        in {line: lines for line in lines}.values()
        if False
        else all(
            line in lines
            for line in (
                "  pass@1: 62.5%  bootstrap_95=[25.0%, 87.5%]  (n=8, k=1)",
                "  tokens: partial  1500 measured over 2 of 3 trials  per trial 750.0  "
                "per passing trial NA  token_cap: 600000 not fully enforced",
                "  cost: partial  0.1000 USD measured over 2 of 3 trials  per trial 0.0500  "
                "per passing trial NA  (harness-reported list price, not a bill)",
            )
        )
    )
    assert "wilson_95" not in text
    assert "declared_confound" not in text and "egress denials" not in text and "tiers" not in text


@pytest.mark.parametrize(
    ("arm", "line"),
    [
        (
            replace(_PARTIAL, mean_tokens=None),
            "  tokens: partial  1500 measured over 2 of 3 trials  per trial NA  ",
        ),
        (
            replace(_PARTIAL, mean_cost_usd=None),
            "  cost: partial  0.1000 USD measured over 2 of 3 trials  per trial NA  ",
        ),
    ],
    ids=["mean tokens", "mean cost"],
)
def test_a_mean_an_arm_has_not_is_na_on_its_line(arm: ArmReport, line: str) -> None:
    assert line + "per passing trial NA  " in render_text(_report(arm))


def test_the_text_opens_with_the_banners_and_the_coverage_of_a_run_that_is_not_whole() -> None:
    text = render_text(_report(_PARTIAL, _BARE, status="running", incomplete=True, unreliable=True))

    assert text.startswith(
        "\n".join(
            (
                "BANNER: UNRELIABLE (excluded share exceeds 10.0%)",
                "BANNER: INCOMPLETE (run status: running)",
                "run_id: run-1  status: running",
                "sandbox_backend: docker  seed: 11",
                *_HEAD[2:6],
                "",
                "Coverage (valid/planned):",
                "  haiku: 8/9",
                "  bare: 0/0",
                "",
                "Arm: haiku (model=haiku-4, harness=claude 2.1.3)",
            )
        )
        + "\n"
    )
    assert text.endswith("  outcomes:\n")


# --- the JSON --------------------------------------------------------------------------------


def test_the_json_of_an_arm_where_all_is_measured_key_by_key() -> None:
    shown = render_json(_report(_FULL))

    assert shown.startswith('{\n  "run_id": "run-1",\n')
    assert json.loads(shown) == {
        "run_id": "run-1",
        "status": "finished",
        "superseded": None,
        "task_set_hash": _TASKS,
        "prompt_hash": _PROMPT,
        "setup_hash": None,
        "seed": 11,
        "sandbox_backend": "docker",
        "max_excluded_share": 0.1,
        "incomplete": False,
        "unreliable": False,
        "scorecard": None,
        "arms": [
            {
                "arm_id": "sonnet",
                "fingerprint": "sha256:" + "f" * 64,
                "harness": "claude",
                "harness_version": "2.1.3",
                "bundle_digest": "sha256:" + "d" * 64,
                "model": "sonnet-4",
                "credential": "claude-sub",
                "egress_hosts": ["api.anthropic.com", "github.com"],
                "declared_confound": "provider web search on",
                "n_tasks": 8,
                "k_epochs": 1,
                "planned_trials": 9,
                "valid_trials": 8,
                "finished_trials": 9,
                "excluded_trials": 1,
                "excluded_rate": 1 / 9,
                "unreliable": False,
                "pass_at_1": 0.625,
                "bootstrap_ci": [0.25, 0.875],
                "wilson_ci": [0.3057423946026273, 0.8631557141764027],
                "crash_adjusted_pass_at_1": 0.5,
                "outcome_counts": {"passed": 5, "failed": 3, "infra_error": 1},
                "mean_wall_seconds": 1234.5,
                "total_wall_seconds": 11110.5,
                "mean_wall_seconds_passing": 1000.25,
                "tokens": "measured",
                "total_tokens": 9000,
                "mean_tokens": 1000.0,
                "mean_tokens_passing": 900.0,
                "measured_token_trials": 9,
                "unknown_token_trials": 0,
                "max_tokens": 100_000,
                "token_cap": "enforced",
                "cost": "measured",
                "total_cost_usd": 0.5,
                "mean_cost_usd": 0.0556,
                "mean_cost_usd_passing": 0.08,
                "measured_cost_trials": 9,
                "setup_seconds_total": None,
                "setup_trials": 0,
                "setup_mean_seconds": None,
                "setup_held": [],
                "tools": None,
                "egress_denied": 3,
                "egress_denials": [
                    {
                        "host": "example.com",
                        "port": 443,
                        "reason": "transparent_tcp_policy_denied",
                        "binary": "/usr/bin/python3",
                        "count": 2,
                    },
                    {
                        "host": "pypi.org",
                        "port": 443,
                        "reason": "transparent_tcp_policy_denied",
                        "binary": "",
                        "count": 1,
                    },
                ],
                "dropped_tasks": [],
                "tiers": [
                    {"tier": "15_min_1_h", "n_tasks": 3, "pass_at_1": 1 / 3},
                    {"tier": "under_15_min", "n_tasks": 5, "pass_at_1": 0.8},
                ],
            }
        ],
    }


def test_the_json_of_an_arm_holds_null_for_each_number_it_has_not() -> None:
    bare, partial = json.loads(render_json(_report(_BARE, _PARTIAL)))["arms"]

    assert bare == {
        **json.loads(render_json(_report(_FULL)))["arms"][0],
        "arm_id": "bare",
        "bundle_digest": None,
        "credential": None,
        "egress_hosts": [],
        "declared_confound": None,
        "n_tasks": 0,
        "k_epochs": 0,
        "planned_trials": 0,
        "valid_trials": 0,
        "finished_trials": 0,
        "excluded_trials": 0,
        "excluded_rate": 0.0,
        "pass_at_1": None,
        "bootstrap_ci": None,
        "wilson_ci": None,
        "crash_adjusted_pass_at_1": None,
        "outcome_counts": {},
        "mean_wall_seconds": None,
        "total_wall_seconds": None,
        "mean_wall_seconds_passing": None,
        "tokens": "unmeasured",
        "total_tokens": None,
        "mean_tokens": None,
        "mean_tokens_passing": None,
        "measured_token_trials": 0,
        "max_tokens": None,
        "token_cap": "none",
        "cost": "unmeasured",
        "total_cost_usd": None,
        "mean_cost_usd": None,
        "mean_cost_usd_passing": None,
        "measured_cost_trials": 0,
        "setup_seconds_total": None,
        "setup_trials": 0,
        "setup_mean_seconds": None,
        "setup_held": [],
        "tools": None,
        "egress_denied": 0,
        "egress_denials": [],
        "tiers": [],
    }
    assert partial["wilson_ci"] is None and partial["bootstrap_ci"] == [0.25, 0.875]


# --- an arm as its trials make it -------------------------------------------------------------

_I = Outcome.INFRA_ERROR
_C = Outcome.HARNESS_CRASH
_THREE_OF_EIGHT: list[Outcome | None] = [_P, _P, _P, _F, _F, _F, _F, _F]


@contextmanager
def _run(
    tmp_path: Path,
    arms: dict[str, list[Outcome | None]],
    *,
    seed: int = 11,
    budget_json: str = "{}",
    stored: dict[str, Any] | None = None,
    buckets: dict[int, str | None] | None = None,
    task_ids: Sequence[str] | None = None,
    wall: float | None = 5.0,
    tokens: tuple[int, int] | None = None,
) -> Iterator[tuple[FileCatalog, EvalStore]]:
    """A finished run of one arm for each of ``arms``: a trial for each outcome, left pending
    where it is None. ``stored`` is the config the run stored as its own; ``buckets`` seed the
    catalog with a record for each task ``github:org/repo:<n>``, labelled as it says."""
    with FileCatalog(tmp_path / "cat") as cat:
        if buckets is not None:
            _seed_tasks(cat, buckets)
        store = EvalStore(cat)
        store.create_run(
            run_id="run-1",
            config_hash=_HASH,
            config_blob=cat.put_blob(json.dumps(stored).encode()) if stored is not None else "",
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=seed,
            sandbox_backend="docker",
            budget_json=budget_json,
            assay_version="0.1.0",
        )
        for arm_id, outcomes in arms.items():
            store.add_arm(
                EvalArm("run-1", arm_id, _HASH, "claude", "2.1.3", None, "claude-sub", "m", "{}")
            )
            tasks = task_ids or [f"t{i}" for i in range(len(outcomes))]
            planned = (
                store.plan_trials("run-1", [(arm_id, task, 0) for task in tasks]) if tasks else ()
            )
            for trial, outcome in zip(planned, outcomes, strict=True):
                if outcome is not None:
                    store.finish_trial(
                        trial.trial_id,
                        outcome,
                        agent_wall_seconds=wall,
                        input_tokens=tokens[0] if tokens else None,
                        output_tokens=tokens[1] if tokens else None,
                    )
        store.set_run_status("run-1", "finished")
        yield cat, store


def _arms(tmp_path: Path, **fields: Any) -> dict[str, ArmReport]:
    with _run(tmp_path, **fields) as (cat, store):
        report = build_report(store, "run-1", catalog=cat, bootstrap_resamples=500)
    assert report.run_id == "run-1"
    return {arm.arm_id: arm for arm in report.arms}


def test_an_arm_with_no_trial_and_one_with_none_finished_have_no_rate_and_no_interval(
    tmp_path: Path,
) -> None:
    arms = _arms(tmp_path, arms={"empty": [], "pending": [None], "one": [_P]})

    empty = arms["empty"]
    assert (
        empty.k_epochs,
        empty.planned_trials,
        empty.finished_trials,
        empty.valid_trials,
        empty.excluded_trials,
        empty.excluded_rate,
        empty.unreliable,
        empty.n_tasks,
        empty.pass_at_1,
        empty.bootstrap_ci,
        empty.wilson_ci,
        empty.crash_adjusted_pass_at_1,
    ) == (0, 0, 0, 0, 0, 0.0, False, 0, None, None, None, None)
    pending = arms["pending"]
    # planned, so k is 1; nothing finished, so nothing is measured and nothing was excluded
    assert (
        pending.k_epochs,
        pending.planned_trials,
        pending.finished_trials,
        pending.excluded_rate,
        pending.n_tasks,
        pending.pass_at_1,
        pending.bootstrap_ci,
        pending.wilson_ci,
        pending.crash_adjusted_pass_at_1,
        pending.total_wall_seconds,
        pending.total_tokens,
        pending.total_cost_usd,
    ) == (1, 1, 0, 0.0, 0, None, None, None, None, None, None, None)
    one = arms["one"]
    assert (one.pass_at_1, one.bootstrap_ci, one.wilson_ci, one.crash_adjusted_pass_at_1) == (
        1.0,
        (1.0, 1.0),
        (0.20654931437723745, 1.0),
        1.0,
    )


def test_an_arm_whose_trials_were_all_excluded_or_all_crashed_has_no_adjusted_rate(
    tmp_path: Path,
) -> None:
    arms = _arms(tmp_path, arms={"excluded": [_I, _I, _I], "crashed": [_C, _C, _C], "one": [_P]})

    excluded = arms["excluded"]
    assert (
        excluded.n_tasks,
        excluded.pass_at_1,
        excluded.bootstrap_ci,
        excluded.wilson_ci,
        excluded.crash_adjusted_pass_at_1,
        excluded.excluded_rate,
        excluded.excluded_trials,
        excluded.unreliable,
    ) == (0, None, None, None, None, 1.0, 3, True)
    crashed = arms["crashed"]
    assert (crashed.n_tasks, crashed.pass_at_1, crashed.crash_adjusted_pass_at_1) == (
        3,
        0.0,
        None,
    )


def test_the_arm_counts_the_trials_that_are_valid_and_excluded_as_their_outcomes_say(
    tmp_path: Path,
) -> None:
    arms = _arms(tmp_path, arms={"a": [*_THREE_OF_EIGHT, _I]})

    assert (arms["a"].planned_trials, arms["a"].finished_trials, arms["a"].valid_trials) == (
        9,
        9,
        8,
    )
    assert (arms["a"].excluded_trials, arms["a"].excluded_rate, arms["a"].n_tasks) == (
        1,
        1 / 9,
        8,
    )


def test_the_intervals_are_taken_with_the_runs_seed_its_resamples_and_its_tasks(
    tmp_path: Path,
) -> None:
    # Three of eight tasks passed. The bootstrap interval moves with the seed: this run's seed
    # is 3, and under the default's, 11, the lower end is 0.0 where here it is 0.125.
    arms = _arms(tmp_path, arms={"a": _THREE_OF_EIGHT}, seed=3)

    assert arms["a"].bootstrap_ci == (0.125, 0.75)
    assert arms["a"].bootstrap_ci != (0.0, 0.75)
    # Wilson is for passes out of tasks: three of eight, and not the five that failed
    assert arms["a"].wilson_ci == (0.13684428582359737, 0.6942576053973728)
    assert arms["a"].wilson_ci != (0.3057423946026273, 0.8631557141764027)


def test_a_task_the_catalog_does_not_hold_is_unlabelled(tmp_path: Path) -> None:
    arms = _arms(tmp_path, arms={"a": _THREE_OF_EIGHT})

    assert arms["a"].tiers == (TierSummary("unlabelled", 8, 0.375),)


def test_a_task_the_catalog_holds_with_no_bucket_is_unlabelled_next_to_its_labelled(
    tmp_path: Path,
) -> None:
    arms = _arms(
        tmp_path,
        arms={"a": [_P, _P]},
        buckets={1: None, 2: "under_15_min"},
        task_ids=["github:org/repo:1", "github:org/repo:2"],
    )

    assert arms["a"].tiers == (
        TierSummary("under_15_min", 1, 1.0),
        TierSummary("unlabelled", 1, 1.0),
    )


@pytest.mark.parametrize(
    ("budget_json", "tokens", "cap"),
    [
        ('{"max_tokens": 600000}', (100, 20), (600_000, "enforced")),
        ('{"max_tokens": 600000}', None, (600_000, "not fully enforced")),
        ("[]", (100, 20), (None, "none")),
        ('{"max_tokens": "600000"}', (100, 20), (None, "none")),
        ('{"max_tokens": 1.5}', (100, 20), (None, "none")),
        ('{"max_tokens": true}', (100, 20), (None, "none")),
        ('{"max_tokens": null}', (100, 20), (None, "none")),
    ],
)
def test_a_stored_cap_that_is_no_whole_number_is_no_cap(
    tmp_path: Path,
    budget_json: str,
    tokens: tuple[int, int] | None,
    cap: tuple[int | None, str],
) -> None:
    arms = _arms(tmp_path, arms={"a": [_P]}, budget_json=budget_json, tokens=tokens)

    assert (arms["a"].max_tokens, arms["a"].token_cap) == cap


def test_an_arm_says_what_its_harness_and_trials_are(tmp_path: Path) -> None:
    arms = _arms(tmp_path, arms={"a": [_P, _F]}, wall=None)

    a = arms["a"]
    assert (a.harness, a.harness_version, a.model, a.k_epochs, a.outcome_counts) == (
        "claude",
        "2.1.3",
        "m",
        1,
        {"passed": 1, "failed_tests": 1},
    )
    # no finished trial kept a wall time, a token count or a cost: none is summed, and none is 0
    assert (
        a.total_wall_seconds,
        a.mean_wall_seconds,
        a.mean_wall_seconds_passing,
        a.total_tokens,
        a.total_cost_usd,
    ) == (None, None, None, None, None)


def test_an_unknown_run_is_named(tmp_path: Path) -> None:
    with (
        _run(tmp_path, arms={"a": [_P]}) as (cat, store),
        pytest.raises(EvalStoreError, match="unknown eval run: 'nope'"),
    ):
        build_report(store, "nope", catalog=cat)


def test_the_arm_reads_the_config_the_run_stored_though_a_list_holds_what_is_no_object(
    tmp_path: Path,
) -> None:
    stored = {
        "credentials": ["claude-sub", {"name": "claude-sub", "hosts": ["api.anthropic.com", 443]}],
        "arms": ["a", {"id": "a", "declared_confound": "provider web search on"}],
    }
    arms = _arms(tmp_path, arms={"a": [_P]}, stored=stored)

    assert arms["a"].egress_hosts == ("api.anthropic.com", "443")
    assert arms["a"].declared_confound == "provider web search on"


def test_the_permutations_a_run_stored_are_read_and_the_configs_stand_in_where_it_stored_none(
    tmp_path: Path,
) -> None:
    at_hand = _cfg(tmp_path / "cat")

    assert stats_settings({"stats": {"permutations": 400}}, at_hand).permutations == 400
    assert stats_settings({"stats": {"permutations": 400}}, None).permutations == 400
    assert stats_settings({"stats": {"permutations": 0}}, at_hand).permutations == (
        at_hand.stats.permutations
    )
    assert stats_settings({}, at_hand).permutations == at_hand.stats.permutations
    assert stats_settings({}, None).permutations == 20000


def test_a_stored_count_no_config_may_hold_stands_aside_for_the_configs(tmp_path: Path) -> None:
    # A draw count over the cap the config's own bounds hold (bootstrap to 10000,
    # permutations to 20000), or one no float could count, is passed over for the
    # config at hand: the readers settle the bound on the stored number itself,
    # where the float a share is read as would overflow.
    at_hand = _cfg(tmp_path / "cat")

    assert stats_settings({"stats": {"permutations": 20001}}, at_hand).permutations == (
        at_hand.stats.permutations
    )
    assert stats_settings({"stats": {"permutations": 10**400}}, at_hand).permutations == (
        at_hand.stats.permutations
    )
    assert stats_settings({"stats": {"bootstrap": 10001}}, at_hand).bootstrap == (
        at_hand.stats.bootstrap
    )
    assert stats_settings({"stats": {"bootstrap": 10**400}}, at_hand).bootstrap == (
        at_hand.stats.bootstrap
    )


def test_the_refusals_are_counted_the_most_refused_first_and_by_who_was_refused() -> None:
    # c.com was refused before a.com was, and its port is the lower: neither the order they
    # came in nor their ports put a.com first; its name does.
    denials = [
        EgressDenial(_NOW, "b.com", 443, "denied"),
        EgressDenial(_NOW, "c.com", 443, "denied"),
        EgressDenial(_NOW, "b.com", 443, "denied"),
        EgressDenial(_NOW, "a.com", 8443, "denied"),
    ]

    assert count_denials(denials) == (
        DenialCount("b.com", 443, "denied", "", 2),
        DenialCount("a.com", 8443, "denied", "", 1),
        DenialCount("c.com", 443, "denied", "", 1),
    )


def test_an_arm_report_can_be_read_off_the_json_of_a_run_as_it_is_stored(tmp_path: Path) -> None:
    with _run(tmp_path, arms={"a": _THREE_OF_EIGHT}, seed=3) as (cat, store):
        report = build_report(store, "run-1", catalog=cat, bootstrap_resamples=500)
        (arm,) = json.loads(render_json(report))["arms"]

    assert arm == {
        "arm_id": "a",
        "fingerprint": _HASH,
        "harness": "claude",
        "harness_version": "2.1.3",
        "bundle_digest": None,
        "model": "m",
        "credential": "claude-sub",
        "egress_hosts": [],
        "declared_confound": None,
        "n_tasks": 8,
        "k_epochs": 1,
        "planned_trials": 8,
        "valid_trials": 8,
        "finished_trials": 8,
        "excluded_trials": 0,
        "excluded_rate": 0.0,
        "unreliable": False,
        "pass_at_1": 0.375,
        "bootstrap_ci": [0.125, 0.75],
        "wilson_ci": [0.13684428582359737, 0.6942576053973728],
        "crash_adjusted_pass_at_1": 0.375,
        "outcome_counts": {"passed": 3, "failed_tests": 5},
        "mean_wall_seconds": 5.0,
        "total_wall_seconds": 40.0,
        "mean_wall_seconds_passing": 5.0,
        "tokens": "unmeasured",
        "total_tokens": None,
        "mean_tokens": None,
        "mean_tokens_passing": None,
        "measured_token_trials": 0,
        "unknown_token_trials": 0,
        "max_tokens": None,
        "token_cap": "none",
        "cost": "unmeasured",
        "total_cost_usd": None,
        "mean_cost_usd": None,
        "mean_cost_usd_passing": None,
        "measured_cost_trials": 0,
        "setup_seconds_total": None,
        "setup_trials": 0,
        "setup_mean_seconds": None,
        "setup_held": [],
        "tools": None,
        "egress_denied": 0,
        "egress_denials": [],
        "dropped_tasks": [],
        "tiers": [{"tier": "unlabelled", "n_tasks": 8, "pass_at_1": 0.375}],
    }


def test_a_stored_count_at_its_cap_is_read_as_stored(tmp_path: Path) -> None:
    """A stored block whose counts sit exactly on the parser's caps — bootstrap 10000,
    permutations 20000 — is read as stored, and no setting is named as refused: the
    cap is a bound the count may stand on. Kills
    assay.eval.report.x__stored_resamples__mutmut_7, which makes the bound strict and
    hands a count that stands on it to the config at hand."""
    from assay.eval.report import stats_settings_said

    at_hand = _cfg(tmp_path / "cat")
    held, said = stats_settings_said(
        {"stats": {"bootstrap": 10000, "permutations": 20000}}, at_hand
    )
    assert (held.bootstrap, held.permutations) == (10000, 20000)
    assert said is None


def test_a_stored_share_at_its_bounds_is_read_as_stored(tmp_path: Path) -> None:
    """A stored share of exactly 1 and of exactly 0 is read as stored — the parser
    accepts both, so each is one a config may hold — and no setting is named as
    refused. Kills the two mutants of the share's bounds in
    assay.eval.report.x__stored_threshold, which make either end strict and hand a
    share that stands on it to the config at hand."""
    from assay.eval.report import stats_settings_said

    at_hand = _cfg(tmp_path / "cat")
    held, said = stats_settings_said({"stats": {"max_excluded_share": 1}}, at_hand)
    assert held.max_excluded_share == 1.0
    assert said is None
    held, said = stats_settings_said({"stats": {"max_excluded_share": 0}}, at_hand)
    assert held.max_excluded_share == 0.0
    assert said is None
