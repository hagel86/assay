"""The brief rules at the edges the queue's other tests leave open.

`brief_problem` strips the spaces out before it looks for one character repeated, so a
brief that repeats the character across spaces is a placeholder too, whatever its length.
A brief is judged with the bucket it is approved under: with no bucket at all, a brief
whose words are empty is refused for its length, not called the bucket's name.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_review import REVIEWER, store_pending

from assay.catalog.records import AdmissionStatus
from assay.catalog.store import FileCatalog
from assay.review import queue
from assay.review.errors import ApprovalRequirements

MINIMUM = 40  # review.min_brief_chars, when a config names none
PLACEHOLDER_WORDS = "write what the task asks for, or pass --force to approve it as it is"
SHORT_WORDS = "write more, or pass --force to approve it as it is"


@pytest.mark.parametrize(
    ("brief", "length"),
    [
        ("aaaa aaaa", 9),
        (". . . . . . . . . .", 19),
        ("aaaa " * 9 + "aaaa", 49),
    ],
    ids=["letters across spaces", "dots across spaces", "longer than the minimum"],
)
def test_a_character_repeated_across_spaces_is_a_placeholder_whatever_its_length(
    brief: str, length: int
) -> None:
    """One character repeated is a placeholder even when spaces part the repeats: the
    spaces are stripped before the distinct characters are counted, so a brief longer
    than ``review.min_brief_chars`` is still not waved through."""
    assert len(brief.strip()) == length, len(brief.strip())
    problem = queue.brief_problem(brief, "under_15_min", MINIMUM)
    assert problem == (
        "the brief is a placeholder (it is one character repeated)",
        "write what the task asks for",
    ), problem


def test_the_words_are_folded_before_the_bucket_is_compared() -> None:
    """A brief said in other case and with other space between the words is still the
    bucket's own name: the words are folded to lower case and runs of other characters
    become one space."""
    problem = queue.brief_problem("Under  15 MIN!", "under_15_min", MINIMUM)
    assert problem == (
        "the brief is a placeholder (it is the bucket's name)",
        "write what the task asks for",
    ), problem


@pytest.mark.parametrize(
    ("brief", "finding"),
    [
        (" \n\t", f"the brief is 0 characters, under the {MINIMUM} of review.min_brief_chars"),
        ("xxxx.", f"the brief is 5 characters, under the {MINIMUM} of review.min_brief_chars"),
    ],
    ids=["blank", "one letter and a full stop"],
)
def test_with_no_bucket_a_wordless_brief_is_refused_for_its_length(
    brief: str, finding: str
) -> None:
    """There is no bucket to compare the brief with, so a brief whose words are empty is
    refused for its length, and never called the bucket's name."""
    problem = queue.brief_problem(brief, None, MINIMUM)
    assert problem == (finding, "write more"), problem


def test_a_blank_brief_without_a_bucket_is_refused_for_its_length_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """The refusal reaches the reviewer as a brief_guardrail that says how short the
    brief is, and nothing is written."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ApprovalRequirements) as refused:
            queue.approve(catalog, task_id, reviewer=REVIEWER, brief=" \n\t")

    assert refused.value.code == "brief_guardrail"
    assert str(refused.value) == (
        f"cannot approve {task_id}: the brief is 0 characters, under the {MINIMUM} of "
        f"review.min_brief_chars; {SHORT_WORDS}"
    ), str(refused.value)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(task_id)
        assert record is not None and record.admission_status is AdmissionStatus.PENDING_REVIEW
        assert record.requirements_brief is None
        assert catalog.review_verdicts(task_id) == ()


def test_a_character_repeated_across_spaces_reaches_the_reviewer_as_a_placeholder(
    tmp_path: Path,
) -> None:
    """The repeated-character refusal reaches the reviewer as a brief_guardrail naming
    the placeholder, and nothing is written."""
    with FileCatalog(tmp_path / "catalog") as catalog:
        task_id = store_pending(catalog, 1)

        with pytest.raises(ApprovalRequirements) as refused:
            queue.approve(
                catalog, task_id, reviewer=REVIEWER, bucket="under_15_min", brief="aaaa aaaa"
            )

    assert refused.value.code == "brief_guardrail"
    assert str(refused.value) == (
        f"cannot approve {task_id}: the brief is a placeholder (it is one character repeated);"
        f" {PLACEHOLDER_WORDS}"
    ), str(refused.value)
    with FileCatalog(tmp_path / "catalog") as catalog:
        record = catalog.get_record(task_id)
        assert record is not None and record.admission_status is AdmissionStatus.PENDING_REVIEW
        assert record.requirements_brief is None
        assert catalog.review_verdicts(task_id) == ()
