"""Drift alerts: what an arm of one fingerprint, task set and setup did against the run
of the same kind made before it.

The runs that finished, were not set aside and are no baseline stand in groups of one
arm's fingerprint, the task-set hash and the setup hash a comparison reads (as_compared's,
so a run that recorded no command is as one that recorded none, and a run whose trials
kept a command nobody hashed joins no other run's arms). In a group the runs stand in the
order they were made, and each run's baseline is the run before it. A run is measured
against its baseline three ways:

- the pass rate over the tasks both hold, by the paired statistics a comparison runs —
  the exact test of the discordant tasks where a task is passed or failed outright, the
  sign-flip permutation where scores are fractions, with its interval and the gap a
  change could have detected — with Holm across every candidate of one report;
- the share of finished trials that broke, by Fisher's exact test of the two-by-two
  table, alerting when the share rose;
- the share itself, against the exclusion share the config allows, with or without a
  baseline.

Every compared number is the run's own against the run before it: a difference is the
run's movement, run minus baseline. A difference the run was not powerful enough to
call, and a baseline too small to compare, are notes and never alerts."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from assay.catalog.store import FileCatalog
from assay.eval.compare import _Z_80, _Z_975, ALPHA
from assay.eval.paired import holm, mcnemar_exact, mde, paired_bootstrap_ci, sign_flip_test
from assay.eval.setup import as_compared, setup_known
from assay.eval.stats import task_scores
from assay.eval.store import EvalArm, EvalRun, EvalStore, EvalStoreError
from assay.eval.types import EvalConfig
from assay.types import Outcome

# the two ways a trial ends without saying what the patch did
_BROKEN = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})

_KIND_PASS_RATE = "pass_rate_drift"
_KIND_INFRA_RISE = "infra_failure_drift"
_KIND_INFRA_HIGH = "infra_share_high"


@dataclass(frozen=True)
class DriftAlert:
    """One drift alert: the kind, the run and its arm, the baseline it was measured
    against, the direction it drifted, and the numbers the kind carries. ``delta`` and
    ``ci`` are the run's own movement against its baseline — run minus baseline, a
    fraction — and ``share`` and ``baseline_share`` are the broken shares."""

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
    table of the same margins, the share of the mass the tables no more likely than
    this one hold, a table's weight read off the hypergeometric as the exact integer
    its counts name."""
    n = a + b + c + d
    if n == 0:
        return 1.0
    r1, c1 = a + b, a + c
    r2 = n - r1
    low, high = max(0, c1 - r2), min(r1, c1)
    best = math.comb(r1, a) * math.comb(r2, c1 - a)
    unlikely = 0
    every = 0
    for x in range(low, high + 1):
        weight = math.comb(r1, x) * math.comb(r2, c1 - x)
        every += weight
        if weight <= best:
            unlikely += weight
    return unlikely / every


@dataclass(frozen=True)
class _Entity:
    """One arm of one qualifying run: what stands in a group."""

    run: EvalRun
    arm: EvalArm
    setup: str | None


def _entities(store: EvalStore) -> list[_Entity]:
    """The arms of the runs that finished, were not set aside and are no baseline, with
    the setup a comparison reads, in the order the runs were made. A run whose trials
    kept a setup command nobody hashed reads as its own, and joins no other run's
    group."""
    found: list[_Entity] = []
    for run in store.list_runs():
        if run.status != "finished" or run.superseded or run.baseline_json is not None:
            continue
        read = replace(as_compared(store, run), setup_hash=setup_known(store, run))
        for arm in store.arms(run.run_id):
            if arm.arm_id == "human" or arm.harness == "human":
                continue
            found.append(_Entity(read, arm, read.setup_hash))
    found.sort(key=lambda one: (one.run.created_at, one.run.run_id))
    return found


def _broken_share(trials: tuple[Any, ...]) -> float | None:
    """The share of a run's finished trials that ended broken, or None where none
    finished."""
    finished = [one for one in trials if one.status == "done" and one.outcome is not None]
    if not finished:
        return None
    broken = sum(1 for one in finished if one.outcome in _BROKEN)
    return broken / len(finished)


def _pairs(
    entities: Sequence[_Entity], run_ids: Sequence[str] | None = None
) -> dict[tuple[str, str], tuple[_Entity, _Entity]]:
    """The measured pairs of the store's groups: each run that stands after another of
    its group, against the run before it — every group's chain, or the runs named only.

    A run that was not named still stands in its chain: the one after it reads against
    it all the same. No arm of a run is paired with the run made before itself: two
    arms of one run stand in one group, and neither is the run before the other."""
    groups: dict[tuple[str, str, str | None], list[_Entity]] = {}
    for one in entities:
        key = (one.arm.fingerprint, one.run.task_set_hash, one.setup)
        groups.setdefault(key, []).append(one)

    measured: dict[tuple[str, str], tuple[_Entity, _Entity]] = {}
    for members in groups.values():
        for before, after in zip(members, members[1:], strict=False):
            if before.run.run_id == after.run.run_id:
                continue
            if run_ids is None or after.run.run_id in run_ids:
                measured[(after.run.run_id, after.arm.arm_id)] = (before, after)
    return measured


def checked_runs(store: EvalStore, run_ids: Sequence[str]) -> list[str]:
    """The runs named, each one the store holds that was not set aside and is no
    baseline: anything else is refused, one line naming every run it does not hold
    and how many runs are stored."""
    known = {run.run_id for run in store.list_runs()}
    unknown = [one for one in dict.fromkeys(run_ids) if one not in known]
    if unknown:
        raise EvalStoreError(
            f"unknown run: {', '.join(repr(one) for one in unknown)}. {_runs_stored(store)}"
        )
    said: list[str] = []
    for run_id in run_ids:
        run = store.get_run(run_id)
        if run is None:
            raise EvalStoreError(f"unknown run: {run_id!r}. {_runs_stored(store)}")
        if run.superseded:
            replaces = (
                f"superseded by run {run.superseded_by!r}" if run.superseded_by else "superseded"
            )
            raise EvalStoreError(f"cannot read run {run_id!r}: it is {replaces}")
        if run.baseline_json is not None:
            raise EvalStoreError(f"cannot read run {run_id!r}: it is a baseline")
        said.append(run_id)
    return said


def _runs_stored(store: EvalStore) -> str:
    """The runs there are, counted, for a run id that is none of them: the count, and
    at most the first five by name, so the line's width does not grow with the store."""
    ids = sorted(run.run_id for run in store.list_runs())
    if not ids:
        return "The store holds no run"
    named = ", ".join(ids[:5])
    if len(ids) > 5:
        named += ", ..."
    return f"The store holds {len(ids)} run{'s' if len(ids) != 1 else ''}: {named}"


def _walk(
    store: EvalStore,
    config: EvalConfig | None,
    run_ids: Sequence[str] | None,
    *,
    catalog: FileCatalog | None,
) -> tuple[
    dict[tuple[str, str], tuple[_Entity, _Entity]],
    list[DriftAlert],
    list[DriftNote],
    list[tuple[str, str, str, str | None, float, dict[str, Any]]],
]:
    """One walk of the store: the pairs it measures — every group's chain where no run
    is named, the named runs' own pairs where some are — the bound alerts of the runs
    it measures, the pairs' notes, and the candidates Holm is to read."""
    # One reading is one look at a time, not a snapshot: the store offers no
    # whole-store snapshot to take, so the runs, their arms and trials and the configs
    # they stored are read as separate queries. One writer at a time is the assumption
    # the eval commands keep among themselves; a reading may stand an instant behind a
    # write, and says what the store said at each of its looks.
    from assay.eval.report import load_blob_config, stats_settings, stats_settings_said

    entities = _entities(store)
    measured = _pairs(entities, run_ids)
    watched = None if run_ids is None else frozenset(run_ids)

    notes: list[DriftNote] = []
    candidates: list[tuple[str, str, str, str | None, float, dict[str, Any]]] = []
    alerts: list[DriftAlert] = []

    # the bound says so of every run the reading measures, with or without a baseline
    bound = stats_settings({}, config).max_excluded_share
    for one in entities:
        if watched is not None and one.run.run_id not in watched:
            continue
        share = _broken_share(store.trials(one.run.run_id))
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
        stored, ill_said = stats_settings_said(blob, config)
        if ill_said is not None:
            # the stored block holds a setting no config may hold: it is an ill-shaped
            # blob, read by the config at hand, and the reading says so
            notes.append(
                DriftNote(
                    run_id=after.run.run_id,
                    arm_id=arm_id,
                    baseline_id=before.run.run_id,
                    said=f"{after.run.run_id}:{arm_id}: {ill_said}",
                )
            )
        seed = after.run.seed

        # the pair reads the two arms' own trials: a run's other arms held what they
        # held, and no word of it is this pair's
        base_trials = store.trials(before.run.run_id, arm_id=before.arm.arm_id)
        run_trials = store.trials(after.run.run_id, arm_id=after.arm.arm_id)
        base_share = _broken_share(base_trials)
        run_share = _broken_share(run_trials)

        base_scores = task_scores(base_trials)
        run_scores = task_scores(run_trials)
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

        # the pass rate, by the paired statistics a comparison runs; the difference is
        # the run's own movement against the run before it, as compare's ``b`` against
        # its ``a``
        held = [(base_scores[one], run_scores[one]) for one in common]
        d = [y - x for x, y in held]
        delta = sum(d) / len(d)
        ci = paired_bootstrap_ci(d, resamples=stored.bootstrap, seed=seed)
        n = len(common)
        if all(x in (0.0, 1.0) and y in (0.0, 1.0) for x, y in held):
            # Binary scores: the exact test on the discordant tasks, and the gap that
            # test detects, as a comparison reads the same pair.
            a_pass_b_fail = sum(1 for x, y in held if x == 1.0 and y == 0.0)
            b_pass_a_fail = sum(1 for x, y in held if y == 1.0 and x == 0.0)
            p_raw: float = mcnemar_exact(a_pass_b_fail, b_pass_a_fail)
            discordant = a_pass_b_fail + b_pass_a_fail
            mde_value = mde(n, max(discordant / n, 1.0 / n))
        else:
            p_raw = sign_flip_test(d, draws=stored.permutations, seed=seed)
            mde_value = (_Z_975 + _Z_80) * statistics.pstdev(d) / (n**0.5)
        from assay.eval.compare import BETTER_BUT_UNDERPOWERED, TIE, decide_verdict

        verdict, side = decide_verdict(delta, ci, p_raw, mde_value)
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
                        "direction": "better" if side == "b" else "worse",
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
                        "share": run_share,
                        "baseline_share": base_share,
                    },
                )
            )

    return measured, alerts, notes, candidates


def _told(
    candidates: list[tuple[str, str, str, str | None, float, dict[str, Any]]],
) -> tuple[list[DriftAlert], list[DriftNote]]:
    """Holm across the family's candidates: one under the level is an alert of its
    kind, one over it a note that carries its adjusted p."""
    alerts: list[DriftAlert] = []
    notes: list[DriftNote] = []
    if candidates:
        adjusted = holm([one[4] for one in candidates])
        for (kind, run_id, arm_id, baseline_id, _p_raw, extra), p_adj in zip(
            candidates, adjusted, strict=True
        ):
            if p_adj >= ALPHA:
                notes.append(
                    DriftNote(
                        run_id=run_id,
                        arm_id=arm_id,
                        baseline_id=baseline_id,
                        said=(
                            f"{run_id}:{arm_id} drifted against {baseline_id}, and the"
                            f" family-adjusted p of {p_adj:.4f} is not under the level"
                        ),
                    )
                )
                continue
            if kind == _KIND_PASS_RATE:
                said = (
                    f"pass_rate_drift: {run_id}:{arm_id} drifted {extra['direction']}"
                    f" against {baseline_id} by {extra['delta'] * 100:+.1f} points"
                    f" ({extra['ci'][0] * 100:.1f}%, {extra['ci'][1] * 100:.1f}%),"
                    f" adjusted p {p_adj:.4f}"
                )
                alerts.append(
                    DriftAlert(
                        kind=kind,
                        run_id=run_id,
                        arm_id=arm_id,
                        baseline_id=baseline_id,
                        direction=extra["direction"],
                        delta=extra["delta"],
                        ci=extra["ci"],
                        p=p_adj,
                        share=None,
                        baseline_share=None,
                        said=said,
                    )
                )
            else:
                said = (
                    f"infra_failure_drift: {run_id}:{arm_id} holds {extra['share']:.0%} of"
                    f" its trials broken against {baseline_id}'s"
                    f" {extra['baseline_share']:.0%}, adjusted p {p_adj:.4f}"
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
                        share=extra["share"],
                        baseline_share=extra["baseline_share"],
                        said=said,
                    )
                )
    return alerts, notes


def _read(
    store: EvalStore,
    config: EvalConfig | None,
    run_ids: Sequence[str] | None,
    *,
    catalog: FileCatalog | None,
) -> tuple[DriftReport, dict[tuple[str, str], tuple[_Entity, _Entity]]]:
    """One reading of the store: the alerts and notes, and the pairs they came from."""
    measured, alerts, notes, candidates = _walk(store, config, run_ids, catalog=catalog)
    family_alerts, family_notes = _told(candidates)
    return DriftReport(tuple(alerts + family_alerts), tuple(notes + family_notes)), measured


def drift_alerts(
    store: EvalStore,
    config: EvalConfig | None,
    run_ids: list[str] | None = None,
    *,
    catalog: FileCatalog | None = None,
) -> DriftReport:
    """The drift alerts and notes of the store's groups, or of the runs named — every
    run of the store still stands in a group, but only the runs named are measured."""
    return _read(store, config, run_ids, catalog=catalog)[0]


def drift_alerts_by_run(
    store: EvalStore,
    config: EvalConfig | None,
    *,
    catalog: FileCatalog | None = None,
) -> dict[str, DriftReport]:
    """One walk of the whole store, and each measured run's own report: the run read in
    the family its own pairs hold, with its bound alerts and its notes — what a reading
    of the run alone would say it, said once for every run of the store."""
    measured, bound, notes, candidates = _walk(store, config, None, catalog=catalog)
    family: dict[str, list[tuple[str, str, str, str | None, float, dict[str, Any]]]] = {}
    for one in candidates:
        family.setdefault(one[1], []).append(one)
    held: dict[str, DriftReport] = {}
    runs = sorted({after.run.run_id for _, after in measured.values()} | {a.run_id for a in bound})
    for run_id in runs:
        run_alerts = [a for a in bound if a.run_id == run_id]
        run_notes = [n for n in notes if n.run_id == run_id]
        more_alerts, more_notes = _told(family.get(run_id, []))
        held[run_id] = DriftReport(tuple(run_alerts + more_alerts), tuple(run_notes + more_notes))
    return held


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
    held, measured = _read(store, config, [run_id], catalog=catalog)
    mine = [one for one in held.alerts if one.run_id == run_id]
    if mine:
        return "Alerts\n" + "\n".join(one.said for one in mine)
    told = [one for one in held.notes if one.run_id == run_id]
    if any(after.run.run_id == run_id for _, after in measured.values()):
        said = "Alerts\nno drift alert against run " + run_id
        if told:
            said += "\n" + "\n".join(one.said for one in told)
        return said
    return None


def _done(trials: tuple[Any, ...]) -> int:
    """How many of a run's trials finished saying what the patch did."""
    return sum(1 for one in trials if one.status == "done" and one.outcome is not None)
