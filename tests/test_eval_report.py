"""Acceptance tests for EV12: assay eval report."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.config import parse_eval_config
from assay.eval.report import EmptyReportError, build_report, render_json, render_text
from assay.eval.run import run_report
from assay.eval.stats import cluster_bootstrap_ci, wilson
from assay.eval.store import EvalArm, EvalStore
from assay.eval.types import BudgetSpec, EvalConfig, canonical_json
from assay.testing.fake_gateway_docker import GATEWAY_IMAGE
from assay.types import Outcome

_HASH = "sha256:" + "a" * 64
# The scores of eight tasks, three passed. With one of the eight an INFRA_ERROR the
# interval is taken over the seven that remain, and that is what tells 50 resamples
# from 500: with fewer tasks both give the same interval.
_THREE_OF_EIGHT = [1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
_THREE_OF_SEVEN = [1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0]


def _cfg(cat_dir: Path, *, max_excluded_share: float = 0.10) -> EvalConfig:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog": f"file://{cat_dir}",
        "workdir": str(cat_dir.parent / "work"),
        "epochs": 1,
        "stats": {"seed": 11, "bootstrap": 500, "max_excluded_share": max_excluded_share},
        "budget": {
            "max_trials": 50,
            "max_wall_hours": 1,
            "max_tokens": 1_000_000,
            "max_tokens_per_trial": 100_000,
        },
        "credentials": {
            "claude-sub": {
                "env_var": "CLAUDE_CODE_OAUTH_TOKEN",
                "hosts": ["api.anthropic.com"],
                "source_env": "ASSAY_CLAUDE_TOKEN",
            }
        },
        # An arm behind a credential on the docker backend needs the gateway's image.
        "sandbox": {"gateway_image": GATEWAY_IMAGE},
        "harnesses": {"claude": {"adapter": "cli", "version": "2.1.3", "command": ["/bin/a"]}},
        "arms": [
            {
                "id": "arm-a",
                "harness": "claude",
                "model": "sonnet-4",
                "credential": "claude-sub",
                "declared_confound": "provider web search on",
            }
        ],
    }
    return parse_eval_config(doc)


def _create_run(store: EvalStore, run_id: str, config_blob: str) -> None:
    """A run of one arm, holding whatever trials its caller plans for it."""
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob=config_blob,
        task_set_hash=_HASH,
        prompt_hash=_HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json="{}",
        assay_version="0.1.0",
    )
    store.add_arm(
        EvalArm(run_id, "arm-a", _HASH, "claude", "2.1.3", None, "claude-sub", "sonnet-4", "{}")
    )


def _finish(
    store: EvalStore,
    run_id: str,
    planned: Sequence[tuple[str, int]],
    outcomes: Sequence[Outcome | None],
) -> None:
    """One trial per ``(task, epoch)`` in ``planned``; ``None`` leaves its trial pending."""
    items = [("arm-a", task, epoch) for task, epoch in planned]
    for trial, outcome in zip(store.plan_trials(run_id, items), outcomes, strict=True):
        if outcome is not None:
            store.finish_trial(trial.trial_id, outcome, agent_wall_seconds=5.0)


def _plan_run(
    store: EvalStore,
    run_id: str,
    config_blob: str,
    outcomes: Sequence[Outcome | None],
) -> None:
    """A one-arm run over ``len(outcomes)`` tasks, one trial each."""
    _create_run(store, run_id, config_blob)
    _finish(store, run_id, [(f"t{i}", 0) for i in range(len(outcomes))], outcomes)


def _plan_epochs(
    store: EvalStore,
    run_id: str,
    config_blob: str,
    per_task: Sequence[Sequence[Outcome | None]],
) -> None:
    """A one-arm run of one trial per epoch for each task, as ``per_task`` gives them.

    ``per_task[i][e]`` is the outcome of task ``i``'s trial at epoch ``e``, so every task
    has as many epochs as it has outcomes.
    """
    _create_run(store, run_id, config_blob)
    planned = [
        (f"t{i}", epoch) for i, trials in enumerate(per_task) for epoch in range(len(trials))
    ]
    _finish(store, run_id, planned, [outcome for trials in per_task for outcome in trials])


def _seed_tasks(cat: FileCatalog, buckets: dict[int, str | None]) -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    ref = cat.put_blob(b"data")
    for idx, bucket in buckets.items():
        cat.upsert_record(
            TaskRecord(
                task_id=f"github:org/repo:{idx}",
                content_hash=f"sha256:{idx:064x}",
                source=SourceInfo(
                    "src1",
                    "github",
                    "github.com",
                    "org",
                    "repo",
                    idx,
                    "1" * 40,
                    "2" * 40,
                    now,
                    now,
                    now,
                ),
                tracker=TrackerInfo("none", "", None, None, "pull_request", ()),
                environment=EnvironmentRef("e1", _HASH, None, ("pytest",), "pytest_json"),
                problem_statement_ref=ref,
                hints_ref=None,
                test_patch_ref=ref,
                gold_patch_ref=ref,
                fail_to_pass=("t::f",),
                pass_to_pass=(),
                difficulty=Difficulty("s", bucket, 15, "estimated"),
                gates=GateResults(True, True, 3, "not_run", (), 0),
                admission_status=AdmissionStatus.ADMITTED,
                rejection_code=None,
                tenant="default",
                visibility="public",
                source_status="active",
                collector_version="0.1.0",
                config_hash=_HASH,
                canary_id=cat.canary_id,
                watermark=Watermark(now, idx),
                flake_runs=3,
                collected_at=now,
                updated_at=now,
            )
        )


def test_report_computes_fixture_metrics_header_tiers_crash_adjusted_and_json(
    tmp_path: Path,
) -> None:
    cat_dir = tmp_path / "cat"
    cfg = _cfg(cat_dir)
    with FileCatalog(cat_dir) as cat:
        _seed_tasks(cat, {1: "under_15_min", 2: "under_15_min", 3: "15_min_1_h", 4: "15_min_1_h"})
        store = EvalStore(cat)
        cfg_blob = cat.put_blob(canonical_json(cfg).encode("utf-8"))
        store.create_run(
            run_id="run-1",
            config_hash=_HASH,
            config_blob=cfg_blob,
            task_set_hash="sha256:" + "1" * 64,
            prompt_hash="sha256:" + "2" * 64,
            seed=11,
            sandbox_backend="docker",
            budget_json='{"max_trials": 50, "max_wall_hours": 1}',
            assay_version="0.1.0",
            status="finished",
        )
        store.add_arm(
            EvalArm(
                run_id="run-1",
                arm_id="arm-a",
                fingerprint="sha256:" + "f" * 64,
                harness="claude",
                harness_version="2.1.3",
                bundle_digest="sha256:" + "d" * 64,
                credential="claude-sub",
                model="sonnet-4",
                params_json="{}",
            )
        )
        trials = store.plan_trials(
            "run-1", [("arm-a", f"github:org/repo:{i}", 0) for i in range(1, 5)]
        )
        # t1 PASS, t2 FAIL (under_15_min); t3 PASS, t4 HARNESS_CRASH (15_min_1_h)
        store.finish_trial(
            trials[0].trial_id, Outcome.PASSED, agent_wall_seconds=10.0, egress_denied=1
        )
        store.finish_trial(trials[1].trial_id, Outcome.FAILED_TESTS, agent_wall_seconds=20.0)
        store.finish_trial(trials[2].trial_id, Outcome.PASSED, agent_wall_seconds=30.0)
        store.finish_trial(
            trials[3].trial_id, Outcome.HARNESS_CRASH, agent_wall_seconds=40.0, egress_denied=2
        )

        rep = build_report(store, "run-1", catalog=cat, config=cfg)
        assert rep.incomplete is False
        assert rep.unreliable is False
        arm = rep.arms[0]
        assert arm.n_tasks == 4
        assert arm.k_epochs == 1
        assert arm.pass_at_1 == pytest.approx(0.5)
        assert arm.wilson_ci == pytest.approx(wilson(2, 4))
        assert arm.bootstrap_ci is not None
        # Crash-adjusted drops t4 (HARNESS_CRASH): 2 passes / 3 non-crash tasks = 2/3
        assert arm.crash_adjusted_pass_at_1 == pytest.approx(2.0 / 3.0)
        assert arm.mean_wall_seconds == pytest.approx(25.0)
        assert arm.excluded_rate == pytest.approx(0.0)
        assert arm.egress_denied == 3
        tiers = {t.tier: (t.n_tasks, t.pass_at_1) for t in arm.tiers}
        assert tiers == {"under_15_min": (2, 0.5), "15_min_1_h": (2, 0.5)}

        text = render_text(rep)
        for expected in (
            "sha256:" + "1" * 64,
            "sha256:" + "2" * 64,
            "sha256:" + "f" * 64,
            "2.1.3",
            "sha256:" + "d" * 64,
            "docker",
            "api.anthropic.com",
            "claude-sub",
            "provider web search on",
            "seed: 11",
        ):
            assert expected in text

        parsed = json.loads(render_json(rep))
        assert parsed["arms"][0]["pass_at_1"] == pytest.approx(arm.pass_at_1)
        assert parsed["arms"][0]["crash_adjusted_pass_at_1"] == pytest.approx(2.0 / 3.0)
        assert parsed["arms"][0]["egress_denied"] == 3


def test_unreliable_incomplete_and_empty_runs_banners_and_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cat_dir = tmp_path / "cat"
    cfg = _cfg(cat_dir, max_excluded_share=0.10)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        # 1. Empty run (0 finished trials) -> EmptyReportError and CLI exit 1 with "no results"
        store.create_run(
            run_id="run-empty",
            config_hash=_HASH,
            config_blob=cat.put_blob(b"{}"),
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
        )
        store.add_arm(
            EvalArm("run-empty", "arm-a", _HASH, "claude", "2.1.3", None, None, "m1", "{}")
        )
        store.plan_trials("run-empty", [("arm-a", "t1", 0)])
        with pytest.raises(EmptyReportError):
            build_report(store, "run-empty", catalog=cat, config=cfg)

        # 2. High excluded share (>10%) + interrupted -> UNRELIABLE + INCOMPLETE + exit 2
        store.create_run(
            run_id="run-bad",
            config_hash=_HASH,
            config_blob=cat.put_blob(canonical_json(cfg).encode("utf-8")),
            task_set_hash=_HASH,
            prompt_hash=_HASH,
            seed=11,
            sandbox_backend="docker",
            budget_json="{}",
            assay_version="0.1.0",
            status="interrupted",
        )
        store.add_arm(
            EvalArm("run-bad", "arm-a", _HASH, "claude", "2.1.3", None, "claude-sub", "m1", "{}")
        )
        t1, t2, _t3 = store.plan_trials("run-bad", [("arm-a", f"t{i}", 0) for i in range(1, 4)])
        store.finish_trial(t1.trial_id, Outcome.PASSED, agent_wall_seconds=5.0)
        store.finish_trial(t2.trial_id, Outcome.INFRA_ERROR, error_code="boom")

    assert run_report(cfg, "run-empty") == 1
    assert "no results" in capsys.readouterr().err.lower()

    assert run_report(cfg, "run-bad") == 2
    out = capsys.readouterr().out
    assert "UNRELIABLE" in out
    assert "INCOMPLETE" in out
    assert "1/3" in out  # valid vs planned coverage


@pytest.mark.parametrize(
    "blob",
    [b"{}", b"not json", b'{"stats": 5}', b'{"stats": []}'],
    ids=["no-stats", "not-json", "stats-not-a-mapping", "stats-empty"],
)
def test_a_run_that_recorded_no_usable_stats_is_reported_by_the_config_at_hand(
    tmp_path: Path, blob: bytes
) -> None:
    # A run's config blob may hold no stats the report can read: it recorded none, or it
    # is not what it should be. The report then goes by the config at hand and, with no
    # config, by the default. Either way it is a report, not a failure.
    cat_dir = tmp_path / "cat"
    at_hand = _cfg(cat_dir, max_excluded_share=0.4)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-bare",
            cat.put_blob(blob),
            (Outcome.PASSED,) * 3 + (Outcome.FAILED_TESTS,) * 5,
        )

        rep = build_report(store, "run-bare", catalog=cat, config=at_hand)
        assert rep.max_excluded_share == 0.4
        assert rep.arms[0].bootstrap_ci == cluster_bootstrap_ci(
            _THREE_OF_EIGHT, resamples=500, seed=11
        )

        rep = build_report(store, "run-bare", catalog=cat)
        assert rep.max_excluded_share == 0.10
        assert rep.arms[0].bootstrap_ci == cluster_bootstrap_ci(
            _THREE_OF_EIGHT, resamples=10000, seed=11
        )

        # With no catalog to read the blob from, it is as if there were none.
        rep = build_report(store, "run-bare", config=at_hand)
        assert rep.max_excluded_share == 0.4


def test_a_number_given_to_build_report_explicitly_outranks_both_configs(tmp_path: Path) -> None:
    # Whatever the run recorded and whatever the config at hand says, a threshold or a
    # resample count passed to build_report itself is the one used. It was asked for.
    cat_dir = tmp_path / "cat"
    stored = _cfg(cat_dir, max_excluded_share=0.5)
    at_hand = replace(stored, stats=replace(stored.stats, max_excluded_share=0.01, bootstrap=50))
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-mes",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            (Outcome.PASSED,) * 3 + (Outcome.FAILED_TESTS,) * 5,
        )

        rep = build_report(
            store,
            "run-mes",
            catalog=cat,
            config=at_hand,
            max_excluded_share=0.9,
            bootstrap_resamples=7,
        )
        assert rep.max_excluded_share == 0.9
        assert rep.arms[0].bootstrap_ci == cluster_bootstrap_ci(
            _THREE_OF_EIGHT, resamples=7, seed=11
        )


@pytest.mark.parametrize(
    ("stats", "want_share", "want_boot"),
    [
        ({"max_excluded_share": "most", "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": True, "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": float("nan"), "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": int("9" * 400), "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": 2.0, "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": -0.5, "bootstrap": 50}, 0.4, 50),
        ({"max_excluded_share": 0.5, "bootstrap": "many"}, 0.5, 500),
        ({"max_excluded_share": 0.5, "bootstrap": True}, 0.5, 500),
        ({"max_excluded_share": 0.5, "bootstrap": 0}, 0.5, 500),
        ({"max_excluded_share": 0.5, "bootstrap": 10001}, 0.5, 500),
        ({"max_excluded_share": None, "bootstrap": None}, 0.4, 500),
    ],
    ids=[
        "share-is-text",
        "share-is-true",
        "share-is-nan",
        "share-overflows-a-float",
        "share-is-over-one",
        "share-is-under-zero",
        "bootstrap-is-text",
        "bootstrap-is-true",
        "bootstrap-is-zero",
        "bootstrap-is-over-its-cap",
        "both-null",
    ],
)
def test_a_stored_setting_the_parser_would_not_have_written_is_not_used(
    tmp_path: Path, stats: dict[str, Any], want_share: float, want_boot: int
) -> None:
    # The config parser writes a number between 0 and 1 for the exclusion share, and an
    # integer from 1 to 10000 for the resample count. A stored setting that is not one of
    # those is passed over for the config at hand, each setting on its own; the number
    # stored beside it still counts. Read bare it would hold a run to an exclusion share
    # of 100% (True is an int in Python) or of nothing (NaN compares false), would fail
    # the report taking no resamples, or overflow the float a share is read as — a
    # four-hundred-digit number is no share and no count of draws.
    cat_dir = tmp_path / "cat"
    at_hand = _cfg(cat_dir, max_excluded_share=0.4)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-odd",
            cat.put_blob(json.dumps({"stats": stats}).encode("utf-8")),
            (Outcome.PASSED,) * 3 + (Outcome.FAILED_TESTS,) * 5,
        )

        rep = build_report(store, "run-odd", catalog=cat, config=at_hand)
        assert rep.max_excluded_share == want_share
        assert rep.unreliable is False
        assert rep.arms[0].bootstrap_ci == cluster_bootstrap_ci(
            _THREE_OF_EIGHT, resamples=want_boot, seed=11
        )


def test_the_report_judges_a_run_by_the_stats_it_was_run_with(tmp_path: Path) -> None:
    # The run was planned to tolerate half its finished trials excluded, and to take 50
    # bootstrap resamples. It is reported under a config that has since been tightened to
    # one in a hundred and widened to 500. The report is about the run: the numbers the
    # run was held to are the ones that say whether it is unreliable, and the ones its
    # interval was taken with.
    cat_dir = tmp_path / "cat"
    stored = _cfg(cat_dir, max_excluded_share=0.5)
    stored = replace(stored, stats=replace(stored.stats, bootstrap=50))
    at_hand = replace(stored, stats=replace(stored.stats, max_excluded_share=0.01, bootstrap=500))
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-mes",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            (Outcome.PASSED,) * 3 + (Outcome.INFRA_ERROR,) + (Outcome.FAILED_TESTS,) * 4,
        )
        rep = build_report(store, "run-mes", catalog=cat, config=at_hand)

    arm = rep.arms[0]
    assert arm.excluded_rate == pytest.approx(1 / 8)
    assert rep.max_excluded_share == 0.5
    assert rep.unreliable is False
    assert arm.bootstrap_ci == cluster_bootstrap_ci(_THREE_OF_SEVEN, resamples=50, seed=11)
    # The exit code of `assay eval report` follows the report: 0, not 2 for unreliable.
    assert run_report(at_hand, "run-mes") == 0


@pytest.mark.parametrize(
    "blob",
    [
        {},
        {"credentials": [{"name": "claude-sub", "hosts": ["api.anthropic.com"]}]},
        {"arms": [{"id": "arm-a", "declared_confound": "provider web search on"}]},
    ],
    ids=["nothing", "no-arms", "no-credentials"],
)
def test_an_arm_the_run_recorded_no_metadata_for_is_described_by_the_config_at_hand(
    tmp_path: Path, blob: dict[str, Any]
) -> None:
    # A run's config blob may not describe its arms: it says nothing about them, or
    # nothing about the one thing asked of it. The report then describes each arm by the
    # config at hand, each of its hosts and its confound on its own.
    cat_dir = tmp_path / "cat"
    at_hand = _cfg(cat_dir)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-bare",
            cat.put_blob(json.dumps(blob).encode("utf-8")),
            (Outcome.PASSED, Outcome.FAILED_TESTS),
        )

        arm = build_report(store, "run-bare", catalog=cat, config=at_hand).arms[0]
        assert arm.egress_hosts == ("api.anthropic.com",)
        assert arm.declared_confound == "provider web search on"

        # With no config at hand either, there is nothing to say about the arm.
        arm = build_report(store, "run-bare", catalog=cat).arms[0]
        want_hosts = ("api.anthropic.com",) if "credentials" in blob else ()
        want_confound = "provider web search on" if "arms" in blob else None
        assert arm.egress_hosts == want_hosts
        assert arm.declared_confound == want_confound


def test_the_report_describes_an_arm_by_the_config_it_was_run_with(tmp_path: Path) -> None:
    # The run was planned with its credential reaching api.anthropic.com, under an arm
    # declared to have provider web search on. The config at hand has since changed both:
    # the credential reaches another host, and the confound is no longer declared. The
    # report describes the arm as it was run.
    cat_dir = tmp_path / "cat"
    stored = _cfg(cat_dir)
    at_hand = replace(
        stored,
        credentials=tuple(replace(c, hosts=("api.openai.com",)) for c in stored.credentials),
        arms=tuple(replace(a, declared_confound=None) for a in stored.arms),
    )
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-arm",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            (Outcome.PASSED, Outcome.FAILED_TESTS),
        )
        rep = build_report(store, "run-arm", catalog=cat, config=at_hand)

    arm = rep.arms[0]
    assert arm.credential == "claude-sub"
    assert arm.egress_hosts == ("api.anthropic.com",)
    assert arm.declared_confound == "provider web search on"
    assert "provider web search on" in render_text(rep)


def test_a_task_scored_between_zero_and_one_gets_no_wilson_interval(tmp_path: Path) -> None:
    # Wilson is a binomial interval: passes out of n tasks, each task one yes or one no.
    # A task that ran three times and split its trials is neither, and with such a task
    # among them the interval over the task scores is the bootstrap's alone.
    cat_dir = tmp_path / "cat"
    stored = replace(_cfg(cat_dir), epochs=3)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_epochs(
            store,
            "run-split",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            [
                (Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.INFRA_ERROR),
                (Outcome.PASSED,) * 3,
            ],
        )
        rep = build_report(store, "run-split", catalog=cat, config=stored)

    arm = rep.arms[0]
    assert arm.k_epochs == 3
    assert arm.n_tasks == 2
    assert arm.pass_at_1 == pytest.approx(0.75)
    assert arm.bootstrap_ci is not None
    assert arm.wilson_ci is None
    assert "wilson_95" not in render_text(rep)


@pytest.mark.parametrize(
    ("passing", "failing"),
    [
        (
            (Outcome.PASSED, Outcome.INFRA_ERROR, Outcome.INFRA_ERROR),
            (Outcome.FAILED_TESTS, Outcome.INFRA_ERROR, Outcome.INFRA_ERROR),
        ),
        (
            (Outcome.PASSED, Outcome.PASSED, Outcome.PASSED),
            (Outcome.FAILED_TESTS, Outcome.FAILED_TESTS, Outcome.FAILED_TESTS),
        ),
    ],
    ids=["one-valid-trial-each", "unanimous-each"],
)
def test_a_task_whose_valid_trials_agree_is_one_yes_or_one_no(
    tmp_path: Path,
    passing: tuple[Outcome, ...],
    failing: tuple[Outcome, ...],
) -> None:
    # k is 3: three epochs were planned. A task is still one yes or one no when its valid
    # trials agree, whether that is the one trial left after two were excluded, or all
    # three. Wilson is the interval for passes out of tasks run so, and is exact for it.
    # The report held it back for as long as k said 3.
    cat_dir = tmp_path / "cat"
    stored = replace(_cfg(cat_dir), epochs=3)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_epochs(
            store,
            "run-agree",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            [passing, failing],
        )
        rep = build_report(store, "run-agree", catalog=cat, config=stored)

    arm = rep.arms[0]
    assert arm.k_epochs == 3
    assert arm.n_tasks == 2
    assert arm.pass_at_1 == pytest.approx(0.5)
    assert arm.wilson_ci == pytest.approx(wilson(1, 2))
    assert "wilson_95" in render_text(rep)


@pytest.mark.parametrize(
    ("excluded", "unreliable"), [(1, False), (2, True)], ids=["one-in-ten", "two-in-ten"]
)
def test_a_run_is_unreliable_only_once_its_excluded_share_exceeds_the_threshold(
    tmp_path: Path, excluded: int, unreliable: bool
) -> None:
    # The threshold is a share the run may not exceed. One excluded trial in ten under a
    # threshold of a tenth is at that threshold and not over it, so the run is held to be
    # as reliable as the threshold asked it to be. One more is over it.
    cat_dir = tmp_path / "cat"
    stored = _cfg(cat_dir, max_excluded_share=0.1)
    outcomes = (Outcome.PASSED,) * (10 - excluded) + (Outcome.INFRA_ERROR,) * excluded
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store, "run-share", cat.put_blob(canonical_json(stored).encode("utf-8")), outcomes
        )
        rep = build_report(store, "run-share", catalog=cat, config=stored)

    arm = rep.arms[0]
    assert arm.finished_trials == 10
    assert arm.excluded_trials == excluded
    assert arm.excluded_rate == pytest.approx(0.1 * excluded)
    assert rep.max_excluded_share == 0.1
    assert arm.unreliable is unreliable
    assert rep.unreliable is unreliable
    assert ("BANNER: UNRELIABLE" in render_text(rep)) is unreliable
    # `assay eval report` exits 2 for an unreliable run and 0 otherwise.
    assert run_report(stored, "run-share") == (2 if unreliable else 0)


def test_a_run_interrupted_with_every_trial_terminal_is_still_incomplete(tmp_path: Path) -> None:
    # A run can be interrupted after its last trial finished and before the run itself was
    # marked finished. Every trial is then terminal and none is owed, but the run did not
    # run to its end, and the report says so. Counting trials alone would call it complete.
    cat_dir = tmp_path / "cat"
    stored = _cfg(cat_dir)
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _plan_run(
            store,
            "run-cut",
            cat.put_blob(canonical_json(stored).encode("utf-8")),
            (Outcome.PASSED, Outcome.FAILED_TESTS, Outcome.PASSED),
        )
        store.set_run_status("run-cut", "interrupted")
        rep = build_report(store, "run-cut", catalog=cat, config=stored)

    assert rep.status == "interrupted"
    assert all(a.finished_trials == a.planned_trials for a in rep.arms)
    assert rep.incomplete is True
    assert "BANNER: INCOMPLETE" in render_text(rep)


# --- Wall time and tokens (EV16, 3 of 3). ---------------------------------------------------
# The report prices nothing of its own. The one figure of money in it is the harness's, what it
# said each trial spent at the model's list price, and it is named as that wherever it stands:
# on every line of the text that says cost or USD, and in the JSON under these keys alone.
_COST_KEYS = frozenset(
    {"cost", "total_cost_usd", "mean_cost_usd", "mean_cost_usd_passing", "measured_cost_trials"}
)
_Signs = ("$", "dollar", "\u20ac", "\u00a3")


def assert_prices_nothing_of_its_own(text: str, shown_json: str) -> None:
    """``text`` and ``shown_json`` are a report's two renderings."""
    for line in text.splitlines():
        lowered = line.lower()
        if "cost" in lowered or "usd" in lowered:
            assert "harness-reported" in lowered, line
        for sign in _Signs:
            assert sign not in lowered, (sign, line)
        assert "price" not in lowered.replace("list price", ""), line
    for word in ("price", *_Signs):
        assert word not in shown_json.lower(), word
    held = json.loads(shown_json)
    keys = {key for arm in held["arms"] for key in arm}
    assert {key for key in keys if "cost" in key or "usd" in key} == _COST_KEYS
    for value in _strings(held):
        assert "cost" not in value.lower() and "usd" not in value.lower(), value


def _strings(held: Any) -> Iterator[str]:
    """Every string the JSON holds as a value, under any key and at any depth; a key is
    not one."""
    if isinstance(held, dict):
        for one in held.values():
            yield from _strings(one)
    elif isinstance(held, list):
        for one in held:
            yield from _strings(one)
    elif isinstance(held, str):
        yield held


_TOKEN_BUDGET = canonical_json(
    BudgetSpec(
        max_trials=50, max_wall_hours=1.0, max_tokens=1_000_000, max_tokens_per_trial=100_000
    )
)


def _tokens_run(store: EvalStore, run_id: str, budget_json: str, config_blob: str) -> None:
    """Three arms: tokens measured, measured for some trials, and measured for none.

    Each trial is its outcome, its wall time, its input and output tokens, and its flags.
    """
    store.create_run(
        run_id=run_id,
        config_hash=_HASH,
        config_blob=config_blob,
        task_set_hash=_HASH,
        prompt_hash=_HASH,
        seed=11,
        sandbox_backend="docker",
        budget_json=budget_json,
        assay_version="0.1.0",
        status="finished",
    )
    profile: dict[str, list[tuple[Outcome, float, int | None, int | None, tuple[str, ...]]]] = {
        # An excluded trial's tokens are spent all the same, and its wall time went by.
        "measured": [
            (Outcome.PASSED, 10.0, 100, 50, ()),
            (Outcome.FAILED_TESTS, 20.0, 1000, 500, ()),
            (Outcome.PASSED, 30.0, 300, 100, ()),
            (Outcome.INFRA_ERROR, 40.0, 50, 50, ()),
        ],
        "partial": [
            (Outcome.PASSED, 5.0, 100, 50, ()),
            (Outcome.FAILED_TESTS, 5.0, None, None, ("usage_unknown",)),
            (Outcome.PASSED, 5.0, 300, 100, ()),
        ],
        "unmeasured": [
            (Outcome.PASSED, 5.0, None, None, ()),
            (Outcome.FAILED_TESTS, 5.0, None, None, ()),
        ],
    }
    for arm_id, trials in profile.items():
        store.add_arm(EvalArm(run_id, arm_id, _HASH, "claude", "2.1.3", None, None, "m", "{}"))
        planned = store.plan_trials(run_id, [(arm_id, f"t{i}", 0) for i in range(len(trials))])
        for trial, (outcome, wall, in_tok, out_tok, flags) in zip(planned, trials, strict=True):
            store.finish_trial(
                trial.trial_id,
                outcome,
                agent_wall_seconds=wall,
                input_tokens=in_tok,
                output_tokens=out_tok,
                flags=flags,
            )


def test_the_report_shows_wall_time_and_tokens_per_arm_per_trial_and_per_passing_trial(
    tmp_path: Path,
) -> None:
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _tokens_run(store, "run-tokens", _TOKEN_BUDGET, cat.put_blob(b"{}"))
        rep = build_report(store, "run-tokens", catalog=cat)
    by_id = {arm.arm_id: arm for arm in rep.arms}

    measured = by_id["measured"]
    assert (measured.tokens, measured.total_tokens) == ("measured", 2150)
    assert (measured.mean_tokens, measured.mean_tokens_passing) == (537.5, 275.0)
    walls = (measured.total_wall_seconds, measured.mean_wall_seconds)
    assert walls == (100.0, 25.0) and measured.mean_wall_seconds_passing == 20.0
    assert (measured.max_tokens, measured.token_cap) == (1_000_000, "enforced")

    # A trial that reported no count is missing from the total, and never a zero in it.
    partial = by_id["partial"]
    assert (partial.tokens, partial.total_tokens, partial.mean_tokens) == ("partial", 550, 275.0)
    assert partial.usage_unknown_trials == 1
    assert partial.token_cap == "not fully enforced"

    unmeasured = by_id["unmeasured"]
    assert (unmeasured.tokens, unmeasured.total_tokens) == ("unmeasured", None)
    assert unmeasured.mean_tokens is None
    assert unmeasured.token_cap == "not fully enforced"

    text = render_text(rep)
    for line in (
        "  wall: 100.00s total  per trial 25.00s  per passing trial 20.00s",
        "  tokens: 2150 total  per trial 537.5  per passing trial 275.0  (measured)"
        "  token_cap: 1000000 enforced",
        "  tokens: partial  550 measured over 2 of 3 trials  per trial 275.0"
        "  per passing trial 275.0  token_cap: 1000000 not fully enforced",
        "  tokens: unmeasured  token_cap: 1000000 not fully enforced",
    ):
        assert line in text, line

    shown = json.loads(render_json(rep))
    arms = {arm["arm_id"]: arm for arm in shown["arms"]}
    assert arms["measured"]["tokens"] == "measured"
    assert arms["measured"]["total_tokens"] == 2150
    assert arms["measured"]["mean_tokens_passing"] == 275.0
    assert arms["measured"]["total_wall_seconds"] == 100.0
    assert arms["partial"]["unknown_token_trials"] == 1
    assert arms["unmeasured"]["total_tokens"] is None
    assert arms["unmeasured"]["token_cap"] == "not fully enforced"

    assert_prices_nothing_of_its_own(text, render_json(rep))


def test_a_run_that_set_no_token_cap_says_so(tmp_path: Path) -> None:
    cat_dir = tmp_path / "cat"
    with FileCatalog(cat_dir) as cat:
        store = EvalStore(cat)
        _tokens_run(store, "run-no-cap", "{}", cat.put_blob(b"{}"))
        rep = build_report(store, "run-no-cap", catalog=cat)
    by_id = {arm.arm_id: arm for arm in rep.arms}
    assert by_id["measured"].max_tokens is None
    assert by_id["measured"].token_cap == "none"
    assert by_id["unmeasured"].token_cap == "none"
    text = render_text(rep)
    assert "  tokens: unmeasured  token_cap: none" in text
    assert text.count("token_cap: none") == 3
