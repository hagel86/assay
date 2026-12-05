"""What the gateway's container is handed to run with (EV14b, stub)."""

from __future__ import annotations

from pathlib import Path

PAYLOAD_DIR = "assay-lib"
THIRD_PARTY_IMPORTS: tuple[str, ...] = ()


def stage_gateway_payload(destination: Path) -> Path:
    raise NotImplementedError
