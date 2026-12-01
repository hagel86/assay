"""JSON serialization for the SPEC 3.1 dataclasses and the catalog records.

``to_json_dict`` returns plain JSON values: enums become their values,
datetimes and dates ISO-8601 strings, UUIDs strings, tuples become lists and
nested dataclasses objects. ``from_json_dict`` reverses that, rejecting unknown
keys, missing required keys and wrongly typed values with a :class:`ValueError`
that names the offending key (``"RunConfig.limits.working_seconds"``). Records
are validated again on construction, so the invariants hold on the parse path too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import MISSING, fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from types import NoneType, UnionType
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints
from uuid import UUID

from assay._validation import fail

_JSON_SCALARS = (str, int, float, bool, type(None))


def to_json_dict(obj: Any) -> dict[str, Any]:
    """Convert a dataclass instance into a dict of JSON-compatible values."""
    if not isinstance(obj, type) and is_dataclass(obj):
        return _encode_dataclass(obj)
    raise TypeError(f"to_json_dict expects a dataclass instance, got {type(obj).__name__}")


def from_json_dict(cls: type[Any], data: Mapping[str, Any]) -> Any:
    """Build ``cls`` from a mapping of JSON values, validating keys, types and invariants."""
    if not isinstance(cls, type) or not is_dataclass(cls):
        raise TypeError(f"from_json_dict expects a dataclass, got {cls!r}")
    return _build(cls, data, cls.__name__)


def _encode_dataclass(obj: Any) -> dict[str, Any]:
    cls = type(obj).__name__
    return {f.name: _encode(getattr(obj, f.name), f"{cls}.{f.name}") for f in fields(obj)}


def _encode(value: Any, where: str) -> Any:
    # Enums first: the spec's enums subclass str, so a scalar check would pass them through.
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, _JSON_SCALARS):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        encoded = {}
        for key, item in value.items():
            if not isinstance(key, str):
                fail(f"{where}[{key!r}]", "have a string key", key)
            encoded[key] = _encode(item, f"{where}[{key!r}]")
        return encoded
    if isinstance(value, (tuple, list)):
        return [_encode(item, f"{where}[{index}]") for index, item in enumerate(value)]
    if is_dataclass(value):
        return _encode_dataclass(value)
    raise TypeError(f"{where} is not JSON-serializable: {type(value).__name__}")


# Resolved annotations per dataclass. This is a hand-written memo instead of ``@cache``: its
# arguments must be ``Hashable``, which ``type[X]`` does not satisfy for mypy.
_hints_by_class: dict[type[Any], dict[str, Any]] = {}


def _hints(cls: type[Any]) -> dict[str, Any]:
    hints = _hints_by_class.get(cls)
    if hints is None:
        hints = get_type_hints(cls)
        _hints_by_class[cls] = hints
    return hints


def _build(cls: type[Any], data: Any, where: str) -> Any:
    if not isinstance(data, Mapping):
        fail(where, "be an object", data)
    unknown = [key for key in data if key not in _hints(cls)]
    if unknown:
        fail(where, f"only contain known keys; unknown key {unknown[0]!r}", data)
    kwargs: dict[str, Any] = {}
    missing: list[str] = []
    for spec in fields(cls):
        if spec.name in data:
            kwargs[spec.name] = _decode(
                _hints(cls)[spec.name], data[spec.name], f"{where}.{spec.name}"
            )
        elif spec.default is MISSING and spec.default_factory is MISSING:
            missing.append(spec.name)
    if missing:
        keys = ", ".join(map(repr, missing))
        fail(where, f"contain the required key(s) {keys}", data)
    try:
        return cls(**kwargs)
    except ValueError as exc:
        if where == cls.__name__:
            raise  # the constructor's message already names the class and field
        raise ValueError(f"{where}: {exc}") from None


def _decode(hint: Any, value: Any, where: str) -> Any:
    if hint is Any or hint is object:
        return value
    if hint is None or hint is NoneType:
        if value is None:
            return None
        fail(where, "be null", value)
    origin = get_origin(hint)
    if origin is Literal:
        if any(type(value) is type(member) and value == member for member in get_args(hint)):
            return value
        fail(where, f"be one of {', '.join(map(repr, get_args(hint)))}", value)
    if origin in (Union, UnionType):
        return _decode_union(hint, value, where)
    if isinstance(hint, type) and is_dataclass(hint):
        return _build(hint, value, where)
    if isinstance(hint, type) and issubclass(hint, Enum):
        if type(value) is str:
            try:
                return hint(value)
            except ValueError:
                pass
        fail(where, f"be one of {', '.join(map(repr, (m.value for m in hint)))}", value)
    if hint is UUID:
        if type(value) is str:
            try:
                return UUID(value)
            except ValueError:
                pass
        fail(where, "be a UUID string", value)
    if hint is datetime or hint is date:
        if type(value) is str:
            try:
                return hint.fromisoformat(value)
            except ValueError:
                pass
        fail(where, f"be an ISO-8601 {'datetime' if hint is datetime else 'date'} string", value)
    if hint is bool:
        if type(value) is bool:
            return value
        fail(where, "be a boolean", value)
    if hint is int:
        if type(value) is int:
            return value
        fail(where, "be an integer", value)
    if hint is float:
        if type(value) in (int, float):
            return float(value)
        fail(where, "be a number", value)
    if hint is str:
        if type(value) is str:
            return value
        fail(where, "be a string", value)
    if origin in (tuple, list):
        args = get_args(hint)
        if len(args) == 2 and args[1] is Ellipsis:
            (item_hint,) = args[:1]
        elif len(args) == 1:
            (item_hint,) = args
        else:
            raise TypeError(f"{where}: only homogeneous sequences are supported ({hint})")
        if not isinstance(value, (list, tuple)):
            fail(where, "be an array", value)
        items = [_decode(item_hint, item, f"{where}[{index}]") for index, item in enumerate(value)]
        return tuple(items) if origin is tuple else items
    if origin is Mapping or origin is dict:
        key_hint, value_hint = get_args(hint)
        if key_hint is not str:
            raise TypeError(f"{where}: only str-keyed mappings are supported ({hint})")
        if not isinstance(value, Mapping):
            fail(where, "be an object", value)
        decoded = {}
        for key, item in value.items():
            if type(key) is not str:
                fail(f"{where}[{key!r}]", "have a string key", key)
            decoded[key] = _decode(value_hint, item, f"{where}[{key!r}]")
        return decoded
    raise TypeError(f"{where}: unsupported annotation {hint!r}")


def _decode_union(hint: Any, value: Any, where: str) -> Any:
    """Decode ``X | None``; any other union is ambiguous and left unsupported."""
    members = [member for member in get_args(hint) if member is not NoneType]
    if len(members) != 1:
        raise TypeError(f"{where}: unsupported annotation {hint!r}")
    if value is None:
        return None
    return _decode(members[0], value, where)


__all__ = ["from_json_dict", "to_json_dict"]
