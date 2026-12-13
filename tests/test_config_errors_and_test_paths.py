"""A refused config is named by the file as the loader was given it.

``load_config`` promises that a config it refuses raises a ``ConfigError`` whose ``file``
is the path as it was given, so that an error names that file — the attribute the command
line takes in preference to the config argument it was handed, which differ when that
argument is a glob the command expands before loading: an operator sees the refused
config's own path on the ``assay: <file>: <problem>`` line, never the glob.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from test_collect_cli import source_entry

from assay.cli import main
from assay.config.errors import ConfigError
from assay.config.loader import load_config


def _document_without_repo() -> dict[str, object]:
    """A document the schema refuses: its one source names no ``repo``."""
    entry = source_entry("widget", "acme/widget")
    del entry["repo"]
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "review": {"required": False, "mode": "auto"},
        "sources": [entry],
    }


def test_a_refused_config_names_the_file_as_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A relative spelling stays as it was given: the loader does not hand back an
    # absolute path, nor anything else, in the error's ``file``.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "collector.yaml").write_text(
        yaml.safe_dump(_document_without_repo()), encoding="utf-8"
    )

    with pytest.raises(ConfigError) as refused:
        load_config("collector.yaml")

    assert list(refused.value.problems) == ["sources[0].repo: required"], refused.value.problems
    assert refused.value.file == "collector.yaml", (refused.value.file, "collector.yaml")


def test_a_config_found_by_a_glob_is_refused_under_its_own_path_not_the_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The command expands the glob and loads the file it found: the refusal names that
    # file, taken from the error's ``file`` and not from the argument it was given.
    monkeypatch.chdir(tmp_path)
    configs = tmp_path / "assay-configs" / "cats"
    configs.mkdir(parents=True)
    (configs / "assay.yml").write_text(yaml.safe_dump(_document_without_repo()), encoding="utf-8")

    assert main(["collect", "--dry-run", "--config", "assay-configs/*/assay.yml"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        "assay: assay-configs/cats/assay.yml: sources[0].repo: required"
    ]
