"""Caches a source keeps between its test containers: ``environment.cache_volumes``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from test_collect_cli import source_entry

from assay.config.errors import ConfigError
from assay.config.loader import load_config


def loaded(tmp_path: Path, cache_volumes: object) -> Any:
    """The one source's ``cache_volumes`` as the loader reads them from ``cache_volumes``;
    the loader's refusals when it refuses them."""
    path = tmp_path / "collector.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "collector_version": "0.1.0",
                "catalog": f"file://{tmp_path / 'catalog'}",
                "sources": [
                    source_entry("a", "acme/widget", environment={"cache_volumes": cache_volumes})
                ],
            }
        ),
        encoding="utf-8",
    )
    try:
        return load_config(path).sources[0].environment.cache_volumes
    except ConfigError as error:
        return error.problems


def test_a_source_may_name_the_paths_its_containers_keep_between_runs(tmp_path: Path) -> None:
    # A language's build or package cache, where the source's image keeps it: each path is
    # mounted as a volume of the source's own in every container the runner starts. A
    # directory at the root is a place like any other, and a space is no control character.
    paths = ["/go/pkg/mod", "/root/.cache/go-build", "/cache", "/home/builder/my cache"]
    assert loaded(tmp_path, paths) == tuple(paths)


def test_a_source_that_names_no_path_keeps_none(tmp_path: Path) -> None:
    assert loaded(tmp_path, None) == ()
    assert loaded(tmp_path, []) == ()


# The ids are spelled out: two of the values hold a control character.
@pytest.mark.parametrize(
    "value",
    [
        "go/pkg/mod",
        "",
        "/work",
        "/work/cache",
        "/work/",
        "//work/cache",
        "/",
        "//go/pkg/mod",
        "/go/pkg//mod",
        "/go/pkg/mod/",
        "/go/../mod",
        "/tmp/../go/pkg/mod",
        "/go/pkg:mod",
        "/tmp/\x00go",
        "/tmp/go\nmod",
    ],
    ids=[
        "relative",
        "empty",
        "the-tree",
        "in-the-tree",
        "in-the-tree-with-a-slash",
        "the-tree-behind-a-doubled-slash",
        "the-root",
        "a-doubled-leading-slash",
        "a-doubled-slash",
        "a-trailing-slash",
        "climbing",
        "climbing-into-the-tree",
        "a-colon",
        "with-a-nul",
        "with-a-newline",
    ],
)
def test_a_path_that_is_no_place_to_keep_a_cache_is_refused(tmp_path: Path, value: str) -> None:
    # The tree is mounted at /work: a volume there would hide a candidate's files. The root
    # would hide the image's. A relative path, one that climbs, one with a colon (which
    # separates a volume from its path when it is mounted) or a control character names no
    # directory a container can keep.
    assert loaded(tmp_path, [value]) == (
        "sources[0].environment.cache_volumes: expected a list of absolute paths in the "
        "container, outside /work and not / itself, with no '..', no ':' and no control "
        "character",
    )


def test_a_path_listed_twice_is_refused(tmp_path: Path) -> None:
    assert loaded(tmp_path, ["/go/pkg/mod", "/go/pkg/mod"]) == (
        "sources[0].environment.cache_volumes: /go/pkg/mod is listed twice",
    )


def test_no_list_of_paths_is_refused(tmp_path: Path) -> None:
    assert loaded(tmp_path, "go/pkg/mod") == (
        "sources[0].environment.cache_volumes: expected a list of absolute paths in the "
        "container, outside /work and not / itself, with no '..', no ':' and no control "
        "character",
    )
