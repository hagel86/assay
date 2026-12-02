"""Record assembly (COLLECTOR 5.7, 5.9, 6, 7, 8): statement, content hash, size, admission.

Stubs: the names exist so that the first tests fail on assertions.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from assay.catalog.records import Decision, TaskRecord
from assay.catalog.store import FileCatalog
from assay.collect.diffsplit import Split
from assay.collect.validation import Validated
from assay.config.loader import EffectiveSourceConfig
from assay.sources.base import PullRequest


def strip_html_comments(text: str) -> str:
    return text


def canary_line(canary_id: str) -> str:
    return ""


def build_statement(title: str, body: str, canary_id: str) -> str:
    return ""


def content_hash(base_commit: str, test_patch: str, gold_patch: str) -> str:
    return ""


def difficulty_size(gold_patch: str, f2p_count: int) -> Literal["xs", "s", "m", "l", "xl"]:
    return "xs"


def assemble(
    catalog: FileCatalog,
    *,
    effective: EffectiveSourceConfig,
    pull: PullRequest,
    base_commit: str,
    first_commit_at: datetime | None,
    split: Split,
    validation: Validated,
    image_digest: str,
) -> TaskRecord | Decision:
    return catalog.record_decision(
        f"{effective.source.provider}:{effective.source.repo}:{pull.number}",
        source_id=effective.source.id,
        outcome="skipped",
        code="stub",
        stage="validate",
        collector_version="0",
        config_hash="sha256:" + "0" * 64,
    )
