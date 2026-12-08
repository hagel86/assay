"""Selection and exclusion-reason tests for :mod:`assay.eval.tasks`."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from test_eval_tasks import _add_record, _cfg

from assay.catalog.records import RecordFilter, TaskRecord
from assay.catalog.store import FileCatalog
from assay.eval.tasks import select_tasks

_AFTER_COLLECTION = datetime(2026, 12, 2, tzinfo=UTC)


class _RecordingCatalog:
    """A task catalog that keeps the record filter every list_records call was handed."""

    def __init__(self) -> None:
        self.filters: list[RecordFilter | None] = []

    def list_records(self, record_filter: RecordFilter | None = None) -> tuple[TaskRecord, ...]:
        self.filters.append(record_filter)
        return ()

    def get_blob(self, ref: str) -> bytes:
        raise AssertionError(f"no blob was to be fetched: {ref}")


def test_select_tasks_hands_the_catalog_an_empty_record_filter() -> None:
    catalog = _RecordingCatalog()

    selection = select_tasks(catalog, _cfg())

    assert catalog.filters == [RecordFilter()], (catalog.filters, selection)
    assert selection.tasks == (), selection.tasks
    assert selection.excluded == (), selection.excluded


def test_a_record_from_another_tenant_is_excluded_as_wrong_tenant(tmp_path: Path) -> None:
    with FileCatalog(tmp_path, clock=lambda: _AFTER_COLLECTION) as cat:
        _add_record(cat, 1)
        other = _add_record(cat, 2)
        cat.upsert_record(replace(other, tenant="other"))

        sel = select_tasks(cat, _cfg(tenant="default"))

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"], sel.tasks
        assert sel.excluded == (("github:org/repo:2", "wrong_tenant"),), sel.excluded


def test_a_removed_source_is_excluded_as_source_removed(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1)
        _add_record(cat, 2, source_status="removed")

        sel = select_tasks(cat, _cfg())

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"], sel.tasks
        assert sel.excluded == (("github:org/repo:2", "source_removed"),), sel.excluded


def test_a_private_record_is_excluded_as_private_excluded_by_default(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, visibility="public")
        _add_record(cat, 2, visibility="private")

        sel = select_tasks(cat, _cfg())

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"], sel.tasks
        assert sel.excluded == (("github:org/repo:2", "private_excluded"),), sel.excluded


def test_a_held_out_record_is_excluded_as_held_out_excluded_by_default(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, visibility="public")
        _add_record(cat, 2, visibility="held_out")

        sel = select_tasks(cat, _cfg())

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"], sel.tasks
        assert sel.excluded == (("github:org/repo:2", "held_out_excluded"),), sel.excluded


def test_a_public_record_is_excluded_as_visibility_excluded_when_public_is_omitted(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, visibility="public")
        _add_record(cat, 2, visibility="private")

        sel = select_tasks(cat, _cfg(visibility=["private"], allow_private=True))

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:2"], sel.tasks
        assert sel.excluded == (("github:org/repo:1", "visibility_excluded"),), sel.excluded


def test_the_tiers_filter_keeps_matching_buckets_and_excludes_others_as_tier_excluded(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, human_bucket="under_15_min")
        _add_record(cat, 2, human_bucket="15_min_1_h")
        _add_record(cat, 3, human_bucket=None)

        sel = select_tasks(cat, _cfg(tiers=["under_15_min"]))

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"], sel.tasks
        assert sel.excluded == (
            ("github:org/repo:2", "tier_excluded"),
            ("github:org/repo:3", "tier_excluded"),
        ), sel.excluded


def test_an_eligible_record_not_in_the_ids_list_is_excluded_as_not_in_ids(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1)
        _add_record(cat, 2)
        _add_record(cat, 3)

        sel = select_tasks(cat, _cfg(ids=["github:org/repo:2"]))

        assert [t.task_id for t in sel.tasks] == ["github:org/repo:2"], sel.tasks
        assert sel.excluded == (
            ("github:org/repo:1", "not_in_ids"),
            ("github:org/repo:3", "not_in_ids"),
        ), sel.excluded


def test_eligible_records_dropped_by_sampling_are_excluded_as_not_sampled(
    tmp_path: Path,
) -> None:
    with FileCatalog(tmp_path) as cat:
        all_ids = [_add_record(cat, i).task_id for i in range(1, 6)]

        sel = select_tasks(cat, _cfg(sample={"n": 2, "seed": 7}))

        picked = {t.task_id for t in sel.tasks}
        expected_excluded = tuple((tid, "not_sampled") for tid in all_ids if tid not in picked)
        assert len(sel.tasks) == 2, sel.tasks
        assert sel.excluded == expected_excluded, sel.excluded


def test_select_tasks_forwards_prompt_include_hints_to_loaded_tasks(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, hints=b"Check the boundary case")

        without_hints = select_tasks(cat, _cfg(include_hints=False))
        with_hints = select_tasks(cat, _cfg(include_hints=True))

        assert without_hints.tasks[0].hints is None, without_hints.tasks[0]
        assert with_hints.tasks[0].hints == "Check the boundary case", with_hints.tasks[0]
