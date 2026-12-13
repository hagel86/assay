"""The approval guardrails: a brief too short to say what the task asks, or a placeholder.

`review.min_brief_chars` (40 by default) is the least a requirements brief may be long, and a
brief that is a placeholder is refused whatever its length. Each refusal is typed, says why,
and writes nothing. `--force` approves the item as it is, and the audit row then says that it
was forced and why the brief was refused. An item that needs no brief still needs none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_review import BRIEF, REVIEWER, store_pending, write_config

from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.cli import main
from assay.config import ConfigError, load_config
from assay.review import queue
from assay.review.errors import ApprovalRequirements

MINIMUM = 40  # review.min_brief_chars, when a config names none
PLACEHOLDER_WORDS = "write what the task asks for, or pass --force to approve it as it is"
SHORT_WORDS = "write more, or pass --force to approve it as it is"

PLACEHOLDERS = [
    pytest.param("TODO", "it says 'todo'", id="todo"),
    pytest.param("TODO: write this once the ticket is read", "it says 'todo'", id="todo sentence"),
    pytest.param("tbd", "it says 'tbd'", id="tbd"),
    pytest.param("TBD", "it says 'tbd'", id="tbd in capitals"),
    pytest.param("FIXME", "it says 'fixme'", id="fixme"),
    pytest.param("a fixme the diff leaves behind", "it says 'fixme'", id="fixme sentence"),
    pytest.param("placeholder", "it says 'placeholder'", id="placeholder"),
    pytest.param(
        "a placeholder until the ticket is read", "it says 'placeholder'", id="placeholder sentence"
    ),
    pytest.param("lorem ipsum", "it says 'lorem ipsum'", id="lorem ipsum"),
    pytest.param(
        "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor",
        "it says 'lorem ipsum'",
        id="lorem ipsum at length",
    ),
    pytest.param("......", "it is one character repeated", id="dots"),
    pytest.param("xxxx", "it is one character repeated", id="a letter repeated"),
    pytest.param("-", "it is one character repeated", id="a dash"),
    pytest.param("under_15_min", "it is the bucket's name", id="the bucket's name"),
    pytest.param("Under 15 min", "it is the bucket's name", id="the bucket's name in words"),
]

APPROVE = ["--reviewer", REVIEWER, "--bucket", "under_15_min"]


def _still_pending(tmp_path: Path, task_id: str) -> None:
    """Nothing was written: the record waits as it did, and no verdict row exists."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(task_id)
        assert record is not None and record.admission_status is AdmissionStatus.PENDING_REVIEW
        assert record.requirements_brief is None
        assert catalog.review_verdicts(task_id) == ()


@pytest.mark.parametrize(("brief", "why"), PLACEHOLDERS)
def test_each_placeholder_brief_is_refused_and_nothing_is_written(
    tmp_path: Path, brief: str, why: str
) -> None:
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ApprovalRequirements) as refused:
            queue.approve(catalog, task_id, reviewer=REVIEWER, bucket="under_15_min", brief=brief)

    assert refused.value.code == "brief_guardrail"
    assert str(refused.value) == (
        f"cannot approve {task_id}: the brief is a placeholder ({why}); {PLACEHOLDER_WORDS}"
    )
    _still_pending(tmp_path, task_id)


def test_a_brief_under_the_minimum_is_refused_naming_both_lengths(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ApprovalRequirements) as refused:
            queue.approve(
                catalog, task_id, reviewer=REVIEWER, bucket="under_15_min", brief="Too short."
            )

    assert refused.value.code == "brief_guardrail"
    assert str(refused.value) == (
        f"cannot approve {task_id}: the brief is 10 characters, under the {MINIMUM} of "
        f"review.min_brief_chars; {SHORT_WORDS}"
    )
    _still_pending(tmp_path, task_id)


def test_a_brief_as_long_as_the_minimum_is_accepted_as_a_real_one_is(tmp_path: Path) -> None:
    assert len(BRIEF) > MINIMUM
    with FileCatalog(tmp_path / "catalog") as catalog:
        for number, brief in enumerate((BRIEF[:MINIMUM], BRIEF), start=1):
            task_id = store_pending(catalog, number)
            admitted = queue.approve(
                catalog, task_id, reviewer=REVIEWER, bucket="under_15_min", brief=brief
            )
            assert admitted.admission_status is AdmissionStatus.ADMITTED
            assert admitted.requirements_brief == brief
            assert catalog.review_verdicts(task_id)[0].reasons == ()


def test_the_minimum_is_the_config_s(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for name, value, problem in (
        ("zero", 0, "must be >= 1, got 0"),
        ("word", "many", "expected a whole number"),
    ):
        (tmp_path / name).mkdir()
        with pytest.raises(ConfigError) as refused:
            load_config(str(write_config(tmp_path / name, review={"min_brief_chars": value})))
        assert refused.value.problems == (f"review.min_brief_chars: {problem}",)

    (tmp_path / "five").mkdir()
    config = load_config(str(write_config(tmp_path / "five", review={"min_brief_chars": 5})))
    approve: dict[str, Any] = {
        "reviewer": REVIEWER,
        "bucket": "under_15_min",
        "brief_file": None,
        "prune_f2p": (),
        "reason": None,
    }
    with FileCatalog(tmp_path / "five" / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ApprovalRequirements) as guard:
            queue.run_approve(config, task_id, brief="Tiny", **approve)

    assert guard.value.code == "brief_guardrail"
    assert str(guard.value) == (
        f"cannot approve {task_id}: the brief is 4 characters, under the 5 of "
        f"review.min_brief_chars; {SHORT_WORDS}"
    )
    _still_pending(tmp_path / "five", task_id)
    capsys.readouterr()

    assert queue.run_approve(config, task_id, brief="Short.", **approve) == 0

    assert capsys.readouterr().out == f"{task_id}: approved, admitted, verification_tier reviewed\n"


@pytest.mark.parametrize(
    ("brief", "finding", "words"),
    [
        ("TODO", "the brief is a placeholder (it says 'todo')", PLACEHOLDER_WORDS),
        (
            "xyz",
            f"the brief is 3 characters, under the {MINIMUM} of review.min_brief_chars",
            SHORT_WORDS,
        ),
    ],
    ids=["placeholder", "too short"],
)
def test_force_approves_the_brief_as_it_is_and_the_audit_row_says_what_was_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], brief: str, finding: str, words: str
) -> None:
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
    approve = ["review", "approve", task_id, "--config", str(config), *APPROVE, "--brief", brief]

    assert main(approve) == 2
    assert capsys.readouterr().err == f"assay: cannot approve {task_id}: {finding}; {words}\n"
    _still_pending(tmp_path, task_id)

    assert main([*approve, "--force"]) == 0

    assert capsys.readouterr().out == f"{task_id}: approved, admitted, verification_tier reviewed\n"
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(task_id)
        assert record is not None and record.admission_status is AdmissionStatus.ADMITTED
        assert record.requirements_brief == brief
        verdict = catalog.review_verdicts(task_id)[0]
    assert (verdict.verdict, verdict.reviewer, verdict.reasons) == (
        "approve",
        REVIEWER,
        (f"approved with --force: {finding}",),
    )


@pytest.mark.parametrize("brief", ["", "   "], ids=["empty", "blank"])
def test_force_does_not_approve_an_item_that_needs_a_brief_with_none_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], brief: str
) -> None:
    """`--force` waves through a brief the guardrails refuse, not the absence of one: an item
    whose severity is above zero is refused with a brief that says nothing, forced or not, and
    nothing is written."""
    config = write_config(tmp_path)
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
    approve = ["review", "approve", task_id, "--config", str(config), *APPROVE, "--brief", brief]

    assert main([*approve, "--force"]) == 2

    assert capsys.readouterr().err == f"assay: cannot approve {task_id}: the brief is empty\n"
    _still_pending(tmp_path, task_id)


def test_an_item_that_needs_no_brief_still_needs_none(tmp_path: Path) -> None:
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)
        admitted = queue.approve(catalog, task_id, reviewer=REVIEWER)

    assert admitted.admission_status is AdmissionStatus.ADMITTED
    assert admitted.requirements_brief is None
