"""The sign-off queue (COLLECTOR section 12): review items, severity, verdicts.

A queue item is a record whose status is ``pending_review``. A reviewer lists the
queue, looks at one item, and records a verdict — ``approve``, ``reject`` or
``request_changes`` — which the store writes atomically with the status move it
carries and one audit row naming the reviewer, the reasons and the aware instant.

**Severity (MVP default, documented here because COLLECTOR leaves it to the
reviewer's checklist ratings).** The record carries no reviewer ratings yet, so the
item's severity is derived from what the collector already stored, on COLLECTOR's
0–3 scale: each leak flag of section 7 rows 1–2 rates by how much it can have hurt
the statement — ``html_comment`` (a comment was stripped) 1, ``unclosed_html_comment``
(the rest of the text was dropped) 2 — and each place a statement shows the fix
(section 7) rates by how much of it: a code block, a diff hunk or a gold-patch line
2, a new identifier or a gold-patch path 1. A statement the pull's own text stood
for rates 1 on its own (COLLECTOR 5.1, ``allow_pull_statement``): a pull request
says what changed, not what was wrong. A flake-pruned record rates 1, since its
test list is already known to be unstable, one with a test excused from B by a
build failure rates 1, and one whose gold patch holds a test or a doctest (COLLECTOR
5.3) rates 1: the test the grader runs may be the agent's to write. The severity is
the highest of those; an item with none of these is 0. An approve of a severity > 0
item must carry a human bucket and a ``requirements_brief``; a severity 0 item needs
neither.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from assay._validation import require_task_id
from assay.catalog.blobs import BlobStoreError
from assay.catalog.decisions import decision_view, print_decision
from assay.catalog.records import (
    LEAK_KINDS,
    AdmissionStatus,
    ReviewVerdict,
    StatementEdit,
    StatementLeak,
    TaskRecord,
    VerificationTier,
)
from assay.catalog.store import FileCatalog
from assay.collect.record import has_canary, restated_statement
from assay.collect.statement import FixFacts, find_leaks
from assay.config.errors import ConfigError
from assay.config.redact import scrub
from assay.config.schema import MIN_BRIEF_CHARS, CollectorConfig
from assay.config.secrets import resolve_secret, source_references
from assay.review.errors import (
    ApprovalRequirements,
    BriefGuardrail,
    PruneNotAllowed,
    ReviewError,
    StatementDamaged,
)

# The time buckets of COLLECTOR section 6, spelled the way ``difficulty.human_bucket``
# stores them; an approve must name one of these when the item's severity > 0.
HUMAN_BUCKETS: tuple[str, ...] = ("under_15_min", "15_min_1_h", "1_4_h", "over_4_h")

# The rejection code a review reject writes (COLLECTOR section 8's ``rejection_code``).
REVIEW_REJECTED = "review_rejected"

# The representative minute value of each bucket: ``Difficulty`` refuses an origin
# without a minute value, and the bucket is the reviewer's actual answer, so the
# record keeps the middle of the range the reviewer picked.
BUCKET_MINUTES: dict[str, int] = {
    "under_15_min": 10,
    "15_min_1_h": 30,
    "1_4_h": 120,
    "over_4_h": 300,
}

# The leak flags' severity (see the module docstring): the unclosed form is the worse
# leak because it silently dropped the rest of the statement's text; a place the statement
# shows the fix is worse than a stripped comment, and worse still when it is the fix itself.
_LEAK_SEVERITY: dict[str, int] = {
    "html_comment": 1,
    "unclosed_html_comment": 2,
    "code_block": 2,
    "diff_hunk": 2,
    "gold_line": 2,
    "new_identifier": 1,
    "gold_path": 1,
}
_FLAKE_PRUNED_SEVERITY = 1
_PULL_STATEMENT_SEVERITY = 1  # the pull's own text stood in for a ticket (section 7)
# A test excused from B by a build failure (COLLECTOR 5.5): the reviewer checks that
# the statement names the new API the test uses, which only a reader of the patch can.
_BUILD_EXCUSED_SEVERITY = 1
# A gold patch that holds a test or a doctest (COLLECTOR 5.3): the test the grader runs
# may be the agent's to write, so the statement has to say what those tests must check.
_INLINE_TESTS_SEVERITY = 1


def item_severity(record: TaskRecord) -> int:
    """The item's severity on COLLECTOR's 0–3 scale (see the module docstring)."""
    from_flags = max((_LEAK_SEVERITY.get(flag, 0) for flag in record.gates.leak_flags), default=0)
    excused = _BUILD_EXCUSED_SEVERITY if record.excused_tests else 0
    pulled = _PULL_STATEMENT_SEVERITY if record.tracker.statement_checked else 0
    inline = _INLINE_TESTS_SEVERITY if record.inline_tests else 0
    ratings = (
        from_flags,
        _FLAKE_PRUNED_SEVERITY if record.flake_pruned else 0,
        excused,
        pulled,
        inline,
    )
    return max(ratings)


def item_view(
    record: TaskRecord,
    verdicts: Sequence[ReviewVerdict],
    edits: Sequence[StatementEdit] = (),
) -> dict[str, object]:
    """The queue item `review show` prints: identity, tests, gates, severity, verdicts."""
    return {
        "task_id": record.task_id,
        "tenant": record.tenant,
        "source_id": record.source.source_id,
        "pull_id": record.source.pull_id,
        "created_at": record.source.created_at.isoformat(),
        "merged_at": record.source.merged_at.isoformat(),
        "admission_status": record.admission_status.value,
        "severity": item_severity(record),
        "leak_flags": list(record.gates.leak_flags),
        "flake_pruned": record.flake_pruned,
        "flake_pruned_tests": list(record.flake_pruned_tests),
        "review_pruned_tests": list(record.review_pruned_tests),
        "excused_tests": [
            {"test_id": one.test_id, "package": one.package} for one in record.excused_tests
        ],
        "inline_tests": list(record.inline_tests),
        "statement_leaks": [
            {"kind": one.kind, "detail": one.detail} for one in record.statement_leaks
        ],
        "statement_rewriter": (
            None
            if record.statement_rewriter is None
            else {
                "command": record.statement_rewriter.command,
                "version": record.statement_rewriter.version,
            }
        ),
        "fail_to_pass": list(record.fail_to_pass),
        "pass_to_pass": list(record.pass_to_pass),
        "gates": {
            "g1_oracle": record.gates.g1_oracle,
            "g2_pre_fix_failure": record.gates.g2_pre_fix_failure,
            "g3_flake_runs": record.gates.g3_flake_runs,
            "g4_exploit": record.gates.g4_exploit,
            "redactions": record.gates.redactions,
        },
        "difficulty": {
            "size": record.difficulty.size,
            "human_bucket": record.difficulty.human_bucket,
            "human_minutes": record.difficulty.human_minutes,
            "human_origin": record.difficulty.human_origin,
        },
        "verification_tier": (
            None if record.verification_tier is None else record.verification_tier.value
        ),
        "requirements_brief": record.requirements_brief,
        "verdicts": [
            {
                "reviewer": verdict.reviewer,
                "verdict": verdict.verdict,
                "reasons": list(verdict.reasons),
                "pruned_tests": list(verdict.pruned_tests),
                "decided_at": verdict.decided_at.isoformat(),
            }
            for verdict in verdicts
        ],
        "statement_history": [
            {
                "reviewer": edit.reviewer,
                "reason": edit.reason,
                "old_ref": edit.old_ref,
                "new_ref": edit.new_ref,
                "decided_at": edit.decided_at.isoformat(),
            }
            for edit in edits
        ],
    }


def pending(catalog: FileCatalog) -> tuple[TaskRecord, ...]:
    """The queue: every record waiting for a verdict, ordered by task id."""
    return catalog.pending_review_items()


def _now() -> datetime:
    return datetime.now(UTC)


def _secrets(config: CollectorConfig, env: Mapping[str, str]) -> tuple[str, ...]:
    """The credential values the config's sources resolve to, for scrubbing the
    reviewer's free text the way a run's journal is scrubbed. A reference the
    environment cannot resolve is skipped: a reviewer reads a catalog they may hold
    no credentials for, and an unset variable is not a refusal here.
    """
    values: list[str] = []
    for source in config.sources:
        for ref in source_references(source, f"sources.{source.id}"):
            try:
                values.append(resolve_secret(ref, env))
            except ConfigError:
                continue
    return tuple(values)


def _require_task_id(task_id: str) -> None:
    """Refuse an id that is no catalog task id before anything is read or written.

    The store would raise a ``ValueError`` from ``ReviewVerdict`` in the middle of
    the verdict transaction; the reviewer gets a :class:`ReviewError` — the CLI's
    exit 2 — instead.
    """
    try:
        require_task_id(task_id, "task_id")
    except ValueError as error:
        raise ReviewError(str(error)) from error


def _require_reviewer(reviewer: str) -> None:
    """Refuse a blank reviewer: the audit row must name who signed the verdict."""
    if not isinstance(reviewer, str) or reviewer.strip() == "":
        raise ReviewError("a verdict needs a non-blank reviewer id")


def _require_verdict_text(text: str, verdict: str, task_id: str, noun: str) -> str:
    """Refuse a blank reason or note before the store sees it: the audit row must say
    why, and the store's ``require_str`` must never be what the reviewer hits."""
    if not isinstance(text, str) or text.strip() == "":
        raise ReviewError(
            f"cannot record a {verdict} for {task_id}: say why, in one non-blank {noun}"
        )
    return text


# The words a requirements brief is left undone under, wherever they stand in it.
_PLACEHOLDER_WORDS = ("todo", "tbd", "fixme", "placeholder", "lorem ipsum")


def _words(text: str) -> str:
    """The text in lower case, every run of other characters one space, stripped."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def brief_problem(
    brief: str | None, bucket: str | None, min_brief_chars: int
) -> tuple[str, str] | None:
    """What keeps a requirements brief from being approved as it is: the finding and what
    to write instead, or ``None`` when nothing does.

    A placeholder is refused whatever its length: it says TODO, TBD, FIXME, placeholder or
    lorem ipsum, is one character repeated, or is the bucket's own name. Any other brief
    must be ``min_brief_chars`` characters at least. No brief is no problem here: whether
    one is needed is the severity's to say.
    """
    if brief is None:
        return None
    words = f" {_words(brief)} "
    said = [f"it says {word!r}" for word in _PLACEHOLDER_WORDS if word in words]
    characters = "".join(brief.split())
    if said:
        return f"the brief is a placeholder ({said[0]})", "write what the task asks for"
    if characters and len(set(characters)) == 1:
        return "the brief is a placeholder (it is one character repeated)", (
            "write what the task asks for"
        )
    if _words(bucket or "") and _words(brief) == _words(bucket or ""):
        return "the brief is a placeholder (it is the bucket's name)", (
            "write what the task asks for"
        )
    length = len(brief.strip())
    if length < min_brief_chars:
        finding = (
            f"the brief is {length} characters, under the {min_brief_chars} of "
            "review.min_brief_chars"
        )
        return finding, "write more"
    return None


def approve(
    catalog: FileCatalog,
    task_id: str,
    *,
    reviewer: str,
    bucket: str | None = None,
    brief: str | None = None,
    prune_f2p: Sequence[str] = (),
    prune_reason: str | None = None,
    decided_at: datetime | None = None,
    secrets: Sequence[str] = (),
    min_brief_chars: int = MIN_BRIEF_CHARS,
    force: bool = False,
) -> TaskRecord:
    """Admit the item, carrying the reviewer's bucket, brief and any pruning (E8).

    A brief the guardrails refuse — a placeholder, or one shorter than ``min_brief_chars``
    — raises :class:`BriefGuardrail` before anything is stored. With ``force`` it is
    approved as it is, and the audit row says that it was forced and what was refused.

    An item whose severity is above zero must be approved with a ``bucket`` from
    :data:`HUMAN_BUCKETS` and a ``requirements_brief`` that survives a strip; a
    severity 0 item needs neither, but whatever is given must be valid. Pruning
    fail-to-pass tests rides on ``prune_f2p`` with ``prune_reason``. The brief and
    the prune reason are scrubbed of ``secrets`` (the config's resolved credential
    values) before anything is stored, so a pasted credential never reaches the
    record or the audit row.
    """
    _require_task_id(task_id)
    _require_reviewer(reviewer)
    # The prune ids dedupe, keeping first-mention order, before anything counts or
    # stores them: a repeated id neither slips the never-all guard (a, b, c, c is
    # still a prune of everything) nor lands twice in the audit row.
    pruned = tuple(dict.fromkeys(prune_f2p))
    audit_reasons: tuple[str, ...] = ()
    if pruned:
        if prune_reason is None or prune_reason.strip() == "":
            raise PruneNotAllowed(
                f"cannot approve {task_id}: pruning {len(pruned)} test(s) needs a reason"
            )
        audit_reasons = (scrub(prune_reason, secrets),)
    problem = brief_problem(brief, bucket, min_brief_chars)
    forced: tuple[str, ...] = ()
    if problem is not None:
        finding, write = problem
        if not force:
            raise BriefGuardrail(
                f"cannot approve {task_id}: {finding}; {write}, or pass --force to approve"
                " it as it is"
            )
        forced = (f"approved with --force: {finding}",)
    brief = None if brief is None else scrub(brief, secrets)
    return catalog.record_review_verdict(
        task_id,
        reviewer=reviewer,
        verdict="approve",
        reasons=(*audit_reasons, *forced),
        pruned_tests=pruned,
        decided_at=decided_at or _now(),
        apply=lambda record: _admitted(record, bucket=bucket, brief=brief, pruned=pruned),
    )


def _admitted(
    record: TaskRecord, *, bucket: str | None, brief: str | None, pruned: tuple[str, ...]
) -> TaskRecord:
    """The record an approve stores: admitted, labelled, pruned, with its tier.

    Raises :class:`PruneNotAllowed` for a prune of a test outside the record's
    fail-to-pass list, or a prune of every one of them — a task with no fail-to-pass
    test is no task, so the reviewer rejects instead (the reason is checked before the
    verdict is recorded, in :func:`approve`). Raises :class:`ApprovalRequirements` for
    an unknown bucket, a blank brief, or a severity > 0 item approved without both —
    the store rolls the whole verdict back either way.
    """
    if pruned:
        outside = [test for test in pruned if test not in record.fail_to_pass]
        if outside:
            raise PruneNotAllowed(
                f"cannot approve {record.task_id}: {', '.join(outside)} is not one of the"
                " record's fail-to-pass tests"
            )
        if len(pruned) == len(record.fail_to_pass):
            raise PruneNotAllowed(
                f"cannot approve {record.task_id}: pruning every fail-to-pass test would"
                " leave no task; reject the item instead"
            )
    severity = item_severity(record)
    if bucket is not None and bucket not in HUMAN_BUCKETS:
        raise ApprovalRequirements(
            f"cannot approve {record.task_id}: bucket {bucket!r} is not one of"
            f" {', '.join(HUMAN_BUCKETS)}"
        )
    if severity > 0 and bucket is None:
        raise ApprovalRequirements(
            f"cannot approve {record.task_id} at severity {severity}: pick a bucket from"
            f" {', '.join(HUMAN_BUCKETS)}"
        )
    if brief is not None and brief.strip() == "":
        raise ApprovalRequirements(f"cannot approve {record.task_id}: the brief is empty")
    if severity > 0 and brief is None:
        raise ApprovalRequirements(
            f"cannot approve {record.task_id} at severity {severity}: write a requirements brief"
        )
    difficulty = record.difficulty
    if bucket is not None:
        difficulty = replace(
            difficulty,
            human_bucket=bucket,
            human_minutes=BUCKET_MINUTES[bucket],
            human_origin="estimated",
        )
    kept = tuple(test for test in record.fail_to_pass if test not in set(pruned))
    review_pruned = tuple(sorted(set(record.review_pruned_tests) | set(pruned)))
    # A test the approve removes is no longer one of the task's, excuse included.
    excused = tuple(one for one in record.excused_tests if one.test_id not in set(pruned))
    pruned_somewhere = bool(review_pruned) or record.flake_pruned
    return replace(
        record,
        admission_status=AdmissionStatus.ADMITTED,
        rejection_code=None,
        difficulty=difficulty,
        requirements_brief=None if brief is None else brief.strip(),
        verification_tier=(
            VerificationTier.REVIEWED_PRUNED if pruned_somewhere else VerificationTier.REVIEWED
        ),
        fail_to_pass=kept,
        review_pruned_tests=review_pruned,
        excused_tests=excused,
    )


def reject(
    catalog: FileCatalog,
    task_id: str,
    *,
    reviewer: str,
    reason: str,
    decided_at: datetime | None = None,
    secrets: Sequence[str] = (),
) -> TaskRecord:
    """Reject the item as ``review_rejected``, with the reviewer's reason (E8)."""
    _require_task_id(task_id)
    _require_reviewer(reviewer)
    reason = _require_verdict_text(reason, "reject", task_id, "reason")
    return catalog.record_review_verdict(
        task_id,
        reviewer=reviewer,
        verdict="reject",
        reasons=(scrub(reason, secrets),),
        decided_at=decided_at or _now(),
        apply=lambda record: replace(
            record,
            admission_status=AdmissionStatus.REJECTED,
            rejection_code=REVIEW_REJECTED,
        ),
    )


def request_changes(
    catalog: FileCatalog,
    task_id: str,
    *,
    reviewer: str,
    note: str,
    decided_at: datetime | None = None,
    secrets: Sequence[str] = (),
) -> TaskRecord:
    """Record the reviewer's note and keep the item pending (E8)."""
    _require_task_id(task_id)
    _require_reviewer(reviewer)
    note = _require_verdict_text(note, "request_changes", task_id, "note")
    return catalog.record_review_verdict(
        task_id,
        reviewer=reviewer,
        verdict="request_changes",
        reasons=(scrub(note, secrets),),
        decided_at=decided_at or _now(),
    )


# The kind of audit row an edit of a statement writes (section 12).
EDIT_STATEMENT = "edit_statement"


def _check_stored_statement(catalog: FileCatalog, record: TaskRecord) -> None:
    """Refuse to build on a stored statement that cannot be trusted: a blob that cannot be
    read or is no text, or a text without the catalog's canary — a damaged record, not one to
    rewrite. Nothing is written by a call that raises."""
    lead = f"cannot edit the statement of {record.task_id}"
    try:
        statement = catalog.get_blob(record.problem_statement_ref).decode("utf-8")
    except BlobStoreError as error:
        raise StatementDamaged(f"{lead}: the stored statement cannot be read: {error}") from error
    except UnicodeDecodeError as error:
        raise StatementDamaged(
            f"{lead}: the stored statement cannot be read: it is not UTF-8 text"
        ) from error
    if not has_canary(statement, catalog.canary_id):
        raise StatementDamaged(
            f"{lead}: the stored statement carries no canary, so the record is damaged"
        )


def _reread(
    catalog: FileCatalog, record: TaskRecord, statement: str, flags: Sequence[str]
) -> TaskRecord:
    """The record as it stands for its new ``statement``, whose comments' flags are ``flags``.

    The stored statement is trusted first. A statement the pull's own text stood for is then
    read for the fix again (section 7), against the patches and what the record keeps of the
    fix; a ticket's statement is not, as at collection. The leak flags are set afresh: those
    of the text's comments, then one for each kind of leak, so the severity follows the text
    and no flag of the old text outlives it.
    """
    _check_stored_statement(catalog, record)
    leaks: tuple[StatementLeak, ...] = ()
    if record.tracker.statement_checked:
        leaks = find_leaks(
            statement,
            FixFacts(
                gold_patch=catalog.get_blob(record.gold_patch_ref).decode("utf-8"),
                test_patch=catalog.get_blob(record.test_patch_ref).decode("utf-8"),
                gold_paths=record.gold_paths,
                new_identifiers=record.fix_identifiers,
            ),
        )
    kinds = tuple(kind for kind in LEAK_KINDS if any(one.kind == kind for one in leaks))
    return replace(
        record,
        gates=replace(record.gates, leak_flags=(*flags, *kinds)),
        statement_leaks=leaks,
    )


def _restated(
    catalog: FileCatalog, task_id: str, text: object, secrets: Sequence[str]
) -> tuple[str, tuple[str, ...]]:
    """The statement ``text`` makes — its comments stripped and flagged, the canary once at
    its end — and the flags of its comments; refused when there is no text or nothing is
    left of it."""
    if not isinstance(text, str) or text.strip() == "":
        raise ReviewError(
            f"cannot record an {EDIT_STATEMENT} for {task_id}: say what the task asks, in one"
            " non-blank text"
        )
    statement, flags = restated_statement(scrub(text, secrets), catalog.canary_id)
    if statement == "":
        raise ReviewError(
            f"cannot record an {EDIT_STATEMENT} for {task_id}: nothing is left of the text once"
            " its HTML comments are gone"
        )
    return statement, flags


def reread_statement(
    catalog: FileCatalog, task_id: str, text: str, *, secrets: Sequence[str] = ()
) -> tuple[str, TaskRecord]:
    """What :func:`edit_statement` would store for ``text``, and the record as it would then
    stand, with nothing stored: what the review app shows of a draft as it is typed. Refused
    as an edit is — :class:`NotPendingReview` for an item that is not pending,
    :class:`StatementDamaged` for a statement that cannot be trusted, :class:`ReviewError`
    for a text that is no text."""
    _require_task_id(task_id)
    record = catalog.pending_item(task_id, f"edit the statement of {task_id}")
    statement, flags = _restated(catalog, task_id, text, secrets)
    return statement, _reread(catalog, record, statement, flags)


def edit_statement(
    catalog: FileCatalog,
    task_id: str,
    *,
    reviewer: str,
    text: str,
    reason: str,
    decided_at: datetime | None = None,
    secrets: Sequence[str] = (),
) -> TaskRecord:
    """Rewrite the statement of a pending item, keeping an audit row of refs (section 12).

    ``text`` and ``reason`` are scrubbed of ``secrets`` before anything is stored. The text is
    read as the collector reads a ticket's: its HTML comments are stripped and flagged, a
    canary line pasted into it is left out, and the catalog's own canary is appended once, at
    the end. Only a record whose status is ``pending_review`` is edited; anything else raises
    :class:`NotPendingReview` and nothing is written. The stored statement must carry the
    catalog's canary — :class:`StatementDamaged` otherwise. The new statement is a new blob;
    the record's ref moves to it in one transaction with a row naming the reviewer, the reason,
    the aware instant and the refs before and after, and the old blob stays. The record's leak
    flags are set afresh from the new text; its content hash is untouched, since it covers the
    patches alone. The statement the record already holds is no edit: no blob is stored and no
    row is written, and only the flags, should they differ, are set afresh.
    """
    _require_task_id(task_id)
    _require_reviewer(reviewer)
    if not isinstance(reason, str) or reason.strip() == "":
        raise ReviewError(
            f"cannot record an {EDIT_STATEMENT} for {task_id}: say why, in one non-blank reason"
        )
    statement, flags = _restated(catalog, task_id, text, secrets)
    return catalog.record_statement_edit(
        task_id,
        reviewer=reviewer,
        reason=scrub(reason, secrets),
        decided_at=decided_at or _now(),
        statement=statement.encode("utf-8"),
        apply=lambda record: _reread(catalog, record, statement, flags),
    )


# --- the `assay review` commands -----------------------------------------------------------------


def _catalog_root(config: CollectorConfig) -> Path:
    """The local directory the config's ``file://`` catalog URI names."""
    return Path(urlsplit(config.catalog).path)


def run_list(config: CollectorConfig, *, as_json: bool = False) -> int:
    """`assay review list`: every pending item, with its severity (E8)."""
    with FileCatalog(_catalog_root(config)) as catalog:
        items = pending(catalog)
        if as_json:
            views = [
                item_view(
                    record,
                    catalog.review_verdicts(record.task_id),
                    catalog.statement_edits(record.task_id),
                )
                for record in items
            ]
            print(json.dumps({"items": views, "count": len(views)}, sort_keys=True))
        else:
            if not items:
                print("no pending items")
            for record in items:
                print(f"{record.task_id}  severity {item_severity(record)}")
    return 0


def run_show(
    config: CollectorConfig, task_id: str, *, as_json: bool = False, log: bool = False
) -> int:
    """`assay review show TASK_ID`: the item's record, gates, flags and severity (E8).

    A pull that earned no record is said by its decision instead: what it was refused
    as, the line saying which run it is about, and — with ``log`` — what each of its test
    runs printed."""
    with FileCatalog(_catalog_root(config)) as catalog:
        record = catalog.get_record(task_id)
        if record is None:
            decision = catalog.get_decision(task_id)
            if decision is None:
                print(f"assay: no record is stored for {task_id}", file=sys.stderr)
                return 1
            print_decision(decision_view(catalog, decision, log=log), as_json=as_json, log=log)
            return 0
        edits = catalog.statement_edits(task_id)
        view = item_view(record, catalog.review_verdicts(task_id), edits)
    if as_json:
        print(json.dumps(view, sort_keys=True))
    else:
        pruned = [*record.flake_pruned_tests, *record.review_pruned_tests]
        excused = [f"{one.test_id} ({one.package})" for one in record.excused_tests]
        print(f"{task_id}: {record.admission_status.value}, severity {view['severity']}")
        print(f"leak flags: {', '.join(record.gates.leak_flags) or '-'}")
        if record.statement_leaks:
            shown = ", ".join(f"{one.kind} ({one.detail})" for one in record.statement_leaks)
            print(f"leaked from the fix: {shown}")
        if record.tracker.statement_checked:
            rewriter = record.statement_rewriter
            by = (
                "the pull's own text"
                if rewriter is None
                else (f"rewritten by {rewriter.command} ({rewriter.version})")
            )
            print(f"statement: {by}")
        print(f"tests inside the gold patch: {', '.join(record.inline_tests) or '-'}")
        print(f"pruned tests: {', '.join(pruned) or '-'}")
        print(f"excused at base: {', '.join(excused) or '-'}")
        print(f"fail_to_pass: {len(record.fail_to_pass)} test(s)")
        print(f"pass_to_pass: {len(record.pass_to_pass)} test(s)")
        if edits:
            print("statement history:")
            for one in edits:
                print(f"  {one.decided_at.isoformat()} by {one.reviewer}: {one.reason}")
                print(f"    {one.old_ref} -> {one.new_ref}")
    return 0


def run_approve(
    config: CollectorConfig,
    task_id: str,
    *,
    reviewer: str,
    bucket: str | None,
    brief: str | None,
    brief_file: str | None,
    prune_f2p: Sequence[str],
    reason: str | None,
    force: bool = False,
) -> int:
    """`assay review approve TASK_ID`: admit the item with the reviewer's labels (E8)."""
    text = brief
    if brief_file is not None:
        try:
            text = Path(brief_file).read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ReviewError(
                f"cannot approve {task_id}: brief file {brief_file} is not UTF-8"
            ) from error
    secrets = _secrets(config, os.environ)
    with FileCatalog(_catalog_root(config)) as catalog:
        record = approve(
            catalog,
            task_id,
            reviewer=reviewer,
            bucket=bucket,
            brief=text,
            prune_f2p=prune_f2p,
            prune_reason=reason,
            secrets=secrets,
            min_brief_chars=config.review.min_brief_chars,
            force=force,
        )
    print(
        f"{record.task_id}: approved, {record.admission_status.value},"
        f" verification_tier {record.verification_tier}"
    )
    return 0


def run_reject(config: CollectorConfig, task_id: str, *, reviewer: str, reason: str) -> int:
    """`assay review reject TASK_ID`: refuse the item as ``review_rejected`` (E8)."""
    with FileCatalog(_catalog_root(config)) as catalog:
        record = reject(
            catalog, task_id, reviewer=reviewer, reason=reason, secrets=_secrets(config, os.environ)
        )
    print(f"{record.task_id}: rejected ({REVIEW_REJECTED})")
    return 0


def run_request_changes(config: CollectorConfig, task_id: str, *, reviewer: str, note: str) -> int:
    """`assay review request-changes TASK_ID`: record the note, keep the item pending."""
    with FileCatalog(_catalog_root(config)) as catalog:
        record = request_changes(
            catalog, task_id, reviewer=reviewer, note=note, secrets=_secrets(config, os.environ)
        )
    print(f"{record.task_id}: request_changes recorded, still {record.admission_status.value}")
    return 0


def run_edit_statement(
    config: CollectorConfig,
    task_id: str,
    *,
    reviewer: str,
    reason: str,
    text: str | None = None,
    text_file: str | None = None,
    stdin: bool = False,
) -> int:
    """`assay review edit-statement TASK_ID`: rewrite the item's statement (section 12).

    The statement comes from ``text``, from the file ``text_file`` or from the standard input;
    a file and the input are read as UTF-8 bytes, whatever the locale. One line says whether the
    statement was edited — with the item's severity as it now stands — or was the one already
    stored.
    """
    given = "" if text is None else text  # the command gives the statement in exactly one way
    if text_file is not None:
        try:
            given = Path(text_file).read_bytes().decode("utf-8")
        except UnicodeDecodeError as error:
            raise ReviewError(
                f"cannot record an {EDIT_STATEMENT} for {task_id}: text file {text_file} is not"
                " UTF-8"
            ) from error
    elif stdin:
        given = sys.stdin.buffer.read().decode("utf-8")
    secrets = _secrets(config, os.environ)
    with FileCatalog(_catalog_root(config)) as catalog:
        before = catalog.get_record(task_id)
        assert before is not None  # an item that is not the queue's is refused by the edit
        after = edit_statement(
            catalog, task_id, reviewer=reviewer, text=given, reason=reason, secrets=secrets
        )
    edited = before.problem_statement_ref != after.problem_statement_ref
    print(
        f"{task_id}: statement {'edited' if edited else 'unchanged'},"
        f" severity {item_severity(after)}"
    )
    return 0


def run_show_statement(
    config: CollectorConfig, task_id: str, *, original: bool = False, ref: str | None = None
) -> int:
    """`assay review show-statement TASK_ID`: the item's statement (section 12).

    The statement as it stands; with ``original``, the text the first edit replaced, which is
    the one standing when no edit was ever made; with ``ref``, the text that blob names. A
    blob that cannot be read is the CLI's exit 4, as a catalog error is.
    """
    with FileCatalog(_catalog_root(config)) as catalog:
        record = catalog.get_record(task_id)
        if record is None:
            print(f"assay: no record is stored for {task_id}", file=sys.stderr)
            return 1
        chosen = record.problem_statement_ref
        if ref is not None:
            chosen = ref
        elif original:
            edits = catalog.statement_edits(task_id)
            if edits:
                chosen = edits[0].old_ref
        try:
            text = catalog.get_blob(chosen).decode("utf-8")
        except UnicodeDecodeError as error:
            raise BlobStoreError(f"blob {chosen} is not UTF-8 text") from error
    print(text)
    return 0


__all__ = [
    "BUCKET_MINUTES",
    "EDIT_STATEMENT",
    "HUMAN_BUCKETS",
    "REVIEW_REJECTED",
    "ApprovalRequirements",
    "PruneNotAllowed",
    "ReviewError",
    "StatementDamaged",
    "approve",
    "brief_problem",
    "edit_statement",
    "item_severity",
    "item_view",
    "pending",
    "reject",
    "request_changes",
    "reread_statement",
    "run_approve",
    "run_edit_statement",
    "run_list",
    "run_reject",
    "run_request_changes",
    "run_show",
    "run_show_statement",
]
