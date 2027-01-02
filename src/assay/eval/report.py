"""Per-arm pass-rate report with intervals, tiers, coverage, and banners (EV12)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from assay.catalog.errors import CatalogError
from assay.catalog.records import RecordFilter
from assay.catalog.store import FileCatalog
from assay.eval.cost import trial_costs
from assay.eval.paired import paired_bootstrap_ci, sign_flip_test
from assay.eval.sandbox.base import EgressDenial
from assay.eval.setup import NO_SETUP, setup_said
from assay.eval.stats import (
    cluster_bootstrap_ci,
    dropped_tasks,
    pass_at_1,
    task_scores,
    wilson,
)
from assay.eval.store import EvalArm, EvalStore, EvalStoreError, EvalTrial, SetupRecord
from assay.eval.tools import said_of, tools_line
from assay.eval.types import EvalConfig, StatsSpec
from assay.types import Outcome

_EXCLUDED_OUTCOMES = frozenset({Outcome.INFRA_ERROR.value, Outcome.GRADER_ERROR.value})


class EmptyReportError(ValueError):
    """Raised when a run has zero finished trials to report."""


@dataclass(frozen=True)
class TierSummary:
    tier: str
    n_tasks: int
    pass_at_1: float


@dataclass(frozen=True)
class DenialCount:
    """The times one connection was refused, over a set of trials.

    A refusal the sandbox only counted, of those it did not keep one by one, has no host,
    port or binary: the reason and the times.
    """

    host: str
    port: int
    reason: str
    # The executable the sandbox's log named for it, when it named one.
    binary: str
    count: int


def count_denials(denials: Iterable[EgressDenial]) -> tuple[DenialCount, ...]:
    """Each connection refused once, with the times it was: the most refused first. A refusal
    counted by the sandbox and not kept one by one brings the times it stands for."""
    counts: dict[tuple[str, int, str, str], int] = {}
    for denial in denials:
        key = (denial.host, denial.port, denial.reason, denial.binary)
        counts[key] = counts.get(key, 0) + denial.count
    return tuple(
        DenialCount(*key, count=count)
        for key, count in sorted(counts.items(), key=lambda said: (-said[1], said[0]))
    )


def denial_line(denial: DenialCount) -> str:
    """One refusal as a line says it: ``example.com:443 transparent_tcp_policy_denied x6 from
    /usr/local/bin/python3.12``. A name refused before there was a connection has no binary.
    One the sandbox only counted has no host, port or binary either:
    ``transparent_tcp_policy_denied x800 (only counted)``."""
    if not denial.host:
        return f"{denial.reason} x{denial.count} (only counted)"
    said = f"{denial.host}:{denial.port} {denial.reason} x{denial.count}"
    return f"{said} from {denial.binary}" if denial.binary else said


def denial_json(denial: DenialCount) -> dict[str, Any]:
    return {
        "host": denial.host,
        "port": denial.port,
        "reason": denial.reason,
        "binary": denial.binary,
        "count": denial.count,
    }


@dataclass(frozen=True)
class ArmReport:
    arm_id: str
    fingerprint: str
    harness: str
    harness_version: str
    bundle_digest: str | None
    model: str
    credential: str | None
    egress_hosts: tuple[str, ...]
    declared_confound: str | None
    n_tasks: int
    k_epochs: int
    planned_trials: int
    valid_trials: int
    finished_trials: int
    excluded_trials: int
    excluded_rate: float
    unreliable: bool
    pass_at_1: float | None
    bootstrap_ci: tuple[float, float] | None
    wilson_ci: tuple[float, float] | None
    crash_adjusted_pass_at_1: float | None
    outcome_counts: Mapping[str, int]
    mean_wall_seconds: float | None
    egress_denied: int
    # Each connection refused, once, with the times it was; the most refused first.
    egress_denials: tuple[DenialCount, ...]
    dropped_tasks: tuple[str, ...]
    tiers: tuple[TierSummary, ...]
    total_wall_seconds: float | None
    mean_wall_seconds_passing: float | None
    # "measured", "partial" where a trial reported no count, or "unmeasured".
    tokens: str
    total_tokens: int | None
    mean_tokens: float | None
    mean_tokens_passing: float | None
    measured_token_trials: int
    usage_unknown_trials: int
    # The run's own cap, and whether it held for this arm: "enforced", "not fully
    # enforced" where tokens went uncounted, or "none" where the run set no cap.
    max_tokens: int | None
    token_cap: str
    # What the harness reported as each trial's cost, at the model's list price: "measured",
    # "partial" where a trial's log held none, or "unmeasured". A trial whose harness said
    # none is missing from the sums, and is never a zero in them.
    cost: str
    total_cost_usd: float | None
    mean_cost_usd: float | None
    mean_cost_usd_passing: float | None
    measured_cost_trials: int
    # What the arm's trials kept of their setup command: how long the commands took together
    # and over how many trials, and the paths they left out of the patch. Nothing over none.
    setup_seconds_total: float | None = None
    setup_trials: int = 0
    setup_mean_seconds: float | None = None
    setup_held: tuple[str, ...] = ()
    # What the arm named as its tools, as :func:`assay.eval.tools.said_of` says them: None
    # where none is recorded.
    tools: Any = None


@dataclass(frozen=True)
class SupersededRun:
    """That the run was set aside: the run that replaces it (None where none is named), when
    it was marked and why."""

    by: str | None
    at: datetime
    reason: str


@dataclass(frozen=True)
class Report:
    run_id: str
    status: str
    task_set_hash: str
    prompt_hash: str
    seed: int
    sandbox_backend: str
    max_excluded_share: float
    incomplete: bool
    unreliable: bool
    arms: tuple[ArmReport, ...]
    # The setup the run recorded when it was made, by hash, or "none". None for a run
    # recorded before runs recorded their setup.
    setup_hash: str | None = None
    # That the run was set aside, or None where it was not: said at the top of the report,
    # its results being not to be read.
    superseded: SupersededRun | None = None
    # The scorecard, where a report of a run with results is built; None where none was
    # built.
    scorecard: Scorecard | None = None


@dataclass(frozen=True)
class ScorecardCell:
    """One arm — or the human — over one suite: what the scorecard says of it."""

    arm_id: str
    n: int
    pass_rate: float | None
    ci: tuple[float, float] | None
    crash_adjusted: float | None
    regressions: int
    median_working: float | None
    tokens: int | None
    cost: float | None
    tool_calls: int | None

    def pass_rate_text(self) -> str:
        """The rate as the scorecard says it: the passes of the tasks, then the rate.

        Where the per-task scores are fractional (epochs), the count of whole tasks
        would contradict the rate beside it — 7 of 8 is not 92.5% — so the mean is
        said with its decimals instead."""
        if self.pass_rate is None:
            return "0 of 0 = NA"
        whole = round(self.pass_rate * self.n)
        if abs(whole / self.n - self.pass_rate) < 1e-9:
            return f"{whole} of {self.n} = {self.pass_rate * 100:.1f}%"
        return f"mean {self.pass_rate:.3g} of 1 over {self.n} tasks = {self.pass_rate * 100:.1f}%"


@dataclass(frozen=True)
class ScorecardPaired:
    """One arm against the human arm on the tasks both hold, in one suite."""

    arm_id: str
    delta: float | None
    ci: tuple[float, float] | None
    call: str
    ratio: str


@dataclass(frozen=True)
class ScorecardSuite:
    """One suite — the whole task set or a tier — of the scorecard."""

    suite: str
    n_tasks: int
    cells: tuple[ScorecardCell, ...]
    paired: tuple[ScorecardPaired, ...]


@dataclass(frozen=True)
class Scorecard:
    """The scorecard of a run: its suites, the baseline they were read against, and whether
    a baseline was asked for at all."""

    baseline: str | None
    asked: bool
    suites: tuple[ScorecardSuite, ...]


@dataclass(frozen=True)
class StatsSettings:
    """The statistics settings a run is read by: its own where it stored them."""

    max_excluded_share: float
    bootstrap: int
    permutations: int


def load_blob_config(catalog: FileCatalog | None, blob_ref: str) -> dict[str, Any]:
    """The config a run stored, as the dict it was written as; empty if unreadable."""
    if catalog is None or not blob_ref:
        return {}
    try:
        raw = catalog.get_blob(blob_ref)
        parsed = json.loads(raw.decode("utf-8"))
    except (CatalogError, ValueError, UnicodeDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _arm_meta(
    arm: EvalArm, config: EvalConfig | None, blob_cfg: Mapping[str, Any]
) -> tuple[tuple[str, ...], str | None]:
    """The hosts ``arm``'s credential reaches, and the confound it declares.

    Read from the config the run stored, which is the one the arm was run under. A config
    edited since changes later runs, not what this arm did. For what the stored config
    does not say, the config at hand stands in.
    """
    hosts: tuple[str, ...] = ()
    confound: str | None = None
    if arm.credential is not None:
        creds = blob_cfg.get("credentials")
        if isinstance(creds, list):
            for c in creds:
                if isinstance(c, dict) and c.get("name") == arm.credential:
                    h = c.get("hosts")
                    if isinstance(h, list):
                        hosts = tuple(str(x) for x in h)
                    break
    arms_cfg = blob_cfg.get("arms")
    if isinstance(arms_cfg, list):
        for a in arms_cfg:
            if isinstance(a, dict) and a.get("id") == arm.arm_id:
                dc = a.get("declared_confound")
                if isinstance(dc, str):
                    confound = dc
                break
    if config is not None:
        if not hosts and arm.credential is not None:
            for c in config.credentials:
                if c.name == arm.credential:
                    hosts = c.hosts
                    break
        if confound is None:
            for a in config.arms:
                if a.id == arm.arm_id:
                    confound = a.declared_confound
                    break
    return hosts, confound


def _tier_lookup(catalog: FileCatalog | None) -> dict[str, str]:
    if catalog is None:
        return {}
    return {
        rec.task_id: (rec.difficulty.human_bucket or "unlabelled")
        for rec in catalog.list_records(RecordFilter())
    }


_BOOTSTRAP_CAP = 10000
_PERMUTATIONS_CAP = 20000


def _stored_threshold(value: Any) -> float | None:
    """The exclusion threshold the run stored, if its config holds a usable number.

    Usable as the config parser would have written it: a number, finite, between 0
    and 1. The bound is settled on the number as stored — a four-hundred-digit integer
    is over 1 before any float is made of it, where that float conversion itself would
    overflow, and no number outside the bounds converts to a float that is not finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        return None
    return float(value)


def _stored_resamples(value: Any, cap: int) -> int | None:
    """A count the run stored (bootstrap resamples or permutation draws), if usable:
    an integer of at least one and at most the count the config's own bounds hold, so
    a four-hundred-digit draw never reaches the resampling loop."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= cap:
        return None
    return value


def stats_settings_said(
    blob_cfg: Mapping[str, Any], at_hand: EvalConfig | None
) -> tuple[StatsSettings, str | None]:
    """The settings to read a run by, and what is said of a stored block that cannot
    be read: where the block holds a setting the config parser would have refused, the
    names of those settings and the word that the config at hand was read instead."""
    raw = blob_cfg.get("stats")
    stats_blob: dict[str, Any] = raw if isinstance(raw, dict) else {}
    threshold = _stored_threshold(stats_blob.get("max_excluded_share"))
    resamples = _stored_resamples(stats_blob.get("bootstrap"), _BOOTSTRAP_CAP)
    permutations = _stored_resamples(stats_blob.get("permutations"), _PERMUTATIONS_CAP)
    fallback = at_hand.stats if at_hand is not None else StatsSpec()
    refused = [
        name
        for name, stored in (
            ("max_excluded_share", threshold),
            ("bootstrap", resamples),
            ("permutations", permutations),
        )
        if stored is None and name in stats_blob
    ]
    settings = StatsSettings(
        max_excluded_share=(threshold if threshold is not None else fallback.max_excluded_share),
        bootstrap=resamples if resamples is not None else fallback.bootstrap,
        permutations=permutations if permutations is not None else fallback.permutations,
    )
    said = None
    if refused:
        said = (
            f"the config it stored holds {', '.join(refused)} outside what a config may"
            " hold, so it is read by the config at hand"
        )
    return settings, said


def stats_settings(blob_cfg: Mapping[str, Any], at_hand: EvalConfig | None) -> StatsSettings:
    """The exclusion threshold and resample counts to read a run by, from its stored config.

    The run's own, from the config it stored, come first: the report is about the run,
    and those are the numbers it was held to and its interval was taken with. A config
    edited since changes how later runs are judged, not this one. For a run that stored
    nothing usable, the config at hand stands in, and after that the default.

    A stored setting is read as the config parser would have written it, or not at all.
    True is an int in Python; read as one it would hold a run to an exclusion share of
    100%, or to a single resample. A setting outside the bounds the config holds —
    a share over 1, a count of draws over the caps, a number no float can hold — is
    refused the same way, and the config at hand read instead.
    """
    return stats_settings_said(blob_cfg, at_hand)[0]


def _stored_max_tokens(budget_json: str) -> int | None:
    """The token cap of the run whose budget block this is, if it set one."""
    try:
        budget = json.loads(budget_json)
    except ValueError:
        return None
    value = budget.get("max_tokens") if isinstance(budget, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def per_trial_cap(budget_json: str) -> int | None:
    """The cap each trial of the run whose budget block this is was held to, if it set one.

    Read as the config parser writes it: an integer. ``None`` where the block sets none, is
    no JSON or is no mapping.
    """
    try:
        budget = json.loads(budget_json)
    except ValueError:
        return None
    value = budget.get("max_tokens_per_trial") if isinstance(budget, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _used(t: EvalTrial) -> int | None:
    """The tokens one trial used, or None when it reported no count."""
    if t.input_tokens is None or t.output_tokens is None:
        return None
    return t.input_tokens + t.output_tokens


def _arm_report(
    arm: EvalArm,
    trials: tuple[EvalTrial, ...],
    *,
    tier_by_task: Mapping[str, str],
    egress_hosts: tuple[str, ...],
    declared_confound: str | None,
    max_excluded_share: float,
    bootstrap_resamples: int,
    seed: int,
    max_tokens: int | None,
    denials: tuple[EgressDenial, ...] = (),
    costs: Mapping[str, float | None],
    setup: Sequence[SetupRecord] = (),
    tools: Any = None,
) -> ArmReport:
    planned = len(trials)
    finished = [t for t in trials if t.status == "done" and t.outcome is not None]
    excluded = [t for t in finished if t.outcome in _EXCLUDED_OUTCOMES]
    valid = [t for t in finished if t.outcome not in _EXCLUDED_OUTCOMES]

    outcome_counts: dict[str, int] = {}
    for t in finished:
        assert t.outcome is not None
        outcome_counts[t.outcome] = outcome_counts.get(t.outcome, 0) + 1

    epochs = max((t.epoch for t in trials), default=-1) + 1
    scores = task_scores(trials)
    dropped = dropped_tasks(trials)
    n_tasks = len(scores)
    p1: float | None = pass_at_1(scores) if n_tasks > 0 else None
    boot_ci: tuple[float, float] | None = (
        cluster_bootstrap_ci(scores, resamples=bootstrap_resamples, seed=seed)
        if n_tasks > 0
        else None
    )
    wilson_ci: tuple[float, float] | None = None
    # Wilson is for passes out of tasks that are each one yes or one no, so the gate is
    # on the scores: every one 0 or 1. That is what k = 1 means as the run was planned,
    # and it holds at any k once a task's valid trials are down to one, or all agree.
    if n_tasks > 0 and all(v in (0.0, 1.0) for v in scores.values()):
        passes = sum(1 for v in scores.values() if v == 1.0)
        wilson_ci = wilson(passes, n_tasks)

    crash_scores = task_scores(trials, drop_crashes=True)
    crash_adj: float | None = pass_at_1(crash_scores) if crash_scores else None

    excluded_rate = len(excluded) / len(finished) if finished else 0.0
    unreliable = excluded_rate > max_excluded_share

    # Wall time and tokens over the finished trials, and over those that passed. A trial
    # that reported no token count is missing from the sums, and is never a zero in them.
    passed = [t for t in finished if t.outcome == Outcome.PASSED.value]
    walls = [t.agent_wall_seconds for t in finished if t.agent_wall_seconds is not None]
    mean_wall = sum(walls) / len(walls) if walls else None
    passing_walls = [t.agent_wall_seconds for t in passed if t.agent_wall_seconds is not None]
    spent = [(t, used) for t in finished if (used := _used(t)) is not None]
    total = sum(used for _, used in spent)
    total_tokens: int | None = total if spent else None
    passing_spent = [used for t, used in spent if t.outcome == Outcome.PASSED.value]
    unknown = sum(1 for t in finished if "usage_unknown" in t.flags)
    measured = "unmeasured" if not spent else ("partial" if unknown else "measured")
    token_cap = (
        "none"
        if max_tokens is None
        else "enforced"
        if measured == "measured"
        else "not fully enforced"
    )
    egress_denied = sum(t.egress_denied for t in trials)

    # The cost the harness reported, over the finished trials and over those that passed. A
    # trial whose harness said none is left out of the sums, and is never a zero in them.
    costed = [(t, costs.get(t.trial_id)) for t in finished]
    said = [cost for _, cost in costed if cost is not None]
    passing_said = [
        cost for t, cost in costed if t.outcome == Outcome.PASSED.value and cost is not None
    ]
    total_cost = math.fsum(said)
    cost_state = (
        "unmeasured" if not said else "partial" if len(said) < len(finished) else "measured"
    )

    # The setup commands of the trials that kept one: their time together over those that ran,
    # and every path they left out of the patch.
    timed = [one.seconds for one in setup if one.seconds is not None]
    setup_total = math.fsum(timed) if timed else None
    setup_held = tuple(sorted({path for one in setup for path in one.held}))

    by_tier: dict[str, list[float]] = {}
    for tid, sc in sorted(scores.items()):
        tier = tier_by_task.get(tid, "unlabelled")
        by_tier.setdefault(tier, []).append(sc)
    tiers = tuple(
        TierSummary(tier=t, n_tasks=len(vals), pass_at_1=sum(vals) / len(vals))
        for t, vals in sorted(by_tier.items())
    )
    return ArmReport(
        arm_id=arm.arm_id,
        fingerprint=arm.fingerprint,
        harness=arm.harness,
        harness_version=arm.harness_version,
        bundle_digest=arm.bundle_digest,
        model=arm.model,
        credential=arm.credential,
        egress_hosts=egress_hosts,
        declared_confound=declared_confound,
        n_tasks=n_tasks,
        k_epochs=max(epochs, 1) if planned else 0,
        planned_trials=planned,
        valid_trials=len(valid),
        finished_trials=len(finished),
        excluded_trials=len(excluded),
        excluded_rate=excluded_rate,
        unreliable=unreliable,
        pass_at_1=p1,
        bootstrap_ci=boot_ci,
        wilson_ci=wilson_ci,
        crash_adjusted_pass_at_1=crash_adj,
        outcome_counts=outcome_counts,
        mean_wall_seconds=mean_wall,
        egress_denied=egress_denied,
        egress_denials=count_denials(denials),
        dropped_tasks=dropped,
        tiers=tiers,
        total_wall_seconds=sum(walls) if walls else None,
        mean_wall_seconds_passing=(
            sum(passing_walls) / len(passing_walls) if passing_walls else None
        ),
        tokens=measured,
        total_tokens=total_tokens,
        mean_tokens=total / len(spent) if spent else None,
        mean_tokens_passing=(sum(passing_spent) / len(passing_spent) if passing_spent else None),
        measured_token_trials=len(spent),
        usage_unknown_trials=unknown,
        max_tokens=max_tokens,
        token_cap=token_cap,
        cost=cost_state,
        total_cost_usd=total_cost if said else None,
        mean_cost_usd=total_cost / len(said) if said else None,
        mean_cost_usd_passing=(
            math.fsum(passing_said) / len(passing_said) if passing_said else None
        ),
        measured_cost_trials=len(said),
        setup_seconds_total=setup_total,
        setup_trials=len(timed),
        setup_mean_seconds=setup_total / len(timed) if setup_total is not None else None,
        setup_held=setup_held,
        tools=tools,
    )


def time_ratio(arm_seconds: float | None, human_seconds: float | None) -> str:
    """The arm's working time over the human's active time, to four places, where both
    are measured; NA — never a zero — where either is not."""
    if arm_seconds is None or human_seconds is None or arm_seconds <= 0.0 or human_seconds <= 0.0:
        return "NA"
    return f"{arm_seconds / human_seconds:.4f}"


def build_report(
    store: EvalStore,
    run_id: str,
    *,
    catalog: FileCatalog | None = None,
    config: EvalConfig | None = None,
    max_excluded_share: float | None = None,
    bootstrap_resamples: int | None = None,
    costs: Mapping[str, float | None] | None = None,
    baseline: str | bool | None = None,  # named, refused, or asked for by default
) -> Report:
    """Build a structured per-arm report for ``run_id`` from ``store``.

    The cost of each trial is what its harness reported in the log the run kept, read from
    ``catalog``; ``costs``, by trial id, stands in for logs already read, and an empty one for
    a run whose trials' logs were not kept.
    """
    run = store.get_run(run_id)
    if run is None:
        raise EvalStoreError(f"unknown eval run: {run_id!r}")
    mark = None
    if run.superseded:
        at = run.superseded_at
        reason = run.supersede_reason
        assert at is not None and reason is not None
        mark = SupersededRun(by=run.superseded_by, at=at, reason=reason)
    all_trials = store.trials(run_id)
    if not any(t.status == "done" for t in all_trials):
        raise EmptyReportError(f"run {run_id!r} has no results (0 finished trials)")

    blob_cfg = load_blob_config(catalog, run.config_blob)
    # A number given to this call explicitly outranks both configs: it was asked for.
    stored = stats_settings(blob_cfg, config)
    mes = stored.max_excluded_share if max_excluded_share is None else max_excluded_share
    boot = stored.bootstrap if bootstrap_resamples is None else bootstrap_resamples
    tier_by_task = _tier_lookup(catalog)
    arms = store.arms(run_id)
    all_denials = store.denials(run_id)
    kept = store.setup_records(run_id)
    # Every record kept is a trial of the run's, so each has an arm here.
    arm_of_trial = {t.trial_id: t.arm_id for t in all_trials}
    named = store.arm_tools(run_id)
    said = trial_costs(catalog, all_trials) if costs is None else costs
    arm_reports = tuple(
        _arm_report(
            arm,
            tuple(t for t in all_trials if t.arm_id == arm.arm_id),
            tier_by_task=tier_by_task,
            egress_hosts=_arm_meta(arm, config, blob_cfg)[0],
            declared_confound=_arm_meta(arm, config, blob_cfg)[1],
            max_excluded_share=mes,
            bootstrap_resamples=boot,
            seed=run.seed,
            max_tokens=_stored_max_tokens(run.budget_json),
            denials=tuple(one.denial for one in all_denials if one.arm_id == arm.arm_id),
            costs=said,
            setup=tuple(one for one in kept if arm_of_trial[one.trial_id] == arm.arm_id),
            tools=said_of(named.get(arm.arm_id)),
        )
        for arm in arms
    )
    scorecard = _scorecard(
        store,
        catalog,
        config,
        run,
        all_trials,
        tier_by_task,
        said,
        baseline=baseline,
        bootstrap=boot,
    )
    incomplete = run.status != "finished" or any(
        a.finished_trials < a.planned_trials for a in arm_reports
    )
    unreliable = any(a.unreliable for a in arm_reports)
    return Report(
        run_id=run.run_id,
        status=run.status,
        task_set_hash=run.task_set_hash,
        prompt_hash=run.prompt_hash,
        seed=run.seed,
        sandbox_backend=run.sandbox_backend,
        max_excluded_share=mes,
        incomplete=incomplete,
        unreliable=unreliable,
        arms=arm_reports,
        setup_hash=run.setup_hash,
        superseded=mark,
        scorecard=scorecard,
    )


def _fmt_pct(value: float | None) -> str:
    return "NA" if value is None else f"{value * 100:.1f}%"


def _fmt_ci(ci: tuple[float, float] | None) -> str:
    return "NA" if ci is None else f"[{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%]"


def _seconds(value: float | None) -> str:
    return f"{value:.2f}s" if value is not None else "NA"


def _wall_line(arm: ArmReport) -> str:
    return (
        f"  wall: {_seconds(arm.total_wall_seconds)} total"
        f"  per trial {_seconds(arm.mean_wall_seconds)}"
        f"  per passing trial {_seconds(arm.mean_wall_seconds_passing)}"
    )


def _setup_line(recorded: str | None, arm: ArmReport) -> str:
    """An arm's setup as a line says it: what its trials kept of their setup command, where any
    is kept; and where none is, what the run recorded — no setup, or none recorded."""
    if arm.setup_trials:
        said = (
            f"  setup: {_seconds(arm.setup_seconds_total)} total"
            f"  per trial {_seconds(arm.setup_mean_seconds)}  n={arm.setup_trials}"
        )
        if arm.setup_held:
            said += f"\n  setup left out of the patch: {', '.join(arm.setup_held)}"
        return said
    if recorded is None:
        return "  setup: not recorded"
    if recorded == NO_SETUP:
        return "  setup: none"
    return "  setup: none kept"


def _tokens_line(arm: ArmReport) -> str:
    cap = (
        f"token_cap: {arm.max_tokens} {arm.token_cap}"
        if arm.max_tokens is not None
        else "token_cap: none"
    )
    if arm.tokens == "unmeasured":
        return f"  tokens: unmeasured  {cap}"
    per_trial = f"{arm.mean_tokens:.1f}" if arm.mean_tokens is not None else "NA"
    per_passing = f"{arm.mean_tokens_passing:.1f}" if arm.mean_tokens_passing is not None else "NA"
    views = f"per trial {per_trial}  per passing trial {per_passing}"
    if arm.tokens == "partial":
        over = (
            f"{arm.total_tokens} measured over {arm.measured_token_trials}"
            f" of {arm.finished_trials} trials"
        )
        return f"  tokens: partial  {over}  {views}  {cap}"
    return f"  tokens: {arm.total_tokens} total  {views}  (measured)  {cap}"


def _cost_line(arm: ArmReport) -> str:
    """One arm's cost as a line says it. The figure is the harness's, and the line says so."""
    if arm.cost == "unmeasured":
        return "  cost: unmeasured  (no harness-reported cost in any trial's log)"
    per_trial = f"{arm.mean_cost_usd:.4f}" if arm.mean_cost_usd is not None else "NA"
    per_passing = (
        f"{arm.mean_cost_usd_passing:.4f}" if arm.mean_cost_usd_passing is not None else "NA"
    )
    views = f"per trial {per_trial}  per passing trial {per_passing}"
    tail = "  (harness-reported list price, not a bill)"
    if arm.cost == "partial":
        over = (
            f"{arm.total_cost_usd:.4f} USD measured over {arm.measured_cost_trials}"
            f" of {arm.finished_trials} trials"
        )
        return f"  cost: partial  {over}  {views}{tail}"
    return f"  cost: {arm.total_cost_usd:.4f} USD total  {views}{tail}"


def _named_harness(arm: ArmReport) -> str:
    """A harness and its version as an arm's line names them: "claude 2.1.3", and where none was
    recorded "claude version unknown" — the words the review app's pages use."""
    return f"{arm.harness} {arm.harness_version or 'version unknown'}"


def _resolve_baseline(
    store: EvalStore, run_id: str, baseline: str | bool | None
) -> tuple[str | None, bool]:
    """The baseline run a scorecard reads, and whether one was asked for at all: the run
    named, where one is named; the newest baseline standing of the same task set, where
    standing, where none is named; and none where ``--no-baseline`` was given.

    A run is a baseline to a scorecard only where it finished recording and holds the
    human arm (:func:`assay.eval.baseline.is_baseline`): a recording cut short leaves a
    run still going whose record counts every task the file named, and it is passed by
    where it stands unnamed and refused, saying why, where it is named."""
    if baseline is False:
        return None, False
    # Imported here and not at the module's head: a line there has the mutation gate mutate
    # the whole of this file, and what it holds beside this function is as it was.
    from assay.eval.baseline import HUMAN_ARM_ID, is_baseline

    if isinstance(baseline, str):
        named = store.get_run(baseline)
        if named is None or named.baseline_json is None:
            raise EvalStoreError(f"run {baseline!r} is no baseline run")
        if named.superseded:
            raise EvalStoreError(f"run {baseline!r} was set aside, so it is not read as a baseline")
        if named.status != "finished":
            raise EvalStoreError(
                f"run {baseline!r} did not finish, so it is not read as a baseline"
            )
        if HUMAN_ARM_ID not in [arm.arm_id for arm in store.arms(baseline)]:
            raise EvalStoreError(
                f"run {baseline!r} has no arm 'human', so it is not read as a baseline"
            )
        held = store.get_run(run_id)
        if held is not None and named.task_set_hash != held.task_set_hash:
            raise EvalStoreError(
                f"run {baseline!r} is of another task set ({named.task_set_hash}"
                f" against {held.task_set_hash})"
            )
        return named.run_id, True
    for one in store.list_runs():
        if one.run_id != run_id and not one.superseded and is_baseline(store, one):
            found = store.get_run(one.run_id)
            if found is not None and found.task_set_hash == store.get_run(run_id).task_set_hash:  # type: ignore[union-attr]
                return one.run_id, True
    return None, True


def _suite_of(trials: Iterable[EvalTrial], tasks: set[str]) -> tuple[EvalTrial, ...]:
    """The trials of one suite: those whose task is in it."""
    return tuple(one for one in trials if one.task_id in tasks)


def _median(values: Sequence[float]) -> float | None:
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _cell_of(
    arm_id: str,
    trials: tuple[EvalTrial, ...],
    costs: Mapping[str, float | None],
    catalog: FileCatalog | None,
    store: EvalStore,
    *,
    bootstrap: int,
    seed: int,
) -> ScorecardCell:
    """One arm's cell over one suite: its pass rate with the interval and n, the
    crash-adjusted rate, the regressions, the working time's median, the tokens and the
    cost the harness measured, and the tool calls."""
    # Imported here and not at the module's head: metrics reads this module, so the tool
    # calls are counted at the call.
    from assay.eval.metrics import tool_calls

    finished = [one for one in trials if one.status == "done" and one.outcome is not None]
    valid = [one for one in finished if one.outcome not in _EXCLUDED_OUTCOMES]
    by_task: dict[str, list[float]] = {}
    for one in valid:
        by_task.setdefault(one.task_id, []).append(
            1.0 if one.outcome == Outcome.PASSED.value else 0.0
        )
    scores = {name: sum(ones) / len(ones) for name, ones in by_task.items()}
    n = len(scores)
    rate: float | None = sum(scores.values()) / n if n else None
    ci: tuple[float, float] | None = (
        cluster_bootstrap_ci(scores, resamples=bootstrap, seed=seed) if n else None
    )
    crash = [one for one in valid if one.outcome != Outcome.HARNESS_CRASH.value]
    crash_by: dict[str, list[float]] = {}
    for one in crash:
        crash_by.setdefault(one.task_id, []).append(
            1.0 if one.outcome == Outcome.PASSED.value else 0.0
        )
    crash_scores = {name: sum(ones) / len(ones) for name, ones in crash_by.items()}
    walls = [one.agent_wall_seconds for one in finished if one.agent_wall_seconds is not None]
    tokens = [
        one.input_tokens + one.output_tokens
        for one in finished
        if one.input_tokens is not None and one.output_tokens is not None
    ]
    said = [costs[one.trial_id] for one in finished if costs.get(one.trial_id) is not None]
    calls: list[int] = []
    if catalog is not None:
        for one in finished:
            counted, _ = tool_calls(catalog, store, one)
            if counted is not None:
                calls.append(counted)
    return ScorecardCell(
        arm_id=arm_id,
        n=n,
        pass_rate=rate,
        ci=ci,
        crash_adjusted=sum(crash_scores.values()) / len(crash_scores) if crash_scores else None,
        regressions=sum(1 for one in finished if one.outcome == Outcome.REGRESSION.value),
        median_working=_median(walls),
        tokens=sum(tokens) if tokens else None,
        cost=math.fsum(one for one in said if one is not None) if said else None,
        tool_calls=sum(calls) if calls else None,
    )


def _scorecard(
    store: EvalStore,
    catalog: FileCatalog | None,
    config: EvalConfig | None,
    run: Any,
    all_trials: tuple[EvalTrial, ...],
    tier_by_task: Mapping[str, str],
    costs: Mapping[str, float | None],
    *,
    baseline: str | bool | None,
    bootstrap: int,
) -> Scorecard | None:
    """The scorecard of the run: by suite — the whole task set and each tier — one cell per
    arm and one Human cell where a baseline is named, each arm's paired difference against
    the human arm on the tasks both hold, and the ratio of the times. A run that is itself
    a baseline prints its own column and no comparison."""
    baseline_id, asked = _resolve_baseline(store, run.run_id, baseline)
    baseline_run = store.get_run(baseline_id) if baseline_id else None
    if is_human_run(run):
        baseline_run = None
        baseline_id = None
    tiers: dict[str, set[str]] = {}
    for one in all_trials:
        tiers.setdefault(tier_by_task.get(one.task_id, "unlabelled"), set()).add(one.task_id)
    named: list[tuple[str, set[str]]] = [("all", {one.task_id for one in all_trials})]
    named += sorted((name, tasks) for name, tasks in tiers.items() if name != "all" and tasks)
    seed = run.seed
    held_suites: list[
        tuple[
            str,
            int,
            list[ScorecardCell],
            list[ScorecardPaired],
            list[tuple[str, tuple[float, tuple[float, float], float, float, str]]],
        ]
    ] = []
    for name, tasks in named:
        cells: list[ScorecardCell] = []
        paired: list[ScorecardPaired] = []
        waiting: list[tuple[str, tuple[float, tuple[float, float], float, float, str]]] = []
        arm_ids = sorted({one.arm_id for one in all_trials})
        for arm_id in arm_ids:
            trials = _suite_of(tuple(one for one in all_trials if one.arm_id == arm_id), tasks)
            cells.append(
                _cell_of(arm_id, trials, costs, catalog, store, bootstrap=bootstrap, seed=seed)
            )
        if baseline_run is not None:
            human_trials_all = store.trials(baseline_run.run_id)
            human_cell = _cell_of(
                "human",
                _suite_of(human_trials_all, tasks),
                {},
                catalog,
                store,
                bootstrap=bootstrap,
                seed=seed,
            )
            cells.append(human_cell)
            for arm_id in arm_ids:
                held = _paired_of(
                    store,
                    catalog,
                    config,
                    run,
                    baseline_run,
                    arm_id,
                    tasks,
                    bootstrap,
                    seed,
                )
                if held is None:
                    paired.append(ScorecardPaired(arm_id, None, None, "unmatched", "NA"))
                else:
                    waiting.append((arm_id, held))
        held_suites.append((name, len(tasks), cells, paired, waiting))

    # The call is taken at the family-adjusted p, as a comparison's is: Holm across
    # every paired row of the run, so two commands cannot disagree on one pair.
    from assay.eval.compare import BETTER, BETTER_BUT_UNDERPOWERED, TIE, decide_verdict
    from assay.eval.paired import holm

    family = [held[2] for _n, _t, _c, _p, waiting in held_suites for _a, held in waiting]
    adjusted = holm(family) if family else []
    index = 0
    suites = []
    for name, n_tasks, cells, paired, waiting in held_suites:
        said = list(paired)
        for arm_id, (delta, ci, _p_raw, mde_value, ratio) in waiting:
            p_adj = adjusted[index]
            index += 1
            verdict, side = decide_verdict(delta, ci, p_adj, mde_value)
            if verdict == BETTER:
                call = "worse" if side == "b" else "better"
            elif verdict == BETTER_BUT_UNDERPOWERED:
                call = "insufficient"
            else:
                call = TIE
            said.append(ScorecardPaired(arm_id, delta, ci, call, ratio))
        suites.append(ScorecardSuite(name, n_tasks, tuple(cells), tuple(said)))
    return Scorecard(baseline_id, asked, tuple(suites))


def _paired_of(
    store: EvalStore,
    catalog: FileCatalog | None,
    config: EvalConfig | None,
    run: Any,
    baseline_run: Any,
    arm_id: str,
    tasks: set[str],
    bootstrap: int,
    seed: int,
) -> tuple[float, tuple[float, float], float, float, str] | None:
    """One arm against the human arm on the suite's tasks both hold: the difference, its
    interval, the raw p of the sign-flip test, the gap its spread could have detected,
    and the ratio of the working times — or None where the pair holds no task in common.
    The call is taken by the caller, at the family-adjusted p."""
    arm_trials = _suite_of(
        tuple(one for one in store.trials(run.run_id) if one.arm_id == arm_id), tasks
    )
    human_trials = _suite_of(store.trials(baseline_run.run_id), tasks)
    arm_scores = _valid_scores(arm_trials)
    human_scores = _valid_scores(human_trials)
    common = sorted(set(arm_scores) & set(human_scores))
    if not common:
        return None
    d = [human_scores[one] - arm_scores[one] for one in common]
    delta = sum(d) / len(d)
    ci = paired_bootstrap_ci(d, resamples=bootstrap, seed=seed)
    # Imported here and not at the module's head: compare reads this module, so the
    # test, the detectable gap and the verdict function are taken at the call.
    import statistics

    from assay.eval.compare import (
        _Z_80,
        _Z_975,
    )

    stored = stats_settings(
        load_blob_config(catalog, run.config_blob) if catalog is not None else {}, config
    )
    p = sign_flip_test(d, draws=stored.permutations, seed=seed)
    mde_value = (_Z_975 + _Z_80) * statistics.pstdev(d) / math.sqrt(len(common))
    arm_walls = [
        one.agent_wall_seconds
        for one in arm_trials
        if one.agent_wall_seconds is not None and one.task_id in common
    ]
    human_walls = [
        one.agent_wall_seconds
        for one in human_trials
        if one.agent_wall_seconds is not None and one.task_id in common
    ]
    ratio = time_ratio(_median(arm_walls), _median(human_walls))
    return delta, ci, p, mde_value, ratio


def _valid_scores(trials: tuple[EvalTrial, ...]) -> dict[str, float]:
    """Per-task pass fraction over the valid finished trials."""
    by_task: dict[str, list[float]] = {}
    for one in trials:
        if one.status != "done" or one.outcome is None or one.outcome in _EXCLUDED_OUTCOMES:
            continue
        by_task.setdefault(one.task_id, []).append(
            1.0 if one.outcome == Outcome.PASSED.value else 0.0
        )
    return {name: sum(ones) / len(ones) for name, ones in by_task.items()}


def is_human_run(run: Any) -> bool:
    """Whether the run is a baseline: its arm is the person's."""
    return bool(run.sandbox_backend == "human")


def render_text(report: Report) -> str:
    """Render a human-readable CLI report."""
    lines: list[str] = []
    if report.superseded is not None:
        # Imported here and not at the module's head: a line there has the mutation gate
        # mutate the whole of this file, and what it holds beside this function is as it was.
        from assay.eval.store import superseded_line

        mark = report.superseded
        lines.append("BANNER: SUPERSEDED (" + superseded_line(mark.by, mark.at, mark.reason) + ")")
    if report.unreliable:
        lines.append(
            f"BANNER: UNRELIABLE (excluded share exceeds {report.max_excluded_share * 100:.1f}%)"
        )
    if report.incomplete:
        lines.append(f"BANNER: INCOMPLETE (run status: {report.status})")
    lines.extend(
        [
            f"run_id: {report.run_id}  status: {report.status}",
            f"sandbox_backend: {report.sandbox_backend}  seed: {report.seed}",
            f"task_set_hash: {report.task_set_hash}",
            f"prompt_hash: {report.prompt_hash}",
            f"setup_hash: {setup_said(report.setup_hash)}",
            "note: intervals describe this task set (1-3 repositories), not all code.",
            "",
        ]
    )
    if report.incomplete:
        lines.append("Coverage (valid/planned):")
        for arm in report.arms:
            lines.append(f"  {arm.arm_id}: {arm.valid_trials}/{arm.planned_trials}")
        lines.append("")

    for arm in report.arms:
        hosts_text = ", ".join(arm.egress_hosts) if arm.egress_hosts else "none"
        lines.extend(
            [
                (f"Arm: {arm.arm_id} (model={arm.model}, harness={_named_harness(arm)})"),
                f"  fingerprint: {arm.fingerprint}",
                f"  bundle_digest: {arm.bundle_digest or 'none'}",
                (
                    f"  credential: {arm.credential or 'none'}  egress_hosts: {hosts_text}"
                    f"  egress_denied: {arm.egress_denied}"
                ),
            ]
        )
        if arm.egress_denials:
            lines.append("  egress denials:")
            lines.extend(f"    {denial_line(denial)}" for denial in arm.egress_denials)
        if arm.declared_confound:
            lines.append(f"  declared_confound: {arm.declared_confound}")
        wilson_part = f"  wilson_95={_fmt_ci(arm.wilson_ci)}" if arm.wilson_ci is not None else ""
        lines.append(
            f"  pass@1: {_fmt_pct(arm.pass_at_1)}  bootstrap_95={_fmt_ci(arm.bootstrap_ci)}"
            f"{wilson_part}  (n={arm.n_tasks}, k={arm.k_epochs})"
        )
        wall_str = f"{arm.mean_wall_seconds:.2f}s" if arm.mean_wall_seconds is not None else "NA"
        lines.append(
            f"  crash_adjusted: {_fmt_pct(arm.crash_adjusted_pass_at_1)}  "
            f"excluded_rate: {arm.excluded_rate * 100:.1f}%  mean_wall: {wall_str}"
        )
        lines.append(_wall_line(arm))
        lines.append(_setup_line(report.setup_hash, arm))
        lines.append(tools_line(arm.tools))
        lines.append(_tokens_line(arm))
        lines.append(_cost_line(arm))
        counts_str = ", ".join(f"{k}={v}" for k, v in sorted(arm.outcome_counts.items()))
        lines.append(f"  outcomes: {counts_str}")
        if arm.tiers:
            tier_str = ", ".join(
                f"{t.tier}={_fmt_pct(t.pass_at_1)} (n={t.n_tasks})" for t in arm.tiers
            )
            lines.append(f"  tiers: {tier_str}")
        lines.append("")
    if report.scorecard is not None:
        lines.append("Scorecard")
        if not report.scorecard.asked:
            lines.append("  no baseline asked for")
        elif report.scorecard.baseline is None:
            if report.sandbox_backend == "human":
                lines.append("  this run is a baseline: no comparison")
            else:
                lines.append("  no baseline of the same task set is recorded")
        else:
            lines.append(f"  baseline: {report.scorecard.baseline}")
        for suite in report.scorecard.suites:
            lines.append(f"  {suite.suite} ({suite.n_tasks} tasks)")
            for cell in suite.cells:
                bounds = (
                    "NA"
                    if cell.ci is None
                    else f"[{cell.ci[0] * 100:.1f}%, {cell.ci[1] * 100:.1f}%]"
                )
                crash = "NA" if cell.crash_adjusted is None else f"{cell.crash_adjusted * 100:.1f}%"
                working = "NA" if cell.median_working is None else f"{cell.median_working:.2f}s"
                tokens = "NA" if cell.tokens is None else str(cell.tokens)
                cost = "NA" if cell.cost is None else f"{cell.cost:.4f}"
                calls = "NA" if cell.tool_calls is None else str(cell.tool_calls)
                lines.append(
                    f"    {cell.arm_id}: pass {cell.pass_rate_text()} {bounds}"
                    f" crash-adjusted {crash} regressions {cell.regressions}"
                    f" working {working} tokens {tokens} tool calls {calls};"
                    f" cost {cost} (the harness-reported list price, not a bill)"
                )
            for one in suite.paired:
                delta = "NA" if one.delta is None else f"{one.delta * 100:+.1f} points"
                bounds = (
                    "NA" if one.ci is None else f"[{one.ci[0] * 100:+.1f}, {one.ci[1] * 100:+.1f}]"
                )
                lines.append(
                    f"    {one.arm_id} vs human: delta {delta} {bounds} {one.call};"
                    f" time ratio {one.ratio}"
                )
    return "\n".join(lines).rstrip() + "\n"


def render_json(report: Report) -> str:
    """Render the report as stable JSON carrying the exact same numbers as text."""
    payload = {
        "run_id": report.run_id,
        "status": report.status,
        "superseded": (
            None
            if report.superseded is None
            else {
                "by": report.superseded.by,
                "at": report.superseded.at.isoformat(),
                "reason": report.superseded.reason,
            }
        ),
        "task_set_hash": report.task_set_hash,
        "prompt_hash": report.prompt_hash,
        "setup_hash": report.setup_hash,
        "seed": report.seed,
        "sandbox_backend": report.sandbox_backend,
        "max_excluded_share": report.max_excluded_share,
        "incomplete": report.incomplete,
        "unreliable": report.unreliable,
        "scorecard": (
            None
            if report.scorecard is None
            else {
                "baseline": report.scorecard.baseline,
                "asked": report.scorecard.asked,
                "suites": [
                    {
                        "suite": suite.suite,
                        "n_tasks": suite.n_tasks,
                        "cells": [
                            {
                                "arm_id": cell.arm_id,
                                "n": cell.n,
                                "pass_rate": cell.pass_rate,
                                "ci": list(cell.ci) if cell.ci is not None else None,
                                "crash_adjusted": cell.crash_adjusted,
                                "regressions": cell.regressions,
                                "median_working": cell.median_working,
                                "tokens": cell.tokens,
                                "cost": cell.cost,
                                "tool_calls": cell.tool_calls,
                            }
                            for cell in suite.cells
                        ],
                        "paired": [
                            {
                                "arm_id": one.arm_id,
                                "delta": one.delta,
                                "ci": list(one.ci) if one.ci is not None else None,
                                "call": one.call,
                                "ratio": one.ratio,
                            }
                            for one in suite.paired
                        ],
                    }
                    for suite in report.scorecard.suites
                ],
            }
        ),
        "arms": [
            {
                "arm_id": a.arm_id,
                "fingerprint": a.fingerprint,
                "harness": a.harness,
                "harness_version": a.harness_version or None,
                "bundle_digest": a.bundle_digest,
                "model": a.model,
                "credential": a.credential,
                "egress_hosts": list(a.egress_hosts),
                "declared_confound": a.declared_confound,
                "n_tasks": a.n_tasks,
                "k_epochs": a.k_epochs,
                "planned_trials": a.planned_trials,
                "valid_trials": a.valid_trials,
                "finished_trials": a.finished_trials,
                "excluded_trials": a.excluded_trials,
                "excluded_rate": a.excluded_rate,
                "unreliable": a.unreliable,
                "pass_at_1": a.pass_at_1,
                "bootstrap_ci": list(a.bootstrap_ci) if a.bootstrap_ci is not None else None,
                "wilson_ci": list(a.wilson_ci) if a.wilson_ci is not None else None,
                "crash_adjusted_pass_at_1": a.crash_adjusted_pass_at_1,
                "outcome_counts": dict(a.outcome_counts),
                "mean_wall_seconds": a.mean_wall_seconds,
                "total_wall_seconds": a.total_wall_seconds,
                "mean_wall_seconds_passing": a.mean_wall_seconds_passing,
                "tokens": a.tokens,
                "total_tokens": a.total_tokens,
                "mean_tokens": a.mean_tokens,
                "mean_tokens_passing": a.mean_tokens_passing,
                "measured_token_trials": a.measured_token_trials,
                "unknown_token_trials": a.usage_unknown_trials,
                "max_tokens": a.max_tokens,
                "token_cap": a.token_cap,
                "cost": a.cost,
                "total_cost_usd": a.total_cost_usd,
                "mean_cost_usd": a.mean_cost_usd,
                "mean_cost_usd_passing": a.mean_cost_usd_passing,
                "measured_cost_trials": a.measured_cost_trials,
                "setup_seconds_total": a.setup_seconds_total,
                "setup_trials": a.setup_trials,
                "setup_mean_seconds": a.setup_mean_seconds,
                "setup_held": list(a.setup_held),
                "tools": a.tools,
                "egress_denied": a.egress_denied,
                "egress_denials": [denial_json(d) for d in a.egress_denials],
                "dropped_tasks": list(a.dropped_tasks),
                "tiers": [
                    {"tier": t.tier, "n_tasks": t.n_tasks, "pass_at_1": t.pass_at_1}
                    for t in a.tiers
                ],
            }
            for a in report.arms
        ],
    }
    return json.dumps(payload, indent=2)
