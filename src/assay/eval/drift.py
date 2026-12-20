"""Drift alerts: what an arm of one fingerprint, task set and setup did against the run
of the same kind made before it.

The runs that finished, were not set aside and are no baseline stand in groups of one
arm's fingerprint, the task-set hash and the setup hash a comparison reads (as_compared's,
so a run that recorded no command is as one that recorded none). In a group the runs
stand in the order they were made, and each run's baseline is the run before it. A run is
measured against its baseline three ways:

- the pass rate over the tasks both hold, by the paired statistics a comparison runs —
  the sign-flip exact test, its interval, the gap a change could have detected — with
  Holm across every alert of one report;
- the share of finished trials that broke, by Fisher's exact test of the two-by-two
  table, alerting when the share rose;
- the share itself, against the exclusion share the config allows, with or without a
  baseline.

A difference the run was not powerful enough to call, and a baseline too small to
compare, are notes and never alerts."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from assay.catalog.store import FileCatalog
from assay.eval.paired import holm, paired_bootstrap_ci, sign_flip_test
from assay.eval.setup import as_compared
from assay.eval.store import EvalArm, EvalRun, EvalStore
from assay.eval.types import EvalConfig
from assay.types import Outcome

# the two ways a trial ends without saying what the patch did
_BROKEN = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})

# the two-sided z of 97.5% and of 80% power, as compare's verdict takes them
_Z_975 = 1.959964
_Z_80 = 0.841621
_ALPHA = 0.05

_KIND_PASS_RATE = "pass_rate_drift"
_KIND_INFRA_RISE = "infra_failure_drift"
_KIND_INFRA_HIGH = "infra_share_high"


@dataclass(frozen=True)
class DriftAlert:
    """One drift alert: the kind, the run and its arm, the baseline it was measured
    against, the direction it drifted, and the numbers the kind carries."""

    kind: str
    run_id: str
    arm_id: str
    baseline_id: str | None
    direction: str | None
    delta: float | None
    ci: tuple[float, float] | None
    p: float | None
    share: float | None
    baseline_share: float | None
    said: str


@dataclass(frozen=True)
class DriftNote:
    """What a run of a group is told of without being alerted: a baseline too small to
    compare, or a difference the run could not have detected."""

    run_id: str
    arm_id: str
    baseline_id: str | None
    said: str


@dataclass(frozen=True)
class DriftReport:
    """The alerts and the notes of one reading of the store."""

    alerts: tuple[DriftAlert, ...]
    notes: tuple[DriftNote, ...]


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """The two-sided exact p of the two-by-two table ``[[a, b], [c, d]]``: over every
    table of the same margins, the mass of the tables no more likely than this one, a
    table's mass read off the hypergeometric through ``math.lgamma``."""
    n = a + b + c + d
    if n == 0:
        return 1.0
    r1, c1 = a + b, a + c
    r2 = n - r1
    low, high = max(0, c1 - r2), min(r1, c1)

    def log_mass(x: int) -> float:
        return (
            math.lgamma(r1 + 1)
            - math.lgamma(x + 1)
            - math.lgamma(r1 - x + 1)
            + math.lgamma(r2 + 1)
            - math.lgamma(c1 - x + 1)
            - math.lgamma(r2 - c1 + x + 1)
        )

    observed = log_mass(a)
    unlikely = 0.0
    every = 0.0
    for x in range(low, high + 1):
        mass = math.exp(log_mass(x))
        every += mass
        if log_mass(x) <= observed + 1e-9:
            unlikely += mass
    if every == 0.0:
        return 1.0
    said: float = min(1.0, unlikely / every)
    return said


@dataclass(frozen=True)
class _Entity:
    """One arm of one qualifying run: what stands in a group."""

    run: EvalRun
    arm: EvalArm
    setup: str | None


def _entities(store: EvalStore) -> list[_Entity]:
    """The arms of the runs that finished, were not set aside and are no baseline, with
    the setup a comparison reads, in the order the runs were made."""
    found: list[_Entity] = []
    for run in store.list_runs():
        if run.status != "finished" or run.superseded or run.baseline_json is not None:
            continue
        read = as_compared(store, run)
        for arm in store.arms(run.run_id):
            if arm.arm_id == "human" or arm.harness == "human":
                continue
            found.append(_Entity(read, arm, read.setup_hash))
    found.sort(key=lambda one: (one.run.created_at, one.run.run_id))
    return found


def _valid_scores(trials: tuple[Any, ...]) -> dict[str, float]:
    """Per-task pass fraction over the trials that finished saying what the patch did."""
    by_task: dict[str, list[float]] = {}
    for one in trials:
        if one.status != "done" or one.outcome is None or one.outcome in _BROKEN:
            continue
        by_task.setdefault(one.task_id, []).append(
            1.0 if one.outcome == Outcome.PASSED.value else 0.0
        )
    return {name: sum(ones) / len(ones) for name, ones in by_task.items()}


def _broken_share(trials: tuple[Any, ...]) -> float | None:
    """The share of a run's finished trials that ended broken, or None where none
    finished."""
    finished = [one for one in trials if one.status == "done" and one.outcome is not None]
    if not finished:
        return None
    broken = sum(1 for one in finished if one.outcome in _BROKEN)
    return broken / len(finished)


def drift_alerts(
    store: EvalStore,
    config: EvalConfig | None,
    run_ids: list[str] | None = None,
    *,
    catalog: FileCatalog | None = None,
) -> DriftReport:
    """The drift alerts and notes of the store's groups, or of the runs named — every
    run of the store still stands in a group, but only the runs named are measured."""
    from assay.eval.report import load_blob_config, stats_settings
    from assay.eval.stats import StatsError

    entities = _entities(store)
    measured = _pairs(store, run_ids)

    notes: list[DriftNote] = []
    candidates: list[tuple[str, str, str, str | None, float, dict[str, Any]]] = []
    alerts: list[DriftAlert] = []

    # the bound says so of every run of a group, with or without a baseline before it
    for one in entities:
        share = _broken_share(store.trials(one.run.run_id))
        bound = stats_settings({}, config).max_excluded_share
        if share is not None and share > bound:
            alerts.append(
                DriftAlert(
                    kind=_KIND_INFRA_HIGH,
                    run_id=one.run.run_id,
                    arm_id=one.arm.arm_id,
                    baseline_id=None,
                    direction="over",
                    delta=None,
                    ci=None,
                    p=None,
                    share=share,
                    baseline_share=None,
                    said=(
                        f"infra_share_high: {one.run.run_id}:{one.arm.arm_id} holds"
                        f" {share:.0%} of its trials broken, over the {bound:.0%}"
                        " the config allows"
                    ),
                )
            )

    for _after_id, (before, after) in measured.items():
        arm_id = after.arm.arm_id
        blob = load_blob_config(catalog, after.run.config_blob) if catalog is not None else {}
        stored = stats_settings(blob, config)
        seed = after.run.seed

        base_trials = store.trials(before.run.run_id)
        run_trials = store.trials(after.run.run_id)
        base_share = _broken_share(base_trials)
        run_share = _broken_share(run_trials)

        base_scores = _valid_scores(base_trials)
        run_scores = _valid_scores(run_trials)
        common = sorted(set(base_scores) & set(run_scores))
        if not common or not base_scores:
            notes.append(
                DriftNote(
                    run_id=after.run.run_id,
                    arm_id=arm_id,
                    baseline_id=before.run.run_id,
                    said=(
                        f"{after.run.run_id}:{arm_id} holds no finished task in common"
                        f" with {before.run.run_id}, so nothing is compared"
                    ),
                )
            )
            continue

        # the pass rate, by the paired statistics a comparison runs
        d = [base_scores[one] - run_scores[one] for one in common]
        delta = sum(d) / len(d)
        ci = paired_bootstrap_ci(d, resamples=stored.bootstrap, seed=seed)
        try:
            p_raw = sign_flip_test(d, draws=stored.permutations, seed=seed)
        except StatsError:
            p_raw = 1.0
        n = len(common)
        mde = (_Z_975 + _Z_80) * _pstdev(d) / (n**0.5)
        from assay.eval.compare import BETTER_BUT_UNDERPOWERED, TIE, decide_verdict

        verdict, side = decide_verdict(delta, ci, p_raw, mde)
        if verdict == BETTER_BUT_UNDERPOWERED:
            notes.append(
                DriftNote(
                    run_id=after.run.run_id,
                    arm_id=arm_id,
                    baseline_id=before.run.run_id,
                    said=(
                        f"{after.run.run_id}:{arm_id} moved {delta * 100:+.1f} points"
                        f" against {before.run.run_id}, wider than its spread could have"
                        " detected: no alert"
                    ),
                )
            )
        elif verdict != TIE:
            candidates.append(
                (
                    _KIND_PASS_RATE,
                    after.run.run_id,
                    arm_id,
                    before.run.run_id,
                    p_raw,
                    {
                        "direction": "worse" if side == "b" else "better",
                        "delta": delta,
                        "ci": ci,
                    },
                )
            )

        # the broken share, by Fisher's own test, only where it rose
        if base_share is not None and run_share is not None and run_share > base_share:
            broken_run = round(run_share * _done(run_trials))
            broken_base = round(base_share * _done(base_trials))
            p_raw_fisher = fisher_exact(
                broken_run,
                _done(run_trials) - broken_run,
                broken_base,
                _done(base_trials) - broken_base,
            )
            candidates.append(
                (
                    _KIND_INFRA_RISE,
                    after.run.run_id,
                    arm_id,
                    before.run.run_id,
                    p_raw_fisher,
                    {
                        "direction": "rise",
                        "share": run_share,
                        "baseline_share": base_share,
                    },
                )
            )

    # Holm across every candidate of the report
    if candidates:
        adjusted = holm([one[4] for one in candidates])
        for (kind, run_id, arm_id, baseline_id, _p_raw, extra), p_adj in zip(
            candidates, adjusted, strict=True
        ):
            if p_adj >= _ALPHA:
                notes.append(
                    DriftNote(
                        run_id=run_id,
                        arm_id=arm_id,
                        baseline_id=baseline_id,
                        said=(
                            f"{run_id}:{arm_id} drifted against {baseline_id}, and the"
                            f" family-adjusted p of {p_adj:.4f} is over the level"
                        ),
                    )
                )
                continue
            if kind == _KIND_PASS_RATE:
                delta = extra["delta"]
                ci = extra["ci"]
                direction = extra["direction"]
                # the line says the arm's own movement: a drift the pair read as the
                # baseline's +70 points is the run's -70
                movement = delta if direction == "better" else -delta
                said = (
                    f"pass_rate_drift: {run_id}:{arm_id} drifted {direction} against"
                    f" {baseline_id} by {movement * 100:+.1f} points"
                    f" ({ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%), adjusted p {p_adj:.4f}"
                )
                alerts.append(
                    DriftAlert(
                        kind=kind,
                        run_id=run_id,
                        arm_id=arm_id,
                        baseline_id=baseline_id,
                        direction=direction,
                        delta=movement,
                        ci=ci,
                        p=p_adj,
                        share=None,
                        baseline_share=None,
                        said=said,
                    )
                )
            else:
                share = extra["share"]
                base_share = extra["baseline_share"]
                said = (
                    f"infra_failure_drift: {run_id}:{arm_id} holds {share:.0%} of its"
                    f" trials broken against {baseline_id}'s {base_share:.0%},"
                    f" adjusted p {p_adj:.4f}"
                )
                alerts.append(
                    DriftAlert(
                        kind=kind,
                        run_id=run_id,
                        arm_id=arm_id,
                        baseline_id=baseline_id,
                        direction="rise",
                        delta=None,
                        ci=None,
                        p=p_adj,
                        share=share,
                        baseline_share=base_share,
                        said=said,
                    )
                )
    return DriftReport(tuple(alerts), tuple(notes))


def _pairs(
    store: EvalStore, run_ids: list[str] | None = None
) -> dict[str, tuple[_Entity, _Entity]]:
    """The measured pairs of the store's groups: each run that stands after another of
    its group, against the run before it — every group's chain, or the runs named only.

    A run that was not named still stands in its chain: the one after it reads against
    it all the same."""
    entities = _entities(store)
    groups: dict[tuple[str, str, str | None], list[_Entity]] = {}
    for one in entities:
        key = (one.arm.fingerprint, one.run.task_set_hash, one.setup)
        groups.setdefault(key, []).append(one)

    measured: dict[str, tuple[_Entity, _Entity]] = {}
    for members in groups.values():
        for before, after in zip(members, members[1:], strict=False):
            if run_ids is None or after.run.run_id in run_ids:
                measured[after.run.run_id] = (before, after)
    return measured


def drift_section(
    store: EvalStore,
    config: EvalConfig | None,
    run_id: str,
    *,
    catalog: FileCatalog | None = None,
) -> str | None:
    """The Alerts section of a run's report: one line per alert of the run's own group,
    or the word that none was found where the run holds a baseline, or None where the
    run stands first in no group and has nothing to read against."""
    held = drift_alerts(store, config, [run_id], catalog=catalog)
    mine = [one for one in held.alerts if one.run_id == run_id]
    if mine:
        return "Alerts\n" + "\n".join(one.said for one in mine)
    told = [one for one in held.notes if one.run_id == run_id]
    if _pairs(store, [run_id]).get(run_id) is not None:
        said = "Alerts\nno drift alert against run " + run_id
        if told:
            said += "\n" + "\n".join(one.said for one in told)
        return said
    return None


def _pstdev(d: Sequence[float]) -> float:
    """The population standard deviation of the differences, 0.0 where they all stand."""
    if not d:
        return 0.0
    mean = sum(d) / len(d)
    said: float = (sum((one - mean) ** 2 for one in d) / len(d)) ** 0.5
    return said


def _done(trials: tuple[Any, ...]) -> int:
    """How many of a run's trials finished saying what the patch did."""
    return sum(1 for one in trials if one.status == "done" and one.outcome is not None)
