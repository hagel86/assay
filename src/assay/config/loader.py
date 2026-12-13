"""Loading the collector config from a YAML file or an already parsed mapping."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml
from yaml.reader import ReaderError

from assay import __version__
from assay.config.schema import (
    CollectorConfig,
    ConfigError,
    RateLimitConfig,
    RetryConfig,
    ReviewConfig,
    SourceConfig,
    build_config,
)

# How a config's ``catalog`` says it is not a path: a scheme and a colon (``file://``,
# ``file:``, ``https:``). The schema judges such a value; anything else is a path.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")


def parse_config(data: object, running_version: str = __version__) -> CollectorConfig:
    """Validate a document that has already been parsed from YAML."""
    return build_config(data, running_version=running_version)


def load_config(path: Path | str, running_version: str = __version__) -> CollectorConfig:
    """Read and validate a YAML config file.

    A ``catalog`` written as a path is read against the config file's directory, so a
    config kept beside its store names the store relatively and loads the same from
    any working directory: ``catalog: ../stores/acme`` is the ``file://`` URI of that
    path under the config file's directory. An absolute path, and a ``file://`` URI,
    name the same directory from anywhere. A config it refuses raises a ``ConfigError``
    whose ``file`` is ``path`` as it was given, so that an error names that file.
    """
    file = Path(path)
    try:
        data = parse_yaml(read_config_text(file), file.name)
        return build_config(
            _catalog_beside(data, file.absolute().parent),
            running_version=running_version,
            origin=file.name,
        )
    except ConfigError as error:
        error.file = str(path)
        raise


def _catalog_beside(data: object, directory: Path) -> object:
    """``data`` with a catalog written as a path made absolute against ``directory``.

    A loaded config always carries a ``file://`` URI with an absolute path — the one
    spelling the schema admits and every reader of the catalog expects — whichever way
    it was written. Everything the value rule below leaves alone is left exactly as it
    is for the schema to judge, and so is a document that is not a mapping.
    """
    if not isinstance(data, dict):
        return data
    return {**data, "catalog": _catalog_uri(data.get("catalog"), directory)}


def _catalog_uri(value: object, directory: Path) -> object:
    """A catalog's value as the loaded config carries it.

    A plain path, relative to the config file's directory, becomes the ``file://`` URI
    of that path under it. Everything else is given back as it is: a value with a scheme
    (``file://…``, ``file:…``, ``https://…``), an empty string, and another type.
    """
    if isinstance(value, str) and value and not _SCHEME.match(value):
        return "file://" + os.path.normpath(directory / value)
    return value


def read_config_text(path: Path, newline: str | None = None) -> str:
    """The file's text; ConfigError, named by the file, says why it cannot be read.

    ``newline=""`` keeps the line endings as they are, for callers that edit the text.
    """
    name = path.name
    try:
        with path.open(encoding="utf-8", newline=newline) as source:
            return source.read()
    except FileNotFoundError:
        raise ConfigError([f"{name}: file not found"]) from None
    except OSError as exc:
        raise ConfigError([f"{name}: cannot be read ({exc.strerror})"]) from None
    except UnicodeDecodeError:
        raise ConfigError([f"{name}: cannot be read (not UTF-8 text)"]) from None
    except ValueError as exc:
        raise ConfigError([f"{name}: cannot be read ({exc})"]) from None


def parse_yaml(text: str, name: str, parse: Callable[[str], Any] = yaml.safe_load) -> Any:
    """Run a YAML parser over ``text``; whatever it cannot take becomes a ConfigError."""
    try:
        return parse(text)
    except RecursionError:
        raise ConfigError([f"{name}: invalid YAML (the document is nested too deeply)"]) from None
    except ValueError as exc:
        raise ConfigError([f"{name}: invalid YAML ({_yaml_value_error(exc)})"]) from None
    except ReaderError as exc:
        # The reader stops on a character YAML cannot hold; there is no mark to point at yet.
        raise ConfigError([f"{name}: invalid YAML ({exc.reason})"]) from None
    except yaml.MarkedYAMLError as exc:
        raise ConfigError([f"{_where(name, exc)}: invalid YAML ({exc.problem})"]) from None


def _where(name: str, exc: yaml.MarkedYAMLError) -> str:
    """``file:line`` when the parser knows where the document broke, else just the file name."""
    mark = getattr(exc, "problem_mark", None)
    return f"{name}:{mark.line + 1}" if mark is not None else name


def _yaml_value_error(exc: ValueError) -> str:
    """Keep huge-integer errors short: Python's default message names the digit limit."""
    message = str(exc)
    if "int_max_str_digits" in message or "integer string conversion" in message:
        return "an integer has too many digits"
    return message


# --- config hash -----------------------------------------------------------------


@dataclass(frozen=True)
class EffectiveSourceConfig:
    """One source with the document-level settings its records depend on.

    ``catalog`` and ``concurrency`` say where and how fast a run works; they shape no
    record, so they are left out: the hash of a source survives moving the catalog.
    """

    source: SourceConfig
    collector_version: str
    flake_runs: int
    flake_policy: str
    review: ReviewConfig
    max_pulls_per_run: int
    retry: RetryConfig
    rate_limit: RateLimitConfig


def effective_source_config(config: CollectorConfig, source_id: str) -> EffectiveSourceConfig:
    """The config one source's records are produced under; ConfigError names an unknown id."""
    source = next((s for s in config.sources if s.id == source_id), None)
    if source is None:
        raise ConfigError([f"sources: no source with id {source_id!r}"])
    return EffectiveSourceConfig(
        source=source,
        collector_version=config.collector_version,
        flake_runs=config.flake_runs,
        flake_policy=config.flake_policy,
        review=config.review,
        max_pulls_per_run=config.max_pulls_per_run,
        retry=config.retry,
        rate_limit=config.rate_limit,
    )


def config_hash(config: CollectorConfig | EffectiveSourceConfig) -> str:
    """The SHA-256 of the config's canonical JSON.

    Equal effective values give equal hashes whatever the key order, and defaults set
    explicitly hash the same as defaults applied. A config holds secret *references*;
    their names are hashed, and no value is ever read.
    """
    canonical = json.dumps(_plain(config), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _plain(value: Any) -> Any:
    """Recursively reduce a config to the JSON types, with keys that sort canonically."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
        return int(seconds) if seconds.is_integer() else seconds
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if is_dataclass(value):
        # A field that does not take part in equality is a label (SecretRef.path), not a value.
        compared = [field.name for field in fields(value) if field.compare]
        return {name: _plain(getattr(value, name)) for name in compared}
    raise TypeError(f"cannot hash a {type(value).__name__}")
