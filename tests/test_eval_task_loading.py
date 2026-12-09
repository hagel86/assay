"""Task loading and task-set hashing tests for :mod:`assay.eval.tasks`."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from test_eval_tasks import _add_record, _GuardedCatalog

from assay.catalog.store import FileCatalog
from assay.eval.tasks import EvalTask, load_task, task_set_hash


def _make_eval_task(task_id: str, content_hash: str) -> EvalTask:
    return EvalTask(
        task_id=task_id,
        content_hash=content_hash,
        source_id="src1",
        base_commit="0" * 40,
        image="sha256:" + "b" * 64,
        test_cmd=("pytest",),
        log_parser="pytest_json",
        problem_statement="Fix bug",
        test_patch="diff --git a/t.py b/t.py\n",
        fail_to_pass=("tests/test_a.py::test_f2p",),
        pass_to_pass=("tests/test_a.py::test_p2p",),
        human_minutes=None,
        human_bucket=None,
        hints=None,
        visibility="public",
    )


def test_load_task_omits_hints_by_default_without_reading_the_hints_blob(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        rec = _add_record(cat, 1, hints=b"Do not read by default")
        assert rec.hints_ref is not None
        guarded = _GuardedCatalog(cat, {rec.gold_patch_ref, rec.hints_ref})

        task = load_task(guarded, rec)

        assert task.hints is None, task


def test_load_task_populates_all_fields_including_float_human_minutes(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        rec = _add_record(
            cat,
            7,
            visibility="private",
            log_parser="pytest_json",
            statement=b"Problem text",
            test_patch=b"Patch text",
            hints=b"Hint text",
            human_bucket="under_15_min",
        )

        task = load_task(cat, rec, include_hints=True)

        assert task == EvalTask(
            task_id="github:org/repo:7",
            content_hash=rec.content_hash,
            source_id="src1",
            base_commit=f"{7:040x}",
            image="sha256:" + "b" * 64,
            test_cmd=("pytest",),
            log_parser="pytest_json",
            problem_statement="Problem text",
            test_patch="Patch text",
            fail_to_pass=("tests/test_a.py::test_f2p",),
            pass_to_pass=("tests/test_a.py::test_p2p",),
            human_minutes=15.0,
            human_bucket="under_15_min",
            hints="Hint text",
            visibility="private",
        ), task
        assert type(task.human_minutes) is float, type(task.human_minutes)


def test_load_task_keeps_human_minutes_none_when_difficulty_has_no_estimate(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        rec = _add_record(cat, 1, human_bucket=None)
        assert rec.difficulty.human_minutes is None

        task = load_task(cat, rec)

        assert task.human_minutes is None, task
        assert task.human_bucket is None, task


def test_the_task_set_hash_is_sha256_of_compact_sorted_json(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        r1 = _add_record(cat, 1, content_seed="a")
        r2 = _add_record(cat, 2, content_seed="b")

        expected_json = (
            f'[["{r1.task_id}","{r1.content_hash}"],["{r2.task_id}","{r2.content_hash}"]]'
        )
        expected = "sha256:" + hashlib.sha256(expected_json.encode("ascii")).hexdigest()

        assert task_set_hash([r1, r2]) == expected, task_set_hash([r1, r2])
        assert task_set_hash([r2, r1]) == expected, task_set_hash([r2, r1])


def test_the_task_set_hash_escapes_non_ascii_task_ids_to_ascii_json(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        rec = replace(_add_record(cat, 1, content_seed="c"), task_id="github:org/café:1")
        expected_json = f'[["github:org/caf\\u00e9:1","{rec.content_hash}"]]'
        expected = "sha256:" + hashlib.sha256(expected_json.encode("ascii")).hexdigest()

        actual = task_set_hash([rec])

        assert actual == expected, (actual, expected)


@settings(max_examples=50)
@given(
    pairs=st.lists(
        st.tuples(
            st.text(min_size=1, max_size=24),
            st.text(alphabet="0123456789abcdef", min_size=4, max_size=8).map(
                lambda h: "sha256:" + h
            ),
        ),
        min_size=1,
        max_size=6,
    ),
    data=st.data(),
)
def test_the_task_set_hash_is_order_independent_for_any_task_sequence(
    pairs: list[tuple[str, str]], data: st.DataObject
) -> None:
    tasks = [_make_eval_task(tid, ch) for tid, ch in pairs]
    shuffled = data.draw(st.permutations(tasks))

    digest = task_set_hash(tasks)

    assert digest == task_set_hash(shuffled), (digest, task_set_hash(shuffled))
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64, digest
