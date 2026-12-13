"""What `FileCatalog.remove_source` refuses, word for word, and which removal retells
the source's one removal row (E10).

Every refusal carries the field's name and the offending value in its message — an
operator reading the log must know which argument was wrong and what was given — and
a pass that moves something only into ``source_status: removed`` counts as a removal
that did something: its row entry is replaced with that pass's remover, instant and
counts, not left naming an earlier removal.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_catalog_store import REMOVED_AT, FakeClock, make_record, store_source, tid

from assay.catalog.records import SourceRemoval
from assay.catalog.store import FileCatalog
from assay.config.schema import RemovePolicy


def test_an_empty_remover_refusal_names_removed_by(tmp_path: Path) -> None:
    """An empty ``removed_by`` is refused with the field's own name, spelled exactly,
    so a mistyped keyword argument is traceable from the error alone."""
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "payments-core", 4821)

        with pytest.raises(ValueError) as excinfo:
            catalog.remove_source(
                "payments-core", policy=RemovePolicy.KEEP, removed_by="", removed_at=REMOVED_AT
            )

        assert str(excinfo.value) == "removed_by must be a non-empty string, got ''", str(
            excinfo.value
        )
        assert catalog.source_removals() == ()


def test_the_blank_remover_refusal_names_the_rule_and_the_value(tmp_path: Path) -> None:
    """A whitespace-only ``removed_by`` is refused with the exact rule — a non-blank
    string — and the exact value given, not a reworded rule or a lost value."""
    blank = "\t"
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "payments-core", 4821)

        with pytest.raises(ValueError) as excinfo:
            catalog.remove_source(
                "payments-core", policy=RemovePolicy.KEEP, removed_by=blank, removed_at=REMOVED_AT
            )

        assert str(excinfo.value) == (f"removed_by must be a non-blank string, got {blank!r}"), str(
            excinfo.value
        )
        assert catalog.source_removals() == ()


def test_the_naive_removal_time_refusal_names_removed_at(tmp_path: Path) -> None:
    """A naive ``removed_at`` is refused with ``removed_at`` as the field's name and the
    offset requirement spelled out, not a name that hides which argument was naive."""
    naive = datetime(2026, 12, 2, 8, 0)
    with FileCatalog(tmp_path) as catalog:
        store_source(catalog, "payments-core", 4821)

        with pytest.raises(ValueError) as excinfo:
            catalog.remove_source(
                "payments-core", policy=RemovePolicy.KEEP, removed_by="ops", removed_at=naive
            )

        assert str(excinfo.value) == (
            f"removed_at must be timezone-aware (ISO-8601 with an offset), got {naive!r}"
        ), str(excinfo.value)
        assert catalog.source_removals() == ()


def test_a_removal_that_only_marks_records_replaces_the_removal_row(tmp_path: Path) -> None:
    """A second pass over an already-removed source that marks a re-pulled record
    ``removed`` but retires and cancels nothing is still a removal that did something:
    the source's one row must name this pass — its remover, its instant, its counts —
    so a later reader is not told the earlier remover removed the new records too."""
    wrote_at = REMOVED_AT + timedelta(hours=1)
    with FileCatalog(tmp_path, clock=FakeClock(wrote_at)) as catalog:
        store_source(catalog, "payments-core", 4821)
        first = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="alice", removed_at=REMOVED_AT
        )
        assert first == SourceRemoval(
            "payments-core", RemovePolicy.KEEP, "alice", REMOVED_AT, (), (), 1
        ), first
        catalog.upsert_record(make_record(tid(4822), "payments-core"))

        second = catalog.remove_source(
            "payments-core", policy=RemovePolicy.KEEP, removed_by="bob", removed_at=wrote_at
        )
        assert second == SourceRemoval(
            "payments-core", RemovePolicy.KEEP, "bob", wrote_at, (), (), 1
        ), second
        assert catalog.source_removals() == (second,), catalog.source_removals()
