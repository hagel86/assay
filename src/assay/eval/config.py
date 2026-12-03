"""Loader and validator for assay-eval.yaml."""

from __future__ import annotations

from pathlib import Path

from assay.eval.types import EvalConfig


def parse_eval_config(data: object) -> EvalConfig:
    raise NotImplementedError


def load_eval_config(path: Path | str) -> EvalConfig:
    raise NotImplementedError


def eval_config_hash(config: EvalConfig) -> str:
    raise NotImplementedError
