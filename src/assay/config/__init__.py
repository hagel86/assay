"""Collector configuration: schema, loader, hash and secret resolution (COLLECTOR 9)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from assay.config.loader import (
    EffectiveSourceConfig,
    config_hash,
    effective_source_config,
    load_config,
    parse_config,
)
from assay.config.schema import CollectorConfig, ConfigError, RemovePolicy
from assay.config.secrets import ResolvedSecrets as ResolvedSecrets  # re-exported for type hints
from assay.config.secrets import SecretRef, resolve_secret, resolve_secrets

__all__ = [
    "CollectorConfig",
    "ConfigError",
    "EffectiveSourceConfig",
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


def add_source(config: CollectorConfig, entry: Mapping[str, Any], path: Path | None = None) -> Any:
    return config


def remove_source(config: CollectorConfig, source_id: str, path: Path | None = None) -> Any:
    return config
