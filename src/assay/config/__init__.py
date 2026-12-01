"""Collector configuration: schema, loader, hash and secret resolution (COLLECTOR 9)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from assay.config.loader import load_config, parse_config
from assay.config.schema import CollectorConfig, ConfigError, RemovePolicy
from assay.config.secrets import SecretRef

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


def config_hash(config: CollectorConfig) -> str:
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
