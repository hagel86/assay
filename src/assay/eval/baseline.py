"""A human baseline: the results file read and validated, and the run, its arm and its
trials recorded through the store.

A baseline is a run of the store with one arm — the person's — so every report, comparison
and page reads it with the code that exists. SPEC 5: a human baseline runs as just another
harness against the same tasks and scorer.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from assay import __version__
from assay.catalog.store import FileCatalog
from assay.eval.config import config_hash_without_budget, eval_config_hash
from assay.eval.store import EvalArm, EvalRun, EvalStore
from assay.eval.tasks import Selection, task_set_hash
from assay.eval.types import (
    ArmSpec,
    EvalConfig,
    HarnessSpec,
    canonical_json,
    prompt_hash,
)
from assay.types import Outcome

# The harness the human arm stands in: the one the arm's fingerprint is taken by, over the
# config at hand with this harness added.
HUMAN_HARNESS = HarnessSpec(name="human", adapter="human")
HUMAN_ARM_ID = "human"


class BaselineError(Exception):
    """Raised on a results file the command cannot record: one line, nothing written."""


_LABEL_LIMIT = 500  # the most characters a baseline's label may hold


def _encodable(text: str) -> bool:
    """Whether a string can be stored as text: the same test the store's mark makes."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True)
class Entry:
    """One task a person attempted: whether the same grader passed it, and the person's
    active time on it."""

    task_id: str
    passed: bool
    active_seconds: float | None


def read_results(path: Path) -> tuple[Entry, ...]:
    """The results file at ``path`` as its entries, the first problem named on the way.

    The file is JSON of one shape: ``{"results": [...]}``, one entry per task a person
    attempted, each with ``task_id`` and a boolean ``passed``, and an optional
    ``active_seconds`` — a finite number of at least zero, the person's active time. An
    empty file, a file that cannot be read as text, a file that is no JSON of that shape
    (however deeply it nests), a task named twice, a missing or non-boolean ``passed``, a
    time beyond what a float holds and a negative, NaN or infinite time are refused.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BaselineError(f"cannot read the results file {path}: {exc}") from None
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        raise BaselineError(f"{path}: the results are not JSON") from None
    if (
        not isinstance(document, dict)
        or set(document) != {"results"}
        or not isinstance(document["results"], list)
    ):
        raise BaselineError(f"{path}: the results are not of the shape {{'results': [...]}}")
    entries: list[Entry] = []
    seen: set[str] = set()
    for one in document["results"]:
        if not isinstance(one, dict):
            raise BaselineError(f"{path}: an entry of the results is not an object")
        task_id = one.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise BaselineError(f"{path}: an entry names no task_id")
        if task_id in seen:
            raise BaselineError(f"{path}: task {task_id} is named twice in the results")
        seen.add(task_id)
        if "passed" not in one:
            raise BaselineError(f"{path}: task {task_id} says no passed")
        passed = one["passed"]
        if not isinstance(passed, bool):
            raise BaselineError(f"{path}: task {task_id}'s passed is not a boolean")
        seconds: float | None = None
        if one.get("active_seconds") is not None:
            raw = one["active_seconds"]
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise BaselineError(f"{path}: task {task_id}'s active_seconds is not a number")
            try:
                seconds = float(raw)
            except OverflowError:
                raise BaselineError(
                    f"{path}: task {task_id}'s active_seconds is too big to be a time"
                ) from None
            if not math.isfinite(seconds) or seconds < 0.0:
                raise BaselineError(
                    f"{path}: task {task_id}'s active_seconds is not a number of at least 0"
                )
        entries.append(Entry(task_id=task_id, passed=passed, active_seconds=seconds))
    if not entries:
        raise BaselineError(f"{path}: the results hold no entry")
    return tuple(entries)


def record_baseline(
    store: EvalStore,
    catalog: FileCatalog,
    config: EvalConfig,
    selection: Selection,
    entries: tuple[Entry, ...],
    *,
    label: str,
    by: str | None = None,
) -> str:
    """Record the person's results as a run of the store with one arm, and return its id.

    The run is on the ``human`` backend, over the selection the config makes and with the
    config's own blob and hashes — so it pairs with the runs of the same cohort — and it is
    marked ``finished`` once its arm and its trials are written. The writes are one
    transaction each, and a recording the process leaves before the last of them is a run
    still going, which no report or comparison reads as a baseline. An entry for a task the
    selection does not hold refuses the whole record before anything is written, and so
    does a label that is no one short line of text or a label or recorder that cannot be
    stored as text.
    """
    from assay.config.redact import scrub
    from assay.eval.run import known_secrets

    # The config's resolved credential values are scrubbed from both, as a mark's
    # reason is: free text beside a config is where a secret leaks from.
    secrets = known_secrets(config)
    label = scrub(label, secrets)
    by = scrub(by, secrets) if by is not None else by
    if not isinstance(label, str) or label.strip() == "":
        raise BaselineError("say a label that survives a strip")
    stripped = label.strip()
    if len(stripped) > _LABEL_LIMIT or any(
        ord(one) < 32 or 127 <= ord(one) <= 159 or one in "\u2028\u2029" for one in stripped
    ):
        raise BaselineError(f"say a label that is one line of at most {_LABEL_LIMIT} characters")
    if not _encodable(stripped):
        raise BaselineError("the label cannot be stored as text")
    if by is not None:
        held = by.strip()
        if len(held) > _LABEL_LIMIT or any(
            ord(one) < 32 or 127 <= ord(one) <= 159 or one in "\u2028\u2029" for one in held
        ):
            raise BaselineError(
                f"say a recorder that is one line of at most {_LABEL_LIMIT} characters"
            )
        if not _encodable(held):
            raise BaselineError("the recorder cannot be stored as text")
        by = held
    selected = {task.task_id for task in selection.tasks}
    unknown = next((one.task_id for one in entries if one.task_id not in selected), None)
    if unknown is not None:
        raise BaselineError(f"task {unknown!r} is not among the tasks the config selects")
    run_id = str(uuid.uuid4())
    viewed = replace(config, harnesses=(*config.harnesses, HUMAN_HARNESS))
    baseline_json = json.dumps(
        {
            "label": stripped,
            "by": by,
            "at": catalog.clock().isoformat(),
            "tasks": len(entries),
            "passed": sum(1 for one in entries if one.passed),
        },
        sort_keys=True,
    )
    # The run is made running — the store's own first status — and is marked finished once
    # everything it holds is written: no reading takes a run for a baseline before that.
    store.create_run(
        run_id=run_id,
        config_hash=eval_config_hash(config),
        config_hash_no_budget=config_hash_without_budget(config),
        config_blob=catalog.put_blob(canonical_json(config).encode("utf-8")),
        task_set_hash=task_set_hash(selection.tasks),
        prompt_hash=prompt_hash(config.prompt),
        seed=config.stats.seed,
        sandbox_backend="human",
        budget_json=canonical_json(config.budget),
        assay_version=__version__,
        baseline_json=baseline_json,
    )
    store.add_arm(
        EvalArm(
            run_id=run_id,
            arm_id=HUMAN_ARM_ID,
            fingerprint=arm_fingerprint_of(viewed),
            harness=HUMAN_ARM_ID,
            harness_version="",
            bundle_digest=None,
            credential=None,
            model=HUMAN_ARM_ID,
            params_json="{}",
        )
    )
    planned = store.plan_trials(run_id, [(HUMAN_ARM_ID, one.task_id, 0) for one in entries])
    for trial, one in zip(planned, entries, strict=True):
        store.finish_trial(
            trial.trial_id,
            Outcome.PASSED if one.passed else Outcome.FAILED_TESTS,
            agent_wall_seconds=one.active_seconds,
        )
    store.set_run_status(run_id, "finished")
    return run_id


def read_record(run_id: str, blob: str | None) -> dict[str, Any]:
    """The baseline record a run carries, as the commands read it: a JSON object with the
    label, the recorder, the instant and the counts. Anything else a host can write in
    the column is refused naming the run — a list, a string that is no JSON, a record
    that misses its label, its recorder, its instant or one of its counts, or counts
    one of its truths."""
    if blob is not None:
        try:
            held = json.loads(blob)
        except (ValueError, RecursionError):
            raise BaselineError(f"run {run_id!r} holds a baseline that is no JSON") from None
        if (
            isinstance(held, dict)
            and isinstance(held.get("label"), str)
            and "by" in held
            and (held["by"] is None or isinstance(held["by"], str))
            and "at" in held
            and isinstance(held["at"], str)
            and isinstance(held.get("tasks"), int)
            and not isinstance(held.get("tasks"), bool)
            and isinstance(held.get("passed"), int)
            and not isinstance(held.get("passed"), bool)
        ):
            return held
    raise BaselineError(f"run {run_id!r} holds no baseline record the commands can read")


def is_baseline(store: EvalStore, run: EvalRun) -> bool:
    """Whether ``run`` is a baseline as the commands read one: it carries the record, it
    finished recording, and its arm is the person's. The record and the arm are read
    together. A recording the process leaves is a run still going, whose record counts
    every task the file named and not the trials written; a record a host wrote by hand may
    stand on a run with no arm. Each is nobody's baseline: a reading passes it by where it
    stands unnamed, and refuses it, saying why, where it is named."""
    return (
        run.baseline_json is not None
        and run.status == "finished"
        and HUMAN_ARM_ID in [arm.arm_id for arm in store.arms(run.run_id)]
    )


def arm_fingerprint_of(config: EvalConfig) -> str:
    """The human arm's fingerprint, taken by the function that takes every arm's."""
    from assay.eval.types import arm_fingerprint

    return arm_fingerprint(
        config, ArmSpec(id=HUMAN_ARM_ID, harness=HUMAN_ARM_ID, model=HUMAN_ARM_ID)
    )
