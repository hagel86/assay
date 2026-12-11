"""A collector config's paths are read against the config file's own directory.

A config may live anywhere — ``../assay-configs/<repo>/assay.yml``, in a directory no
clone owns — and is run from whatever directory the schedule or the operator is in. Every
path it writes relative to itself is found beside it and nowhere else:

- ``environment.dockerfile`` (COLLECTOR 5.4): the recipe beside the config, and the build
  context is that recipe's directory;
- ``catalog``, written as a path: the store beside the config.

An absolute path and a ``file://`` URI name the same directory from anywhere. Each test
that needs a working directory gives it files of the same names as the config's, so a path
read against the working directory answers with the wrong file.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from test_environment import PIN

import assay.cli as cli
import assay.collect.registry as registry
from assay.collect.paths import DEFAULT_TEST_PATHS
from assay.config.errors import ConfigError
from assay.config.loader import config_hash, load_config, parse_config
from assay.config.schema import CollectorConfig
from assay.sources.base import PullRequest
from assay.testing.fake_source import FakeSource

PINNED_BASE = f"FROM python@{PIN}\n"  # a recipe the lint passes
UNPINNED_BASE = "FROM python:3.11-slim\n"  # the lint refuses its first line
UNPINNED_FINDING = (
    "sources.widget.environment.dockerfile:1: unpinned_base: base image "
    "'python:3.11-slim' is not pinned by digest (name@sha256:<64 hex digits>)"
)
MERGED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


IMAGE = "registry.example.net/assay/widget@sha256:" + "ab12" * 16  # pinned by digest


def _document(environment: dict[str, Any], catalog: object) -> dict[str, Any]:
    """One public GitHub source built on ``environment``, and ``catalog``."""
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": catalog,
        "review": {"required": False, "mode": "auto"},
        "sources": [
            {
                "id": "widget",
                "provider": "github",
                "repo": "acme/widget",
                "visibility": "public",
                "tenant": "platform",
                "default_branch": "main",
                "issue_tracker": {"type": "none"},
                "environment": environment,
            }
        ],
    }


def _recipe(dockerfile: str) -> dict[str, Any]:
    """An environment built from the recipe at ``dockerfile``."""
    return {
        "dockerfile": dockerfile,
        "test_cmd": ["python", "-m", "pytest", "tests"],
        "log_parser": "pytest_json",
    }


def _prebuilt() -> dict[str, Any]:
    """An environment that names a prebuilt image: a real run builds nothing."""
    return {"image": IMAGE, "test_cmd": ["python", "-m", "pytest", "tests"]}


def _write_config(
    directory: Path, environment: dict[str, Any], catalog: object, name: str = "assay.yml"
) -> Path:
    """The config file ``directory/name``, holding the document; the directory is made."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(yaml.safe_dump(_document(environment, catalog)), encoding="utf-8")
    return path


def _loaded(path: Path) -> CollectorConfig:
    """The config at ``path`` as the CLI loads it; a refusal fails the test, naming it."""
    try:
        return load_config(path)
    except ConfigError as error:
        pytest.fail(f"{path} was refused: {error.problems}")


def _assay(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """The real command line, run from ``cwd`` as a user would run it from a schedule."""
    return subprocess.run(
        [sys.executable, "-m", "assay", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _clone_with_a_recipe(tmp_path: Path, recipe: str) -> Path:
    """A working directory that is not the config's, holding a ``Dockerfile`` of its own."""
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / "Dockerfile").write_text(recipe, encoding="utf-8")
    return clone


def _gated_pull() -> PullRequest:
    """A merged pull whose target is not the default branch: the metadata gate skips it."""
    return PullRequest(
        number=1,
        title="Add a rate limiter",
        body="",
        head_ref="fix/1",
        base_ref="develop",
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_commit_sha="c" * 40,
        created_at=MERGED_AT,
        updated_at=MERGED_AT,
        merged_at=MERGED_AT,
        is_merged=True,
    )


def _collect(monkeypatch: pytest.MonkeyPatch, cwd: Path, config: Path) -> int:
    """A real collect of ``config``, run from ``cwd``, of a source whose one pull is skipped."""
    source = FakeSource().add_pull(_gated_pull())
    monkeypatch.setattr(registry, "_PROVIDERS", {"github": lambda request: source})
    monkeypatch.chdir(cwd)
    return cli.main(["collect", "--config", str(config)])


# --- the paths already resolve against the config file: held here --------------------------------


def test_a_config_with_relative_paths_dry_runs_the_same_from_any_directory(
    tmp_path: Path,
) -> None:
    # The recipe is beside the config; the working directory holds a refused recipe of the
    # same name, so one read against the working directory would fail the dry run.
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _recipe("Dockerfile"), "catalog")
    (configs / "Dockerfile").write_text(PINNED_BASE, encoding="utf-8")
    clone = _clone_with_a_recipe(tmp_path, UNPINNED_BASE)

    from_elsewhere = _assay(clone, "collect", "--dry-run", "--config", str(config))
    from_home = _assay(configs, "collect", "--dry-run", "--config", "assay.yml")

    defaults = ", ".join(DEFAULT_TEST_PATHS)
    answer = (
        0,
        "would process 1 source(s)\n"
        "widget: credentials: none needed\n"
        f"widget: test_paths: {defaults}\n",
        "",
    )
    assert (from_elsewhere.returncode, from_elsewhere.stdout, from_elsewhere.stderr) == answer, (
        from_elsewhere.returncode,
        from_elsewhere.stdout,
        from_elsewhere.stderr,
    )
    assert (from_home.returncode, from_home.stdout, from_home.stderr) == answer, (
        from_home.returncode,
        from_home.stdout,
        from_home.stderr,
    )


def _store(tmp_path: Path, name: str) -> str:
    """A store under ``tmp_path``, spelled the way a config always spelled one."""
    return (tmp_path / "stores" / name).as_uri()


def test_the_recipe_beside_the_config_is_the_one_linted(tmp_path: Path) -> None:
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _recipe("Dockerfile"), _store(tmp_path, "widget"))
    (configs / "Dockerfile").write_text(UNPINNED_BASE, encoding="utf-8")
    clone = _clone_with_a_recipe(tmp_path, PINNED_BASE)

    done = _assay(clone, "collect", "--dry-run", "--config", str(config))

    assert done.returncode == 1, (done.returncode, done.stdout)
    assert done.stderr.splitlines() == [f"assay: {config}: {UNPINNED_FINDING}"], done.stderr


def test_a_recipe_missing_beside_the_config_is_not_taken_from_the_working_directory(
    tmp_path: Path,
) -> None:
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _recipe("Dockerfile"), _store(tmp_path, "widget"))
    clone = _clone_with_a_recipe(tmp_path, PINNED_BASE)

    done = _assay(clone, "collect", "--dry-run", "--config", str(config))

    assert done.returncode == 1, (done.returncode, done.stdout)
    assert done.stderr.splitlines() == [
        f"assay: {config}: sources.widget.environment.dockerfile: file not found"
    ], done.stderr


def test_an_absolute_recipe_is_taken_as_written(tmp_path: Path) -> None:
    # An absolute path names its file wherever the command runs from: it is not joined to
    # the config's directory, where a clean recipe of the same name sits, nor read from
    # the working directory.
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    (recipes / "Dockerfile").write_text(UNPINNED_BASE, encoding="utf-8")
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _recipe(str(recipes / "Dockerfile")), _store(tmp_path, "w"))
    (configs / "Dockerfile").write_text(PINNED_BASE, encoding="utf-8")
    clone = _clone_with_a_recipe(tmp_path, PINNED_BASE)

    done = _assay(clone, "collect", "--dry-run", "--config", str(config))

    assert done.returncode == 1, (done.returncode, done.stdout)
    assert done.stderr.splitlines() == [f"assay: {config}: {UNPINNED_FINDING}"], done.stderr


def test_a_file_uri_catalog_is_taken_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real run from another directory writes the store where the URI says: not beside
    # the config, not in the working directory.
    store = _store(tmp_path, "widget")
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _prebuilt(), store)
    clone = tmp_path / "clone"
    clone.mkdir()

    assert _loaded(config).catalog == store
    assert _collect(monkeypatch, clone, config) == 0

    assert (tmp_path / "stores" / "widget" / "catalog.sqlite").is_file()
    assert not (configs / "stores").exists()


# --- a catalog written as a path ---------------------------------------------------------------


def test_a_relative_catalog_is_read_against_the_config_file_s_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _recipe("Dockerfile"), "../stores/widget")
    clone = tmp_path / "clone"
    clone.mkdir()

    monkeypatch.chdir(clone)
    from_the_clone = _loaded(config)
    monkeypatch.chdir(configs)
    from_home = _loaded(config)

    # One level up from the config's own directory is ``assay-configs``.
    assert from_the_clone.catalog == (configs.parent / "stores" / "widget").as_uri()
    assert from_home == from_the_clone
    assert config_hash(from_home) == config_hash(from_the_clone)


def test_a_relative_catalog_is_created_beside_the_config_not_in_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = tmp_path / "assay-configs" / "widget"
    config = _write_config(configs, _prebuilt(), "catalog")
    clone = tmp_path / "clone"
    clone.mkdir()

    assert _collect(monkeypatch, clone, config) == 0

    assert (configs / "catalog" / "catalog.sqlite").is_file()
    assert not (clone / "catalog").exists()
    # The run's journal is read back from the same place, from the same other directory.
    monkeypatch.chdir(clone)
    assert cli.main(["collect", "status", "--config", str(config)]) == 0


def test_an_absolute_catalog_path_and_its_file_uri_are_one_catalog(tmp_path: Path) -> None:
    uri = f"file://{tmp_path / 'stores'}"

    by_path = _loaded(
        _write_config(tmp_path / "by-path", _recipe("Dockerfile"), str(tmp_path / "stores"))
    )
    by_uri = _loaded(_write_config(tmp_path / "by-uri", _recipe("Dockerfile"), uri))

    assert by_path.catalog == uri
    assert by_path == by_uri


@pytest.mark.parametrize(
    ("catalog", "problem"),
    [
        ("file://catalog", "catalog: expected a file:// URI with an absolute path"),
        ("file:catalog", "catalog: expected a file:// URI with an absolute path"),
        (
            "https://acme.example/catalog",
            "catalog: 'https' catalogs are not supported in the MVP (expected a file:// URI)",
        ),
    ],
)
def test_a_catalog_spelled_with_a_scheme_is_the_schema_s_and_never_joined_to_a_path(
    tmp_path: Path, catalog: str, problem: str
) -> None:
    # A value with a scheme is judged as it always was; it is never read as a path that
    # would quietly name a directory beside the config.
    config = _write_config(tmp_path / "configs", _recipe("Dockerfile"), catalog)

    with pytest.raises(ConfigError) as refused:
        load_config(config)

    assert list(refused.value.problems) == [problem]


def test_a_document_validated_without_a_file_has_no_directory_to_read_a_path_against(
    tmp_path: Path,
) -> None:
    # ``parse_config`` is handed a mapping, not a file: a plain path cannot be resolved
    # there, so it is refused as it was, and the refusal says what to write instead.
    with pytest.raises(ConfigError) as refused:
        parse_config(_document(_recipe("Dockerfile"), "catalog"))

    assert list(refused.value.problems) == ["catalog: expected a file:// URI with an absolute path"]


def test_a_resume_is_given_the_config_file_s_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, object] = {}

    def resume(config: CollectorConfig, **keywords: object) -> int:
        seen.update(keywords)
        return 0

    _write_config(
        tmp_path, _recipe("Dockerfile"), _store(tmp_path, "widget"), name="collector.yaml"
    )
    monkeypatch.setattr(cli, "run_resume", resume)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["collect", "resume", "--config", "collector.yaml"]) == 0

    assert seen["config_dir"] == tmp_path
    assert seen["env"] is os.environ


# --- under the catalog key: a plain path is joined, anything else is the schema's -------


_PLAIN_SEGMENT = st.text(
    alphabet=st.characters(codec="utf-8", exclude_characters=":/\\"), min_size=1, max_size=8
)
_PLAIN_PATH = st.builds("/".join, st.lists(_PLAIN_SEGMENT, min_size=1, max_size=3))
_UTF8_TEXT = st.text(alphabet=st.characters(codec="utf-8"))
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_SPELLINGS = st.sampled_from(
    [
        "https://acme.example/catalog",
        "file://catalog",
        "file:catalog",
        "file:///stores",
        "/stores",
        "a",
    ]
)
_ANY_VALUE = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    _SPELLINGS,
    _UTF8_TEXT,
    st.lists(_UTF8_TEXT, max_size=3),
    st.dictionaries(_UTF8_TEXT, _UTF8_TEXT, max_size=2),
)
_CONFIGS = Path("assay-configs") / "widget"


def _written(room: Path, value: object, tenant: str, whole: bool) -> Path:
    """A config under ``room``: the document with ``value`` under ``catalog`` and
    ``tenant`` as the source's tenant — or, with ``whole``, ``value`` as the whole
    document. A document YAML cannot give back as it was written is not used."""
    configs = room / _CONFIGS
    configs.mkdir(parents=True)
    config = configs / "assay.yml"
    document: object = value
    if not whole:
        typed = _document(_prebuilt(), value)
        typed["sources"][0]["tenant"] = tenant
        document = typed
    config.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    assume(yaml.safe_load(config.read_text(encoding="utf-8")) == document)
    return config


@settings(deadline=None, max_examples=200)
@given(path=_PLAIN_PATH, tenant=_UTF8_TEXT)
def test_whatever_plain_path_the_catalog_names_it_is_read_against_the_config_directory(
    path: str, tenant: str
) -> None:
    """Fuzz: a catalog written as a plain path — one to three segments of any text — in a
    document holding any text beside it, is the config file's directory joined to it.

    Kills, in ``config/loader.py``: the right operand of the join dropped (the directory
    alone would name the config's directory as the store) and the operands swapped; the
    document returned unjoined; the path left with its ``..`` in.
    """
    with tempfile.TemporaryDirectory() as room:
        root = Path(room)
        loaded = _loaded(_written(root, path, tenant, whole=False))

    assert loaded.catalog == "file://" + os.path.normpath(root / _CONFIGS / path)


@settings(deadline=None, max_examples=300)
@given(value=_ANY_VALUE, tenant=_UTF8_TEXT, whole=st.booleans())
def test_whatever_else_the_file_holds_the_load_refuses_it_or_leaves_the_value_alone(
    value: object, tenant: str, whole: bool
) -> None:
    """Fuzz: nothing, a number, a list, a mapping, a short or a huge text, a ``scheme:``
    spelling, under ``catalog`` — or as the whole document — beside any text: the load
    either refuses with its problems named or answers the config with the value exactly
    as written; no other exception leaves it, and nothing but a plain path is ever joined
    to the config file's directory.

    Kills, in ``config/loader.py``: the test of the document answering that a list or a
    scalar is a mapping (``.get`` would raise), the ``isinstance`` test of the value
    answering True (a list or a mapping would be joined, and raise) and its emptiness
    test dropped (``""`` would name the config's own directory as the store), and the
    scheme test answering False (``https://…`` would be joined instead of refused).
    """
    plain = isinstance(value, str) and bool(value) and _SCHEME.match(value) is None
    with tempfile.TemporaryDirectory() as room:
        config = _written(Path(room), value, tenant, whole)
        try:
            loaded = load_config(config)
        except ConfigError as error:
            assert whole or not plain, f"a plain path was refused: {error.problems}"
            assert error.problems, "a refusal names its problems"
            return
        accepted = loaded.catalog

    assert not whole, f"{value!r} as the whole document was loaded"
    if plain:
        assert accepted == "file://" + os.path.normpath(Path(room) / _CONFIGS / str(value))
    else:
        assert accepted == value, "a value that is not a plain path was rewritten"
