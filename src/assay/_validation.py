"""Validation helpers shared by the core types and the catalog records.

Every helper raises :class:`ValueError` with a message that names the offending
field (``"TimeBudget.working_seconds"``) so that an invalid value is traceable
whether it came from code or from a parsed JSON document.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from enum import Enum
from types import NoneType
from typing import Literal, NoReturn, get_args, get_origin

# A SHA-256 digest as the catalog spells it: algorithm, colon, 64 lowercase hex digits.
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# ``{provider}:{owner}/{repo}:{pull_number}`` (COLLECTOR 5.9); owner/repo may nest, as GitLab
# subgroups do: ``gitlab:platform/group/docs-site:12``. Owner and repo keep the case the
# source configured, so a repo like PowerShell/PowerShell is a valid task id.
_TASK_ID = re.compile(r"[a-z][a-z0-9_]*:[^\s:/]+(?:/[^\s:/]+)+:[1-9][0-9]*")


def fail(where: str, requirement: str, value: object) -> NoReturn:
    """Raise ValueError naming ``where``; call only once the caller knows the value is bad."""
    raise ValueError(f"{where} must {requirement}, got {value!r}")


def require(condition: bool, where: str, requirement: str, value: object) -> None:
    """Check one invariant. A NaN value fails every comparison, so it is rejected too."""
    if not condition:
        fail(where, requirement, value)


def require_aware(value: datetime, where: str) -> None:
    """Reject naive datetimes: they cannot be ordered against model release dates."""
    if not isinstance(value, datetime):
        fail(where, "be a datetime", value)
    if value.utcoffset() is None:
        fail(where, "be timezone-aware (ISO-8601 with an offset)", value)


def require_sha256(value: str, where: str) -> None:
    """Require a ``sha256:<64 hex>`` reference, as the catalog addresses blobs and images."""
    if not isinstance(value, str) or not _SHA256_DIGEST.fullmatch(value):
        fail(where, "be a sha256:<64 hex digits> reference", value)


def require_task_id(value: str, where: str) -> None:
    """Require a ``{provider}:{owner}/{repo}:{pull_number}`` task id, the catalog's primary key."""
    if not isinstance(value, str) or not _TASK_ID.fullmatch(value):
        fail(where, "be a '{provider}:{owner}/{repo}:{pull_number}' task id", value)


def require_enum(value: object, enum_type: type[Enum], where: str) -> None:
    """Require a member of ``enum_type``: the spec's enums subclass str, so a plain string would
    compare equal to a member and slip past every ``is`` check."""
    if not isinstance(value, enum_type):
        name = enum_type.__name__
        article = "an" if name[:1].lower() in "aeiou" else "a"
        fail(where, f"be {article} {name} member", value)


def require_one_of(value: str, allowed: Iterable[str], where: str) -> None:
    """Restrict ``value`` to a closed set the spec names."""
    options = tuple(allowed)
    if not isinstance(value, str) or value not in options:
        fail(where, f"be one of {', '.join(map(repr, options))}", value)


def require_literal(value: str, literal: object, where: str) -> None:
    """Restrict ``value`` to the members of a ``Literal[...]`` type (optionally ``| None``)."""
    members: list[str] = []
    for member in get_args(literal):
        if get_origin(member) is Literal:  # a Literal inside an Optional union
            members.extend(str(arg) for arg in get_args(member))
        elif member is not NoneType:
            members.append(str(member))
    require_one_of(value, members, where)


def require_str(value: object, where: str) -> None:
    """Require a non-empty string."""
    if not isinstance(value, str) or value == "":
        fail(where, "be a non-empty string", value)


def require_non_negative(value: int | float, where: str) -> None:
    require(value >= 0, where, "be >= 0", value)


def require_positive(value: int | float, where: str) -> None:
    require(value > 0, where, "be > 0", value)


def require_test_lists(
    fail_to_pass: tuple[str, ...], pass_to_pass: tuple[str, ...], where: str
) -> None:
    """F2P must be non-empty and disjoint from P2P: a test cannot grade both ways."""
    where_f2p = f"{where}.fail_to_pass"
    require(len(fail_to_pass) > 0, where_f2p, "contain at least one test id", fail_to_pass)
    overlap = sorted(set(fail_to_pass) & set(pass_to_pass))
    require(not overlap, where_f2p, "be disjoint from pass_to_pass", overlap)


def require_relative_path(value: str, where: str) -> None:
    """Require a diff path that can only name something inside the tree it came from:
    relative, non-empty, and with no ``..`` component."""
    if not isinstance(value, str) or not value or value.startswith("/") or ".." in value.split("/"):
        fail(where, "be a relative path with no '..' component", value)
