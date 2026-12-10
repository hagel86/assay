"""A config error names the file it was found in and the key it is about.

Every command that reads a config prints each problem as ``assay: <file>: <key path>:
<message>``, with the file as the command was given it; a problem about the file itself keeps
its line. A run over several configs names the file of each one's own errors, and an eval run
names its config and its key.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_collect_cli import source_entry

from assay.cli import main
from assay.eval import run as eval_run
from assay.testing.fake_sandbox import FakeBackend

Damage = Callable[[dict[str, Any]], None]


def _config_at(root: Path, relative: str, damage: Damage) -> None:
    """Write a collector config at ``relative``, its one source damaged by ``damage``."""
    entry = source_entry("widget", "acme/widget")
    damage(entry)
    document = {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": f"file://{root / 'catalog'}",
        "review": {"required": False, "mode": "auto"},
        "sources": [entry],
    }
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        pytest.param(
            lambda entry: entry.pop("repo"), "sources[0].repo: required", id="missing key"
        ),
        pytest.param(
            lambda entry: entry.update(build_failure_as_fail="yes"),
            "sources[0].build_failure_as_fail: expected a boolean",
            id="wrong type",
        ),
        pytest.param(
            lambda entry: entry.update(licence="MIT"),
            "sources[0].licence: unknown key",
            id="unknown key",
        ),
    ],
)
def test_a_config_problem_names_the_file_and_the_key_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: Damage,
    problem: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _config_at(tmp_path, "assay-configs/widget/assay.yml", damage)

    assert main(["collect", "--dry-run", "--config", "assay-configs/widget/assay.yml"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        f"assay: assay-configs/widget/assay.yml: {problem}"
    ]


def test_a_config_that_cannot_be_read_names_the_file_as_the_command_was_given_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "assay-configs" / "widget").mkdir(parents=True)
    (tmp_path / "assay-configs" / "widget" / "broken.yml").write_text(
        "sources: [\n  id: widget\n", encoding="utf-8"
    )
    missing = ["--config", "assay-configs/widget/missing.yml"]

    assert main(["collect", "--dry-run", *missing]) == 1
    assert main(["catalog", "list", *missing]) == 1
    assert main(["catalog", "list", "--config", "assay-configs/widget/broken.yml"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        "assay: assay-configs/widget/missing.yml: file not found",
        "assay: assay-configs/widget/missing.yml: file not found",
        "assay: assay-configs/widget/broken.yml:3: invalid YAML "
        "(expected ',' or ']', but got '<stream end>')",
    ]


def test_a_run_over_several_configs_names_the_file_of_each_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    _config_at(tmp_path, "assay-configs/cats/assay.yml", lambda entry: entry.pop("repo"))
    _config_at(tmp_path, "assay-configs/dogs/assay.yml", lambda entry: entry.update(licence="MIT"))

    assert main(["collect", "--dry-run", "--config", "assay-configs/*/assay.yml"]) == 1

    lines = capsys.readouterr().err.splitlines()
    assert "cats: assay: assay-configs/cats/assay.yml: sources[0].repo: required" in lines, lines
    assert "dogs: assay: assay-configs/dogs/assay.yml: sources[0].licence: unknown key" in lines, (
        lines
    )


def test_an_eval_run_names_its_config_and_the_key_it_needs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(eval_run, "_CLI_SANDBOX_FACTORY", lambda config: FakeBackend())
    (tmp_path / "configs").mkdir()
    path = tmp_path / "configs" / "assay-eval.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "catalog": f"file://{tmp_path / 'catalog'}",
                "workdir": "work",
                "epochs": 1,
                "budget": {"max_trials": 20, "max_wall_hours": 1},
                "harnesses": {"fake": {"adapter": "cli", "command": ["/bin/agent"]}},
                "arms": [{"id": "arm-a", "harness": "fake", "model": "m1"}],
            }
        ),
        encoding="utf-8",
    )

    assert main(["eval", "run", "--config", "configs/assay-eval.yaml"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        "assay: configs/assay-eval.yaml: collector_config: required to clone repositories "
        "when trees not supplied"
    ]
