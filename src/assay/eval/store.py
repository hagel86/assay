"""SQLite persistence for eval runs, arms, trials, and artifacts over FileCatalog."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from assay._validation import require_aware
from assay.catalog.store import FileCatalog
from assay.config.redact import shown
from assay.eval.sandbox.base import EgressDenial, EgressDenials
from assay.types import Outcome

_RUN_STATUSES = frozenset({"running", "finished", "interrupted", "failed"})
_ARTIFACT_KINDS = frozenset({"transcript", "agent_stdout", "agent_stderr"})
_EXCLUDED_OUTCOMES = frozenset({Outcome.INFRA_ERROR, Outcome.GRADER_ERROR})
_REASON_LIMIT = 500  # the most characters a mark's reason may hold


def _encodable(text: str) -> bool:
    """Whether ``text`` can be stored as the catalog stores text: a lone surrogate —
    what an invalid UTF-8 byte on a command line arrives as — is not."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# The same outcomes by their stored spelling: the ones a resume runs again.
RETRYABLE_OUTCOMES = frozenset(o.value for o in _EXCLUDED_OUTCOMES)
_TRIAL_COLS = (
    "trial_id, run_id, arm_id, task_id, epoch, status, outcome, score, error_code, "
    "started_at, finished_at, agent_wall_seconds, agent_exit_code, "
    "f2p_passed, f2p_total, p2p_passed, p2p_total, input_tokens, output_tokens, "
    "egress_denied, patch_ref, agent_log_ref, grade_log_ref, flags_json, provider_signal, "
    "statement_ref"
)


class EvalStoreError(Exception):
    """Raised on invalid eval-store state or arguments."""


def superseded_line(by: str | None, at: datetime, reason: str) -> str:
    """How a mark is said, wherever it is said: "superseded by <run> on <date, UTC>: <reason>",
    without a run where none is named."""
    stamp = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    if by is None:
        return f"superseded on {stamp} UTC: {reason}"
    return f"superseded by {by} on {stamp} UTC: {reason}"


@dataclass(frozen=True)
class EvalRun:
    run_id: str
    created_at: str
    finished_at: str | None
    status: str
    config_hash: str
    config_blob: str
    task_set_hash: str
    prompt_hash: str
    seed: int
    sandbox_backend: str
    budget_json: str
    assay_version: str
    # The config's hash with its budget left out: None for runs recorded before it was.
    config_hash_no_budget: str | None = None
    # The rule the run's per-trial token cap is counted by, by name; None for a run recorded
    # before it was kept, whatever rule it ran under.
    token_cap_rule: str | None = None
    # The setup the run's trials ran, by hash, or "none" where no task of the run was from a
    # source the config named a setup command for. None for a run recorded before it was kept.
    setup_hash: str | None = None
    # When the run was set aside, which run replaces it and why it was: None, all three, for
    # a run recorded before the columns existed, and nothing is invented for it.
    superseded_at: datetime | None = None
    superseded_by: str | None = None
    supersede_reason: str | None = None
    # What a baseline holds: its label, who recorded it, when, and the counts. None for a
    # run an agent made, and nothing is invented for it.
    baseline_json: str | None = None

    @property
    def superseded(self) -> bool:
        """Whether the run was set aside: it stays in the catalog and keeps what it measured,
        but it is not to be read as a result whatever its trials say."""
        return self.superseded_at is not None

    @property
    def supersede_line(self) -> str:
        """The mark as every way of saying it says it: "superseded by <run> on <date, UTC>:
        <reason>", without a run where none is named."""
        assert self.superseded_at is not None and self.supersede_reason is not None
        return superseded_line(self.superseded_by, self.superseded_at, self.supersede_reason)


@dataclass(frozen=True)
class EvalArm:
    run_id: str
    arm_id: str
    fingerprint: str
    harness: str
    harness_version: str
    bundle_digest: str | None
    credential: str | None
    model: str
    params_json: str


@dataclass(frozen=True)
class EvalTrial:
    trial_id: str
    run_id: str
    arm_id: str
    task_id: str
    epoch: int
    status: str
    outcome: str | None = None
    score: int | None = None
    error_code: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    agent_wall_seconds: float | None = None
    agent_exit_code: int | None = None
    f2p_passed: int | None = None
    f2p_total: int | None = None
    p2p_passed: int | None = None
    p2p_total: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    egress_denied: int = 0
    patch_ref: str | None = None
    agent_log_ref: str | None = None
    grade_log_ref: str | None = None
    flags: tuple[str, ...] = ()
    provider_signal: str | None = None
    # The ref of the statement the task held when the trial was planned: None for a task that
    # is no record, and for a trial recorded before the ref was kept.
    statement_ref: str | None = None


@dataclass(frozen=True)
class EvalArtifact:
    trial_id: str
    kind: str
    blob_ref: str
    redacted: bool
    truncated: bool


@dataclass(frozen=True)
class DenialRow:
    """One connection a trial's sandbox was refused, as a run recorded it. Or, for a reason,
    the refusals it counted beyond the ones it kept one by one: all of them in one row, with
    no host, port or binary, saying how many they are in ``denial.count``."""

    trial_id: str
    arm_id: str
    task_id: str
    epoch: int
    denial: EgressDenial


@dataclass(frozen=True)
class SetupRecord:
    """What a trial kept of its setup command: how long it took — None where it could not
    run — and the outermost paths it changed, which were left out of the patch."""

    trial_id: str
    seconds: float | None
    held: tuple[str, ...]


@dataclass(frozen=True)
class RunStatus:
    run: EvalRun
    by_status: Mapping[str, int]
    by_outcome: Mapping[str, int]
    total_wall_seconds: float
    total_input_tokens: int
    total_output_tokens: int
    total_egress_denied: int
    # Each connection refused, None kept before they were (a catalog from before that).
    denials: tuple[DenialRow, ...] = ()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _score_for(outcome: Outcome) -> int | None:
    if outcome is Outcome.PASSED:
        return 1
    if outcome in _EXCLUDED_OUTCOMES:
        return None
    return 0


def _parse_outcome(value: Outcome | str) -> Outcome:
    if isinstance(value, Outcome):
        return value
    try:
        return Outcome(value)
    except ValueError as exc:
        raise EvalStoreError(f"unknown outcome: {value!r}") from exc


def _row_to_run(row: tuple[Any, ...]) -> EvalRun:
    # Indexed by column, read off the SELECT above, so a column appended to the query cannot
    # be read as the one before it. The mark's instant is stored as the store stamps instants
    # and read back as one.
    marked = None if row[15] is None else datetime.fromisoformat(row[15])
    return EvalRun(
        run_id=row[0],
        created_at=row[1],
        finished_at=row[2],
        status=row[3],
        config_hash=row[4],
        config_blob=row[5],
        task_set_hash=row[6],
        prompt_hash=row[7],
        seed=row[8],
        sandbox_backend=row[9],
        budget_json=row[10],
        assay_version=row[11],
        config_hash_no_budget=row[12],
        token_cap_rule=row[13],
        setup_hash=row[14],
        superseded_at=marked,
        superseded_by=row[16],
        supersede_reason=row[17],
        baseline_json=row[18],
    )


def _row_to_arm(row: tuple[Any, ...]) -> EvalArm:
    return EvalArm(*row)


def _row_to_trial(row: tuple[Any, ...]) -> EvalTrial:
    # Index by column name, read from _TRIAL_COLS, so a column appended to the query
    # cannot be read as the one before it.
    col = _TRIAL_COLS.replace(" ", "").split(",").index
    flags = tuple(str(item) for item in json.loads(row[col("flags_json")]))
    return EvalTrial(
        trial_id=row[col("trial_id")],
        run_id=row[col("run_id")],
        arm_id=row[col("arm_id")],
        task_id=row[col("task_id")],
        epoch=row[col("epoch")],
        status=row[col("status")],
        outcome=row[col("outcome")],
        score=row[col("score")],
        error_code=row[col("error_code")],
        started_at=row[col("started_at")],
        finished_at=row[col("finished_at")],
        agent_wall_seconds=row[col("agent_wall_seconds")],
        agent_exit_code=row[col("agent_exit_code")],
        f2p_passed=row[col("f2p_passed")],
        f2p_total=row[col("f2p_total")],
        p2p_passed=row[col("p2p_passed")],
        p2p_total=row[col("p2p_total")],
        input_tokens=row[col("input_tokens")],
        output_tokens=row[col("output_tokens")],
        egress_denied=row[col("egress_denied")],
        patch_ref=row[col("patch_ref")],
        agent_log_ref=row[col("agent_log_ref")],
        grade_log_ref=row[col("grade_log_ref")],
        flags=flags,
        provider_signal=row[col("provider_signal")],
        statement_ref=row[col("statement_ref")],
    )


def _beyond_kept(denials: EgressDenials) -> tuple[tuple[str, int], ...]:
    """Of each reason a sandbox counted, how many refusals are beyond the ones kept."""
    kept: dict[str, int] = {}
    for refusal in denials:
        kept[refusal.reason] = kept.get(refusal.reason, 0) + 1
    return tuple(
        (reason, count - kept.get(reason, 0))
        for reason, count in denials.counted
        if count > kept.get(reason, 0)
    )


class EvalStore:
    """Stores eval runs, arms, trials, and artifact references in the catalog database."""

    def __init__(self, catalog: FileCatalog) -> None:
        self._catalog = catalog

    def _now(self) -> str:
        return _iso(self._catalog.clock())

    def _require_run(self, conn: sqlite3.Connection, run_id: str) -> EvalRun:
        row = conn.execute(
            "SELECT run_id, created_at, finished_at, status, config_hash, config_blob, "
            "task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, assay_version, "
            "config_hash_no_budget, token_cap_rule, setup_hash, "
            "superseded_at, superseded_by, supersede_reason, baseline_json "
            "FROM eval_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise EvalStoreError(f"unknown eval run: {run_id!r}")
        return _row_to_run(row)

    def create_run(
        self,
        *,
        run_id: str,
        config_hash: str,
        config_blob: str,
        task_set_hash: str,
        prompt_hash: str,
        seed: int,
        sandbox_backend: str,
        budget_json: str,
        assay_version: str,
        status: str = "running",
        config_hash_no_budget: str | None = None,
        token_cap_rule: str | None = None,
        setup_hash: str | None = None,
        baseline_json: str | None = None,
    ) -> EvalRun:
        if status not in _RUN_STATUSES:
            raise EvalStoreError(f"invalid run status: {status!r}")
        created_at = self._now()
        with self._catalog.transaction() as conn:
            conn.execute(
                "INSERT INTO eval_runs (run_id, created_at, finished_at, status, config_hash, "
                "config_blob, task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, "
                "assay_version, config_hash_no_budget, token_cap_rule, setup_hash, "
                "baseline_json) "
                "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    created_at,
                    status,
                    config_hash,
                    config_blob,
                    task_set_hash,
                    prompt_hash,
                    seed,
                    sandbox_backend,
                    budget_json,
                    assay_version,
                    config_hash_no_budget,
                    token_cap_rule,
                    setup_hash,
                    baseline_json,
                ),
            )
            return self._require_run(conn, run_id)

    def get_run(self, run_id: str) -> EvalRun | None:
        with self._catalog.transaction() as conn:
            row = conn.execute(
                "SELECT run_id, created_at, finished_at, status, config_hash, config_blob, "
                "task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, assay_version, "
                "config_hash_no_budget, token_cap_rule, setup_hash, "
                "superseded_at, superseded_by, supersede_reason, baseline_json "
                "FROM eval_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return _row_to_run(row) if row is not None else None

    def list_runs(self, include_superseded: bool = True) -> tuple[EvalRun, ...]:
        """Every run of the catalog, the newest first; of two made at one tick, the one made
        after the other comes first. Asked to leave the set-aside runs out, it leaves out the
        ones a mark was written for and keeps the rest, in the same order."""
        with self._catalog.transaction() as conn:
            where = "" if include_superseded else " WHERE superseded_at IS NULL"
            rows = conn.execute(
                "SELECT run_id, created_at, finished_at, status, config_hash, config_blob, "
                "task_set_hash, prompt_hash, seed, sandbox_backend, budget_json, assay_version, "
                "config_hash_no_budget, token_cap_rule, setup_hash, "
                "superseded_at, superseded_by, supersede_reason, baseline_json "
                "FROM eval_runs" + where + " ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
            return tuple(_row_to_run(r) for r in rows)

    def set_run_status(
        self, run_id: str, status: str, *, finished_at: datetime | None = None
    ) -> None:
        if status not in _RUN_STATUSES:
            raise EvalStoreError(f"invalid run status: {status!r}")
        fin = (
            _iso(finished_at)
            if finished_at is not None
            else (self._now() if status != "running" else None)
        )
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            conn.execute(
                "UPDATE eval_runs SET status = ?, finished_at = ? WHERE run_id = ?",
                (status, fin, run_id),
            )

    def supersede(
        self, run_id: str, *, reason: str, by: str | None = None, at: datetime | None = None
    ) -> EvalRun:
        """Set a run aside, in one transaction: when it was marked, which run replaces it and
        why it was.

        The reason survives a strip and holds no control character — one line, said wherever
        the run is read — or the store refuses, nothing written. A run that is still running
        is refused, its trials still being to be read; a run named as its own replacement and
        an unknown replacement are refused. Marking a run that is already superseded replaces
        the mark, so a wrong replacement can be corrected; the run's status and its
        finished_at are not touched.
        """
        if not isinstance(reason, str) or reason.strip() == "":
            raise EvalStoreError(
                f"cannot supersede {run_id}: say why, in a reason that survives a strip"
            )
        stripped = reason.strip()
        if len(stripped) > _REASON_LIMIT or any(
            ord(one) < 32 or 127 <= ord(one) <= 159 or one in "\u2028\u2029" for one in stripped
        ):
            raise EvalStoreError(
                f"cannot supersede {run_id}: say why, in a reason that is one line"
                f" of at most {_REASON_LIMIT} characters"
            )
        if not _encodable(stripped):
            raise EvalStoreError(f"cannot supersede {run_id}: the reason cannot be stored as text")
        if at is not None:
            require_aware(at, "at")
        marked_at = _iso(at if at is not None else self._catalog.clock())
        with self._catalog.transaction() as conn:
            run = self._require_run(conn, run_id)
            if run.status == "running":
                raise EvalStoreError(f"cannot supersede {run_id}: it is running, not finished")
            if by == run_id:
                raise EvalStoreError(f"cannot supersede {run_id}: it is its own replacement")
            if by is not None and not _encodable(by):
                raise EvalStoreError(
                    f"cannot supersede {run_id}: the replacing run cannot be stored"
                )
            if by is not None and (
                conn.execute("SELECT 1 FROM eval_runs WHERE run_id = ?", (by,)).fetchone() is None
            ):
                raise EvalStoreError(f"unknown superseding run: {shown(by)}")
            conn.execute(
                "UPDATE eval_runs SET superseded_at = ?, superseded_by = ?, supersede_reason = ?"
                " WHERE run_id = ?",
                (marked_at, by, stripped, run_id),
            )
            return self._require_run(conn, run_id)

    def add_arm(self, arm: EvalArm) -> None:
        """Record an arm of a run. An arm's identity is its id within the run, so a second
        one under an id already on record is refused by name and nothing is written."""
        with self._catalog.transaction() as conn:
            self._require_run(conn, arm.run_id)
            try:
                conn.execute(
                    "INSERT INTO eval_arms (run_id, arm_id, fingerprint, harness, "
                    "harness_version, bundle_digest, credential, model, params_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        arm.run_id,
                        arm.arm_id,
                        arm.fingerprint,
                        arm.harness,
                        arm.harness_version,
                        arm.bundle_digest,
                        arm.credential,
                        arm.model,
                        arm.params_json,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise EvalStoreError(
                    f"run {arm.run_id!r} already has an arm {arm.arm_id!r}"
                ) from exc

    def arms(self, run_id: str) -> tuple[EvalArm, ...]:
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            rows = conn.execute(
                "SELECT run_id, arm_id, fingerprint, harness, harness_version, bundle_digest, "
                "credential, model, params_json FROM eval_arms WHERE run_id = ? ORDER BY arm_id",
                (run_id,),
            ).fetchall()
            return tuple(_row_to_arm(r) for r in rows)

    def plan_trials(
        self, run_id: str, items: Sequence[tuple[str, str, int]]
    ) -> tuple[EvalTrial, ...]:
        """Create one pending trial for each ``(arm id, task id, epoch)``, and return the
        stored row of each: one planned before is returned as it is, not made again.

        A trial keeps the ref of the statement its task held when it was planned, read from
        the record in the same transaction; a task that is no record keeps none.
        """
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            known_arms = {
                r[0]
                for r in conn.execute(
                    "SELECT arm_id FROM eval_arms WHERE run_id = ?", (run_id,)
                ).fetchall()
            }
            for arm_id, _, epoch in items:
                if arm_id not in known_arms:
                    raise EvalStoreError(f"unknown arm {arm_id!r} for run {run_id!r}")
                if epoch < 0:
                    raise EvalStoreError(f"epoch must be >= 0, got {epoch}")
            out: list[EvalTrial] = []
            for arm_id, task_id, epoch in items:
                record = self._catalog.get_record(task_id)
                conn.execute(
                    "INSERT OR IGNORE INTO eval_trials "
                    "(trial_id, run_id, arm_id, task_id, epoch, status, statement_ref) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        str(uuid.uuid4()),
                        run_id,
                        arm_id,
                        task_id,
                        epoch,
                        None if record is None else record.problem_statement_ref,
                    ),
                )
                row = conn.execute(
                    f"SELECT {_TRIAL_COLS} FROM eval_trials "
                    "WHERE run_id = ? AND arm_id = ? AND task_id = ? AND epoch = ?",
                    (run_id, arm_id, task_id, epoch),
                ).fetchone()
                out.append(_row_to_trial(row))
            return tuple(out)

    def claim_trial(self, run_id: str, *, trial_id: str | None = None) -> EvalTrial | None:
        now = self._now()
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            if trial_id is not None:
                row = conn.execute(
                    f"SELECT {_TRIAL_COLS} FROM eval_trials "
                    "WHERE run_id = ? AND trial_id = ? AND status = 'pending'",
                    (run_id, trial_id),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT {_TRIAL_COLS} FROM eval_trials "
                    "WHERE run_id = ? AND status = 'pending' ORDER BY rowid LIMIT 1",
                    (run_id,),
                ).fetchone()
            if row is None:
                return None
            claimed_id = row[0]
            conn.execute(
                "UPDATE eval_trials SET status = 'running', started_at = ? "
                "WHERE trial_id = ? AND status = 'pending'",
                (now, claimed_id),
            )
            updated = conn.execute(
                f"SELECT {_TRIAL_COLS} FROM eval_trials WHERE trial_id = ?", (claimed_id,)
            ).fetchone()
            return _row_to_trial(updated)

    def requeue_trial(self, trial_id: str) -> None:
        """Put a trial back to be run again: one not yet finished, or one whose outcome
        is retried on resume. A trial with any other result refuses — its score is
        recorded and requeueing could only erase it."""
        with self._catalog.transaction() as conn:
            row = conn.execute(
                "SELECT status, outcome FROM eval_trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            if row is None:
                raise EvalStoreError(f"unknown trial: {trial_id!r}")
            status, outcome = row
            if status == "done" and outcome not in RETRYABLE_OUTCOMES:
                raise EvalStoreError(
                    f"trial {trial_id!r} finished as {outcome!r}, which is not retried; "
                    "it cannot be requeued"
                )
            conn.execute(
                "UPDATE eval_trials SET status = 'pending', outcome = NULL, score = NULL, "
                "error_code = NULL, started_at = NULL, finished_at = NULL, "
                "provider_signal = NULL WHERE trial_id = ?",
                (trial_id,),
            )
            # What it was refused goes with the result it belonged to; a retry brings its own.
            conn.execute("DELETE FROM eval_denials WHERE trial_id = ?", (trial_id,))

    def finish_trial(
        self,
        trial_id: str,
        outcome: Outcome | str,
        *,
        error_code: str | None = None,
        agent_wall_seconds: float | None = None,
        agent_exit_code: int | None = None,
        f2p_passed: int | None = None,
        f2p_total: int | None = None,
        p2p_passed: int | None = None,
        p2p_total: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        egress_denied: int = 0,
        patch_ref: str | None = None,
        agent_log_ref: str | None = None,
        grade_log_ref: str | None = None,
        flags: Sequence[str] = (),
        provider_signal: str | None = None,
        denials: Sequence[EgressDenial] = (),
    ) -> EvalTrial:
        """Finish the trial's row and keep what its sandbox was refused, replacing any a
        former finish of it kept. The count kept is of those, as the sandbox says in all
        where it counted the ones it did not keep; where none are given it is
        ``egress_denied``, for a backend that counts and keeps no more. What it counted
        beyond the ones it kept is kept as one refusal for each reason."""
        parsed = _parse_outcome(outcome)
        if isinstance(denials, EgressDenials):
            # Every refusal, the ones the sandbox counted and did not keep one by one included.
            refused = denials.total
            beyond = _beyond_kept(denials)
        else:
            refused = len(denials) if denials else egress_denied
            beyond = ()
        score = _score_for(parsed)
        now = self._now()
        with self._catalog.transaction() as conn:
            row = conn.execute(
                f"SELECT {_TRIAL_COLS} FROM eval_trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            if row is None:
                raise EvalStoreError(f"unknown trial: {trial_id!r}")
            existing = _row_to_trial(row)
            if existing.status == "done":
                if existing.outcome != parsed.value:
                    raise EvalStoreError(
                        f"trial {trial_id!r} already finished as {existing.outcome!r}; "
                        f"cannot change to {parsed.value!r}"
                    )
                return existing
            conn.execute(
                "UPDATE eval_trials SET status = 'done', outcome = ?, score = ?, error_code = ?, "
                "finished_at = ?, agent_wall_seconds = ?, agent_exit_code = ?, "
                "f2p_passed = ?, f2p_total = ?, p2p_passed = ?, p2p_total = ?, "
                "input_tokens = ?, output_tokens = ?, egress_denied = ?, "
                "patch_ref = ?, agent_log_ref = ?, grade_log_ref = ?, flags_json = ?, "
                "provider_signal = ? "
                "WHERE trial_id = ?",
                (
                    parsed.value,
                    score,
                    error_code,
                    now,
                    agent_wall_seconds,
                    agent_exit_code,
                    f2p_passed,
                    f2p_total,
                    p2p_passed,
                    p2p_total,
                    input_tokens,
                    output_tokens,
                    refused,
                    patch_ref,
                    agent_log_ref,
                    grade_log_ref,
                    json.dumps(list(flags)),
                    provider_signal,
                    trial_id,
                ),
            )
            conn.execute("DELETE FROM eval_denials WHERE trial_id = ?", (trial_id,))
            conn.executemany(
                "INSERT INTO eval_denials (trial_id, seq, at, host, port, reason, binary) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        trial_id,
                        seq,
                        kept.time.isoformat(),
                        kept.host,
                        kept.port,
                        kept.reason,
                        kept.binary,
                    )
                    for seq, kept in enumerate(denials)
                ],
            )
            # Those beyond the ones kept have no host, port or binary to be named by: the
            # sandbox counted them and kept only their reason. One row stands for all of them.
            conn.executemany(
                "INSERT INTO eval_denials (trial_id, seq, at, host, port, reason, count) "
                "VALUES (?, ?, ?, '', 0, ?, ?)",
                [
                    (trial_id, seq, now, reason, count)
                    for seq, (reason, count) in enumerate(beyond, start=len(denials))
                ],
            )
            updated = conn.execute(
                f"SELECT {_TRIAL_COLS} FROM eval_trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            return _row_to_trial(updated)

    def trials(self, run_id: str, arm_id: str | None = None) -> tuple[EvalTrial, ...]:
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            if arm_id is None:
                rows = conn.execute(
                    f"SELECT {_TRIAL_COLS} FROM eval_trials WHERE run_id = ? ORDER BY rowid",
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_TRIAL_COLS} FROM eval_trials "
                    "WHERE run_id = ? AND arm_id = ? ORDER BY rowid",
                    (run_id, arm_id),
                ).fetchall()
            return tuple(_row_to_trial(r) for r in rows)

    def denials(self, run_id: str) -> tuple[DenialRow, ...]:
        """Every connection a trial of the run was refused: in the order the trials were, and
        within a trial in the order its sandbox logged them. Then, for each reason, the ones
        its sandbox counted beyond those it kept, one row standing for all of them."""
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            rows = conn.execute(
                "SELECT d.trial_id, t.arm_id, t.task_id, t.epoch, d.at, d.host, d.port,"
                " d.reason, d.binary, d.count FROM eval_denials d"
                " JOIN eval_trials t ON t.trial_id = d.trial_id"
                " WHERE t.run_id = ? ORDER BY t.rowid, d.seq",
                (run_id,),
            ).fetchall()
        return tuple(
            DenialRow(
                trial_id=r[0],
                arm_id=r[1],
                task_id=r[2],
                epoch=int(r[3]),
                denial=EgressDenial(
                    time=datetime.fromisoformat(r[4]),
                    host=r[5],
                    port=int(r[6]),
                    reason=r[7],
                    binary=r[8],
                    count=int(r[9]),
                ),
            )
            for r in rows
        )

    def run_status(self, run_id: str) -> RunStatus:
        with self._catalog.transaction() as conn:
            run = self._require_run(conn, run_id)
            by_status: dict[str, int] = {}
            by_outcome: dict[str, int] = {}
            wall = 0.0
            in_tok = 0
            out_tok = 0
            denied = 0
            for status, outcome, w, it, ot, ed in conn.execute(
                "SELECT status, outcome, agent_wall_seconds, input_tokens, output_tokens, "
                "egress_denied FROM eval_trials WHERE run_id = ?",
                (run_id,),
            ).fetchall():
                by_status[status] = by_status.get(status, 0) + 1
                if outcome is not None:
                    by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
                if w is not None:
                    wall += float(w)
                if it is not None:
                    in_tok += int(it)
                if ot is not None:
                    out_tok += int(ot)
                denied += int(ed)
        return RunStatus(
            run=run,
            by_status=by_status,
            by_outcome=by_outcome,
            total_wall_seconds=wall,
            total_input_tokens=in_tok,
            total_output_tokens=out_tok,
            total_egress_denied=denied,
            denials=self.denials(run_id),
        )

    def note_setup(self, record: SetupRecord) -> None:
        """Keep what a trial's setup command said, in place of what was kept for the trial: one
        run again brings its own, and leaves nothing of the last behind."""
        with self._catalog.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO eval_trial_setup (trial_id, seconds, held_json) "
                "VALUES (?, ?, ?)",
                (record.trial_id, record.seconds, json.dumps(list(record.held))),
            )

    def setup_records(self, run_id: str) -> tuple[SetupRecord, ...]:
        """What each trial of the run kept of its setup command, in the order the trials are. A
        trial whose source names no command kept none, and is not in it."""
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            rows = conn.execute(
                "SELECT s.trial_id, s.seconds, s.held_json FROM eval_trial_setup s "
                "JOIN eval_trials t ON t.trial_id = s.trial_id "
                "WHERE t.run_id = ? ORDER BY t.rowid",
                (run_id,),
            ).fetchall()
        return tuple(SetupRecord(row[0], row[1], tuple(json.loads(row[2]))) for row in rows)

    def note_tools(self, run_id: str, tools: Mapping[str, str]) -> None:
        """Keep what each of the run's arms named as its tools, in place of what was kept for
        an arm. An arm the run does not have refuses the whole note, and nothing is written."""
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            known = {
                row[0]
                for row in conn.execute("SELECT arm_id FROM eval_arms WHERE run_id = ?", (run_id,))
            }
            unknown = sorted(set(tools) - known)
            if unknown:
                raise EvalStoreError(f"run {run_id!r} has no arm {unknown[0]!r}")
            conn.executemany(
                "INSERT OR REPLACE INTO eval_arm_tools (run_id, arm_id, tools_json) "
                "VALUES (?, ?, ?)",
                [(run_id, arm_id, said) for arm_id, said in sorted(tools.items())],
            )

    def arm_tools(self, run_id: str) -> dict[str, str]:
        """What each arm of the run named as its tools, by arm id in order: "none" where the arm
        named none. An arm that kept none is not in it."""
        with self._catalog.transaction() as conn:
            self._require_run(conn, run_id)
            rows = conn.execute(
                "SELECT arm_id, tools_json FROM eval_arm_tools WHERE run_id = ? ORDER BY arm_id",
                (run_id,),
            ).fetchall()
        return dict(rows)

    def put_artifact(
        self,
        trial_id: str,
        kind: str,
        data: bytes,
        *,
        redacted: bool = True,
        truncated: bool = False,
    ) -> EvalArtifact:
        """Store a trial's artifact and return its reference.

        The trial is looked up before the blob is written: the blob store has no garbage
        collection, so a blob written for a trial that turns out not to exist would never
        be reclaimed. A replace takes the trial's one slot for the kind; the superseded
        blob stays, as every blob does.
        """
        if kind not in _ARTIFACT_KINDS:
            raise EvalStoreError(f"invalid artifact kind: {kind!r}")
        with self._catalog.transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM eval_trials WHERE trial_id = ?", (trial_id,)
            ).fetchone()
            if exists is None:
                raise EvalStoreError(f"unknown trial: {trial_id!r}")
        blob_ref = self._catalog.put_blob(data)
        with self._catalog.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO eval_artifacts (trial_id, kind, blob_ref, redacted, "
                "truncated) VALUES (?, ?, ?, ?, ?)",
                (trial_id, kind, blob_ref, int(redacted), int(truncated)),
            )
        return EvalArtifact(
            trial_id=trial_id,
            kind=kind,
            blob_ref=blob_ref,
            redacted=redacted,
            truncated=truncated,
        )

    def artifacts(self, trial_id: str) -> tuple[EvalArtifact, ...]:
        with self._catalog.transaction() as conn:
            rows = conn.execute(
                "SELECT trial_id, kind, blob_ref, redacted, truncated "
                "FROM eval_artifacts WHERE trial_id = ? ORDER BY kind",
                (trial_id,),
            ).fetchall()
            return tuple(
                EvalArtifact(
                    trial_id=r[0],
                    kind=r[1],
                    blob_ref=r[2],
                    redacted=bool(r[3]),
                    truncated=bool(r[4]),
                )
                for r in rows
            )
