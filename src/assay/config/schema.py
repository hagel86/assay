"""The collector config document: frozen dataclasses, and validation that reports every problem.

Each problem is led by the dotted path of the offending key (``sources[0].auth.method``).
A config holds credential *references* only; messages describe bad values by their type,
never by their content.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, TypeAlias
from urllib.parse import urlsplit

from assay import __version__
from assay.config.duration import parse_duration
from assay.config.errors import ConfigError as ConfigError  # re-exported: the config's error type
from assay.config.redact import looks_like_credential, shown
from assay.config.resources import cpu as _cpu
from assay.config.resources import memory as _memory
from assay.config.secrets import SecretRef

PROVIDERS = ("github", "gitlab", "bitbucket_cloud", "bitbucket_dc", "git_http")
# The host a source collects from when its entry omits one; the github adapter defaults
# to github.com (sources/base hosts are mirrored here so cross-source rules can compare).
_DEFAULT_HOSTS = {"github": "github.com"}
VISIBILITIES = ("private", "public", "held_out")


def default_host(provider: str) -> str:
    """The host a source of ``provider`` collects from when its entry omits one — the
    spelling records carry too, so an omitted host and its explicit spelling of the
    same repository are one identity, not two."""
    return _DEFAULT_HOSTS.get(provider, "")


_CLOSED_VISIBILITIES = ("private", "held_out")  # these must name a credential
TRACKER_TYPES = ("jira", "github_issues", "gitlab_issues", "linear", "none")
AUTH_METHODS = ("none", "token", "basic", "app")
FLAKE_POLICIES = ("instance", "test")
REVIEW_MODES = ("human", "auto")
SNAPSHOT_HISTORIES = ("none", "shallow")

SCHEMA_VERSION = 1


class RemovePolicy(StrEnum):
    KEEP = "keep"
    RETIRE = "retire"
    PURGE = "purge"


# --- the document ----------------------------------------------------------------


@dataclass(frozen=True)
class AuthConfig:
    """Credential references for one host or tracker. Values are resolved at run time."""

    method: str | None  # None only when an issue tracker reuses the host credential
    use_source_auth: bool = False
    token_env: SecretRef | None = None
    token_file: SecretRef | None = None
    token_secret: SecretRef | None = None
    username_env: SecretRef | None = None

    def ref(self, field: str) -> SecretRef | None:
        """The reference stored in ``field``, or None for any other field name."""
        return getattr(self, field) if field in _REFERENCE_KINDS else None


@dataclass(frozen=True)
class IssueTrackerConfig:
    type: str
    host: str = ""
    auth: AuthConfig | None = None
    project_keys: tuple[str, ...] = ()
    link_patterns: tuple[str, ...] = ()
    include_hints: bool = True
    allow_pull_statement: bool = False  # the pull's own text may stand in when no ticket links


@dataclass(frozen=True)
class Resources:
    cpu: str | None = None
    memory: str | None = None


@dataclass(frozen=True)
class EnvironmentConfig:
    dockerfile: str | None = None
    image: str | None = None
    test_cmd: tuple[str, ...] = ()
    log_parser: str = ""
    resources: Resources = Resources()
    test_timeout: timedelta = timedelta(minutes=15)
    report_path: str | None = None
    cache_volumes: tuple[str, ...] = ()
    # The install overlay and its reading (COLLECTOR 5.4, reuse before rebuild). Each is
    # left out of a config's digest (compare=False), so a config that names none of them
    # hashes as it did before they existed: what a record was built under is pinned on
    # the record's own environment, not on the config's digest.
    setup: tuple[str, ...] = dataclasses.field(default=(), compare=False)
    setup_timeout: timedelta = dataclasses.field(default=timedelta(minutes=10), compare=False)
    lockfiles: tuple[str, ...] = dataclasses.field(default=(), compare=False)
    freeze: tuple[str, ...] = dataclasses.field(default=(), compare=False)
    mirror_prefix: str | None = dataclasses.field(default=None, compare=False)


@dataclass(frozen=True)
class PathFilters:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class SnapshotConfig:
    """The git history a task snapshot carries (E6, COLLECTOR 5.2).

    ``history: none`` — the default — exports the tree at ``base_commit`` only, no
    ``.git`` directory, byte-identical to the collector's output before the option
    existed. ``history: shallow`` builds the snapshot as a real git repository whose
    history stops at ``base_commit`` with no remotes, for a harness under test that
    needs git.
    """

    history: str = "none"


@dataclass(frozen=True)
class SourceRetention:
    on_remove: RemovePolicy = RemovePolicy.KEEP


@dataclass(frozen=True)
class SourceConfig:
    id: str
    provider: str
    repo: str
    visibility: str
    tenant: str
    default_branch: str
    issue_tracker: IssueTrackerConfig
    environment: EnvironmentConfig
    snapshot: SnapshotConfig = SnapshotConfig()
    host: str = ""
    api_base_url: str | None = None  # the https API root; the provider's default when None
    data_classification: str = ""
    merge_targets: tuple[str, ...] = ()
    auth: AuthConfig | None = None
    paths: PathFilters = PathFilters()
    test_paths: tuple[str, ...] = ()
    pull_links: tuple[str, ...] = ()
    cutoff_date: date | None = None
    watermark_overlap: timedelta = timedelta(days=7)
    schedule: str | None = None
    acl_read: tuple[str, ...] = ()  # tenants allowed to read the records, or ("*",)
    clone_url: str | None = None
    raw_file_url: str | None = None
    commit_link_patterns: tuple[str, ...] = ()
    retention: SourceRetention = SourceRetention()
    build_failure_as_fail: bool = False
    language: str | None = None  # the repository's language, told to the statement rewriter
    statement_rewriter: tuple[str, ...] = ()  # rewrites a statement the pull's own text stands for
    leak_reject_threshold: int | None = None  # more leaks than this reject as statement_leak


@dataclass(frozen=True)
class Concurrency:
    candidates_per_source: int = 8
    # How many test containers a run keeps going at once; None — left out — is one for every
    # two of the machine's processors.
    containers: int | None = None


# The least a requirements brief may be long, when a config names no other minimum: about
# a sentence, enough to say what the task asks for.
MIN_BRIEF_CHARS = 40


@dataclass(frozen=True)
class ReviewConfig:
    required: bool = True
    mode: str = "human"
    reviewers: int = 1
    min_brief_chars: int = MIN_BRIEF_CHARS


# The most the catalog keeps of refused candidates' test logs in all: a broken setup
# prints a few kilobytes a run, and this holds thousands of candidates' runs.
REJECTION_LOG_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class RetentionConfig:
    rejected_candidates: timedelta = timedelta(days=180)
    clone_cache: timedelta = timedelta(days=14)
    rejection_log_bytes: int = REJECTION_LOG_BYTES


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int = 6


@dataclass(frozen=True)
class RateLimitConfig:
    reserve: int = 100
    max_wait: timedelta = timedelta(minutes=30)


@dataclass(frozen=True)
class CollectorConfig:
    schema_version: int
    collector_version: str
    catalog: str
    concurrency: Concurrency
    flake_runs: int
    flake_policy: str
    review: ReviewConfig
    retention: RetentionConfig
    max_pulls_per_run: int
    retry: RetryConfig
    rate_limit: RateLimitConfig
    sources: tuple[SourceConfig, ...]


# --- validation ------------------------------------------------------------------

_Parse: TypeAlias = Callable[[Any, str, "_Collector"], Any]


@dataclass
class _Collector:
    """Every problem in the document, in the order it was met, so none hides a sibling."""

    items: list[str]

    def add(self, path: str, message: str) -> None:
        self.items.append(f"{path}: {message}")

    def __len__(self) -> int:
        return len(self.items)


def _at(path: str, key: object) -> str:
    return f"{path}.{key}" if path else str(key)


@dataclass(frozen=True)
class _Field:
    name: str
    parse: _Parse
    default: Any = None
    required: bool = False


def _mapping(
    value: Any, path: str, r: _Collector, message: str = "expected a mapping"
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        r.add(path, message)
        return None
    return value


def _fields(
    data: dict[str, Any], path: str, r: _Collector, spec: Sequence[_Field]
) -> dict[str, Any]:
    """Parse the known keys of one mapping in the order they are declared."""
    values: dict[str, Any] = {}
    for field in spec:
        value = data.get(field.name)
        if value is None:
            if field.required:
                r.add(_at(path, field.name), "required")
            values[field.name] = field.default
        else:
            values[field.name] = field.parse(value, _at(path, field.name), r)
    known = {field.name for field in spec}
    for key in data:
        if key not in known:
            r.add(_at(path, key), "unknown key")
    return values


def _shown_value(value: object) -> str:
    """Format a value for an error message. A very large integer cannot be stringified."""
    try:
        return f"{value}"
    except ValueError:
        return "(an integer with too many digits)"


def _string(value: Any, path: str, r: _Collector) -> str | None:
    if not isinstance(value, str):
        r.add(path, "expected a string")
        return None
    return value


def _boolean(value: Any, path: str, r: _Collector) -> bool | None:
    if not isinstance(value, bool):
        r.add(path, "expected a boolean")
        return None
    return value


def _integer(minimum: int) -> _Parse:
    def parse(value: Any, path: str, r: _Collector) -> int | None:
        if type(value) is not int:
            r.add(path, "expected a whole number")
            return None
        if value < minimum:
            r.add(path, f"must be >= {minimum}, got {_shown_value(value)}")
            return None
        return value

    return parse


def _one_of(options: Sequence[str]) -> _Parse:
    def parse(value: Any, path: str, r: _Collector) -> str | None:
        if not isinstance(value, str):
            r.add(path, "expected a string")
        elif value not in options:
            names = ", ".join(options)
            r.add(path, f"unknown value {shown(value)} (expected one of {names})")
        else:
            return value
        return None

    return parse


def _string_list(value: Any, path: str, r: _Collector) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        r.add(path, "expected a list of strings")
        return None
    return tuple(value)


def _regex_list(value: Any, path: str, r: _Collector) -> tuple[str, ...] | None:
    items = _string_list(value, path, r)
    if items is not None:
        for index, pattern in enumerate(items):
            try:
                re.compile(pattern)
            except re.error:
                r.add(f"{path}[{index}]", "invalid regular expression")
    return items


def _duration(value: Any, path: str, r: _Collector) -> timedelta | None:
    if not isinstance(value, str):
        r.add(path, "expected a duration such as '15m' or '7d'")
        return None
    try:
        return parse_duration(value)
    except ValueError as exc:
        r.add(path, str(exc))
        return None


def _date(value: Any, path: str, r: _Collector) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):  # a datetime is a date too
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    r.add(path, "expected an ISO date such as 2025-01-01")
    return None


def _schema_version(value: Any, path: str, r: _Collector) -> int | None:
    # type() rather than ==: True == 1 and 1.0 == 1, and neither names the schema version.
    if type(value) is not int or value != SCHEMA_VERSION:
        r.add(
            path,
            "unsupported value "
            f"{_shown_value(value)} (this collector reads schema version {SCHEMA_VERSION})",
        )
        return None
    return SCHEMA_VERSION


def _version(value: Any, path: str, r: _Collector) -> str | None:
    text = _string(value, path, r)
    if text is not None and _VERSION.fullmatch(text) is None:
        r.add(path, "expected a version such as 1.0.0")
        return None
    return text


def _catalog(value: Any, path: str, r: _Collector) -> str | None:
    if not isinstance(value, str):
        r.add(path, "expected a file:// URI with an absolute path")
        return None
    try:
        uri = urlsplit(value)
    except ValueError:  # a bracketed host that never closes, for instance
        r.add(path, "expected a file:// URI with an absolute path")
        return None
    scheme = uri.scheme.lower()
    if scheme not in ("", "file"):
        r.add(path, f"'{scheme}' catalogs are not supported in the MVP (expected a file:// URI)")
        return None
    if not value.startswith("file://") or not uri.path.startswith("/"):
        r.add(path, "expected a file:// URI with an absolute path")
        return None
    if uri.netloc:  # file://host/x names another machine; the catalog is a local path
        r.add(path, "a file:// URI must not name a host (write file:///path)")
        return None
    return value


def _api_base_url(value: Any, path: str, r: _Collector) -> str | None:
    """An https API root (E3): a host, and no userinfo, query, fragment or trailing
    slash — the provider joins endpoint paths onto it, so its shape is pinned here.
    The refusal is one fixed line: it quotes nothing from the value."""
    text = _string(value, path, r)
    if text is None:
        return None
    if _api_base_problem(text) is not None:
        r.add(path, _API_BASE_MESSAGE)
        return None
    return text


def _report_path(value: Any, path: str, r: _Collector) -> str | None:
    """Where inside the container the test command writes its report: an absolute path
    outside the tree the runner mounts. The refusal is one fixed line: it quotes nothing
    from the value."""
    text = _string(value, path, r)
    if text is None:
        return None
    if not _names_a_file_outside_the_tree(text):
        r.add(path, _REPORT_PATH_MESSAGE)
        return None
    return text


_REPORT_PATH_MESSAGE = (
    "expected an absolute path in the container, outside /work, with no '..' "
    "and no control character"
)


def _names_a_file_outside_the_tree(text: str) -> bool:
    """Whether ``text`` names a file a run's report can be read from: absolute, with no
    control character, climbing nowhere, and not under ``/work``. The tree is mounted
    there, and it is the one place a run shares with what came before it: a report left
    in it would be read as this run's. A doubled leading slash is read as one, as
    Linux reads it."""
    parts = [part for part in text.split("/") if part]
    return (
        text.startswith("/")
        and not any(ord(char) < 32 or char == "\x7f" for char in text)
        and ".." not in parts
        and parts[:1] != ["work"]
    )


_CACHE_MESSAGE = (
    "expected a list of absolute paths in the container, outside /work and not / itself, "
    "with no '..', no ':' and no control character"
)


def _cache_paths(value: Any, path: str, r: _Collector) -> tuple[str, ...] | None:
    """The paths in the container a source's containers keep between runs
    (``environment.cache_volumes``): each a place a volume can be mounted where nothing else
    would be hidden by it. The refusal of a place is one fixed line, quoting nothing from the
    value; a path is quoted only to say it is listed twice."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        r.add(path, _CACHE_MESSAGE)
        return None
    if any(not _names_a_cache_path(item) for item in value):
        r.add(path, _CACHE_MESSAGE)
        return None
    seen: set[str] = set()
    for item in value:
        if item in seen:
            r.add(path, f"{item} is listed twice")
        seen.add(item)
    return tuple(value)


def _setup_command(value: Any, path: str, r: _Collector) -> tuple[str, ...] | None:
    """The words of the install overlay (``environment.setup``), at least one of them:
    a setup of no word installs nothing, so it is refused."""
    words = _string_list(value, path, r)
    if words is not None and words == ():
        r.add(path, "must contain at least one argument")
        return None
    return words


_MIRROR_MESSAGE = (
    "expected an http:// or https:// URL with a host, and no userinfo, query, fragment,"
    " whitespace or control character, ending in /"
)


def _mirror_prefix(value: Any, path: str, r: _Collector) -> str | None:
    """An internal mirror prefix (``environment.mirror_prefix``): an ``http`` or
    ``https`` URL with a host and no userinfo, query, fragment, whitespace or control
    character, ending in ``/`` — a value that looks like a credential is refused as every
    config value is. The refusal is one fixed line: it quotes nothing from the value."""
    text = _string(value, path, r)
    if text is None:
        return None
    if looks_like_credential(text) or _mirror_problem(text) is not None:
        r.add(path, _MIRROR_MESSAGE)
        return None
    return text


def _mirror_problem(text: str) -> str | None:
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
    except ValueError:
        return _MIRROR_MESSAGE
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return _MIRROR_MESSAGE
    if "@" in parts.netloc or parts.query or parts.fragment:
        return _MIRROR_MESSAGE
    if not text.endswith("/") or any(
        ord(char) < 32 or char == "\x7f" or char.isspace() for char in text
    ):
        return _MIRROR_MESSAGE
    return None


def _names_a_cache_path(text: str) -> bool:
    """Whether ``text`` names a directory a volume can be mounted at in a container: absolute,
    spelled as one path (no doubled or trailing slash), with no control character in it,
    climbing nowhere, with no colon, and neither the root nor under ``/work``. The root would
    hide the image, the tree is mounted at ``/work`` and a volume there would hide a
    candidate's files, and a colon is what separates a volume from its path in a mount."""
    parts = text.split("/")
    return (
        text.startswith("/")
        and all(parts[1:])
        and ".." not in parts
        and parts[1] != "work"
        and ":" not in text
        and not any(ord(char) < 32 or char == "\x7f" for char in text)
    )


_API_BASE_MESSAGE = (
    "expected an https:// URL with a host, and no userinfo, query, fragment or trailing slash"
)


def _api_base_problem(text: str) -> str | None:
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
    except ValueError:  # a bracketed host that never closes, for instance
        return _API_BASE_MESSAGE
    if parts.scheme.lower() != "https" or not hostname:
        return _API_BASE_MESSAGE
    if "@" in parts.netloc or parts.query or parts.fragment or text.endswith("/"):
        return _API_BASE_MESSAGE
    return None


def _cron(value: Any, path: str, r: _Collector) -> str | None:
    text = _string(value, path, r)
    if text is not None and len(text.split()) != 5:
        r.add(path, "expected a cron expression with 5 fields")
        return None
    return text


def _block(cls: type, spec: Sequence[_Field]) -> _Parse:
    def parse(value: Any, path: str, r: _Collector) -> Any:
        data = _mapping(value, path, r)
        return None if data is None else cls(**_fields(data, path, r, spec))

    return parse


# --- credentials -----------------------------------------------------------------

_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# Reference key -> the kind of secret it names.
_REFERENCE_KINDS = {
    "token_env": "env",
    "username_env": "env",
    "token_file": "file",
    "token_secret": "vault",
}
# The reference fields of each method, as the spec lists them.
_METHOD_FIELDS = {
    "none": (),
    "token": ("token_env", "token_file", "token_secret"),
    "basic": ("username_env", "token_env"),
    "app": ("app_id_env", "installation_id", "private_key_secret"),
}
_KNOWN_KEYS = {"method", "use_source_auth"} | {
    key for keys in _METHOD_FIELDS.values() for key in keys
}
_UNEXPECTED_KEY = (
    "unexpected key; auth holds credential references (method, token_env, ...) and never a value"
)
_NOT_ENV = (
    "secret kind '{}' is not supported in the MVP "
    "(reference an environment variable with token_env)"
)
_NOT_AN_ENV_NAME = (
    "expected an environment variable name (names only: credential values never belong in config)"
)


def _auth(value: Any, path: str, r: _Collector, *, tracker: bool) -> AuthConfig | None:
    """Parse one ``auth`` block; ``tracker`` selects the rules of ``issue_tracker.auth``."""
    data = _mapping(value, path, r)
    if data is None:
        return None

    if not tracker and "use_source_auth" in data:
        r.add(_at(path, "use_source_auth"), "only issue_tracker.auth may reuse the host credential")
        return None
    reuse = data.get("use_source_auth")
    if "use_source_auth" in data and not isinstance(reuse, bool):
        r.add(_at(path, "use_source_auth"), "expected a boolean")
        return None
    if tracker and reuse is True:
        if len(data) > 1:
            r.add(path, "use_source_auth cannot be combined with method")
            return None
        return AuthConfig(method=None, use_source_auth=True)

    if data.get("method") is None:
        r.add(_at(path, "method"), "required")
        return None
    method = _one_of(AUTH_METHODS)(data["method"], _at(path, "method"), r)
    if method is None:
        return None
    if method == "app":
        r.add(_at(path, "method"), "method 'app' is not supported in the MVP")
        return None

    before = len(r)
    for key in data:
        if key in ("method", "use_source_auth"):
            continue
        if key not in _KNOWN_KEYS:
            r.add(_at(path, key), _UNEXPECTED_KEY)
        elif key not in _METHOD_FIELDS[method]:
            r.add(_at(path, key), f"not a reference field of method {method!r}")
    if len(r) > before:
        return None  # the combination rule would only repeat what the keys already said

    if method == "token":
        present = [key for key in _METHOD_FIELDS["token"] if key in data]
        if len(present) != 1:
            where = _at(path, present[-1]) if present else path
            r.add(where, "method 'token' takes exactly one of token_env, token_file, token_secret")
            return None
    elif method == "basic" and not {"username_env", "token_env"} <= data.keys():
        r.add(path, "method 'basic' requires username_env and token_env")
        return None

    refs = {
        key: _reference(key, data[key], _at(path, key), r, path) if key in data else None
        for key in _METHOD_FIELDS[method]
    }
    return AuthConfig(
        method=method,
        token_env=refs.get("token_env"),
        token_file=refs.get("token_file"),
        token_secret=refs.get("token_secret"),
        username_env=refs.get("username_env"),
    )


def _reference(key: str, item: Any, path: str, r: _Collector, block: str) -> SecretRef | None:
    kind = _REFERENCE_KINDS[key]
    if not isinstance(item, str):
        r.add(path, "expected a string")
    elif kind != "env":
        r.add(path, _NOT_ENV.format(kind))
    elif not _ENV_NAME.fullmatch(item) or looks_like_credential(item):
        r.add(path, _NOT_AN_ENV_NAME)
    else:
        return SecretRef(kind, item, path=block, field=key)
    return None


# --- sources ---------------------------------------------------------------------


def _raw(value: Any, path: str, r: _Collector) -> Any:
    """Pass a value through; _readers checks it together with its sibling."""
    return value


def _host_auth(value: Any, path: str, r: _Collector) -> AuthConfig | None:
    return _auth(value, path, r, tracker=False)


def _tracker_auth(value: Any, path: str, r: _Collector) -> AuthConfig | None:
    return _auth(value, path, r, tracker=True)


def _policy(value: Any, path: str, r: _Collector) -> RemovePolicy | None:
    name = _one_of(("keep", "retire", "purge"))(value, path, r)
    return None if name is None else RemovePolicy(name)


_RESOURCES_SPEC = (
    _Field("cpu", _cpu),
    _Field("memory", _memory),
)
_ENVIRONMENT_SPEC = (
    _Field("dockerfile", _string),
    _Field("image", _string),
    _Field("test_cmd", _string_list, required=True),
    _Field("log_parser", _string),
    _Field("resources", _block(Resources, _RESOURCES_SPEC), Resources()),
    _Field("test_timeout", _duration, timedelta(minutes=15)),
    _Field("report_path", _report_path),
    _Field("cache_volumes", _cache_paths, ()),
    _Field("setup", _setup_command, ()),
    _Field("setup_timeout", _duration, timedelta(minutes=10)),
    _Field("lockfiles", _string_list, ()),
    _Field("freeze", _setup_command, ()),
    _Field("mirror_prefix", _mirror_prefix, None),
)
_SNAPSHOT_SPEC = (_Field("history", _one_of(SNAPSHOT_HISTORIES), "none"),)
_TRACKER_SPEC = (
    _Field("type", _one_of(TRACKER_TYPES), required=True),
    _Field("host", _string),
    _Field("auth", _tracker_auth),
    _Field("project_keys", _string_list, ()),
    _Field("link_patterns", _regex_list, ()),
    _Field("include_hints", _boolean, True),
    _Field("allow_pull_statement", _boolean, False),
)
_PATHS_SPEC = (
    _Field("include", _string_list, ()),
    _Field("exclude", _string_list, ()),
)
_SOURCE_RETENTION_SPEC = (_Field("on_remove", _policy, RemovePolicy.KEEP),)


def _environment(value: Any, path: str, r: _Collector) -> EnvironmentConfig | None:
    data = _mapping(value, path, r)
    if data is None:
        return None
    if "test_parallelism" in data:
        # Read from the first version on, and by nothing that runs a test.
        r.add(
            _at(path, "test_parallelism"),
            "no longer a setting: nothing ever read it; how many test containers a run keeps"
            " at once is concurrency.containers",
        )
        data = {key: item for key, item in data.items() if key != "test_parallelism"}
    values = _fields(data, path, r, _ENVIRONMENT_SPEC)
    if values["test_cmd"] == ():  # None means the list itself was malformed
        r.add(_at(path, "test_cmd"), "must contain at least one argument")
    mirror = values["mirror_prefix"]
    for name in ("setup", "freeze"):
        words = values[name] or ()
        for word in words:
            if "{credential}" in word:
                r.add(
                    _at(path, name),
                    "a word may not name {credential}: no credential reaches these commands",
                )
                break
        if mirror is None and any("{mirror}" in word for word in words):
            r.add(
                _at(path, name),
                "'{mirror}' needs environment.mirror_prefix, which this source does not name",
            )
    return EnvironmentConfig(**values)


_SOURCE_SPEC = (
    _Field("id", _string, required=True),
    _Field("provider", _one_of(PROVIDERS), required=True),
    _Field("host", _string),
    _Field("api_base_url", _api_base_url),
    _Field("repo", _string, required=True),
    _Field("visibility", _one_of(VISIBILITIES), required=True),
    _Field("data_classification", _string),
    _Field("default_branch", _string, required=True),
    _Field("merge_targets", _string_list, ()),
    _Field("auth", _host_auth),
    _Field("paths", _block(PathFilters, _PATHS_SPEC), PathFilters()),
    _Field("test_paths", _string_list, ()),
    _Field("pull_links", _regex_list, ()),
    _Field("issue_tracker", _block(IssueTrackerConfig, _TRACKER_SPEC), required=True),
    _Field("environment", _environment, required=True),
    _Field("snapshot", _block(SnapshotConfig, _SNAPSHOT_SPEC), SnapshotConfig()),
    _Field("cutoff_date", _date),
    _Field("watermark_overlap", _duration, timedelta(days=7)),
    _Field("schedule", _cron),
    _Field("clone_url", _string),
    _Field("raw_file_url", _string),
    _Field("commit_link_patterns", _string_list, ()),
    _Field("retention", _block(SourceRetention, _SOURCE_RETENTION_SPEC), SourceRetention()),
    _Field("build_failure_as_fail", _boolean, False),
    _Field("language", _string),
    _Field("statement_rewriter", _string_list, ()),
    _Field("leak_reject_threshold", _integer(0)),
    _Field("tenant", _raw, required=True),  # checked with acl.read, see _readers
    _Field("acl", _raw),
)


def _readers(values: dict[str, Any], path: str, r: _Collector) -> None:
    """Check ``tenant`` and ``acl.read``: a tenant name, and "*" or a list of tenant names."""
    tenant = values["tenant"]
    if tenant is not None and not isinstance(tenant, str):
        r.add(_at(path, "tenant"), "expected a string")
    acl = values.pop("acl")
    values["acl_read"] = ()
    if acl is None:
        return
    if not isinstance(acl, dict):
        r.add(_at(path, "acl"), "expected a mapping")
        return
    for key in acl:
        if key != "read":
            r.add(_at(path, f"acl.{key}"), "unknown key")
    read = acl.get("read", ())
    if read == "*":
        values["acl_read"] = ("*",)
    elif isinstance(read, list) and all(isinstance(item, str) for item in read):
        values["acl_read"] = tuple(read)
    else:
        r.add(_at(path, "acl.read"), 'expected "*" or a list of tenant names')


def _source_rules(data: dict[str, Any], values: dict[str, Any], path: str, r: _Collector) -> None:
    """Rules that relate fields of one source to each other."""
    environment = values["environment"]
    if environment is not None and (environment.dockerfile is None) == (environment.image is None):
        r.add(_at(path, "environment"), "exactly one of dockerfile, image is required")
    if data.get("statement_rewriter") == []:  # None means the list itself was malformed
        r.add(_at(path, "statement_rewriter"), "must contain at least one argument")

    # An auth block that was rejected left ``auth`` as None; it is not reported again here.
    auth, visibility = values["auth"], values["visibility"]
    restricted = visibility in _CLOSED_VISIBILITIES
    if restricted and data.get("auth") is None:  # absent, or explicitly null
        r.add(_at(path, "auth"), f"required for a {visibility} repository")
    if restricted and auth is not None and auth.method == "none":
        r.add(
            _at(path, "auth.method"),
            f"method 'none' is not allowed for a {visibility} repository",
        )

    tracker_auth = None if values["issue_tracker"] is None else values["issue_tracker"].auth
    names_credential = "auth" in data and auth is not None and auth.method != "none"
    if tracker_auth is not None and tracker_auth.use_source_auth and not names_credential:
        r.add(
            _at(path, "issue_tracker.auth.use_source_auth"),
            "the host source names no credential to reuse",
        )

    # A jira tracker (E11) names its Cloud site by its bare host and authenticates
    # basically, on its own: the rules live in one place of their own. A sibling whose
    # own block was rejected is None here and is not judged again.
    if values["issue_tracker"] is not None and values["issue_tracker"].type == "jira":
        _jira_tracker_rules(data, values["issue_tracker"], _at(path, "issue_tracker"), r)

    # A tracker that reuses the source's credential must sit on the source's own host
    # (E1): ``use_source_auth`` hands the host's bearer token to the tracker's client,
    # and a tracker on another host would carry it to a machine the source's host rule
    # never named. The rule binds the tracker E1 wires — the one whose client would
    # carry the token; the other types' reuse semantics arrive with their adapters
    # (E11). One host is compared the identity way — no scheme, no case, no port; an
    # omitted host is its provider's default.
    base, host, provider = values["api_base_url"], values["host"], values["provider"]
    tracker = values["issue_tracker"]
    if (
        tracker is not None
        and tracker.type == "github_issues"
        and tracker_auth is not None
        and tracker_auth.use_source_auth
        and tracker.host
        and provider is not None
        and not ("host" in data and host is None)
    ):
        source_host = host or default_host(provider)
        if host_identity(tracker.host) != host_identity(source_host):
            where = source_host or "its provider's default host"
            r.add(
                _at(path, "issue_tracker.auth.use_source_auth"),
                f"the tracker's host {tracker.host!r} is not the source's ({where}); "
                "the source's credential must not leave its host",
            )

    # An api_base_url serves one host: the source's own. A base on another host would
    # send the repository's records — and its bearer token — to a machine the source's
    # host rule never named, so the load refuses it (E3). The comparison lowercases and
    # drops a scheme, and compares the port as written; a source with no host collects
    # from its provider's default. One base is exempt: github.com's records are served
    # by the official API root api.github.com, not by https://github.com, so exactly
    # that root — https, api.github.com, no port — binds to a github.com source, and to
    # no other host's source. A provider without a default names no host to bind
    # to, and a sibling that was already rejected is not judged again: its own problem
    # is already reported.
    if base is None or provider is None or ("host" in data and host is None):
        return
    expected = _api_base_host(host or default_host(provider))
    served_by = urlsplit(base).netloc.lower()
    if (
        expected
        and served_by != expected
        and not (expected == "github.com" and served_by == "api.github.com")
    ):
        r.add(
            _at(path, "api_base_url"),
            f"expected an https:// URL on {expected} (the source's host)",
        )


def _names_a_site(text: str) -> bool:
    """Whether ``text`` is a bare site name: no scheme, path, userinfo, query, fragment
    or port, no bracket or backslash — a bracket is where the URL reader looks for an
    IPv6 literal, and it fails on a lone one — and no whitespace or control character.
    The API root is built by joining endpoint paths onto it, so its shape is pinned
    here."""
    return not any(character in text for character in "/:?@#[]\\") and all(
        not character.isspace() and " " <= character <= "~" for character in text
    )


def _jira_tracker_rules(
    data: dict[str, Any], tracker: IssueTrackerConfig, path: str, r: _Collector
) -> None:
    """The rules of a ``type: jira`` tracker (E11): the host names the Cloud site as a
    bare name, and the tracker authenticates with its own basic credential or not at
    all — the host's bearer token must not leave its host. Anonymous is allowed: a
    public project's tickets need no credential."""
    block = data.get("issue_tracker")
    host = block.get("host") if isinstance(block, dict) else None
    if isinstance(host, str) and host:
        if not _names_a_site(host):
            r.add(
                _at(path, "host"),
                "expected the site's bare host name,"
                " and no scheme, path, userinfo, query, fragment, port, bracket or backslash",
            )
    else:
        r.add(_at(path, "host"), "required for the jira tracker")
    auth = tracker.auth
    if auth is None:
        return
    if auth.method == "token":
        r.add(
            _at(path, "auth.method"),
            "the jira tracker authenticates with method 'basic': username_env and token_env",
        )
    if auth.use_source_auth:
        r.add(
            _at(path, "auth.use_source_auth"),
            "the jira tracker cannot reuse the host credential:"
            " the host's bearer token must not leave its host",
        )


def _source(value: Any, path: str, r: _Collector) -> SourceConfig | None:
    data = _mapping(value, path, r)
    if data is None:
        return None
    values = _fields(data, path, r, _SOURCE_SPEC)
    _readers(values, path, r)
    _source_rules(data, values, path, r)
    return SourceConfig(**values)


def _host_identity(host: str) -> str:
    """The comparison spelling of a host: no scheme, no ``:port``, no case — one host
    spelled ``HTTPS://GitHub.com:443`` and spelled ``github.com`` is one host."""
    text = host.strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    head, sep, tail = text.rpartition(":")
    if sep and tail.isdigit():
        text = head
    return text.rstrip("/")


def host_identity(host: str) -> str:
    """The comparison spelling of a host for rules outside this module (E1: the
    tracker's credential host binding) — the same spelling :func:`_host_identity` uses."""
    return _host_identity(host)


def _api_base_host(host: str) -> str:
    """The comparison spelling of the host an api_base_url must be served by: no
    scheme, no case, the port as written — ``ghe.example.com`` and
    ``ghe.example.com:8443`` are different endpoints, not spellings of one."""
    text = host.strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    return text.rstrip("/")


def _repo_identity(repo: str) -> str:
    """The comparison spelling of a repository: no case — ``Acme/X`` and ``acme/x``
    are one repository on every host the adapters serve."""
    return repo.strip().lower()


def _sources(value: Any, path: str, r: _Collector) -> tuple[SourceConfig, ...]:
    if not isinstance(value, list):
        r.add(path, "expected a list")
        return ()
    sources: list[SourceConfig] = []
    first_seen: dict[str, str] = {}
    first_host: dict[tuple[str, str], tuple[str, str, str]] = {}
    for index, item in enumerate(value):
        at = f"{path}[{index}]"
        source = _source(item, at, r)
        if source is None:
            continue
        if source.id in first_seen:
            r.add(
                _at(at, "id"),
                f"duplicate source id {source.id!r} (already defined at {first_seen[source.id]})",
            )
        else:
            first_seen[source.id] = at
        # One repository collected from two hosts — or under two API bases — would give
        # one repository two identities and two watermarks; the hosts must agree
        # (Gauntlet #29 design call, 2 Dec 2026).
        # The comparison spells host and repository their identity way: no case, no
        # scheme, no port — a difference in spelling is not a difference of identity,
        # in either direction. A source whose repository was rejected has no identity
        # to compare; its own problems are already reported.
        host = source.host or default_host(source.provider)
        base = source.api_base_url or ""
        if source.repo is None:
            sources.append(source)
            continue
        repo_key = (source.provider, _repo_identity(source.repo))
        earlier = first_host.get(repo_key)
        if earlier is not None and _host_identity(earlier[0]) != _host_identity(host):
            where = earlier[0] or "its provider's default host"
            r.add(
                _at(at, "repo"),
                f"repository {source.repo!r} is already collected from {where} "
                f"by source {earlier[1]!r}; one repository must not be collected from two hosts",
            )
        elif earlier is not None and earlier[2] != base:
            where = earlier[0] or "its provider's default host"
            earlier_base = (
                f"with the API base {earlier[2]!r}"
                if earlier[2]
                else "with its provider's default API base"
            )
            r.add(
                _at(at, "repo"),
                f"repository {source.repo!r} is already collected from {where} "
                f"{earlier_base} by source {earlier[1]!r}; "
                "one repository must not be collected from two API bases",
            )
        elif earlier is None:
            first_host[repo_key] = (host, source.id, base)
        sources.append(source)
    return tuple(sources)


# --- the document ----------------------------------------------------------------

_CONCURRENCY_SPEC = (
    _Field("candidates_per_source", _integer(1), 8),
    _Field("containers", _integer(1)),
)


def _concurrency(value: Any, path: str, r: _Collector) -> Concurrency | None:
    """The ``concurrency`` block. ``sources`` is refused: it was read into the config from the
    first version on, and nothing that collects ever read it."""
    data = _mapping(value, path, r)
    if data is None:
        return None
    if "sources" in data:
        r.add(
            _at(path, "sources"),
            "no longer a setting: nothing ever read it; how many of a source's candidates are"
            " taken at once is concurrency.candidates_per_source",
        )
        data = {key: item for key, item in data.items() if key != "sources"}
    return Concurrency(**_fields(data, path, r, _CONCURRENCY_SPEC))


_REVIEW_SPEC = (
    _Field("required", _boolean, True),
    _Field("mode", _one_of(REVIEW_MODES), "human"),
    _Field("reviewers", _integer(1), 1),
    _Field("min_brief_chars", _integer(1), MIN_BRIEF_CHARS),
)
_RETENTION_SPEC = (
    _Field("rejected_candidates", _duration, timedelta(days=180)),
    _Field("clone_cache", _duration, timedelta(days=14)),
    _Field("rejection_log_bytes", _integer(0), REJECTION_LOG_BYTES),
)
_RETRY_SPEC = (_Field("max_attempts", _integer(1), 6),)
_RATE_LIMIT_SPEC = (
    _Field("reserve", _integer(0), 100),
    _Field("max_wait", _duration, timedelta(minutes=30)),
)
_DOCUMENT_SPEC = (
    _Field("schema_version", _schema_version, required=True),
    _Field("collector_version", _version, required=True),
    _Field("catalog", _catalog, required=True),
    _Field("concurrency", _concurrency, Concurrency()),
    _Field("flake_runs", _integer(1), 3),
    _Field("flake_policy", _one_of(FLAKE_POLICIES), "instance"),
    _Field("review", _block(ReviewConfig, _REVIEW_SPEC), ReviewConfig()),
    _Field("retention", _block(RetentionConfig, _RETENTION_SPEC), RetentionConfig()),
    _Field("max_pulls_per_run", _integer(1), 500),
    _Field("retry", _block(RetryConfig, _RETRY_SPEC), RetryConfig()),
    _Field("rate_limit", _block(RateLimitConfig, _RATE_LIMIT_SPEC), RateLimitConfig()),
    _Field("sources", _sources, required=True),
)


def _version_tuple(text: str | None) -> tuple[int, ...] | None:
    match = (
        None if text is None else _VERSION.match(text)
    )  # a prefix: a build may carry a pre-release suffix
    return tuple(int(part) for part in match.group().split(".")) if match else None


def _comparable(version: tuple[int, ...], other: tuple[int, ...]) -> tuple[int, ...]:
    return version + (0,) * (len(other) - len(version))


def _review_rules(values: dict[str, Any], r: _Collector) -> None:
    """Auto-admit runs without a reviewer, so it needs review off and nothing private.

    ``mode: auto`` with ``required`` left at its default is reported as ``review.required``
    (the explicit default would admit without review); a private or held_out source is
    reported as ``review.mode``, naming the sources that close it (Q3, COLLECTOR 12).
    """
    review = values["review"]
    if review is None or review.mode != "auto":
        return
    if review.required:
        r.add("review.required", "must be false when review.mode is auto")
    closed = [
        f"{source.id} ({source.visibility})"
        for source in values["sources"]
        if source.visibility in _CLOSED_VISIBILITIES
    ]
    if closed:
        r.add(
            "review.mode",
            "mode auto requires every source to be public (" + ", ".join(closed) + ")",
        )


def build_config(
    data: Any, running_version: str = __version__, origin: str = ""
) -> CollectorConfig:
    """Validate an already loaded document; raise ConfigError listing every problem."""
    r = _Collector([])
    if not isinstance(data, dict):
        raise ConfigError(
            [
                f"{origin}: expected a mapping at the root"
                if origin
                else "expected a mapping at the root"
            ]
        )
    values = _fields(data, "", r, _DOCUMENT_SPEC)
    _review_rules(values, r)

    required_text = values["collector_version"]
    required = _version_tuple(required_text)
    running = _version_tuple(running_version)
    if required and running and _comparable(required, running) > _comparable(running, required):
        r.add(
            "collector_version",
            f"this config requires collector {required_text}, "
            "which is newer than the running build",
        )
    if r.items:
        raise ConfigError(r.items)
    return CollectorConfig(**values)
