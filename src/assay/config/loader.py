"""Loading the collector config from a YAML file or an already parsed mapping."""

from __future__ import annotations

from pathlib import Path

import yaml

from assay import __version__
from assay.config.schema import CollectorConfig, ConfigError, build_config


def parse_config(data: object, running_version: str = __version__) -> CollectorConfig:
    """Validate a document that has already been parsed from YAML."""
    return build_config(data, running_version=running_version)


def load_config(path: Path | str, running_version: str = __version__) -> CollectorConfig:
    """Read and validate a YAML config file."""
    name = Path(path).name
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError([f"{name}: file not found"]) from None
    except OSError as exc:
        raise ConfigError([f"{name}: cannot be read ({exc.strerror})"]) from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError([f"{_where(name, exc)}: invalid YAML ({exc.problem})"]) from None
    return build_config(data, running_version=running_version, origin=name)


def _where(name: str, exc: yaml.YAMLError) -> str:
    """``file:line`` when the parser knows where the document broke, else just the file name."""
    mark = getattr(exc, "problem_mark", None)
    return f"{name}:{mark.line + 1}" if mark is not None else name
