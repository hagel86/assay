"""Credential references: the config names a secret and never holds its value."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SecretRef:
    """A pointer to a credential.

    ``path`` is the config path of the ``auth`` block and ``field`` the key inside it, so
    an error can name where the reference came from.
    """

    kind: str  # env | file | vault
    name: str  # env var name, file path or secret-store path
    path: str = ""
    field: str = ""
