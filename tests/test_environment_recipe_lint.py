"""Recipe lint edge cases: fetch dedup, bare FROM, pip flags, ONBUILD, stages, and I/O errors."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_environment import PIN, findings

from assay.collect.environment import linted_dockerfile
from assay.config.errors import ConfigError
from assay.config.schema import EnvironmentConfig, IssueTrackerConfig, SourceConfig


def _source(dockerfile: str, source_id: str = "a") -> SourceConfig:
    return SourceConfig(
        id=source_id,
        provider="github",
        repo="acme/a",
        visibility="public",
        tenant="platform",
        default_branch="main",
        issue_tracker=IssueTrackerConfig(type="none"),
        environment=EnvironmentConfig(dockerfile=dockerfile, test_cmd=("pytest",)),
    )


def test_the_fetch_advisory_reports_every_distinct_tool_in_one_run() -> None:
    """Two different network fetch tools in the same RUN each earn a warning, in order."""
    found = findings(
        f"FROM python@{PIN}\n"
        "RUN curl -fsSL https://example.invalid/a && wget -qO- https://example.invalid/b\n"
    )
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("network_fetch", 2, "warning"),
        ("network_fetch", 2, "warning"),
    ], found
    assert "'curl'" in found[0].message, found
    assert "'wget'" in found[1].message, found


def test_a_from_with_only_flags_and_no_image_does_not_crash() -> None:
    """A FROM carrying only a platform flag and no image token produces no findings."""
    assert findings("FROM --platform=linux/amd64\n") == ()


def test_a_pinned_requirement_starting_with_x_is_allowed() -> None:
    """Shell-quote stripping does not strip ordinary package-name letters such as X."""
    assert findings(f"FROM python@{PIN}\nRUN pip install X==1.0\n") == ()


def test_an_editable_install_spelled_with_long_flag_is_refused_with_exact_message() -> None:
    """Both --editable and -e are refused with the exact editable-install message."""
    for flag in ("-e", "--editable", "--EDITABLE"):
        found = findings(f"FROM python@{PIN}\nRUN pip install {flag} .\n")
        assert [(f.rule, f.line, f.message) for f in found] == [
            ("unpinned_pip", 2, "editable installs ('-e') pin nothing and are refused"),
        ], (flag, found)


def test_a_trailing_requirement_flag_without_a_file_does_not_crash() -> None:
    """A bare -r at the end of a pip install command does not raise IndexError."""
    assert findings(f"FROM python@{PIN}\nRUN pip install -r\n") == ()


def test_an_unpinned_package_immediately_after_a_value_flag_is_refused() -> None:
    """Consuming the value of -r or another value flag advances by one token, not two."""
    for cmd in (
        "RUN pip install --require-hashes -r requirements.txt requests\n",
        "RUN pip install --index-url https://pypi.invalid/simple requests\n",
        "RUN pip install --index-url=https://pypi.org/simple requests\n",
    ):
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line) for f in found] == [("unpinned_pip", 2)], (cmd, found)
        assert found[0].message == "'requests' is not pinned exactly (name==version)", (cmd, found)
    pinned_index = (
        f"FROM python@{PIN}\nRUN pip install --index-url=https://pypi.org/simple requests==2.31.0\n"
    )
    assert findings(pinned_index) == ()
    assert findings(f"FROM python@{PIN}\nRUN pip install --requirement=requirements.txt\n") == ()


def test_an_unpinned_requirement_after_a_pinned_one_is_still_refused() -> None:
    """Matching a pinned requirement continues scanning the rest of the install arguments."""
    found = findings(f"FROM python@{PIN}\nRUN pip install a==1.0 requests\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_pip", 2)], found
    assert found[0].message == "'requests' is not pinned exactly (name==version)", found


def test_an_onbuild_with_a_line_continuation_reports_the_inner_line() -> None:
    """An ONBUILD continued onto the next line maps inner findings to the physical line."""
    found = findings(f"FROM python@{PIN}\nONBUILD \\\nRUN pip install requests\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_pip", 3, "error")], found


def test_a_copy_with_a_url_source_earns_a_network_fetch_warning() -> None:
    """COPY is dispatched to the URL scanner alongside ADD."""
    found = findings(f"FROM python@{PIN}\nCOPY https://example.invalid/pkg.tar /tmp/pkg.tar\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("network_fetch", 2, "warning")], found


def test_stage_names_ignore_flags_and_do_not_treat_non_as_tokens_as_stages() -> None:
    """Stage name extraction skips -- flags, records the token after AS, and handles bare AS."""
    # -- flag between AS and stage name is skipped
    assert findings(f"FROM python@{PIN} AS --platform=linux/amd64 builder\nFROM builder\n") == ()
    # 'AS' itself is not recorded as a stage name
    found = findings(f"FROM python@{PIN} AS builder\nFROM AS\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_base", 2)], found
    # trailing AS with no following token does not raise IndexError
    assert findings(f"FROM python@{PIN} AS\n") == ()


def test_linted_dockerfile_resolves_relative_path_against_cwd_when_config_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When config_dir is omitted, a relative dockerfile path resolves against Path.cwd()."""
    body = f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n"
    (tmp_path / "Dockerfile").write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    built = linted_dockerfile(_source("Dockerfile"), config_dir=None)

    assert built.path == tmp_path / "Dockerfile"
    assert built.text == body


def test_linted_dockerfile_refuses_non_utf8_and_unreadable_paths_with_config_error(
    tmp_path: Path,
) -> None:
    """Invalid UTF-8 bytes and OS read errors (e.g. a directory) raise ConfigError with problems."""
    bad_utf8 = tmp_path / "bad.Dockerfile"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(ConfigError) as exc_utf8:
        linted_dockerfile(_source(str(bad_utf8)))
    assert exc_utf8.value.problems == (
        "sources.a.environment.dockerfile: cannot be read (not UTF-8 text)",
    )

    as_dir = tmp_path / "dir.Dockerfile"
    as_dir.mkdir()
    with pytest.raises(ConfigError) as exc_dir:
        linted_dockerfile(_source(str(as_dir)))
    assert len(exc_dir.value.problems) == 1
    assert exc_dir.value.problems[0].startswith(
        "sources.a.environment.dockerfile: cannot be read ("
    )
