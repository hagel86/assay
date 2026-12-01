"""Collector configuration: schema, loader, hash and secret resolution (COLLECTOR 9).

Stub: the public names exist with no behavior yet, so the acceptance tests fail on
their assertions rather than on import.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from assay import __version__

__all__ = [
    "CollectorConfig",
    "ConfigError",
    "RemovePolicy",
    "SecretRef",
    "add_source",
    "config_hash",
    "effective_source_config",
    "load_config",
    "parse_config",
    "remove_source",
    "resolve_secret",
    "resolve_secrets",
]


class ConfigError(Exception):
    """Every problem found in a config, each led by a dotted path."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("\n".join(problems))


class RemovePolicy(StrEnum):
    KEEP = "keep"
    RETIRE = "retire"
    PURGE = "purge"


@dataclass(frozen=True)
class SecretRef:
    kind: str
    name: str
    path: str = ""
    field: str = ""


@dataclass(frozen=True)
class CollectorConfig:
    sources: tuple[Any, ...] = ()


def parse_config(data: Any) -> CollectorConfig:
    return CollectorConfig()


def load_config(path: Path, running_version: str = __version__) -> CollectorConfig:
    return CollectorConfig()


def config_hash(config: Any) -> str:
    return ""


def effective_source_config(config: CollectorConfig, source_id: str) -> Any:
    return None


def resolve_secrets(config: CollectorConfig, env: Mapping[str, str]) -> Any:
    return None


def resolve_secret(ref: SecretRef, env: Mapping[str, str]) -> str:
    return ""


def add_source(config: CollectorConfig, entry: Mapping[str, Any], path: Path | None = None) -> Any:
    return config


def remove_source(config: CollectorConfig, source_id: str, path: Path | None = None) -> Any:
    return config
