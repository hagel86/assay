"""Collector config: loading, validation errors, config hash, secrets and source edits."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from assay.config import (
    CollectorConfig,
    ConfigError,
    RemovePolicy,
    SecretRef,
    add_source,
    config_hash,
    effective_source_config,
    load_config,
    parse_config,
    remove_source,
    resolve_secret,
    resolve_secrets,
)
from assay.config.schema import AuthConfig

SECRET = "fakesecret2fd41c9e7ba6"  # made up: no real credential has this shape
RUNNING = "1.0.0"  # the build the spec example's collector_version targets

SPEC_EXAMPLE = """\
# assay-collector.yaml — proposal. Names only: no credential value ever appears in this file.
schema_version: 1
collector_version: 1.0.0                      # minimum collector build this config requires
catalog: file:///var/lib/assay/catalog        # or postgres://… plus blob_store: s3://…
concurrency: {candidates_per_source: 8}
flake_runs: 3                                 # 3 as in SWE-rebench V2 [CN-08]
flake_policy: instance
review: {required: true, mode: human, reviewers: 1}    # mode: human | auto
retention: {rejected_candidates: 180d, clone_cache: 14d}

sources:
  # Repository 1: private GitHub repository, tracked in Jira Cloud.
  - id: payments-core
    provider: github                          # github.com; host: github.example.com for Enterprise
    repo: acme/payments-core
    visibility: private
    tenant: payments
    data_classification: internal              # never sent to a hosted agent
    default_branch: main
    merge_targets: [main]
    auth: {method: token, token_env: ASSAY_GH_PAYMENTS_TOKEN}
    paths:
      include: ["services/**", "pkg/**"]
      exclude: ["**/vendor/**"]
    test_paths: ["**/test_*.py", "tests/**", "**/*_test.go"]
    pull_links: ['\\b([A-Z][A-Z0-9]+-\\d+)\\b']
    issue_tracker:
      type: jira
      host: acme.atlassian.net                 # the site's bare name; the API root is https://host/rest/api/3
      auth: {method: basic, username_env: ASSAY_JIRA_USER, token_env: ASSAY_JIRA_PAYMENTS_TOKEN}
      project_keys: [PAY]
      link_patterns: ['\\b(PAY-\\d+)\\b']
      include_hints: false
    environment:
      dockerfile: env/payments-core.Dockerfile
      test_cmd: [python, -m, pytest, tests, --json-report]
      log_parser: pytest_json
      resources: {cpu: "4", memory: 16Gi}
      test_timeout: 15m
    cutoff_date: 2025-01-01
    watermark_overlap: 7d
    schedule: "17 2 * * *"                    # daily, processed by the run starting 02:17 UTC
    acl: {read: [payments, ai-enablement]}
    retention: {on_remove: keep}

  # Repository 2: public self-hosted GitLab repository with GitLab issues.
  - id: docs-site
    provider: gitlab
    host: https://gitlab.example.net
    repo: platform/docs-site
    visibility: public
    tenant: platform
    data_classification: public
    default_branch: main
    auth: {method: none}                      # public; a shared token may be named via token_env
    paths:
      include: ["**"]
      exclude: ["docs/generated/**"]
    test_paths: ["tests/**", "e2e/**"]
    pull_links:
      - '(?i)\\b(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)\\s+#(\\d+)\\b'
      - 'https://gitlab\\.example\\.net/platform/docs-site/-/issues/(\\d+)'
    issue_tracker:
      type: gitlab_issues
      host: https://gitlab.example.net
      auth: {method: none}
    environment:
      image: registry.example.net/assay/docs-site@sha256:<digest>
      test_cmd: [npm, test, --, --reporter=json]
      log_parser: mocha_json
      resources: {cpu: "2", memory: 4Gi}
    cutoff_date: 2025-06-01
    schedule: "17 2 * * 1"                    # weekly
    acl: {read: "*"}
    retention: {on_remove: retire}
"""


def entry(**overrides: Any) -> dict[str, Any]:
    """A private GitHub repository tracked in Jira: the MVP's source combination."""
    base: dict[str, Any] = {
        "id": "payments-core",
        "provider": "github",
        "repo": "acme/payments-core",
        "visibility": "private",
        "tenant": "payments",
        "default_branch": "main",
        "auth": {"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        "pull_links": [r"\b([A-Z][A-Z0-9]+-\d+)\b"],
        "issue_tracker": {
            "type": "jira",
            "host": "acme.atlassian.net",
            "auth": {
                "method": "basic",
                "username_env": "ASSAY_JIRA_USER",
                "token_env": "ASSAY_JIRA_TOKEN",
            },
            "project_keys": ["PAY"],
            "link_patterns": [r"\b(PAY-\d+)\b"],
        },
        "environment": {
            "dockerfile": "env/payments-core.Dockerfile",
            "test_cmd": ["python", "-m", "pytest", "tests"],
            "log_parser": "pytest_json",
        },
        "cutoff_date": date(2025, 1, 1),
    }
    for key, value in overrides.items():
        if value is None:
            del base[key]
        elif isinstance(value, Mapping) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


def public_entry() -> dict[str, Any]:
    return entry(
        id="docs-site",
        repo="platform/docs-site",
        visibility="public",
        tenant="platform",
        auth=None,
        issue_tracker={"type": "none", "auth": None, "project_keys": None, "link_patterns": None},
    )


def document() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "sources": [entry(), public_entry()],
    }


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "collector.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def load(tmp_path: Path, data: Mapping[str, Any]) -> Any:
    return load_config(write(tmp_path, yaml.safe_dump(dict(data), sort_keys=False)))


def problems_of(exc: pytest.ExceptionInfo[ConfigError]) -> list[str]:
    return list(exc.value.problems)


def set_path(data: dict[str, Any], path: tuple[Any, ...], value: Any) -> None:
    """Replace the value at ``path``, creating missing mapping keys along the way."""
    node: Any = data
    for step in path[:-1]:
        node = node.setdefault(step, {}) if isinstance(node, dict) else node[step]
    node[path[-1]] = value


def drop(data: dict[str, Any], path: tuple[Any, ...]) -> None:
    node: Any = data
    for step in path[:-1]:
        node = node[step]
    del node[path[-1]]


def reverse_order(value: Any) -> Any:
    """The same mapping with every key order reversed: semantically identical YAML."""
    if isinstance(value, dict):
        return {key: reverse_order(value[key]) for key in reversed(list(value))}
    if isinstance(value, list):
        return [reverse_order(item) for item in value]
    return value


class RecordingEnv(Mapping[str, str]):
    """A fake environment that records which variables were read."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values
        self.read: list[str] = []

    def __getitem__(self, key: str) -> str:
        self.read.append(key)
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


# --- loading and defaults -------------------------------------------------------


def test_spec_example_loads_both_sources(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, SPEC_EXAMPLE), running_version=RUNNING)

    assert [source.id for source in config.sources] == ["payments-core", "docs-site"]
    gh, gl = config.sources
    assert (gh.provider, gh.repo, gh.visibility, gh.tenant) == (
        "github",
        "acme/payments-core",
        "private",
        "payments",
    )
    assert (gh.issue_tracker.type, gh.issue_tracker.host) == (
        "jira",
        "acme.atlassian.net",
    )
    assert cast("AuthConfig", gh.auth).ref("token_env") is not None
    assert gh.environment.test_cmd == ("python", "-m", "pytest", "tests", "--json-report")
    assert (gl.provider, gl.host, gl.issue_tracker.type) == (
        "gitlab",
        "https://gitlab.example.net",
        "gitlab_issues",
    )
    assert gl.acl_read == ("*",)
    assert gl.retention.on_remove is RemovePolicy.RETIRE
    assert config.concurrency.candidates_per_source == 8
    assert config.flake_policy == "instance"


def test_how_many_test_containers_a_run_keeps_at_once_is_configured_and_shapes_no_record() -> None:
    # `concurrency.containers` is one run-wide budget of test containers. Left out, the
    # run decides from the machine and the config holds no number; a number is read as
    # written. Like the rest of `concurrency`, it says how fast a run works and takes no
    # part in the digest of a source's records.
    silent = parse_config(document())
    try:
        written = parse_config({**document(), "concurrency": {"containers": 3}})
    except ConfigError as error:
        pytest.fail(f"concurrency.containers is not read: {error.problems}")

    assert getattr(silent.concurrency, "containers", "unread") is None
    assert written.concurrency.containers == 3
    # One is the smallest a config may write: a validation then runs one container at a time.
    assert (
        parse_config({**document(), "concurrency": {"containers": 1}}).concurrency.containers == 1
    )
    assert config_hash(written) != config_hash(silent)
    assert config_hash(effective_source_config(written, "docs-site")) == config_hash(
        effective_source_config(silent, "docs-site")
    )
    with pytest.raises(ConfigError) as exc_info:
        parse_config({**document(), "concurrency": {"containers": 0}})
    assert problems_of(exc_info) == ["concurrency.containers: must be >= 1, got 0"]


def test_test_parallelism_is_refused_and_says_what_to_write_instead() -> None:
    # The key was read into each environment, and nothing ever used it.
    data = document()
    data["sources"][0]["environment"]["test_parallelism"] = 4

    with pytest.raises(ConfigError) as exc_info:
        parse_config(data)

    assert problems_of(exc_info) == [
        "sources[0].environment.test_parallelism: no longer a setting: nothing ever read it;"
        " how many test containers a run keeps at once is concurrency.containers"
    ]
    assert not hasattr(parse_config(document()).sources[0].environment, "test_parallelism")


def test_defaults_are_applied_when_optional_keys_are_omitted(tmp_path: Path) -> None:
    source = load(tmp_path, document()).sources[0]

    assert source.watermark_overlap == timedelta(days=7)
    assert source.merge_targets == ()
    assert source.environment.test_timeout == timedelta(minutes=15)


def test_document_defaults(tmp_path: Path) -> None:
    config = load(tmp_path, document())

    assert config.flake_runs == 3
    assert config.flake_policy == "instance"
    assert config.review.reviewers == 1
    assert config.review.required is True
    assert config.sources[1].retention.on_remove is RemovePolicy.KEEP
    assert config.retention.rejected_candidates == timedelta(days=180)
    assert config.retention.clone_cache == timedelta(days=14)


def test_allow_pull_statement_defaults_to_false_and_loads_when_set(tmp_path: Path) -> None:
    data = document()
    config = load(tmp_path, data)

    assert config.sources[0].issue_tracker.allow_pull_statement is False

    set_path(data, ("sources", 0, "issue_tracker", "allow_pull_statement"), True)
    assert load(tmp_path, data).sources[0].issue_tracker.allow_pull_statement is True


def test_allow_pull_statement_that_is_not_a_boolean_is_refused(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("sources", 0, "issue_tracker", "allow_pull_statement"), "yes")

    with pytest.raises(ConfigError) as raised:
        load(tmp_path, data)

    assert problems_of(raised) == [
        "sources[0].issue_tracker.allow_pull_statement: expected a boolean"
    ]


def test_snapshot_history_defaults_to_none_and_loads_when_set(tmp_path: Path) -> None:
    data = document()
    config = load(tmp_path, data)

    assert config.sources[0].snapshot.history == "none"

    set_path(data, ("sources", 0, "snapshot", "history"), "shallow")
    assert load(tmp_path, data).sources[0].snapshot.history == "shallow"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("15m", timedelta(minutes=15)),
        ("7d", timedelta(days=7)),
        ("180d", timedelta(days=180)),
        ("2h", timedelta(hours=2)),
        ("90s", timedelta(seconds=90)),
        ("1h30m", timedelta(minutes=90)),
    ],
)
def test_durations_parse_to_timedeltas(tmp_path: Path, text: str, expected: timedelta) -> None:
    data = document()
    set_path(data, ("sources", 0, "environment", "test_timeout"), text)

    assert load(tmp_path, data).sources[0].environment.test_timeout == expected


@pytest.mark.parametrize(
    "text", ["soon", "15", "m", "-3d", "0s", "99999999999w", "1000000000d", "hunter2"]
)
def test_unparseable_duration_is_an_error_naming_the_key(tmp_path: Path, text: str) -> None:
    data = document()
    set_path(data, ("sources", 0, "environment", "test_timeout"), text)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    # The value is never echoed: a duration field is as likely to hold a pasted secret as a typo.
    assert problems_of(exc) == [
        "sources[0].environment.test_timeout: invalid duration "
        "(expected a whole number of s, m, h, d or w, such as '15m' or '7d')"
    ]


def test_an_invalid_duration_never_echoes_a_pasted_value_of_any_shape(tmp_path: Path) -> None:
    pasted = "ghp_" + SECRET
    data = document()
    set_path(data, ("sources", 0, "environment", "test_timeout"), pasted)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].environment.test_timeout: invalid duration "
        "(expected a whole number of s, m, h, d or w, such as '15m' or '7d')"
    ]
    assert pasted not in str(exc.value)
    assert pasted not in repr(exc.value)


@pytest.mark.parametrize("digits", [4300, 5000])
def test_a_huge_digit_count_is_the_standard_invalid_duration(tmp_path: Path, digits: int) -> None:
    data = document()
    set_path(data, ("sources", 0, "watermark_overlap"), "9" * digits + "d")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    # CPython refuses to build ints past a digit limit; that refusal must not leak into the error.
    assert problems_of(exc) == [
        "sources[0].watermark_overlap: invalid duration "
        "(expected a whole number of s, m, h, d or w, such as '15m' or '7d')"
    ]
    assert "4300" not in str(exc.value)
    assert "set_int_max_str_digits" not in str(exc.value)


def test_empty_file_and_non_mapping_root_are_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as empty:
        load_config(write(tmp_path, "# nothing here\n"))
    with pytest.raises(ConfigError) as listing:
        load_config(write(tmp_path, "- a\n- b\n"))
    with pytest.raises(ConfigError) as syntax:
        load_config(write(tmp_path, "sources: [\n"))
    with pytest.raises(ConfigError) as absent:
        load_config(tmp_path / "missing.yaml")

    assert problems_of(empty) == ["collector.yaml: expected a mapping at the root"]
    assert problems_of(listing) == ["collector.yaml: expected a mapping at the root"]
    assert problems_of(absent) == ["missing.yaml: file not found"]
    assert re.fullmatch(r"collector\.yaml:2: invalid YAML \(.*\)", problems_of(syntax)[0])


def test_a_file_yaml_cannot_read_is_a_config_error(tmp_path: Path) -> None:
    latin1 = "schema_version: 1\ncatalog: file:///var/lib/assay/caf\xe9\n".encode("latin-1")
    cases = [
        (
            b"schema_version: 1\nx: \x07\n",
            "collector.yaml: invalid YAML (special characters are not allowed)",
        ),
        (latin1, "collector.yaml: cannot be read (not UTF-8 text)"),
        (None, "collector.yaml: cannot be read (Is a directory)"),  # None: a directory of that name
    ]
    for index, (content, problem) in enumerate(cases):
        path = tmp_path / str(index) / "collector.yaml"
        path.parent.mkdir()
        if content is None:
            path.mkdir()
        else:
            path.write_bytes(content)

        with pytest.raises(ConfigError) as exc:
            load_config(path)

        assert problems_of(exc) == [problem]


def test_a_deeply_nested_document_is_a_config_error(tmp_path: Path) -> None:
    # Deep enough to overflow the parser's call stack (observed around 500 levels).
    lines = ["x: 1"]
    for _ in range(800):
        lines = ["a:"] + ["  " + line for line in lines]
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, "\n".join(lines) + "\n"))
    assert problems_of(exc) == ["collector.yaml: invalid YAML (the document is nested too deeply)"]


def test_an_integer_with_thousands_of_digits_in_a_file_is_a_config_error(tmp_path: Path) -> None:
    text = "schema_version: " + "1" + "0" * 5000 + "\n"
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, text))
    assert problems_of(exc) == ["collector.yaml: invalid YAML (an integer has too many digits)"]


def test_an_integer_with_thousands_of_digits_is_a_config_error() -> None:
    data = document()
    data["schema_version"] = 10**5000
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert problems_of(exc) == [
        "schema_version: unsupported value (an integer with too many digits) "
        "(this collector reads schema version 1)"
    ]

    data = document()
    data["flake_runs"] = -(10**5000)
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert problems_of(exc) == ["flake_runs: must be >= 1, got (an integer with too many digits)"]


def test_a_path_containing_a_nul_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "collector.yaml\0x")
    assert problems_of(exc) == ["collector.yaml\0x: cannot be read (embedded null byte)"]


# --- validation -----------------------------------------------------------------


def test_every_missing_required_key_is_reported_with_its_path(tmp_path: Path) -> None:
    data = document()
    drop(data, ("sources", 1, "environment", "test_cmd"))
    drop(data, ("sources", 1, "default_branch"))
    drop(data, ("sources", 0, "repo"))
    drop(data, ("sources", 0, "issue_tracker"))
    drop(data, ("sources", 0, "auth", "method"))
    drop(data, ("catalog",))

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "catalog: required",
        "sources[0].repo: required",
        "sources[0].auth.method: required",
        "sources[0].issue_tracker: required",
        "sources[1].default_branch: required",
        "sources[1].environment.test_cmd: required",
    ]
    assert str(exc.value) == (
        "invalid config:\n"
        "  - catalog: required\n"
        "  - sources[0].repo: required\n"
        "  - sources[0].auth.method: required\n"
        "  - sources[0].issue_tracker: required\n"
        "  - sources[1].default_branch: required\n"
        "  - sources[1].environment.test_cmd: required"
    )


def test_a_broken_value_does_not_hide_errors_in_its_siblings(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("sources", 0, "issue_tracker", "type"), "jiraa")
    set_path(data, ("sources", 0, "environment", "test_cmd"), "pytest")
    set_path(data, ("flake_runs",), 0)
    set_path(data, ("typo",), True)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert sorted(problems_of(exc)) == [
        "flake_runs: must be >= 1, got 0",
        "sources[0].environment.test_cmd: expected a list of strings",
        "sources[0].issue_tracker.type: unknown value 'jiraa' "
        "(expected one of jira, github_issues, gitlab_issues, linear, none)",
        "typo: unknown key",
    ]


Case = tuple[str, Callable[[dict[str, Any]], object], str]


def _auth_none(data: dict[str, Any]) -> None:
    set_path(data, ("sources", 0, "auth"), {"method": "none"})


VALIDATION_CASES: list[Case] = [
    (
        "schema_version true",
        lambda d: set_path(d, ("schema_version",), True),
        "schema_version: unsupported value True (this collector reads schema version 1)",
    ),
    (
        "schema_version 1.0",
        lambda d: set_path(d, ("schema_version",), 1.0),
        "schema_version: unsupported value 1.0 (this collector reads schema version 1)",
    ),
    (
        "unknown provider",
        lambda d: set_path(d, ("sources", 0, "provider"), "githubh"),
        "sources[0].provider: unknown value 'githubh' "
        "(expected one of github, gitlab, bitbucket_cloud, bitbucket_dc, git_http)",
    ),
    (
        "unknown tracker",
        lambda d: set_path(d, ("sources", 1, "issue_tracker", "type"), "jiraa"),
        "sources[1].issue_tracker.type: unknown value 'jiraa' "
        "(expected one of jira, github_issues, gitlab_issues, linear, none)",
    ),
    (
        "unknown visibility",
        lambda d: set_path(d, ("sources", 0, "visibility"), "secret"),
        "sources[0].visibility: unknown value 'secret' (expected one of private, public, held_out)",
    ),
    (
        "auth none on private",
        _auth_none,
        "sources[0].auth.method: method 'none' is not allowed for a private repository",
    ),
    (
        "auth null on private",
        lambda d: set_path(d, ("sources", 0, "auth"), None),
        "sources[0].auth: required for a private repository",
    ),
    (
        "auth missing on private",
        lambda d: drop(d, ("sources", 0, "auth")),
        "sources[0].auth: required for a private repository",
    ),
    (
        "auth missing on held_out",
        lambda d: (
            set_path(d, ("sources", 0, "visibility"), "held_out"),  # type: ignore[func-returns-value]
            drop(d, ("sources", 0, "auth")),  # type: ignore[func-returns-value]
        ),
        "sources[0].auth: required for a held_out repository",
    ),
    (
        "auth null on held_out",
        lambda d: (
            set_path(d, ("sources", 0, "visibility"), "held_out"),  # type: ignore[func-returns-value]
            set_path(d, ("sources", 0, "auth"), None),  # type: ignore[func-returns-value]
        ),
        "sources[0].auth: required for a held_out repository",
    ),
    (
        "environment neither",
        lambda d: set_path(d, ("sources", 0, "environment", "dockerfile"), None),
        "sources[0].environment: exactly one of dockerfile, image is required",
    ),
    (
        "environment both",
        lambda d: set_path(d, ("sources", 0, "environment", "image"), "python:3"),
        "sources[0].environment: exactly one of dockerfile, image is required",
    ),
    (
        "bad pull_links regex",
        lambda d: set_path(d, ("sources", 0, "pull_links"), [r"\b(PAY-\d+"]),
        "sources[0].pull_links[0]: invalid regular expression",
    ),
    (
        "bad link_patterns regex",
        lambda d: set_path(d, ("sources", 0, "issue_tracker", "link_patterns", 0), "("),
        "sources[0].issue_tracker.link_patterns[0]: invalid regular expression",
    ),
    (
        "collector_version above build",
        lambda d: set_path(d, ("collector_version",), "99.0.0"),
        "collector_version: this config requires collector 99.0.0, "
        "which is newer than the running build",
    ),
    ("unknown top-level key", lambda d: d.update(flake_run=3), "flake_run: unknown key"),
    (
        "unknown source key",
        lambda d: d["sources"][0].update(licence="MIT"),
        "sources[0].licence: unknown key",
    ),
    (
        "unknown environment key",
        lambda d: d["sources"][0]["environment"].update(image_name="x"),
        "sources[0].environment.image_name: unknown key",
    ),
    (
        "unsupported schema version",
        lambda d: set_path(d, ("schema_version",), 2),
        "schema_version: unsupported value 2 (this collector reads schema version 1)",
    ),
    (
        "postgres catalog",
        lambda d: set_path(d, ("catalog",), "postgres://db/assay"),
        "catalog: 'postgres' catalogs are not supported in the MVP (expected a file:// URI)",
    ),
    (
        "relative catalog",
        lambda d: set_path(d, ("catalog",), "file://catalog"),
        "catalog: expected a file:// URI with an absolute path",
    ),
    (
        "catalog naming a host",
        lambda d: set_path(d, ("catalog",), "file://evilhost/x"),
        "catalog: a file:// URI must not name a host (write file:///path)",
    ),
    (
        "catalog naming localhost",
        lambda d: set_path(d, ("catalog",), "file://localhost/var/lib/assay"),
        "catalog: a file:// URI must not name a host (write file:///path)",
    ),
    (
        "cutoff_date with a time of day",
        lambda d: set_path(d, ("sources", 0, "cutoff_date"), datetime(2025, 1, 1, 10, 30)),
        "sources[0].cutoff_date: expected an ISO date such as 2025-01-01",
    ),
    (
        "cutoff_date at midnight with an offset",
        lambda d: set_path(d, ("sources", 0, "cutoff_date"), datetime(2025, 1, 1, tzinfo=UTC)),
        "sources[0].cutoff_date: expected an ISO date such as 2025-01-01",
    ),
    (
        "duplicate source id",
        lambda d: set_path(d, ("sources", 1, "id"), "payments-core"),
        "sources[1].id: duplicate source id 'payments-core' (already defined at sources[0])",
    ),
    (
        "token with two references",
        lambda d: set_path(
            d, ("sources", 0, "auth"), {"method": "token", "token_env": "A", "token_secret": "B"}
        ),
        "sources[0].auth.token_secret: method 'token' takes exactly one of token_env, "
        "token_file, token_secret",
    ),
    (
        "token with no reference",
        lambda d: set_path(d, ("sources", 0, "auth"), {"method": "token"}),
        "sources[0].auth: method 'token' takes exactly one of token_env, token_file, token_secret",
    ),
    (
        "basic without username",
        lambda d: set_path(d, ("sources", 0, "auth"), {"method": "basic", "token_env": "A"}),
        "sources[0].auth: method 'basic' requires username_env and token_env",
    ),
    (
        "reference outside the method",
        lambda d: set_path(
            d,
            ("sources", 0, "auth"),
            {"method": "basic", "username_env": "A", "token_env": "B", "app_id_env": "C"},
        ),
        "sources[0].auth.app_id_env: not a reference field of method 'basic'",
    ),
    (
        "github app auth",
        lambda d: set_path(
            d,
            ("sources", 0, "auth"),
            {"method": "app", "app_id_env": "A", "installation_id": 1, "private_key_secret": "B"},
        ),
        "sources[0].auth.method: method 'app' is not supported in the MVP",
    ),
    (
        "file secret",
        lambda d: set_path(
            d, ("sources", 0, "auth"), {"method": "token", "token_file": "/run/secrets/token"}
        ),
        "sources[0].auth.token_file: secret kind 'file' is not supported in the MVP "
        "(reference an environment variable with token_env)",
    ),
    (
        "vault secret",
        lambda d: set_path(
            d, ("sources", 0, "auth"), {"method": "token", "token_secret": "vault:secret/data/gh"}
        ),
        "sources[0].auth.token_secret: secret kind 'vault' is not supported in the MVP "
        "(reference an environment variable with token_env)",
    ),
    (
        "use_source_auth on the host",
        lambda d: set_path(d, ("sources", 0, "auth"), {"use_source_auth": True}),
        "sources[0].auth.use_source_auth: only issue_tracker.auth may reuse the host credential",
    ),
    (
        "tracker auth mixed with use_source_auth",
        lambda d: set_path(
            d, ("sources", 0, "issue_tracker", "auth"), {"use_source_auth": True, "method": "none"}
        ),
        "sources[0].issue_tracker.auth: use_source_auth cannot be combined with method",
    ),
    (
        "use_source_auth without host credential",
        lambda d: set_path(d, ("sources", 1, "issue_tracker", "auth"), {"use_source_auth": True}),
        "sources[1].issue_tracker.auth.use_source_auth: "
        "the host source names no credential to reuse",
    ),
    (
        "bad cron",
        lambda d: set_path(d, ("sources", 0, "schedule"), "daily"),
        "sources[0].schedule: expected a cron expression with 5 fields",
    ),
    (
        "empty test command",
        lambda d: set_path(d, ("sources", 0, "environment", "test_cmd"), []),
        "sources[0].environment.test_cmd: must contain at least one argument",
    ),
    (
        "flake_runs zero",
        lambda d: set_path(d, ("flake_runs",), 0),
        "flake_runs: must be >= 1, got 0",
    ),
    (
        "flake_policy",
        lambda d: set_path(d, ("flake_policy",), "rerun"),
        "flake_policy: unknown value 'rerun' (expected one of instance, test)",
    ),
    (
        "review mode",
        lambda d: set_path(d, ("review", "mode"), "llm"),
        "review.mode: unknown value 'llm' (expected one of human, auto)",
    ),
    (
        "reviewers zero",
        lambda d: set_path(d, ("review", "reviewers"), 0),
        "review.reviewers: must be >= 1, got 0",
    ),
    (
        "on_remove policy",
        lambda d: set_path(d, ("sources", 0, "retention", "on_remove"), "delete"),
        "sources[0].retention.on_remove: unknown value 'delete' "
        "(expected one of keep, retire, purge)",
    ),
    (
        "snapshot history",
        lambda d: set_path(d, ("sources", 0, "snapshot", "history"), "full"),
        "sources[0].snapshot.history: unknown value 'full' (expected one of none, shallow)",
    ),
    (
        "snapshot not a mapping",
        lambda d: set_path(d, ("sources", 0, "snapshot"), "shallow"),
        "sources[0].snapshot: expected a mapping",
    ),
    (
        "snapshot history not a string",
        lambda d: set_path(d, ("sources", 0, "snapshot", "history"), True),
        "sources[0].snapshot.history: expected a string",
    ),
    (
        "snapshot unknown key",
        lambda d: set_path(d, ("sources", 0, "snapshot", "depth"), 2),
        "sources[0].snapshot.depth: unknown key",
    ),
    (
        "collector_version not a version",
        lambda d: set_path(d, ("collector_version",), "latest"),
        "collector_version: expected a version such as 1.0.0",
    ),
    (
        "catalog URI that does not parse",
        lambda d: set_path(d, ("catalog",), "file://[abc/x"),
        "catalog: expected a file:// URI with an absolute path",
    ),
]


@pytest.mark.parametrize(
    ("name", "mutate", "problem"),
    VALIDATION_CASES,
    ids=[case[0] for case in VALIDATION_CASES],
)
def test_validation_errors_name_the_offending_path(
    tmp_path: Path, name: str, mutate: Callable[[dict[str, Any]], None], problem: str
) -> None:
    data = document()
    mutate(data)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [problem]


def test_collector_version_at_or_below_the_running_build_loads(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("collector_version",), "1.2.0")

    config = load_config(
        write(tmp_path, yaml.safe_dump(data, sort_keys=False)), running_version="1.2.0"
    )

    assert config.collector_version == "1.2.0"
    with pytest.raises(ConfigError):
        load_config(tmp_path / "collector.yaml", running_version="1.1.9")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["sources"][0].update(
            auth={"method": "token", "token_env": "ASSAY_GH_TOKEN", "token": SECRET}
        ),
        lambda d: d["sources"][0].update(auth={"method": "token", "token_env": "ghp_" + SECRET}),
        lambda d: d["sources"][0].update(
            auth={"method": "basic", "username_env": "u", "token_env": "sk-" + SECRET}
        ),
        lambda d: d["sources"][0]["issue_tracker"].update(
            auth={"method": "token", "token": SECRET}
        ),
    ],
    ids=["inline token key", "token in an env name", "api key as env name", "inline tracker token"],
)
def test_inline_credentials_are_rejected_and_never_echoed(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None]
) -> None:
    data = document()
    mutate(data)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert len(problems_of(exc)) == 1
    assert problems_of(exc)[0].startswith("sources[0].")
    assert SECRET not in str(exc.value)
    assert SECRET not in repr(exc.value)


def test_reference_names_must_be_environment_variable_names(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("sources", 0, "auth", "token_env"), "https://user:pw@host/token")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].auth.token_env: expected an environment variable name "
        "(names only: credential values never belong in config)"
    ]


def test_tracker_may_reuse_the_host_credential(tmp_path: Path) -> None:
    # The reuse is the github_issues tracker's (E1): a jira tracker cannot reuse the
    # host credential at all (E11) - the host's bearer token must not leave its host.
    data = document()
    set_path(
        data,
        ("sources", 0, "issue_tracker"),
        {"type": "github_issues", "host": None, "auth": {"use_source_auth": True}},
    )

    source = load(tmp_path, data).sources[0]

    assert source.issue_tracker.auth.use_source_auth is True
    assert source.issue_tracker.auth.method is None


def test_bad_values_are_described_by_type_not_by_content(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("sources", 0, "repo"), [SECRET])
    set_path(data, ("sources", 0, "cutoff_date"), SECRET)
    set_path(data, ("sources", 0, "tenant"), {"name": SECRET})
    set_path(data, ("sources", 0, "acl", "read"), 5)

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[0].repo: expected a string",
        "sources[0].cutoff_date: expected an ISO date such as 2025-01-01",
        "sources[0].tenant: expected a string",
        'sources[0].acl.read: expected "*" or a list of tenant names',
    ]


# --- config hash ----------------------------------------------------------------


def test_config_hash_is_a_sha256_of_canonical_json(tmp_path: Path) -> None:
    data = document()

    digest = config_hash(load(tmp_path, data))

    assert digest.startswith("sha256:")
    assert len(digest) == len("sha256:") + 64
    int(digest[len("sha256:") :], 16)


# Golden digests: they pin the algorithm, the "sha256:" prefix, the canonical form (sorted keys,
# compact separators, ASCII escapes) and every field that takes part. A hash recorded in a
# catalog stops matching if any of these moves, so changing one of them is a deliberate act:
# update these values in the same commit and say why.
# Moved for E1: issue_tracker gained allow_pull_statement (default false), which takes part.
# Moved for E6: each source gained snapshot.history (default none), which takes part.
# Moved: each source's environment gained report_path (default none), which takes part.
# Moved: each source gained build_failure_as_fail (default false), which takes part.
# Moved: each source gained language, statement_rewriter and leak_reject_threshold, empty by
# default, which take part.
# Moved: retention gained rejection_log_bytes (default 64 MiB), which takes part.
# Moved: review gained min_brief_chars (default 40), which takes part.
# Moved: each source's environment lost test_parallelism, which took part and which nothing
# ever read; how many test containers a run keeps at once is concurrency.containers, which
# takes part in no source's digest.
# Moved: each source's environment gained cache_volumes, empty by default, which takes part.
# Moved: concurrency lost sources, which took part in the document's digest and which nothing
# ever read; no part of concurrency takes part in a source's digest.
# Moved: the jira tracker's host is the site's bare name (E11), where the example wrote
# a scheme before it; every digest a jira host takes part in moved with the spelling.
GOLDEN_DOCUMENT_HASH = "sha256:82bf8a4f039acfaea55badd812ebcdff4b4fb38576e9ac7d7f2e3ebb0c55e52d"
GOLDEN_NON_ASCII_HASH = "sha256:c4e7183379086be3aef1d4fb12ac3dce357c0fd1e6309f254585835efe3cd543"
GOLDEN_DOCS_SITE_HASH = "sha256:31fb4be2c80969a073cbae4e0be49a6c4038dd2fe9668182742f81c0230b1135"


def test_config_hash_of_the_reference_document_is_a_known_value() -> None:
    assert config_hash(parse_config(document())) == GOLDEN_DOCUMENT_HASH


def test_config_hash_escapes_non_ascii_text_in_the_canonical_form() -> None:
    data = document()
    data["sources"][0]["tenant"] = "pa\u00ffments \u2603"

    assert config_hash(parse_config(data)) == GOLDEN_NON_ASCII_HASH


def test_the_hash_of_one_source_is_a_known_value() -> None:
    config = parse_config(document())

    assert config_hash(effective_source_config(config, "docs-site")) == GOLDEN_DOCS_SITE_HASH


def test_hash_is_stable_across_key_order_whitespace_and_comments(tmp_path: Path) -> None:
    first = yaml.safe_dump(document(), sort_keys=True)
    second = "# a hand-edited file\n\n" + yaml.safe_dump(
        reverse_order(document()), sort_keys=False, width=20
    ).replace("tenant: payments", "tenant: payments   # owning team")
    assert second != first

    assert config_hash(load_config(write(tmp_path, first))) == config_hash(
        load_config(write(tmp_path, second))
    )


def test_hash_ignores_an_explicit_default(tmp_path: Path) -> None:
    explicit = document()
    explicit["sources"][0]["retention"] = {"on_remove": "keep"}
    explicit["sources"][0]["watermark_overlap"] = "7d"
    explicit["sources"][0]["environment"]["test_timeout"] = "15m"
    explicit["review"] = {"reviewers": 1}

    assert config_hash(load(tmp_path, explicit)) == config_hash(load(tmp_path, document()))


Change = tuple[tuple[Any, ...], Any]


HASH_CHANGES: list[Change] = [
    (("catalog",), "file:///elsewhere/catalog"),
    (("collector_version",), "0.0.9"),
    (("flake_runs",), 5),
    (("flake_policy",), "test"),
    (("review", "required"), False),
    (("sources", 0, "default_branch"), "develop"),
    (("sources", 0, "auth", "token_env"), "ASSAY_GH_OTHER_TOKEN"),
    (("sources", 1, "schedule"), "0 3 * * *"),
    (("sources", 0, "pull_links", 0), r"\bPAY-(\d+)\b"),
    (("sources", 0, "environment", "test_cmd", 2), "unittest"),
    (("sources", 0, "environment", "test_timeout"), "30m"),
    (("sources", 0, "cutoff_date"), date(2025, 2, 1)),
    (("sources", 0, "retention", "on_remove"), "retire"),
    (("sources", 0, "snapshot", "history"), "shallow"),
    (("sources", 0, "acl", "read"), ["payments", "ai-enablement"]),
]


@pytest.mark.parametrize(
    ("path", "value"),
    HASH_CHANGES,
    ids=[".".join(map(str, path)) for path, _ in HASH_CHANGES],
)
def test_hash_changes_when_a_setting_changes(
    tmp_path: Path, path: tuple[Any, ...], value: Any
) -> None:
    data = document()
    set_path(data, path, value)
    before = config_hash(load(tmp_path, document()))

    assert config_hash(load(tmp_path, data)) != before


def test_hash_covers_every_source(tmp_path: Path) -> None:
    data = document()
    data["sources"].append(public_entry() | {"id": "third"})

    assert config_hash(load(tmp_path, data)) != config_hash(load(tmp_path, document()))


def test_effective_source_config_merges_inherited_defaults(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("flake_runs",), 7)
    config = load(tmp_path, data)

    effective = effective_source_config(config, "docs-site")

    assert effective.source is config.sources[1]
    assert (effective.flake_runs, effective.flake_policy) == (7, "instance")
    assert effective.review is config.review
    assert effective.max_pulls_per_run == 500
    with pytest.raises(ConfigError) as exc:
        effective_source_config(config, "nobody")
    assert problems_of(exc) == ["sources: no source with id 'nobody'"]


def test_source_hash_ignores_unrelated_sources_and_the_catalog(tmp_path: Path) -> None:
    data = document()
    config = load(tmp_path, data)
    before = config_hash(effective_source_config(config, "docs-site"))

    edited = document()
    edited["sources"][0]["default_branch"] = "develop"
    edited["catalog"] = "file:///somewhere/else"
    assert config_hash(effective_source_config(load(tmp_path, edited), "docs-site")) == before

    own = document()
    own["sources"][1]["environment"]["test_timeout"] = "20m"
    assert config_hash(effective_source_config(load(tmp_path, own), "docs-site")) != before

    inherited = document()
    inherited["flake_runs"] = 4
    assert config_hash(effective_source_config(load(tmp_path, inherited), "docs-site")) != before


def test_source_hash_does_not_depend_on_where_the_source_sits(tmp_path: Path) -> None:
    def hashes(config: CollectorConfig) -> dict[str, str]:
        return {s.id: config_hash(effective_source_config(config, s.id)) for s in config.sources}

    data = document()
    data["sources"].insert(0, entry(id="ledger", repo="acme/ledger"))
    before = hashes(load(tmp_path, data))

    reordered = document()
    reordered["sources"] = [data["sources"][0], *reversed(document()["sources"])]
    assert hashes(load(tmp_path, reordered)) == before

    without_first = document()  # ledger gone: payments-core and docs-site move up one place
    del before["ledger"]
    assert hashes(load(tmp_path, without_first)) == before


def test_secret_values_do_not_affect_the_hash(tmp_path: Path) -> None:
    config = load(tmp_path, document())

    resolve_secrets(
        config, {"ASSAY_GH_TOKEN": SECRET, "ASSAY_JIRA_USER": "u", "ASSAY_JIRA_TOKEN": "t"}
    )

    assert config_hash(config) == config_hash(load(tmp_path, document()))


# --- review mode and one repository, one host (loader rules, C13) -----------------


def all_public_document() -> dict[str, Any]:
    """A document whose every source is public: the only company auto-admit may run on."""
    return {
        "schema_version": 1,
        "collector_version": "0.1.0",
        "catalog": "file:///var/lib/assay/catalog",
        "sources": [
            public_entry(),
            public_entry() | {"id": "other", "repo": "platform/other"},
        ],
    }


def test_auto_mode_with_a_private_source_is_refused(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("review", "mode"), "auto")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert [p for p in problems_of(exc) if p.startswith("review.mode:")] != []


def test_auto_mode_with_a_held_out_source_is_refused(tmp_path: Path) -> None:
    data = all_public_document()
    set_path(data, ("sources", 1, "visibility"), "held_out")
    set_path(data, ("review", "mode"), "auto")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("review.mode:")]
    assert problems != []
    assert "other" in problems[0] and "held_out" in problems[0]


def test_auto_mode_with_required_true_is_refused_even_when_every_source_is_public(
    tmp_path: Path,
) -> None:
    data = all_public_document()
    set_path(data, ("review", "required"), True)
    set_path(data, ("review", "mode"), "auto")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert [p for p in problems_of(exc) if p.startswith("review.required:")] != []


def test_auto_mode_with_the_default_required_is_refused(tmp_path: Path) -> None:
    data = all_public_document()
    set_path(data, ("review", "mode"), "auto")  # required stays at its default, true

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert [p for p in problems_of(exc) if p.startswith("review.required:")] != []


def test_auto_mode_reports_required_and_the_private_sources_together(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("review", "required"), True)
    set_path(data, ("review", "mode"), "auto")

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = problems_of(exc)
    assert [p for p in problems if p.startswith("review.required:")] != []
    mode_problems = [p for p in problems if p.startswith("review.mode:")]
    assert mode_problems != []
    assert "payments-core" in mode_problems[0]


def test_two_sources_on_one_repository_from_two_hosts_are_refused(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "ghe", "host": "github.example.com"}

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("sources[1].repo:")]
    assert problems == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from github.com"
        " by source 'docs-site'; one repository must not be collected from two hosts"
    ]


def test_an_omitted_first_host_is_named_by_its_default_host_words(tmp_path: Path) -> None:
    # A provider with no default host, omitted first: the error names the omission in
    # words, not an empty string, when a second source spells a host for the same
    # repository.
    data = all_public_document()
    data["sources"][0] = public_entry() | {"id": "docs-site", "provider": "git_http"}
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "provider": "git_http",
        "host": "git.example.com",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("sources[1].repo:")]
    assert problems == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from"
        " its provider's default host by source 'docs-site'; one repository must not"
        " be collected from two hosts"
    ]


def test_one_repository_under_two_providers_loads(tmp_path: Path) -> None:
    # The same-repository rule is per provider: github and git_http are different
    # collections, not two hosts of one collection.
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "other", "provider": "git_http"}

    config = load(tmp_path, data)

    assert [source.id for source in config.sources] == ["docs-site", "other"]


# --- api_base_url (E3): the API root a github source talks to ---------------------


def test_an_api_base_url_that_is_not_a_string_is_refused(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "ghe", "repo": "platform/ghe", "api_base_url": 7}

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == ["sources[1].api_base_url: expected a string"]


_BAD_API_BASES = [
    "http://ghe.example.com/api/v3",
    "ghe.example.com/api/v3",
    "https://token@ghe.example.com/api/v3",
    "https://ghe.example.com/api/v3?x=1",
    "https://ghe.example.com/api/v3#fragment",
    "https://ghe.example.com/api/v3/",
    "https:///api/v3",
]


@pytest.mark.parametrize("value", _BAD_API_BASES)
def test_an_api_base_url_that_is_not_a_bare_https_root_is_refused(
    tmp_path: Path, value: str
) -> None:
    # The message is one fixed line: it quotes nothing from the value.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "api_base_url": value,
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL with a host, and no userinfo,"
        " query, fragment or trailing slash"
    ]


# --- api_base_url's host: the source's own (E3) -----------------------------------


def test_an_api_base_url_on_another_host_than_the_source_is_refused(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "ghe.corp.example",
        "api_base_url": "https://collector.other.example/api",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL on ghe.corp.example (the source's host)"
    ]


def test_an_api_base_url_on_another_host_than_the_default_is_refused(tmp_path: Path) -> None:
    # No host: the source collects from github.com, so its API base must be served
    # by github.com too — a base on ghe.example.com is not.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "api_base_url": "https://ghe.example.com/api/v3",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL on github.com (the source's host)"
    ]


def test_an_api_base_url_on_a_port_the_host_does_not_name_is_refused(tmp_path: Path) -> None:
    # The port compares as written: a base on :8443 is another endpoint than the
    # host's own, not a spelling of it.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "ghe.example.com",
        "api_base_url": "https://ghe.example.com:8443/api/v3",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL on ghe.example.com (the source's host)"
    ]


def test_an_api_base_url_on_the_host_loads_whatever_the_case(tmp_path: Path) -> None:
    # Case is not a difference: either spelling of one host binds.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "GHE.Example.COM",
        "api_base_url": "https://ghe.EXAMPLE.com/api/v3",
    }

    config = load(tmp_path, data)

    assert config.sources[1].api_base_url == "https://ghe.EXAMPLE.com/api/v3"


def test_an_api_base_url_on_the_default_host_loads(tmp_path: Path) -> None:
    # No host: the source collects from github.com, and a base served by github.com
    # is bound to it.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "api_base_url": "https://github.com/api/v3",
    }

    config = load(tmp_path, data)

    assert config.sources[1].api_base_url == "https://github.com/api/v3"


def test_an_api_base_url_on_the_port_the_host_names_loads(tmp_path: Path) -> None:
    # A host and its base may both name the port, as long as they name the same one.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "ghe.example.com:8443",
        "api_base_url": "https://ghe.example.com:8443/api/v3",
    }

    config = load(tmp_path, data)

    assert config.sources[1].api_base_url == "https://ghe.example.com:8443/api/v3"


def test_the_official_api_root_loads_for_a_github_com_source(tmp_path: Path) -> None:
    # github.com's records are served by api.github.com, not by https://github.com:
    # exactly that official root — https, api.github.com, no port — binds to a source
    # whose host is github.com or omitted.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "api_base_url": "https://api.github.com",
    }

    try:
        config = load(tmp_path, data)
    except ConfigError as error:
        pytest.fail(f"the official API root must load for a github.com source: {error.problems}")

    assert config.sources[1].api_base_url == "https://api.github.com"


def test_the_official_api_root_loads_when_the_host_names_github_com(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "github.com",
        "api_base_url": "https://api.github.com/v3",
    }

    try:
        config = load(tmp_path, data)
    except ConfigError as error:
        pytest.fail(f"the official API root must load for a github.com source: {error.problems}")

    assert config.sources[1].api_base_url == "https://api.github.com/v3"


@pytest.mark.parametrize(
    "base",
    [
        "https://api.github.com:443/v3",
        "https://api.github.com.evil.example/v3",
        "https://metadata.github.com/v3",
    ],
    ids=["a port", "a look-alike host", "another host"],
)
def test_an_api_base_url_that_is_not_exactly_the_official_root_is_refused(
    tmp_path: Path, base: str
) -> None:
    # Only the official root itself is exempt from the host bind: a port, a scheme or
    # a longer host that merely contains api.github.com is refused like any other base.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "api_base_url": base,
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL on github.com (the source's host)"
    ]


def test_the_official_api_root_is_refused_for_an_enterprise_host(tmp_path: Path) -> None:
    # The exemption runs one way only: api.github.com answers for github.com's
    # records, so a ghe.example.com source must not bind to it.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "ghe.example.com",
        "api_base_url": "https://api.github.com/v3",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].api_base_url: expected an https:// URL on ghe.example.com (the source's host)"
    ]


def test_two_sources_on_one_repository_with_different_api_bases_are_refused(
    tmp_path: Path,
) -> None:
    # The first source omits the API base, the second names one: two API roots for one
    # repository would give it two identities and two watermarks, like two hosts.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/docs-site",
        "api_base_url": "https://ghe.example.com/api/v3",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("sources[1].repo:")]
    assert problems == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from"
        " github.com with its provider's default API base by source 'docs-site';"
        " one repository must not be collected from two API bases"
    ]


def test_two_sources_on_one_repository_with_the_api_bases_the_other_way_round_are_refused(
    tmp_path: Path,
) -> None:
    data = all_public_document()
    data["sources"][0] = public_entry() | {"api_base_url": "https://ghe.example.com/api/v3"}
    data["sources"][1] = public_entry() | {"id": "ghe", "repo": "platform/docs-site"}

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("sources[1].repo:")]
    assert problems == [
        "sources[1].repo: repository 'platform/docs-site' is already collected from"
        " github.com with the API base 'https://ghe.example.com/api/v3' by source"
        " 'docs-site'; one repository must not be collected from two API bases"
    ]


# --- the tracker's credential host binding (E1) -----------------------------------


def test_use_source_auth_on_a_tracker_on_another_host_is_refused(tmp_path: Path) -> None:
    # Gauntlet probe A: `use_source_auth` hands the host's bearer token to the
    # tracker's client, so a tracker on another host would carry it to a machine the
    # source's host rule never named. The load refuses it.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "tracked",
        "repo": "platform/tracked",
        "auth": {"method": "token", "token_env": "ASSAY_GH_TOKEN"},
        "issue_tracker": {
            "type": "github_issues",
            "host": "tracker.other.example",
            "auth": {"use_source_auth": True},
        },
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    assert problems_of(exc) == [
        "sources[1].issue_tracker.auth.use_source_auth: the tracker's host"
        " 'tracker.other.example' is not the source's (github.com);"
        " the source's credential must not leave its host"
    ]


def test_the_api_base_url_is_a_value_of_the_source_in_the_config_hash(tmp_path: Path) -> None:
    # both documents name the same host, so the hash difference is api_base_url's alone
    entry = {"id": "ghe", "repo": "platform/ghe", "host": "ghe.example.com"}
    base = all_public_document()
    base["sources"][1] = public_entry() | entry
    named = all_public_document()
    named["sources"][1] = (
        public_entry()
        | entry
        # the base names the source's own host: the loader binds them
        | {"api_base_url": "https://ghe.example.com/api/v3"}
    )
    assert base["sources"][1] != named["sources"][1]

    hash_of_base = config_hash(load(tmp_path, base))
    (tmp_path / "second").mkdir()
    hash_of_named = config_hash(load(tmp_path / "second", named))

    assert hash_of_base != hash_of_named


def test_allow_pull_statement_is_a_value_of_the_source_in_the_config_hash(tmp_path: Path) -> None:
    plain = document()
    allowed = document()
    set_path(allowed, ("sources", 0, "issue_tracker", "allow_pull_statement"), True)

    assert config_hash(load(tmp_path, plain)) != config_hash(load(tmp_path, allowed))


def test_two_non_github_sources_with_omitted_hosts_load(tmp_path: Path) -> None:
    # Two git_http sources with no host at all: both resolve to the same empty
    # default, and their repositories differ, so nothing collides.
    data = all_public_document()
    data["sources"][0] = public_entry() | {"id": "a", "provider": "git_http", "repo": "acme/one"}
    data["sources"][1] = public_entry() | {"id": "b", "provider": "git_http", "repo": "acme/two"}

    config = load(tmp_path, data)

    assert [source.id for source in config.sources] == ["a", "b"]


def test_auto_mode_loads_when_review_is_off_and_every_source_is_public(tmp_path: Path) -> None:
    data = all_public_document()
    set_path(data, ("review", "required"), False)
    set_path(data, ("review", "mode"), "auto")

    config = load(tmp_path, data)

    assert (config.review.required, config.review.mode) == (False, "auto")


def test_human_mode_with_a_private_source_still_loads(tmp_path: Path) -> None:
    config = load(tmp_path, document())  # review omitted entirely: human, required

    assert (config.review.required, config.review.mode) == (True, "human")


@pytest.mark.parametrize(
    "spelling",
    ["HTTPS://GitHub.com:443", "GitHub.com", "github.com/", "  github.com  "],
    ids=["scheme-case-port", "case", "trailing-slash", "surrounding-space"],
)
def test_one_repository_from_one_host_in_other_spellings_loads(
    tmp_path: Path, spelling: str
) -> None:
    # HTTPS://GitHub.com:443 names github.com: one host, however it is spelled — with
    # case, a scheme, an explicit port, a trailing slash or padding — is still one
    # host. The two sources are one repository on one host, and load; refusing them
    # would forbid a legal config.
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "ghe", "host": spelling}

    config = load(tmp_path, data)

    assert [source.id for source in config.sources] == ["docs-site", "ghe"]


def test_two_sources_on_one_repository_in_other_repo_spellings_are_refused(
    tmp_path: Path,
) -> None:
    # Acme/X and acme/x are one repository on every host the adapters serve: case in
    # the repository name does not evade the same-repository rule, so one repository
    # spelled two ways is still not two repositories on two hosts.
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "Platform/Docs-Site",
        "host": "github.example.com",
    }

    with pytest.raises(ConfigError) as exc:
        load(tmp_path, data)

    problems = [p for p in problems_of(exc) if p.startswith("sources[1].repo:")]
    assert problems == [
        "sources[1].repo: repository 'Platform/Docs-Site' is already collected from github.com"
        " by source 'docs-site'; one repository must not be collected from two hosts"
    ]


def test_two_sources_on_one_repository_from_one_host_load(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {"id": "ghe", "host": "github.com"}

    config = load(tmp_path, data)  # explicit default host agrees with an omitted one too

    assert [source.id for source in config.sources] == ["docs-site", "ghe"]


# --- secrets --------------------------------------------------------------------


def test_secrets_resolve_from_the_given_environment_only(tmp_path: Path) -> None:
    config = load(tmp_path, document())
    env = RecordingEnv(
        {
            "ASSAY_GH_TOKEN": SECRET,
            "ASSAY_JIRA_USER": "svc-assay",
            "ASSAY_JIRA_TOKEN": "jira-token-value",
            "UNRELATED": "never-read",
        }
    )

    secrets = resolve_secrets(config, env)
    tracker_auth = config.sources[0].issue_tracker.auth

    assert secrets.get(config.sources[0].auth.ref("token_env")) == SECRET
    assert secrets.get(tracker_auth.ref("username_env")) == "svc-assay"
    assert secrets.get(tracker_auth.ref("token_env")) == "jira-token-value"
    assert sorted(set(env.read)) == ["ASSAY_GH_TOKEN", "ASSAY_JIRA_TOKEN", "ASSAY_JIRA_USER"]
    assert (
        resolve_secret(config.sources[0].auth.ref("token_env"), {"ASSAY_GH_TOKEN": SECRET})
        == SECRET
    )


def test_unset_variables_are_all_reported_by_name_and_path(tmp_path: Path) -> None:
    data = document()
    set_path(data, ("sources", 0, "auth", "token_env"), "MISSING_ONE")
    set_path(data, ("sources", 0, "issue_tracker", "auth", "token_env"), "MISSING_TWO")
    config = load(tmp_path, data)

    with pytest.raises(ConfigError) as exc:
        resolve_secrets(config, {"ASSAY_JIRA_USER": SECRET})

    assert sorted(problems_of(exc)) == [
        "sources[0].auth.token_env: environment variable 'MISSING_ONE' is not set",
        "sources[0].issue_tracker.auth.token_env: environment variable 'MISSING_TWO' is not set",
    ]
    assert SECRET not in str(exc.value)


def test_secrets_of_a_moved_source_are_reported_at_its_new_position(tmp_path: Path) -> None:
    data = document()
    data["sources"].insert(0, entry(id="ledger", repo="acme/ledger"))
    config = load(tmp_path, data)

    removed = remove_source(config, "ledger")

    with pytest.raises(ConfigError) as exc:
        resolve_secrets(removed.config, {})
    assert sorted(problems_of(exc)) == [
        "sources[0].auth.token_env: environment variable 'ASSAY_GH_TOKEN' is not set",
        "sources[0].issue_tracker.auth.token_env: environment variable 'ASSAY_JIRA_TOKEN' "
        "is not set",
        "sources[0].issue_tracker.auth.username_env: environment variable 'ASSAY_JIRA_USER' "
        "is not set",
    ]
    env = {"ASSAY_GH_TOKEN": SECRET, "ASSAY_JIRA_USER": "u", "ASSAY_JIRA_TOKEN": "t"}
    secrets = resolve_secrets(removed.config, env)
    auth = cast("AuthConfig", removed.config.sources[0].auth)
    assert secrets.get(cast("SecretRef", auth.ref("token_env"))) == SECRET


def test_file_and_vault_references_are_unsupported() -> None:
    for kind in ("file", "vault"):
        ref = SecretRef(
            kind, "secret/data/gh", path="sources[0].auth.token_secret", field="token_secret"
        )

        with pytest.raises(ConfigError) as exc:
            resolve_secret(ref, {"secret/data/gh": SECRET})

        assert problems_of(exc) == [
            f"sources[0].auth.token_secret: secret kind '{kind}' is not supported in the MVP"
        ]
        assert SECRET not in str(exc.value)


def test_resolve_secret_reads_only_the_env_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    # The process environment holds the very variable, but the caller passed an env without it.
    monkeypatch.setenv("ASSAY_GH_TOKEN", SECRET)
    ref = SecretRef("env", "ASSAY_GH_TOKEN", path="sources[0].auth", field="token_env")

    with pytest.raises(ConfigError) as exc:
        resolve_secret(ref, {})
    assert problems_of(exc) == [
        "sources[0].auth.token_env: environment variable 'ASSAY_GH_TOKEN' is not set"
    ]
    assert SECRET not in str(exc.value)

    assert resolve_secret(ref, {"ASSAY_GH_TOKEN": "from-the-given-env"}) == "from-the-given-env"


def test_resolve_secrets_does_not_fall_back_to_the_process_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("ASSAY_GH_TOKEN", "ASSAY_JIRA_USER", "ASSAY_JIRA_TOKEN"):
        monkeypatch.setenv(name, SECRET)
    config = load(tmp_path, document())

    with pytest.raises(ConfigError) as exc:
        resolve_secrets(config, {})

    assert len(problems_of(exc)) == 3
    assert SECRET not in str(exc.value)


def test_secrets_never_appear_in_repr_or_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASSAY_GH_TOKEN", SECRET)
    data = document()
    set_path(data, ("sources", 0, "issue_tracker", "auth", "token_env"), "NOT_SET_ANYWHERE")
    config = load(tmp_path, data)

    with pytest.raises(ConfigError) as exc:
        resolve_secrets(config, os.environ)

    secrets = resolve_secrets(
        load(tmp_path, document()),
        {"ASSAY_GH_TOKEN": SECRET, "ASSAY_JIRA_USER": "u", "ASSAY_JIRA_TOKEN": "t"},
    )

    for text in (
        repr(config),
        str(config),
        repr(secrets),
        str(secrets),
        str(exc.value),
        repr(exc.value),
    ):
        assert SECRET not in text
    # A reference nobody resolved; where it claims to sit no longer tells references apart.
    stray = SecretRef(
        "env", "NOT_SET_ANYWHERE", path="sources[9].auth.token_env", field="token_env"
    )
    with pytest.raises(KeyError) as unknown:
        secrets.get(stray)
    assert SECRET not in str(unknown.value)


def test_an_empty_variable_is_reported_as_unset() -> None:
    config = parse_config(dict(document()))
    env = RecordingEnv({"ASSAY_GH_TOKEN": "", "ASSAY_JIRA_USER": "u", "ASSAY_JIRA_TOKEN": "t"})

    with pytest.raises(ConfigError) as exc:
        resolve_secrets(config, env)

    assert problems_of(exc) == [
        "sources[0].auth.token_env: environment variable 'ASSAY_GH_TOKEN' is not set"
    ]


# --- adding and removing sources ------------------------------------------------


def test_add_source_appends_and_rejects_a_duplicate_id(tmp_path: Path) -> None:
    config = load(tmp_path, document())

    added = add_source(config, entry(id="ledger", repo="acme/ledger"))

    assert isinstance(added, type(config))
    assert [source.id for source in added.sources] == ["payments-core", "docs-site", "ledger"]
    assert [source.id for source in config.sources] == ["payments-core", "docs-site"]

    with pytest.raises(ConfigError) as exc:
        add_source(config, entry(id="docs-site"))
    assert problems_of(exc) == [
        "sources[2].id: duplicate source id 'docs-site' (already defined at sources[1])"
    ]


def test_add_source_reports_every_problem_of_the_new_entry(tmp_path: Path) -> None:
    config = load(tmp_path, document())
    bad = entry(id="ledger", visibility=None)
    bad["auth"] = {"method": "none", "token": SECRET}
    del bad["environment"]["test_cmd"]

    with pytest.raises(ConfigError) as exc:
        add_source(config, bad)

    assert sorted(problems_of(exc)) == [
        "sources[2].auth.token: unexpected key; auth holds credential references "
        "(method, token_env, ...) and never a value",
        "sources[2].environment.test_cmd: required",
        "sources[2].visibility: required",
    ]
    assert SECRET not in str(exc.value)


def test_remove_source_deletes_by_id_and_reports_the_policy(tmp_path: Path) -> None:
    data = document()
    data["sources"][1]["retention"] = {"on_remove": "retire"}
    config = load(tmp_path, data)

    removed = remove_source(config, "payments-core")

    assert [source.id for source in removed.config.sources] == ["docs-site"]
    assert removed.policy is RemovePolicy.KEEP
    assert removed.source_id == "payments-core"
    assert [source.id for source in config.sources] == ["payments-core", "docs-site"]
    assert remove_source(config, "docs-site").policy is RemovePolicy.RETIRE

    with pytest.raises(ConfigError) as exc:
        remove_source(config, "nobody")
    assert problems_of(exc) == ["sources: no source with id 'nobody'"]


def test_remove_source_rewrites_the_file_and_keeps_the_rest_intact(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)

    removed = remove_source(load_config(path, running_version=RUNNING), "payments-core", path=path)

    text = path.read_text(encoding="utf-8")
    assert "payments-core" not in text
    assert "# Repository 2: public self-hosted GitLab repository with GitLab issues." in text
    assert 'schedule: "17 2 * * 1"                    # weekly' in text
    assert "collector_version: 1.0.0                      # minimum collector build" in text
    assert "flake_policy: instance\nreview:" in text
    assert removed.config == load_config(path, running_version=RUNNING)
    assert path.read_text(encoding="utf-8") == text


def test_remove_source_takes_the_comment_that_introduces_the_entry(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)

    remove_source(load_config(path, running_version=RUNNING), "docs-site", path=path)

    text = path.read_text(encoding="utf-8")
    assert "# Repository 2: public self-hosted GitLab repository" not in text
    assert "# Repository 1: private GitHub repository, tracked in Jira Cloud." in text


def _add_ledger(config: CollectorConfig, path: Path) -> object:
    return add_source(config, entry(id="ledger", repo="acme/ledger"), path=path)


def _remove_docs_site(config: CollectorConfig, path: Path) -> object:
    return remove_source(config, "docs-site", path=path)


@pytest.mark.parametrize("edit", [_add_ledger, _remove_docs_site])
@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        pytest.param(
            lambda path: path.write_text(SPEC_EXAMPLE + "\n  - [unclosed\n", encoding="utf-8"),
            r"collector\.yaml:\d+: invalid YAML \(.+\)",
            id="file no longer parses",
        ),
        pytest.param(
            lambda path: path.write_bytes(b"\xff\xfe" + SPEC_EXAMPLE.encode()),
            r"collector\.yaml: cannot be read \(not UTF-8 text\)",
            id="file is no longer UTF-8",
        ),
        pytest.param(
            lambda path: path.unlink(),
            r"collector\.yaml: file not found",
            id="file was deleted",
        ),
    ],
)
def test_editing_a_file_that_changed_since_loading_is_a_config_error(
    tmp_path: Path,
    edit: Callable[[CollectorConfig, Path], object],
    damage: Callable[[Path], object],
    problem: str,
) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)
    config = load_config(path, running_version=RUNNING)
    damage(path)
    before = path.read_bytes() if path.exists() else None

    with pytest.raises(ConfigError) as exc:
        edit(config, path)

    assert len(problems_of(exc)) == 1
    assert re.fullmatch(problem, problems_of(exc)[0])
    assert (path.read_bytes() if path.exists() else None) == before


def test_add_source_appends_to_the_file_and_keeps_the_rest_intact(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)
    config = load_config(path, running_version=RUNNING)

    added = add_source(config, entry(id="ledger", repo="acme/ledger"), path=path)

    text = path.read_text(encoding="utf-8")
    assert text.startswith(SPEC_EXAMPLE)
    assert "# Repository 1: private GitHub repository" in text
    assert added == load_config(path, running_version=RUNNING)
    assert [source.id for source in added.sources] == ["payments-core", "docs-site", "ledger"]


def test_edits_replace_the_file_instead_of_rewriting_it_in_place(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)
    original = path.read_text(encoding="utf-8")
    path.chmod(0o640)

    with path.open(encoding="utf-8") as reader:
        add_source(
            load_config(path, running_version=RUNNING),
            entry(id="ledger", repo="acme/ledger"),
            path=path,
        )
        # A reader that opened the file before the edit never sees it half written.
        assert reader.read() == original

    assert "id: ledger" in path.read_text(encoding="utf-8")
    assert path.stat().st_mode & 0o777 == 0o640
    assert [item.name for item in tmp_path.iterdir()] == ["collector.yaml"]


def test_edits_write_through_a_symlink_instead_of_replacing_it(tmp_path: Path) -> None:
    target = tmp_path / "real-collector.yaml"
    target.write_text(SPEC_EXAMPLE, encoding="utf-8")
    path = tmp_path / "collector.yaml"
    path.symlink_to(target.name)

    add_source(
        load_config(path, running_version=RUNNING),
        entry(id="ledger", repo="acme/ledger"),
        path=path,
    )

    assert path.is_symlink()
    assert "id: ledger" in target.read_text(encoding="utf-8")


def test_edits_keep_the_line_endings_of_a_crlf_file(tmp_path: Path) -> None:
    crlf = SPEC_EXAMPLE.replace("\n", "\r\n")
    path = tmp_path / "collector.yaml"
    path.write_bytes(crlf.encode("utf-8"))

    added = add_source(
        load_config(path, running_version=RUNNING),
        entry(id="ledger", repo="acme/ledger"),
        path=path,
    )

    after_add = path.read_bytes()

    assert after_add.startswith(crlf.encode("utf-8"))  # every byte that was there still is
    assert "id: ledger\r\n" in after_add.decode("utf-8")
    assert load_config(path, running_version=RUNNING) == added
    removed = remove_source(added, "docs-site", path=path)

    after_remove = path.read_bytes()
    assert b"docs-site" not in after_remove
    assert b"\n" not in after_remove.replace(b"\r\n", b"")  # no line ending became a bare LF
    assert load_config(path, running_version=RUNNING) == removed.config


def test_edits_keep_crlf_when_a_crlf_file_has_no_final_newline(tmp_path: Path) -> None:
    crlf = SPEC_EXAMPLE.replace("\n", "\r\n").removesuffix("\r\n")
    path = tmp_path / "collector.yaml"
    path.write_bytes(crlf.encode("utf-8"))
    assert b"\n" not in crlf.encode("utf-8").replace(b"\r\n", b"")  # the file as described

    added = add_source(
        load_config(path, running_version=RUNNING),
        entry(id="ledger", repo="acme/ledger"),
        path=path,
    )

    after_add = path.read_bytes()
    assert b"\n" not in after_add.replace(b"\r\n", b"")  # no line ending became a bare LF
    assert [source.id for source in added.sources] == ["payments-core", "docs-site", "ledger"]
    assert load_config(path, running_version=RUNNING) == added
    removed = remove_source(added, "ledger", path=path)  # the last entry

    after_remove = path.read_bytes()
    assert b"\n" not in after_remove.replace(b"\r\n", b"")
    assert load_config(path, running_version=RUNNING) == removed.config


def test_removing_the_last_entry_keeps_crlf_without_a_final_newline(tmp_path: Path) -> None:
    crlf = SPEC_EXAMPLE.replace("\n", "\r\n").removesuffix("\r\n")
    path = tmp_path / "collector.yaml"
    path.write_bytes(crlf.encode("utf-8"))
    config = load_config(path, running_version=RUNNING)

    removed = remove_source(config, "docs-site", path=path)

    after = path.read_bytes()
    assert b"docs-site" not in after
    assert b"\n" not in after.replace(b"\r\n", b"")  # no line ending became a bare LF
    assert load_config(path, running_version=RUNNING) == removed.config


def test_edits_keep_lf_when_a_file_without_a_final_newline_has_lf_endings(
    tmp_path: Path,
) -> None:
    lf = SPEC_EXAMPLE.removesuffix("\n")
    path = tmp_path / "collector.yaml"
    path.write_bytes(lf.encode("utf-8"))
    assert b"\r" not in lf.encode("utf-8")  # the file as described

    added = add_source(
        load_config(path, running_version=RUNNING),
        entry(id="ledger", repo="acme/ledger"),
        path=path,
    )

    after = path.read_bytes()
    assert b"\r" not in after  # the edit did not turn the file CRLF
    assert load_config(path, running_version=RUNNING) == added


def test_add_and_remove_work_when_sources_is_not_the_last_key(tmp_path: Path) -> None:
    text = SPEC_EXAMPLE + "\n# tuning\nmax_pulls_per_run: 50\n"
    path = write(tmp_path, text)
    config = load_config(path, running_version=RUNNING)

    with_id = add_source(config, entry(id="ledger", repo="acme/ledger"), path=path)
    after = remove_source(with_id, "docs-site", path=path)

    assert [s.id for s in with_id.sources] == ["payments-core", "docs-site", "ledger"]
    assert [s.id for s in after.config.sources] == ["payments-core", "ledger"]
    assert after.config.max_pulls_per_run == 50
    assert load_config(path, running_version=RUNNING) == after.config
    assert "max_pulls_per_run: 50" in path.read_text(encoding="utf-8")


def test_edits_refuse_to_leave_a_file_that_would_not_load(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "schema_version: 1\ncollector_version: 0.1.0\ncatalog: file:///tmp/c\nsources: []\n",
    )
    original = path.read_bytes()
    config = load_config(path)

    with pytest.raises(ConfigError) as invalid:
        add_source(config, entry(id="ledger", repo="acme/ledger", tenant=None), path=path)

    assert problems_of(invalid) == ["sources[0].tenant: required"]
    assert path.read_bytes() == original

    # A flow-style list cannot be edited while preserving its formatting; since E10
    # the empty list is not that refusal, so the flow document below carries it.
    flow = tmp_path / "flow.yaml"
    flow.write_text(yaml.safe_dump(document(), default_flow_style=True), encoding="utf-8")
    flow_original = flow.read_bytes()

    with pytest.raises(ConfigError) as uneditable:
        add_source(load_config(flow), entry(id="ledger", repo="acme/ledger"), path=flow)

    assert problems_of(uneditable) == [
        "flow.yaml: sources is not a block-style list, so the file cannot be edited "
        "while preserving its formatting"
    ]
    assert flow.read_bytes() == flow_original


def test_add_source_writes_nothing_when_the_entry_is_invalid(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)
    original = path.read_bytes()
    config = load_config(path, running_version=RUNNING)

    with pytest.raises(ConfigError) as exc:
        add_source(config, entry(id="ledger", repo="acme/ledger", tenant=None), path=path)

    assert problems_of(exc) == ["sources[2].tenant: required"]
    assert path.read_bytes() == original


def test_remove_source_writes_nothing_when_the_result_would_not_load(tmp_path: Path) -> None:
    # Removing from a flow-style list is refused — the formatting cannot be kept —
    # and the file stays byte-identical. (E10: removing a config's only entry from a
    # block-style list now succeeds, rewriting the list as `sources: []`; the unloadable
    # `sources:` left behind by the old refusal is gone, see the removal test of the
    # last entry below.)
    path = write(tmp_path, yaml.safe_dump(document(), default_flow_style=True))
    original = path.read_bytes()

    with pytest.raises(ConfigError) as exc:
        remove_source(load_config(path), "payments-core", path=path)

    assert problems_of(exc) == [
        "collector.yaml: sources is not a block-style list, so the file cannot be edited "
        "while preserving its formatting"
    ]
    assert path.read_bytes() == original


def test_edits_refuse_when_the_file_no_longer_matches_the_config(tmp_path: Path) -> None:
    """The config was loaded, then the file on disk changed: an edit must not go by stale state."""
    path = write(tmp_path, yaml.safe_dump(document(), sort_keys=False))
    config = load_config(path)
    extra = entry(id="added-meanwhile", repo="acme/added")
    for change in ({"flake_runs": 5}, {"sources": [entry(), public_entry(), extra]}):
        path.write_text(yaml.safe_dump(document() | change, sort_keys=False), encoding="utf-8")
        changed = path.read_bytes()

        with pytest.raises(ConfigError) as added:
            add_source(config, entry(id="ledger", repo="acme/ledger"), path=path)
        with pytest.raises(ConfigError) as removed:
            remove_source(config, "docs-site", path=path)

        expected = ["collector.yaml: the edit would change settings other than the sources"]
        assert problems_of(added) == expected
        assert problems_of(removed) == expected
        assert path.read_bytes() == changed


@pytest.mark.parametrize("edit", [_add_ledger, _remove_docs_site])
def test_editing_in_a_read_only_directory_is_a_config_error(
    tmp_path: Path, edit: Callable[[CollectorConfig, Path], object]
) -> None:
    if os.geteuid() == 0:  # root writes anywhere, whatever the mode bits say
        pytest.skip("running as root")
    path = write(tmp_path, SPEC_EXAMPLE)
    config = load_config(path, running_version=RUNNING)
    original = path.read_bytes()
    tmp_path.chmod(0o555)
    try:
        # Creating the temporary file fails; the OSError must still come out as a ConfigError.
        with pytest.raises(Exception) as info:  # noqa: B017
            edit(config, path)
        assert isinstance(info.value, ConfigError)
        assert path.name in problems_of(cast("pytest.ExceptionInfo[ConfigError]", info))[0]
    finally:
        tmp_path.chmod(0o755)

    assert path.read_bytes() == original
    # A failed edit leaves nothing beside the config, temporary file included.
    assert [item.name for item in tmp_path.iterdir()] == ["collector.yaml"]


def test_a_writable_directory_still_edits(tmp_path: Path) -> None:
    path = write(tmp_path, SPEC_EXAMPLE)

    add_source(
        load_config(path, running_version=RUNNING),
        entry(id="ledger", repo="acme/ledger"),
        path=path,
    )

    assert "id: ledger" in path.read_text(encoding="utf-8")
    assert [item.name for item in tmp_path.iterdir()] == ["collector.yaml"]


def test_parse_config_takes_an_already_loaded_mapping() -> None:
    assert parse_config(dict(document())) == parse_config(dict(reverse_order(document())))
    with pytest.raises(ConfigError) as exc:
        parse_config(["not", "a", "mapping"])
    assert problems_of(exc) == ["expected a mapping at the root"]


def test_a_ghe_host_with_an_api_base_url_loads(tmp_path: Path) -> None:
    data = all_public_document()
    data["sources"][1] = public_entry() | {
        "id": "ghe",
        "repo": "platform/ghe",
        "host": "ghe.example.com",
        "api_base_url": "https://ghe.example.com/api/v3",
    }

    config = load(tmp_path, data)

    assert config.sources[1].api_base_url == "https://ghe.example.com/api/v3"
    assert config.sources[1].host == "ghe.example.com"


def test_two_sources_on_one_ghe_repository_with_the_same_api_base_load(
    tmp_path: Path,
) -> None:
    # One repository, one host, one API base: one identity, so it loads.
    data = all_public_document()
    entry = {"host": "ghe.example.com", "api_base_url": "https://ghe.example.com/api/v3"}
    data["sources"][0] = public_entry() | entry
    data["sources"][1] = public_entry() | entry | {"id": "ghe", "repo": "platform/docs-site"}

    config = load(tmp_path, data)

    assert [source.id for source in config.sources] == ["docs-site", "ghe"]


# --- removing the last entry, adding to an empty list --------------------------------------------


def test_remove_source_of_the_last_entry_leaves_a_loadable_empty_list(tmp_path: Path) -> None:
    """A config with no sources still loads: dropping the last entry rewrites the
    list as the empty flow list, since an empty block list is no YAML."""
    path = write(tmp_path, yaml.safe_dump(document() | {"sources": [entry()]}, sort_keys=False))
    try:
        removed = remove_source(
            load_config(path, running_version=RUNNING), "payments-core", path=path
        )
    except ConfigError as error:
        pytest.fail(f"the last entry cannot be removed yet: {error.problems}")

    assert removed.config.sources == ()
    after = load_config(path, running_version=RUNNING)
    assert after.sources == ()
    assert after == removed.config
    assert "sources: []" in path.read_text(encoding="utf-8")


def test_add_source_seeds_an_empty_sources_list(tmp_path: Path) -> None:
    """Adding to a `sources: []` config starts a fresh block-style list, so the file
    stays editable the way every other config is."""
    path = write(tmp_path, yaml.safe_dump(document() | {"sources": []}, sort_keys=False))
    try:
        added = add_source(
            load_config(path, running_version=RUNNING),
            entry(id="ledger", repo="acme/ledger"),
            path=path,
        )
    except ConfigError as error:
        pytest.fail(f"an empty sources list cannot be added to yet: {error.problems}")

    assert [source.id for source in added.sources] == ["ledger"]
    assert load_config(path, running_version=RUNNING) == added
    text = path.read_text(encoding="utf-8")
    assert text.count("- id: ledger") == 1
    assert "sources: []" not in text
