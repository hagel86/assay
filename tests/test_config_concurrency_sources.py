"""``concurrency.sources``: read into the config from the first version on, and by nothing that
collects since. It is refused, naming the setting that says how much of one source is in a
worker's hands at once. What the refusal stands on is held here too: a run takes its sources
one after another, inside one lease of the catalog's, and nothing in a config says otherwise.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_collect_cli import fake_providers, gated_source, source_entry, write_config
from test_config import document, problems_of

import assay.collect.registry as registry
import assay.collect.run as collect_run
from assay.cli import main
from assay.collect.pipeline import collect_source
from assay.config import ConfigError, parse_config
from assay.config.schema import Concurrency

_REFUSED = (
    "concurrency.sources: no longer a setting: nothing ever read it; how many of a source's"
    " candidates are taken at once is concurrency.candidates_per_source"
)


def test_concurrency_sources_is_refused_and_names_the_setting_to_write_instead() -> None:
    # The key was read into the config, and nothing ever used it.
    with pytest.raises(ConfigError) as exc_info:
        parse_config({**document(), "concurrency": {"sources": 4}})

    assert problems_of(exc_info) == [_REFUSED]


def test_a_concurrency_block_that_is_no_mapping_is_refused_under_its_own_name() -> None:
    # The block has a parser of its own now, and refuses as the generic one did: what is no
    # mapping is said to be that, where the block stands.
    with pytest.raises(ConfigError) as exc_info:
        parse_config({**document(), "concurrency": 4})

    assert problems_of(exc_info) == ["concurrency: expected a mapping"]


def test_a_block_that_holds_nothing_wrong_loads_with_its_defaults() -> None:
    config = parse_config({**document(), "concurrency": {}})

    assert config.concurrency == Concurrency()


def test_the_config_holds_no_sources_under_concurrency(tmp_path: Path) -> None:
    assert not hasattr(parse_config(document()).concurrency, "sources")


def test_the_refusal_is_one_problem_of_the_document_and_hides_none() -> None:
    # The rest of the block is read as it would be beside it: what is wrong there is said too.
    with pytest.raises(ConfigError) as exc_info:
        parse_config({**document(), "concurrency": {"sources": 4, "containers": 0}})

    assert problems_of(exc_info) == [_REFUSED, "concurrency.containers: must be >= 1, got 0"]


def test_the_refusal_of_a_document_read_from_a_file_names_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # As a run meets it: the document is read from YAML, and the run refuses it before it
    # asks a provider for anything.
    config = write_config(tmp_path, [source_entry("a", "acme/a")], concurrency={"sources": 4})
    asked: list[str] = []

    def nobody(request: Any) -> Any:
        asked.append(request.source.id)
        raise AssertionError("a provider was asked for although the config is refused")

    monkeypatch.setattr(registry, "_PROVIDERS", {"github": nobody})

    assert main(["collect", "--config", str(config)]) == 1
    assert asked == []
    said = capsys.readouterr().err
    assert _REFUSED in said, said


def test_a_run_takes_its_sources_one_after_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two sources: the second is begun once the first has ended, and never beside it. A
    # run holds the catalog's lease for its sources one at a time and makes every write to
    # the catalog and the journal from one thread; `concurrency.sources` would have run
    # sources beside each other, each with a budget of test containers of its own.
    config = write_config(tmp_path, [source_entry("a", "acme/a"), source_entry("b", "acme/b")])
    fake_providers(monkeypatch, {"a": gated_source(), "b": gated_source()})
    being_collected: list[str] = []
    ended: list[str] = []
    real = collect_source

    def one_at_a_time(effective: Any, *args: Any, **what: Any) -> Any:
        name = effective.source.id
        assert not being_collected, (
            f"source {name} was begun while {being_collected} was being collected"
        )
        being_collected.append(name)
        try:
            return real(effective, *args, **what)
        finally:
            being_collected.clear()
            ended.append(name)

    monkeypatch.setattr(collect_run, "collect_source", one_at_a_time)

    assert main(["collect", "--config", str(config)]) == 0
    assert ended == ["a", "b"]
    assert [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.endswith("done, 0 new record(s)")
    ] == [
        "a: done, 0 new record(s)",
        "b: done, 0 new record(s)",
    ]
