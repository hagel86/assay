"""A statement the pull's own text stands for, under ``issue_tracker.allow_pull_statement``:
the rewriter's rewrite, the fix the statement shows, and the review both send the record to
(COLLECTOR section 7).

The tests collect pulls of a real repository through ``collect_source`` with a scripted
runner and a tracker that links no ticket; the rewriters are the interpreter running a few
lines. One test collects through the command and reads the review queue.

The scope is pinned too: a source with no tracker keeps its pull statements as they were, a
ticket's statement is neither rewritten nor read, and with ``allow_pull_statement`` off a
pull without a ticket is skipped as before.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import GitRepo, make_task_record
from test_collect_cli import fake_providers, source_entry, write_config
from test_collect_pipeline import (
    T0,
    Clock,
    History,
    decision_of,
    good,
    link_one,
    make_effective,
    record_of,
    run_once,
    tracked,
)
from test_statement_rewriter import FAILING, KEEPING, NOTED, REWRITE, SILENT, rewriter

from assay.catalog.records import (
    AdmissionStatus,
    StatementLeak,
    StatementRewriter,
    TaskRecord,
    TrackerInfo,
)
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.collect import registry
from assay.collect.diffsplit import Rejected, split_diff
from assay.collect.pipeline import CollectResult
from assay.collect.record import build_statement, canary_line
from assay.collect.statement import FixFacts, find_leaks
from assay.config import ConfigError, load_config
from assay.config.loader import EffectiveSourceConfig
from assay.config.schema import IssueTrackerConfig, ReviewConfig
from assay.review.queue import item_severity
from assay.sources.base import Commit
from assay.testing.fake_testrunner import FakeTestRunner
from assay.testing.fake_tracker import FakeTracker
from assay.trackers.base import Ticket

AUTO = ReviewConfig(required=False, mode="auto")  # whatever passes is admitted, unless it waits


@pytest.fixture
def catalog(tmp_path: Path) -> Iterator[FileCatalog]:
    with FileCatalog(tmp_path / "catalog", clock=Clock()) as opened:
        yield opened


@pytest.fixture
def history(git_repo: GitRepo) -> History:
    return History(git_repo)


TASK_ID = "github:acme/payments-core:1"
DRAIN = "def _drain_queue(self, key):"
# The fix adds a limiter whose private helper the tests never name.
FIX = f'class BurstLimiter:\n    {DRAIN}\n        raise RateExceeded("the burst limit")\n'
LEAKY = f"Adds `src/mod1.py`:\n```python\n{DRAIN}\n```\n"
CLEAN = "A client that renews too often is answered at once."
# What the base tree holds before the pull, so that ``class``, ``self``, ``key`` and
# ``raise`` are no name the fix introduces.
BASE_CODE = "class Keeper:\n    def get(self, key):\n        raise KeyError(key)\n"

LEAKS = (
    StatementLeak("code_block", DRAIN),
    StatementLeak("gold_line", DRAIN),
    StatementLeak("gold_path", "src/mod1.py"),
    StatementLeak("new_identifier", "_drain_queue"),
)
CHECKED = TrackerInfo("github_issues", "", None, None, "pull_request", (), True)
REWRITER = StatementRewriter("rewriter --model small", "rewriter 2.1.0")
ORIGINAL_REF = "sha256:" + "a1b2" * 16


def land(history: History, number: int, source: str, title: str, body: str) -> None:
    """Land pull ``number`` with ``source`` as its fix and the given title and body."""
    landed = history.land(
        number, {f"tests/test_n{number}.py": "def test_it(): ...\n", f"src/mod{number}.py": source}
    )
    pull = replace(landed.pull, title=title, body=body)
    base = landed.merge_base.base_commit
    assert base is not None and pull.merge_commit_sha is not None
    when = pull.created_at
    history.source.add_pull(
        pull,
        files=landed.files,
        commits=[Commit(pull.merge_commit_sha, (base,), when, when, f"pull {number}")],
        merge_base=landed.merge_base,
    )


def land_paths(history: History, number: int, files: dict[str, str], title: str, body: str) -> None:
    """Land pull ``number`` changing exactly ``files``, with the given title and body."""
    landed = history.land(number, files)
    pull = replace(landed.pull, title=title, body=body)
    base = landed.merge_base.base_commit
    assert base is not None and pull.merge_commit_sha is not None
    when = pull.created_at
    history.source.add_pull(
        pull,
        files=landed.files,
        commits=[Commit(pull.merge_commit_sha, (base,), when, when, f"pull {number}")],
        merge_base=landed.merge_base,
    )


def land_leaky(history: History) -> None:
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land(history, 1, FIX, "Add a limiter", LEAKY)


def pull_texted(**source: object) -> EffectiveSourceConfig:
    """A tracked source whose pulls may stand in for their tickets, under auto review."""
    effective = make_effective(
        issue_tracker=IssueTrackerConfig(type="github_issues", allow_pull_statement=True),
        **source,  # type: ignore[arg-type]
    )
    return replace(effective, review=AUTO)


def take(
    history: History,
    catalog: FileCatalog,
    tmp_path: Path,
    effective: EffectiveSourceConfig,
    *numbers: int,
    tracker: FakeTracker | None = None,
) -> tuple[CollectResult, FakeTestRunner]:
    """Collect once with a runner that passes each of ``numbers``: the result and the runner."""
    runner = FakeTestRunner([answer for number in numbers for answer in good(number)])
    result = run_once(
        history, catalog, runner, tmp_path, effective=effective, tracker=tracker or FakeTracker()
    )
    return result, runner


def refuse(
    history: History, catalog: FileCatalog, tmp_path: Path, effective: EffectiveSourceConfig
) -> tuple[CollectResult, FakeTestRunner]:
    """Collect once with a runner whose script is empty: the candidate must never be run."""
    runner = FakeTestRunner([])
    result = run_once(
        history, catalog, runner, tmp_path, effective=effective, tracker=FakeTracker()
    )
    return result, runner


# --- the rewriter ----------------------------------------------------------------------------


def test_a_rewriter_s_output_is_the_statement_and_the_pull_s_own_text_is_kept(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    command, _ = rewriter(tmp_path, KEEPING)

    result, _ = take(
        history, catalog, tmp_path, pull_texted(statement_rewriter=tuple(command), language="go"), 1
    )

    assert result.records == (TASK_ID,)
    record = record_of(catalog, 1)
    assert catalog.get_blob(record.problem_statement_ref).decode("utf-8") == (
        f"{REWRITE}\n\n{canary_line(record.canary_id)}"
    )
    assert record.original_statement_ref is not None
    assert catalog.get_blob(record.original_statement_ref).decode("utf-8") == build_statement(
        "Add a limiter", LEAKY, record.canary_id
    )
    assert record.statement_rewriter == StatementRewriter(" ".join(command), "fake-rewriter 2.1.0")
    assert record.tracker == CHECKED
    # It is the rewrite that is read for the fix: the code block of the pull's own text
    # is kept on the record and is no part of the statement.
    assert (record.gates.leak_flags, record.statement_leaks) == ((), ())
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW  # under auto review


def test_the_rewriter_is_given_the_test_patch_and_never_the_gold_patch(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land(history, 1, FIX, "Add a limiter", CLEAN)  # the pull's own text names no gold path
    command, kept = rewriter(tmp_path, KEEPING)
    effective = pull_texted(statement_rewriter=tuple(command), language="go")

    take(history, catalog, tmp_path, effective, 1)

    assert kept.exists(), "the rewriter was not run"
    given = json.loads(kept.read_text(encoding="utf-8"))
    split = split_diff(history.landed[1].files, effective.source.test_paths)
    assert not isinstance(split, Rejected)
    assert set(given) == {"pr_title", "pr_body", "test_patch", "language"}
    assert (given["pr_title"], given["pr_body"], given["language"]) == (
        "Add a limiter",
        CLEAN,
        "go",
    )
    assert given["test_patch"] == split.test_patch  # the tests, in full
    # Nothing of the gold side reaches the rewriter: neither its path nor its names.
    kept_text = kept.read_text(encoding="utf-8")
    assert "src/mod1.py" not in kept_text
    assert "BurstLimiter" not in kept_text


@pytest.mark.parametrize("script", [SILENT, FAILING], ids=["nothing", "failure"])
def test_a_rewriter_that_wrote_no_statement_rejects_the_candidate_before_any_run(
    script: str, history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    command, _ = rewriter(tmp_path, script)

    result, runner = refuse(
        history, catalog, tmp_path, pull_texted(statement_rewriter=tuple(command))
    )

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "statement_rewrite_failed",
        "statement",
    )
    assert (result.records, result.decisions) == ((), ((TASK_ID, "statement_rewrite_failed"),))
    assert catalog.get_record(TASK_ID) is None
    assert runner.calls == []  # refused before a single run


# --- what the statement shows ---------------------------------------------------------------


def test_a_statement_showing_the_fix_is_flagged_and_waits_for_review(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)

    result, _ = take(history, catalog, tmp_path, pull_texted(), 1)

    assert result.records == (TASK_ID,)
    record = record_of(catalog, 1)
    # The flags name each kind once, in the order the record knows the kinds.
    assert record.gates.leak_flags == ("code_block", "gold_line", "new_identifier", "gold_path")
    assert record.statement_leaks == LEAKS
    assert record.tracker == CHECKED
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW  # under auto review
    assert (record.original_statement_ref, record.statement_rewriter) == (None, None)
    assert item_severity(record) == 2


# What only the collector, which holds the base tree, can find of the fixture's fix: its one
# path, and the three names its new file introduces that no test and no file of the tree has.
NAMES = ("BurstLimiter", "RateExceeded", "_drain_queue")


def test_a_checked_record_keeps_what_its_statement_is_read_against(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)

    take(history, catalog, tmp_path, pull_texted(), 1)

    # The collector alone holds the base tree, so the record keeps what it alone could find.
    record = record_of(catalog, 1)
    assert record.gold_paths == ("src/mod1.py",)
    assert record.fix_identifiers == NAMES
    # Read from the record alone, without the tree, the statement shows the same leaks.
    facts = FixFacts(
        gold_patch=catalog.get_blob(record.gold_patch_ref).decode("utf-8"),
        test_patch=catalog.get_blob(record.test_patch_ref).decode("utf-8"),
        gold_paths=record.gold_paths,
        new_identifiers=record.fix_identifiers,
    )
    statement = catalog.get_blob(record.problem_statement_ref).decode("utf-8")

    assert find_leaks(statement, facts) == LEAKS


def test_a_record_whose_statement_was_rewritten_keeps_them_too(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    command, _ = rewriter(tmp_path, KEEPING)

    take(history, catalog, tmp_path, pull_texted(statement_rewriter=tuple(command)), 1)

    record = record_of(catalog, 1)
    assert (record.gold_paths, record.fix_identifiers) == (("src/mod1.py",), NAMES)


def test_the_fix_s_paths_follow_the_source_s_test_paths_not_the_defaults(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    """The sides follow the source's ``test_paths`` when it names them, not the default
    matcher: a fixture file only the configured paths call a test is kept out of the
    fix's paths, so a statement naming it shows no leak of it."""
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land_paths(
        history,
        1,
        {"fixtures/cases.yaml": "burst: once\n", "src/mod1.py": FIX},
        "Add a limiter",
        "Bursts are capped by the cases in `fixtures/cases.yaml`.",
    )

    take(history, catalog, tmp_path, pull_texted(test_paths=("fixtures/**",)), 1)

    record = record_of(catalog, 1)
    assert record.gold_paths == ("src/mod1.py",)
    assert record.statement_leaks == ()


def test_a_statement_with_nothing_of_the_fix_waits_for_review_at_severity_1(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land(history, 1, FIX, "Add a limiter", CLEAN)

    take(history, catalog, tmp_path, pull_texted(), 1)

    record = record_of(catalog, 1)
    assert (record.gates.leak_flags, record.statement_leaks) == ((), ())
    assert record.tracker == CHECKED
    assert record.admission_status is AdmissionStatus.PENDING_REVIEW
    assert item_severity(record) == 1


@pytest.mark.parametrize(
    ("threshold", "outcome"),
    [(None, "review"), (4, "review"), (3, "statement_leak"), (0, "statement_leak")],
)
def test_leaks_over_the_threshold_reject_the_candidate_and_the_rest_wait_for_review(
    threshold: int | None, outcome: str, history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    effective = pull_texted(leak_reject_threshold=threshold)

    if outcome == "review":
        result, _ = take(history, catalog, tmp_path, effective, 1)
        record = record_of(catalog, 1)
        assert (result.records, record.statement_leaks) == ((TASK_ID,), LEAKS)
        assert record.admission_status is AdmissionStatus.PENDING_REVIEW
        return
    result, runner = refuse(history, catalog, tmp_path, effective)
    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "rejected",
        "statement_leak",
        "statement",
    )
    assert result.records == ()
    assert catalog.get_record(TASK_ID) is None
    assert runner.calls == []  # refused before a single run


def test_an_identifier_the_base_tree_names_is_not_new(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land(history, 1, FIX, "Add a limiter", CLEAN)
    land(
        history,
        2,
        "def _refill_queue(bucket):\n    ...\n",
        "Refill the queue",
        "It calls _drain_queue, then _refill_queue.",
    )

    take(history, catalog, tmp_path, pull_texted(), 1, 2)

    # Pull 2's base tree holds pull 1's helper; its own is in no tree and in no test.
    second = record_of(catalog, 2)
    assert second.statement_leaks == (StatementLeak("new_identifier", "_refill_queue"),)
    assert second.gates.leak_flags == ("new_identifier",)
    assert record_of(catalog, 1).statement_leaks == ()


# --- what is left alone ---------------------------------------------------------------------


def test_a_ticket_s_statement_is_neither_rewritten_nor_read(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    history.repo.commit({"src/mod0.py": BASE_CODE}, "base code")
    land(history, 1, FIX, "Add a limiter", "")
    ticket = Ticket("12", "Add a limiter", LEAKY, "open", T0)  # the ticket shows the fix
    command, kept = rewriter(tmp_path, NOTED)  # notes every call: it must make none
    effective = pull_texted(statement_rewriter=tuple(command), leak_reject_threshold=0)

    result, _ = take(history, catalog, tmp_path, effective, 1, tracker=link_one(history, ticket))

    record = record_of(catalog, 1)
    assert result.records == (TASK_ID,)
    assert (record.tracker.statement_source, record.tracker.statement_checked) == ("ticket", False)
    assert catalog.get_blob(record.problem_statement_ref).decode("utf-8") == build_statement(
        ticket.title, ticket.body, record.canary_id
    )
    assert (record.gates.leak_flags, record.statement_leaks) == ((), ())
    assert (record.original_statement_ref, record.statement_rewriter) == (None, None)
    # A ticket's statement is not read for the fix, so the record keeps nothing to read it against.
    assert (record.gold_paths, record.fix_identifiers) == ((), ())
    assert not kept.exists()
    assert record.admission_status is AdmissionStatus.ADMITTED  # as any ticket's statement


def test_a_source_with_no_tracker_keeps_its_pull_statements_as_they_were(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    command, kept = rewriter(tmp_path, NOTED)  # notes every call: it must make none
    effective = replace(
        make_effective(statement_rewriter=tuple(command), leak_reject_threshold=0), review=AUTO
    )

    result, _ = take(history, catalog, tmp_path, effective, 1)

    record = record_of(catalog, 1)
    assert result.records == (TASK_ID,)
    assert (record.tracker.statement_source, record.tracker.statement_checked) == (
        "pull_request",
        False,
    )
    assert (record.gates.leak_flags, record.statement_leaks) == ((), ())
    assert catalog.get_blob(record.problem_statement_ref).decode("utf-8") == build_statement(
        "Add a limiter", LEAKY, record.canary_id
    )
    assert not kept.exists()
    assert record.admission_status is AdmissionStatus.ADMITTED


def test_with_allow_pull_statement_off_a_pull_without_a_ticket_is_skipped_as_before(
    history: History, catalog: FileCatalog, tmp_path: Path
) -> None:
    land_leaky(history)
    command, kept = rewriter(tmp_path, NOTED)  # notes every call: it must make none
    with_tracker = tracked(IssueTrackerConfig(type="github_issues"))
    effective = replace(
        with_tracker,
        source=replace(
            with_tracker.source, statement_rewriter=tuple(command), leak_reject_threshold=0
        ),
        review=AUTO,
    )

    result, runner = refuse(history, catalog, tmp_path, effective)

    decision = decision_of(catalog, 1)
    assert (decision.outcome, decision.code, decision.stage) == (
        "skipped",
        "no_linked_ticket",
        "gate",
    )
    assert (result.records, runner.calls) == ((), [])
    assert not kept.exists()


# --- the record's rules ---------------------------------------------------------------------


def changed(record: TaskRecord, **change: object) -> TaskRecord:
    """``record`` with ``change`` made to it."""
    return replace(record, **change)  # type: ignore[arg-type]


def checked_record() -> TaskRecord:
    """A record whose statement the pull's text stood for, as the pipeline writes it."""
    base = make_task_record()
    return replace(
        base,
        tracker=CHECKED,
        gates=replace(base.gates, leak_flags=("gold_path",)),
        statement_leaks=(StatementLeak("gold_path", "src/limiter.py"),),
    )


@pytest.mark.parametrize(
    "change",
    [
        {"gates": replace(make_task_record().gates, leak_flags=())},
        {"statement_leaks": ()},
    ],
    ids=["a-flag-without-its-leak", "a-leak-without-its-flag"],
)
def test_a_leak_kind_is_flagged_exactly_when_a_leak_of_it_is_kept(
    change: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        changed(checked_record(), **change)


def test_a_leak_of_a_kind_the_record_does_not_flag_is_refused() -> None:
    with pytest.raises(ValueError):
        changed(checked_record(), statement_leaks=(StatementLeak("gold_line", "x" * 30),))


@pytest.mark.parametrize(
    "kind, detail",
    [("no_such_kind", "src/limiter.py"), ("gold_path", "  "), ("gold_path", "")],
    ids=["no-kind", "spaces", "nothing"],
)
def test_a_leak_names_one_of_the_kinds_and_says_what_the_statement_shows(
    kind: str, detail: str
) -> None:
    with pytest.raises(ValueError):
        StatementLeak(kind, detail)


def test_leaks_are_sorted_by_kind_and_detail_and_named_once() -> None:
    record = checked_record()
    kept = (StatementLeak("gold_path", "src/a.py"), StatementLeak("gold_path", "src/b.py"))

    assert replace(record, statement_leaks=kept).statement_leaks == kept
    with pytest.raises(ValueError):
        replace(record, statement_leaks=kept[::-1])
    with pytest.raises(ValueError):
        replace(record, statement_leaks=(kept[1], kept[1]))


def test_the_rewriter_and_the_original_text_are_kept_together() -> None:
    both: dict[str, object] = {
        "statement_rewriter": REWRITER,
        "original_statement_ref": ORIGINAL_REF,
    }

    assert changed(checked_record(), **both).statement_rewriter == REWRITER
    for alone in ({"statement_rewriter": REWRITER}, {"original_statement_ref": ORIGINAL_REF}):
        with pytest.raises(ValueError):
            changed(checked_record(), **alone)


def test_a_rewrite_or_a_leak_is_kept_only_on_a_statement_that_was_read() -> None:
    base = make_task_record()
    unchecked = changed(
        checked_record(),
        tracker=replace(CHECKED, statement_checked=False),
        statement_leaks=(),
        gates=base.gates,
    )

    with pytest.raises(ValueError):
        changed(unchecked, statement_rewriter=REWRITER, original_statement_ref=ORIGINAL_REF)
    with pytest.raises(ValueError):
        changed(unchecked, statement_leaks=(StatementLeak("gold_path", "src/limiter.py"),))


PATHS = ("src/a.py", "src/b.py")
NAMES_SORTED = ("_b", "a_c")


def test_the_fix_s_paths_and_names_are_sorted_and_named_once() -> None:
    record = checked_record()

    kept = changed(record, gold_paths=PATHS, fix_identifiers=NAMES_SORTED)
    assert (kept.gold_paths, kept.fix_identifiers) == (PATHS, NAMES_SORTED)
    for wrong in (
        {"gold_paths": PATHS[::-1]},
        {"fix_identifiers": NAMES_SORTED[::-1]},
        {"gold_paths": (PATHS[1], PATHS[1])},
        {"fix_identifiers": (NAMES_SORTED[1], NAMES_SORTED[1])},
    ):
        with pytest.raises(ValueError):
            changed(record, **wrong)


@pytest.mark.parametrize(
    "change",
    [
        {"gold_paths": ("src/a.py", "")},
        {"gold_paths": ("src/a.py", " ")},
        {"fix_identifiers": ("a_c", "2x")},
        {"fix_identifiers": ("a_c", "a-b")},
        {"fix_identifiers": ("a_c", "")},
    ],
    ids=["no-path", "spaces", "a-digit-first", "a-hyphen", "no-name"],
)
def test_a_path_is_a_path_and_a_name_is_an_identifier(change: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        changed(checked_record(), **change)


def test_the_fix_s_paths_and_names_are_kept_only_on_a_statement_that_was_read() -> None:
    unchecked = changed(
        checked_record(),
        tracker=replace(CHECKED, statement_checked=False),
        statement_leaks=(),
        gates=make_task_record().gates,
    )

    with pytest.raises(ValueError):
        changed(unchecked, gold_paths=PATHS)
    with pytest.raises(ValueError):
        changed(unchecked, fix_identifiers=NAMES_SORTED)


def test_the_fix_s_paths_and_names_round_trip_through_the_store(tmp_path: Path) -> None:
    record = changed(checked_record(), gold_paths=PATHS, fix_identifiers=NAMES_SORTED)

    with FileCatalog(tmp_path) as catalog:
        catalog.upsert_unique_record(record)
        assert catalog.get_record(record.task_id) == record


# --- the command: the review queue -----------------------------------------------------------


def test_review_show_names_the_rewriter_and_the_approve_needs_a_brief(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    git_repo: GitRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command, _ = rewriter(tmp_path, KEEPING)
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/widget",
                issue_tracker={"type": "github_issues", "allow_pull_statement": True},
                statement_rewriter=command,
                language="go",
            )
        ],
    )
    history = History(git_repo)
    land_leaky(history)
    fake_providers(monkeypatch, {"a": history.source})
    monkeypatch.setattr(
        registry, "_TRACKERS", {"github_issues": lambda tracker, request: FakeTracker()}
    )
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    assert main(["collect", "--config", str(config)]) == 0
    capsys.readouterr()  # the run's own lines: what follows is the review's
    shown = main(["review", "show", "github:acme/widget:1", "--config", str(config)])

    out = capsys.readouterr().out.splitlines()
    assert shown == 0
    assert out[0] == "github:acme/widget:1: pending_review, severity 1"
    assert "leak flags: -" in out
    assert f"statement: rewritten by {' '.join(command)} (fake-rewriter 2.1.0)" in out

    approve = [
        "review",
        "approve",
        "github:acme/widget:1",
        "--config",
        str(config),
        "--reviewer",
        "kim",
    ]
    assert main(approve) == 2
    assert "at severity 1: pick a bucket" in capsys.readouterr().err


# --- the config ------------------------------------------------------------------------------


def test_a_source_may_name_a_language_a_rewriter_and_a_leak_threshold(tmp_path: Path) -> None:
    config = write_config(
        tmp_path,
        [
            source_entry(
                "a",
                "acme/widget",
                language="go",
                statement_rewriter=["python3", "examples/statement_rewriter.py"],
                leak_reject_threshold=2,
            )
        ],
    )

    source = load_config(config).sources[0]

    assert (source.language, source.leak_reject_threshold) == ("go", 2)
    assert source.statement_rewriter == ("python3", "examples/statement_rewriter.py")


def test_a_source_that_names_none_of_the_three_has_no_rewriter_and_never_rejects_for_leaks(
    tmp_path: Path,
) -> None:
    source = load_config(write_config(tmp_path, [source_entry("a", "acme/widget")])).sources[0]

    assert (source.language, source.statement_rewriter, source.leak_reject_threshold) == (
        None,
        (),
        None,
    )


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("statement_rewriter", [], "must contain at least one argument"),
        ("statement_rewriter", "python3 rewriter.py", "expected a list of strings"),
        ("statement_rewriter", ["python3", 7], "expected a list of strings"),
        ("language", 7, "expected a string"),
        ("leak_reject_threshold", -1, "must be >= 0, got -1"),
        ("leak_reject_threshold", 1.5, "expected a whole number"),
        ("leak_reject_threshold", "2", "expected a whole number"),
    ],
)
def test_a_language_a_rewriter_or_a_threshold_of_the_wrong_shape_is_refused(
    tmp_path: Path, field: str, value: object, problem: str
) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget", **{field: value})])

    with pytest.raises(ConfigError) as refused:
        load_config(config)

    assert refused.value.problems == (f"sources[0].{field}: {problem}",)


def test_a_source_may_set_a_threshold_of_zero_so_that_any_leak_rejects(tmp_path: Path) -> None:
    config = write_config(tmp_path, [source_entry("a", "acme/widget", leak_reject_threshold=0)])

    assert load_config(config).sources[0].leak_reject_threshold == 0
