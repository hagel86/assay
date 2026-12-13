"""Unit checks for the Java sample task, with no Docker.

The sample under ``tests/sample_tasks/java/`` must ship a Dockerfile that passes the
pinned-install lint with zero errors, arm patches that are exactly the diffs
``extract_patch`` computes for their overlay trees, and a ``task.json`` that names the
``junit_xml`` parser, the Surefire test ids, and the arms it ships.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from assay.collect.environment import lint_dockerfile
from assay.eval.patch import Extracted, extract_patch

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "sample_tasks" / "java"


def _project() -> Path:
    project = SAMPLE / "project"
    assert project.is_dir(), "the Java sample must ship the base project under project/"
    return project


def _overlay_applied(arm: str, tmp_path: Path) -> Path:
    """The base project with one arm's overlay copied over it, the way the harness does."""
    overlay = SAMPLE / "arms" / arm
    assert overlay.is_dir(), f"the Java sample must ship the {arm} overlay under arms/{arm}"
    work = tmp_path / arm
    shutil.copytree(_project(), work)
    shutil.copytree(overlay, work, dirs_exist_ok=True)
    return work


def test_the_dockerfile_has_zero_error_findings() -> None:
    dockerfile = SAMPLE / "Dockerfile"
    assert dockerfile.is_file(), "the Java sample must ship a Dockerfile"
    findings = lint_dockerfile(dockerfile.read_text(encoding="utf-8"))
    errors = [
        f"{finding.line}: {finding.rule}: {finding.message}"
        for finding in findings
        if finding.severity == "error"
    ]
    assert errors == [], "the sample Dockerfile must obey the pinned-install lint"


def test_the_dockerfile_s_maven_asks_maven_central_again_while_it_refuses() -> None:
    # The image's one step that downloads asks Maven Central for every pinned artifact, and
    # Maven Central answers 429 to a runner's address now and then. Maven 3.9.16 asks three
    # times more and gives up half a minute in: measured against a mirror that answers 429 to
    # four requests in a row, it made four requests in 31 s and ended on
    # PluginResolutionException, as the two runs of 13 December 2026 did. With ten, it asked
    # until the mirror answered. Every mvn of the image reads MAVEN_OPTS.
    dockerfile = (SAMPLE / "Dockerfile").read_text(encoding="utf-8")

    opts = re.findall(r'^\s+MAVEN_OPTS="([^"]*)"$', dockerfile, re.MULTILINE)
    assert len(opts) == 1, opts

    assert "-Daether.connector.http.retryHandler.count=10" in opts[0].split(), opts[0]


def test_the_arm_patches_are_exactly_the_overlays_diffs(tmp_path: Path) -> None:
    for arm in ("good", "bad"):
        patch_path = SAMPLE / f"{arm}.patch"
        assert patch_path.is_file(), f"the Java sample must ship {arm}.patch"
        extracted = extract_patch(_project(), _overlay_applied(arm, tmp_path))
        assert isinstance(extracted, Extracted), f"the {arm} overlay must extract a patch"
        assert extracted.patch.strip(), f"the {arm} patch must change the project"
        assert patch_path.read_text(encoding="utf-8") == extracted.patch, (
            f"{arm}.patch must be exactly the diff extract_patch computes for arms/{arm}"
        )


def test_the_task_contract_names_junit_xml_the_ids_and_the_arms() -> None:
    path = SAMPLE / "task.json"
    assert path.is_file(), "the Java sample must ship task.json"
    task: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    assert task.get("log_parser") == "junit_xml", "the sample is graded through its JUnit XML"
    assert task.get("fail_to_pass"), "the sample must name at least one fail-to-pass id"
    assert task.get("pass_to_pass"), "the sample must name at least one pass-to-pass id"
    cmd = task.get("test_cmd")
    assert isinstance(cmd, list) and cmd and all(isinstance(arg, str) for arg in cmd), (
        "test_cmd must be a non-empty list of strings"
    )
    assert cmd[0] == "/bin/sh", "the test command runs under /bin/sh so it can keep the status"
    image = task.get("image")
    assert isinstance(image, str) and image.startswith("maven@sha256:"), (
        "the sample's base image must be pinned by digest"
    )
    arms = task.get("arms")
    assert isinstance(arms, dict) and arms, "task.json must map every arm id to its overlay"
    for arm, rel in arms.items():
        assert (SAMPLE / str(rel)).is_dir(), f"arm {arm} must exist at {rel}"
