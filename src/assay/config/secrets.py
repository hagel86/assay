"""Credential references: the config names a secret and never holds its value."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from assay.config.errors import ConfigError

if TYPE_CHECKING:
    from assay.config.schema import SourceConfig


@dataclass(frozen=True)
class SecretRef:
    """A pointer to a credential.

    ``path`` is the config path of the ``auth`` block and ``field`` the key inside it, so
    an error can name where the reference came from. They are a label only: two references
    to the same secret are equal wherever they sit in the config.
    """

    kind: str  # env | file | vault
    name: str  # env var name, file path or secret-store path
    path: str = field(default="", compare=False)
    field: str = field(default="", compare=False)

    @property
    def where(self) -> str:
        """The dotted config path of the reference, for error messages.

        ``path`` normally names the ``auth`` block; it may already end in the field.
        """
        if not self.field or self.path.endswith(f".{self.field}") or self.path == self.field:
            return self.path
        return f"{self.path}.{self.field}"


class ResolvedSecrets:
    """Values looked up for the references of one config; they live in memory only."""

    __slots__ = ("_values",)

    def __init__(self, values: dict[SecretRef, str]) -> None:
        self._values = values

    def get(self, ref: SecretRef) -> str:
        """The value resolved for exactly this reference; KeyError names nothing secret."""
        try:
            return self._values[ref]
        except KeyError:
            raise KeyError(f"{ref.where}: secret was not resolved") from None

    def __repr__(self) -> str:
        return f"<ResolvedSecrets: {len(self._values)} secret(s)>"


def _unsupported(ref: SecretRef) -> ConfigError:
    return ConfigError([f"{ref.where}: secret kind '{ref.kind}' is not supported in the MVP"])


def _unset(ref: SecretRef) -> str:
    return f"{ref.where}: environment variable '{ref.name}' is not set"


def resolve_secret(ref: SecretRef, env: Mapping[str, str]) -> str:
    """Look up one reference in ``env``; an unset or empty variable is an error."""
    if ref.kind != "env":
        raise _unsupported(ref)
    value = env.get(ref.name, "")
    if not value:
        raise ConfigError([_unset(ref)])
    return value


def resolve_secrets(config: object, env: Mapping[str, str]) -> ResolvedSecrets:
    """Resolve every credential reference of ``config`` from ``env`` and nothing else.

    All unset variables are reported together, by path.
    """
    values: dict[SecretRef, str] = {}
    problems: list[str] = []
    for ref in _references(config):
        try:
            values[ref] = resolve_secret(ref, env)
        except ConfigError as exc:
            problems.extend(exc.problems)
    if problems:
        raise ConfigError(problems)
    return ResolvedSecrets(values)


def source_references(source: SourceConfig, at: str) -> Iterator[SecretRef]:
    """Every credential reference one source names, under the path ``at``.

    Named by where the reference sits now, not by the path it was parsed at, so a run
    that works on a selection still reports ``sources.<id>.auth.token_env``.
    """
    # Imported here: schema builds the references this module defines.
    from assay.config.schema import AuthConfig

    blocks = [(f"{at}.auth", source.auth)]
    if source.issue_tracker:
        blocks.append((f"{at}.issue_tracker.auth", source.issue_tracker.auth))
    for path, auth in blocks:
        if isinstance(auth, AuthConfig):
            for field in ("username_env", "token_env", "token_file", "token_secret"):
                ref = auth.ref(field)
                if ref is not None:
                    yield replace(ref, path=path)


def _references(config: object) -> Iterator[SecretRef]:
    # Imported here: schema builds the references this module defines.
    from assay.config.schema import CollectorConfig

    if not isinstance(config, CollectorConfig):
        return
    for index, source in enumerate(config.sources):
        yield from source_references(source, f"sources[{index}]")
