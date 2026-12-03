"""Acceptance tests for EV3: task selection and EvalTask loading."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from assay.catalog.records import (
    AdmissionStatus,
    Difficulty,
    EnvironmentRef,
    GateResults,
    RecordFilter,
    SourceInfo,
    TaskRecord,
    TrackerInfo,
    Watermark,
)
from assay.catalog.store import FileCatalog
from assay.eval.config import parse_eval_config
from assay.eval.tasks import EvalTask, load_task, select_tasks, task_set_hash
from assay.eval.types import EvalConfig


def _cfg(**task_overrides: object) -> EvalConfig:
    tasks: dict[str, object] = {"tenant": "default", "visibility": ["public"]}
    prompt: dict[str, object] = {}
    if "include_hints" in task_overrides:
        prompt["include_hints"] = task_overrides.pop("include_hints")
    tasks.update(task_overrides)
    return parse_eval_config(
        {
            "schema_version": 1,
            "catalog": "file:///tmp/cat",
            "workdir": "/tmp/work",
            "tasks": tasks,
            "prompt": prompt,
            "budget": {"max_trials": 50, "max_wall_hours": 1},
            "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/true"]}},
            "arms": [{"id": "a1", "harness": "fake", "model": "m1"}],
        }
    )


def _add_record(
    cat: FileCatalog,
    pull_id: int,
    *,
    status: AdmissionStatus = AdmissionStatus.ADMITTED,
    source_status: Literal["active", "removed"] = "active",
    visibility: Literal["public", "private", "held_out"] = "public",
    log_parser: str = "pytest_json",
    statement: bytes = b"Fix bug\nCANARY:abc-123\n",
    test_patch: bytes = b"diff --git a/t.py b/t.py\n",
    gold_patch: bytes = b"diff --git a/g.py b/g.py\nSECRET_GOLD\n",
    hints: bytes | None = b"Hint text",
    human_bucket: str | None = "under_15_min",
    content_seed: str | None = None,
) -> TaskRecord:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    stmt_ref = cat.put_blob(statement)
    test_ref = cat.put_blob(test_patch)
    gold_ref = cat.put_blob(gold_patch)
    hints_ref = cat.put_blob(hints) if hints is not None else None
    ch = "sha256:" + ((content_seed or f"{pull_id:x}") * 64)[:64]
    rec = TaskRecord(
        task_id=f"github:org/repo:{pull_id}",
        content_hash=ch,
        source=SourceInfo(
            source_id="src1",
            provider="github",
            host="github.com",
            owner="org",
            repo="repo",
            pull_id=pull_id,
            base_commit=f"{pull_id:040x}",
            merge_commit=f"{pull_id + 100:040x}",
            created_at=now,
            merged_at=now,
            first_commit_at=now,
        ),
        tracker=TrackerInfo(
            kind="none",
            host="",
            ticket_id=None,
            ticket_created_at=None,
            statement_source="pull_request",
            link_sources=(),
        ),
        environment=EnvironmentRef(
            environment_id="env1",
            image_digest="sha256:" + "b" * 64,
            dockerfile_ref=None,
            test_cmd=("pytest",),
            log_parser=log_parser,
        ),
        problem_statement_ref=stmt_ref,
        hints_ref=hints_ref,
        test_patch_ref=test_ref,
        gold_patch_ref=gold_ref,
        fail_to_pass=("tests/test_a.py::test_f2p",),
        pass_to_pass=("tests/test_a.py::test_p2p",),
        difficulty=Difficulty(
            size="s",
            human_bucket=human_bucket,
            human_minutes=15 if human_bucket else None,
            human_origin="estimated" if human_bucket else None,
        ),
        gates=GateResults(
            g1_oracle=True,
            g2_pre_fix_failure=True,
            g3_flake_runs=3,
            g4_exploit="not_run",
            leak_flags=(),
            redactions=0,
        ),
        admission_status=status,
        rejection_code="no_test_change" if status is AdmissionStatus.REJECTED else None,
        tenant="default",
        visibility=visibility,
        source_status=source_status,
        collector_version="0.1.0",
        config_hash="sha256:" + "c" * 64,
        canary_id=cat.canary_id,
        watermark=Watermark(last_merged_at=now, last_pull_number=pull_id),
        flake_runs=3,
        collected_at=now,
        updated_at=now,
    )
    cat.upsert_record(rec)
    return rec


class _GuardedCatalog:
    def __init__(self, inner: FileCatalog, forbidden_refs: set[str]) -> None:
        self._inner = inner
        self._forbidden = forbidden_refs

    def list_records(self, record_filter: RecordFilter | None = None) -> tuple[TaskRecord, ...]:
        return self._inner.list_records(record_filter)

    def get_blob(self, ref: str) -> bytes:
        if ref in self._forbidden:
            raise AssertionError(f"forbidden blob fetch: {ref}")
        return self._inner.get_blob(ref)


def test_selects_only_admitted_active_pytest_json_and_explains_exclusions(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1)
        _add_record(cat, 2, status=AdmissionStatus.RETIRED)
        _add_record(cat, 3, status=AdmissionStatus.ORPHANED)
        _add_record(cat, 4, status=AdmissionStatus.REJECTED)
        _add_record(cat, 5, source_status="removed")
        _add_record(cat, 6, log_parser="mocha_json")

        sel = select_tasks(cat, _cfg())
        assert [t.task_id for t in sel.tasks] == ["github:org/repo:1"]
        reasons = dict(sel.excluded)
        assert "github:org/repo:2" in reasons
        assert "github:org/repo:3" in reasons
        assert "github:org/repo:4" in reasons
        assert "github:org/repo:5" in reasons
        assert reasons["github:org/repo:6"] == "unsupported_log_parser"


def test_visibility_rules_for_private_and_held_out(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        _add_record(cat, 1, visibility="public")
        _add_record(cat, 2, visibility="private")
        _add_record(cat, 3, visibility="held_out")

        default_sel = select_tasks(cat, _cfg())
        assert [t.task_id for t in default_sel.tasks] == ["github:org/repo:1"]

        priv_sel = select_tasks(cat, _cfg(allow_private=True))
        assert [t.task_id for t in priv_sel.tasks] == ["github:org/repo:1", "github:org/repo:2"]

        held_sel = select_tasks(cat, _cfg(), include_held_out=True)
        assert [t.task_id for t in held_sel.tasks] == ["github:org/repo:1", "github:org/repo:3"]


def test_sampling_is_seeded_and_ids_override_sampling(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        for i in range(1, 16):
            _add_record(cat, i)
        s1 = select_tasks(cat, _cfg(sample={"n": 5, "seed": 7}))
        s2 = select_tasks(cat, _cfg(sample={"n": 5, "seed": 7}))
        s3 = select_tasks(cat, _cfg(sample={"n": 5, "seed": 99}))
        assert [t.task_id for t in s1.tasks] == [t.task_id for t in s2.tasks]
        assert len(s1.tasks) == 5
        assert [t.task_id for t in s1.tasks] != [t.task_id for t in s3.tasks]

        override = select_tasks(
            cat, _cfg(sample={"n": 5, "seed": 7}, ids=["github:org/repo:1", "github:org/repo:2"])
        )
        assert [t.task_id for t in override.tasks] == ["github:org/repo:1", "github:org/repo:2"]


def test_load_task_never_reads_gold_patch_and_respects_include_hints(tmp_path: Path) -> None:
    field_names = {f.name for f in fields(EvalTask)}
    assert "gold_patch" not in field_names
    assert "gold_patch_ref" not in field_names

    with FileCatalog(tmp_path) as cat:
        rec = _add_record(cat, 1, statement=b"Exact text\nCANARY:xyz\n", hints=b"Useful hint")
        assert rec.hints_ref is not None

        guarded_no_hints = _GuardedCatalog(cat, {rec.gold_patch_ref, rec.hints_ref})
        t_no_hints = load_task(guarded_no_hints, rec, include_hints=False)
        assert t_no_hints.problem_statement == "Exact text\nCANARY:xyz\n"
        assert t_no_hints.test_patch == "diff --git a/t.py b/t.py\n"
        assert t_no_hints.hints is None

        guarded_with_hints = _GuardedCatalog(cat, {rec.gold_patch_ref})
        t_hints = load_task(guarded_with_hints, rec, include_hints=True)
        assert t_hints.hints == "Useful hint"


def test_task_set_hash_tracks_content_hash_not_timestamps(tmp_path: Path) -> None:
    with FileCatalog(tmp_path) as cat:
        r1 = _add_record(cat, 1, content_seed="1")
        r2 = replace(r1, updated_at=r1.updated_at + timedelta(hours=5))
        r3 = replace(r1, content_hash="sha256:" + "9" * 64)
        assert task_set_hash([r1]) == task_set_hash([r2])
        assert task_set_hash([r1]) != task_set_hash([r3])
