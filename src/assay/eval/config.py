"""Loader and validator for assay-eval.yaml."""

from __future__ import annotations

import hashlib
import math
import re
import string
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlsplit

from assay.config.duration import parse_duration
from assay.config.errors import ConfigError
from assay.config.loader import parse_yaml, read_config_text
from assay.config.redact import looks_like_credential, shown
from assay.docker import pinned_ref
from assay.eval.types import (
    DEFAULT_PROMPT_TEMPLATE,
    DEFAULT_PROTECTED_GLOBS,
    ArmSpec,
    BudgetSpec,
    CredentialSpec,
    EvalConfig,
    GatewayConfig,
    GradingSpec,
    HarnessSpec,
    OpenShellSpec,
    PatchSpec,
    PromptSpec,
    ReplaySpec,
    SampleSpec,
    SandboxConfig,
    StatsSpec,
    TasksSpec,
    TreesSpec,
    UpstreamSpec,
    canonical_json,
)

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROVIDER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ARM_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_MEMORY = re.compile(r"^([1-9][0-9]*)([mgMG])$")
_PARAM_FIELD = re.compile(r"^param\.[A-Za-z_][A-Za-z0-9_-]*$")
_FIXED_PLACEHOLDERS = frozenset(
    {"prompt", "prompt_file", "model", "workdir", "base_url", "credential", "bundle_dir"}
)
# What the prompt template is filled with, for each trial (``trial.render_prompt``).
_PROMPT_FIELDS = frozenset({"workdir", "problem_statement"})
_TOP_KEYS = frozenset(
    {
        "schema_version",
        "catalog",
        "collector_config",
        "workdir",
        "tasks",
        "prompt",
        "epochs",
        "max_parallel",
        "budget",
        "sandbox",
        "trees",
        "patch",
        "grading",
        "credentials",
        "gateway",
        "stats",
        "replay",
        "harnesses",
        "arms",
    }
)


def load_eval_config(path: Path | str) -> EvalConfig:
    """The config in the file at ``path``.

    What the file leaves out for the run to decide, the config says so: ``max_parallel``
    is 0 where the file says nothing of how many trials run at once, and on the OpenShell
    backend its limit is 8 where the file says nothing of that — the most that was measured
    at once on one gateway. A document handed to :func:`parse_eval_config` in code keeps
    the defaults of the types. The config says the path it was read from, as it was given,
    and that is all the path is to it: no part of what the config says.
    """
    p = Path(path)
    doc = parse_yaml(read_config_text(p), p.name)
    config = replace(parse_eval_config(doc), given_path=str(path))
    if not isinstance(doc, Mapping):
        return config
    if "max_parallel" not in doc:
        config = replace(config, max_parallel=0)
    sandbox = doc.get("sandbox")
    block = sandbox.get("openshell") if isinstance(sandbox, Mapping) else None
    unsaid = not isinstance(block, Mapping) or "max_parallel" not in block
    if config.sandbox.backend == "openshell" and unsaid:
        limit = replace(config.sandbox.openshell, max_parallel=8)
        config = replace(config, sandbox=replace(config.sandbox, openshell=limit))
    return config


def eval_config_hash(config: EvalConfig) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(config).encode("utf-8")).hexdigest()


def config_hash_without_budget(config: EvalConfig) -> str:
    """The config's hash with its budget left out: what the run *is*, not when it stops.

    Two configs with the same hash here decide the same trials the same way, so one can
    resume the other's run whatever either's budget; the budget only says when to stop.
    The budget is compared separately, since a resume may raise a cap but not lower one.
    """
    unbudgeted = replace(config, budget=BudgetSpec(max_trials=0, max_wall_hours=0.0))
    return eval_config_hash(unbudgeted)


def budget_is_no_stricter(new: BudgetSpec, old: BudgetSpec) -> str | None:
    """None when every cap in ``new`` is at least as permissive as in ``old``, else the
    caps that are lower, by name and comma-joined. A cap absent from ``old`` was never
    enforced, so any value for it in ``new`` is allowed."""
    lowered = []
    if new.max_trials < old.max_trials:
        lowered.append("max_trials")
    if new.max_wall_hours < old.max_wall_hours:
        lowered.append("max_wall_hours")
    for name in ("max_tokens", "max_tokens_per_trial"):
        before, after = getattr(old, name), getattr(new, name)
        if before is not None and (after is None or after < before):
            lowered.append(name)
    return ", ".join(lowered) or None


def _is_int(v: object) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


def _a_name(text: str) -> bool:
    """Whether ``text`` is a plain name, as a placeholder's or a server's is written, and
    no credential: nothing a known prefix or a mixed case marks; a letter or an underscore,
    then letters, digits, `_` and `-` in words of at most twenty-four characters joined by
    dots; and never four digits together. A name is said as written in a message only where
    it is one: a token pasted where a name belongs is not told from a name by its prefix
    alone."""
    return (
        not looks_like_credential(text)
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,23}(\.[A-Za-z_][A-Za-z0-9_-]{0,23})*", text)
        is not None
        and re.search(r"\d{4,}", text) is None
    )


def _is_num(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class _V:
    """Validation accumulator collecting dotted-path config problems."""

    def __init__(self) -> None:
        self.probs: list[str] = []

    def err(self, path: str, msg: str) -> None:
        # A key is the user's to write, and a token may be pasted for one: in the path of a
        # problem it is said as `str`, and its place is still named.
        shown = ".".join("str" if looks_like_credential(one) else one for one in path.split("."))
        self.probs.append(f"{shown}: {msg}" if path else msg)

    def mapping(
        self, v: object, path: str, allowed: frozenset[str] | None = None
    ) -> Mapping[str, Any] | None:
        if not isinstance(v, Mapping):
            self.err(path, "expected a mapping")
            return None
        if any(not isinstance(k, str) for k in v):
            self.err(path, "mapping keys must be strings")
            return None
        if allowed is not None:
            for k in v:
                if k not in allowed:
                    self.err(f"{path}.{k}" if path else k, "unknown key")
        return v

    def text(self, v: object, path: str, *, allow_empty: bool = False) -> str | None:
        if not isinstance(v, str) or (not allow_empty and not v.strip()):
            self.err(path, "expected a string" if allow_empty else "expected a non-empty string")
            return None
        return v

    def choice(self, v: object, path: str, options: tuple[str, ...], default: str) -> str:
        if v not in options:
            self.err(path, f"expected one of {', '.join(options)}")
            return default
        return str(v)

    def int_min(self, v: object, path: str, minimum: int, default: int) -> int:
        if not _is_int(v) or v < minimum:
            self.err(path, f"expected an integer >= {minimum}")
            return default
        return v

    def pos_float(self, v: object, path: str, default: float) -> float:
        # Finite as well as positive: an infinite value is no cap, and NaN compares false
        # against everything, so a deadline computed from it can never be reached.
        if not _is_num(v) or not math.isfinite(v) or v <= 0:
            self.err(path, "expected a positive finite number")
            return default
        return float(v)

    def flag(self, v: object, path: str, default: bool = False) -> bool:
        if not isinstance(v, bool):
            self.err(path, "expected a boolean")
            return default
        return v

    def dur(self, v: object, path: str, default: timedelta) -> timedelta:
        if not isinstance(v, str):
            self.err(path, "expected a duration string such as '30m'")
            return default
        try:
            return parse_duration(v)
        except ValueError as exc:
            self.err(path, str(exc))
            return default

    def str_list(self, v: object, path: str, *, non_empty: bool = False) -> tuple[str, ...]:
        if not isinstance(v, list):
            self.err(path, "expected a list of strings")
            return ()
        out = [s for i, item in enumerate(v) if (s := self.text(item, f"{path}[{i}]")) is not None]
        if non_empty and not out:
            self.err(path, "must not be empty")
        return tuple(out)

    def tool_map(self, raw: object, path: str) -> tuple[tuple[str, str], ...]:
        """A map of a server's strings — its environment, or the headers it is reached with —
        each name and each value as :meth:`tool` reads one. A value that looks like a credential
        is refused, as :meth:`str_map` refuses one."""
        m = self.mapping(raw, path)
        if m is None:
            return ()
        out: list[tuple[str, str]] = []
        for key, value in sorted(m.items()):
            named = self.tool(key, f"{path}.{key}")
            said = self.tool(value, f"{path}.{key}", allow_empty=True)
            if named is None or said is None:
                continue
            if looks_like_credential(said):
                self.err(f"{path}.{key}", "value looks like a credential")
                continue
            out.append((named, said))
        return tuple(out)

    def str_map(
        self, v: object, path: str, *, check_placeholders: bool = False
    ) -> tuple[tuple[str, str], ...]:
        m = self.mapping(v, path)
        if m is None:
            return ()
        out: list[tuple[str, str]] = []
        for k, val in sorted(m.items()):
            s = self.text(val, f"{path}.{k}", allow_empty=True)
            if s is None:
                continue
            if looks_like_credential(s):
                self.err(f"{path}.{k}", "value looks like a credential (use a reference)")
                continue
            if check_placeholders:
                self.placeholders(s, f"{path}.{k}")
            out.append((k, s))
        return tuple(out)

    def words(self, raw: object, path: str, *, to_a_file: bool = False) -> tuple[str, ...]:
        """A list of words, run as they are written: no credential in it, and no placeholder that
        nothing fills. With ``to_a_file``, for the command of a server or of a hook, which is
        written among the trial's inputs before any sandbox is made: it names none of what a
        sandbox gives after (:meth:`_sandbox_gives`). Empty where none is written or none is
        left."""
        words = self.str_list(raw, path)
        for at, word in enumerate(words):
            self.placeholders(word, f"{path}[{at}]")
            if looks_like_credential(word):
                self.err(f"{path}[{at}]", "value looks like a credential")
            if to_a_file:
                self._sandbox_gives(word, f"{path}[{at}]")
        return words

    def placeholders(
        self,
        text: str,
        path: str,
        *,
        known: frozenset[str] = _FIXED_PLACEHOLDERS,
        parameters: bool = True,
    ) -> None:
        """Refuse a placeholder in ``text`` that nothing will fill.

        A harness text, the default, may also name a run parameter (``{param.<name>}``).
        The prompt template is filled with the workdir and the problem statement alone.
        A format spec may hold placeholders of its own, filled from the same names.
        """
        try:
            self._read_placeholders(text, path, known, parameters)
        except (ValueError, RecursionError):
            self.err(path, "invalid placeholder syntax")
            return

    def _sandbox_gives(self, text: str, path: str) -> None:
        """Refuse in ``text`` a placeholder a sandbox gives, the gateway's address and the
        session's placeholder: written among the trial's inputs before any sandbox is made, it
        would stand empty there. Read as the harness's command is filled: a format spec or a
        conversion after the placeholder changes nothing, and a spec of its own may hold
        placeholders. A text in no form to read is refused as an invalid placeholder syntax
        by :meth:`placeholders` before this reads it, and nothing more is read of it. A spec
        is read in its turn and not inside the one before it: the call stack is no measure of
        how far a text may be nested.
        """
        waiting = [text]
        while waiting:
            try:
                read = list(string.Formatter().parse(waiting.pop()))
            except ValueError:
                return
            for _, field, spec, _ in read:
                if field in ("credential", "base_url"):
                    self.err(
                        path,
                        f"names {{{field}}}, which a sandbox gives after the trial's inputs"
                        " are written",
                    )
                if spec:
                    waiting.append(spec)

    def _read_placeholders(
        self, text: str, path: str, known: frozenset[str], parameters: bool
    ) -> None:
        # Each item is the literal text, the field, its format spec and its conversion. A
        # spec is a text of its own, read in its turn and not inside the one before it: the
        # call stack is no measure of how far a text may be nested.
        waiting = [text]
        while waiting:
            for _, field, spec, _ in string.Formatter().parse(waiting.pop()):
                if field is not None and not (
                    field in known or (parameters and _PARAM_FIELD.fullmatch(field))
                ):
                    # The name is said as written only where it is a plain one: a token
                    # pasted where a name belongs is not told from a name by its prefix
                    # alone.
                    said = repr("{" + field + "}") if _a_name(field) else "str"
                    self.err(path, f"unknown placeholder {said}")
                if spec:
                    waiting.append(spec)

    def ref_name(self, v: object, path: str, pattern: re.Pattern[str], label: str) -> str | None:
        s = self.text(v, path)
        if s is None:
            return None
        if pattern.fullmatch(s) is None or looks_like_credential(s):
            self.err(path, f"expected a {label} name, not a value")
            return None
        return s

    def tool(self, text: object, path: str, *, allow_empty: bool = False) -> str | None:
        """A text of a server's or of a hook's, written among the trial's inputs before any
        sandbox is made: a string, naming no placeholder that nothing fills and none that a
        sandbox gives after (:meth:`_sandbox_gives`). Said and kept where it names one, for the
        rest of the block is read."""
        said = self.text(text, path, allow_empty=allow_empty)
        if said is not None:
            self.placeholders(said, path)
            self._sandbox_gives(said, path)
        return said


def parse_eval_config(data: object) -> EvalConfig:
    v = _V()
    root = v.mapping(data, "", _TOP_KEYS | {"setup"})
    if root is None:
        raise ConfigError(["config: root document must be a mapping"])

    sv = root.get("schema_version")
    if not _is_int(sv) or sv != 1:
        v.err("schema_version", "expected 1")
    catalog = _parse_catalog(v, root.get("catalog"))
    workdir = v.text(root.get("workdir"), "workdir") or ""
    cc_raw = root.get("collector_config")
    collector_config = v.text(cc_raw, "collector_config") if cc_raw is not None else None
    epochs = v.int_min(root.get("epochs", 3), "epochs", 1, 3)
    max_parallel = v.int_min(root.get("max_parallel", 2), "max_parallel", 1, 2)

    tasks = _parse_tasks(v, root.get("tasks"))
    prompt = _parse_prompt(v, root.get("prompt"))
    sandbox = _parse_sandbox(v, root.get("sandbox"))
    trees = _parse_trees(v, root.get("trees"), workdir)
    patch = _parse_patch(v, root.get("patch"))
    grading = _parse_grading(v, root.get("grading"))
    stats = _parse_stats(v, root.get("stats"))
    replay = _parse_replay(v, root.get("replay"))
    setup = _parse_setup(v, root.get("setup"))
    creds = _parse_credentials(v, root.get("credentials"), sandbox.backend)
    cred_names = {c.name for c in creds}
    gateway = _parse_gateway(v, root.get("gateway"), cred_names)
    harnesses = _parse_harnesses(v, root.get("harnesses"))
    arms = _parse_arms(v, root.get("arms"), {h.name for h in harnesses}, cred_names)
    needs_tokens = sandbox.backend == "docker" and any(a.credential is not None for a in arms)
    if needs_tokens and not sandbox.gateway_image:
        v.err(
            "sandbox.gateway_image",
            "required when an arm has a credential on the docker backend: the stock Python"
            " image the gateway runs in, pinned by digest",
        )
    budget = _parse_budget(v, root.get("budget"), needs_tokens)

    if v.probs:
        raise ConfigError(v.probs)
    return EvalConfig(
        schema_version=1,
        catalog=catalog,
        workdir=workdir,
        collector_config=collector_config,
        tasks=tasks,
        prompt=prompt,
        epochs=epochs,
        max_parallel=max_parallel,
        budget=budget,
        sandbox=sandbox,
        trees=trees,
        patch=patch,
        grading=grading,
        credentials=creds,
        gateway=gateway,
        stats=stats,
        replay=replay,
        setup=setup,
        harnesses=harnesses,
        arms=arms,
    )


def _parse_catalog(v: _V, raw: object) -> str:
    if not isinstance(raw, str):
        v.err("catalog", "expected a file:///abs/path URI")
        return ""
    uri = urlsplit(raw)
    if not raw.startswith("file://") or uri.netloc or not uri.path.startswith("/"):
        v.err("catalog", "expected a file:///abs/path URI")
        return ""
    return raw


def _parse_tasks(v: _V, raw: object) -> TasksSpec:
    if raw is None:
        return TasksSpec()
    m = v.mapping(
        raw, "tasks", frozenset({"tenant", "visibility", "allow_private", "tiers", "ids", "sample"})
    )
    if m is None:
        return TasksSpec()
    vis = v.str_list(m.get("visibility", ["public"]), "tasks.visibility")
    for i, item in enumerate(vis):
        if item not in ("public", "private", "held_out"):
            v.err(f"tasks.visibility[{i}]", "expected public, private, or held_out")
    sample: SampleSpec | None = None
    if m.get("sample") is not None:
        sm = v.mapping(m["sample"], "tasks.sample", frozenset({"n", "seed"}))
        if sm is not None:
            n = v.int_min(sm.get("n"), "tasks.sample.n", 1, 1)
            seed = sm.get("seed")
            if not _is_int(seed):
                v.err("tasks.sample.seed", "expected an integer")
            else:
                sample = SampleSpec(n=n, seed=seed)
    return TasksSpec(
        tenant=v.text(m.get("tenant", "default"), "tasks.tenant") or "default",
        visibility=vis,
        allow_private=v.flag(m.get("allow_private", False), "tasks.allow_private"),
        tiers=v.str_list(m.get("tiers", []), "tasks.tiers"),
        ids=v.str_list(m.get("ids", []), "tasks.ids"),
        sample=sample,
    )


def _parse_prompt(v: _V, raw: object) -> PromptSpec:
    if raw is None:
        return PromptSpec()
    m = v.mapping(raw, "prompt", frozenset({"template", "include_hints"}))
    if m is None:
        return PromptSpec()
    tpl = v.text(m.get("template", DEFAULT_PROMPT_TEMPLATE), "prompt.template")
    if tpl is not None:
        v.placeholders(tpl, "prompt.template", known=_PROMPT_FIELDS, parameters=False)
    return PromptSpec(
        template=tpl or DEFAULT_PROMPT_TEMPLATE,
        include_hints=v.flag(m.get("include_hints", False), "prompt.include_hints"),
    )


def _parse_budget(v: _V, raw: object, needs_tokens: bool) -> BudgetSpec:
    if raw is None:
        v.err("budget", "required")
        return BudgetSpec(max_trials=1, max_wall_hours=1.0)
    m = v.mapping(
        raw,
        "budget",
        frozenset({"max_trials", "max_wall_hours", "max_tokens", "max_tokens_per_trial"}),
    )
    if m is None:
        return BudgetSpec(max_trials=1, max_wall_hours=1.0)
    mt, mpt = m.get("max_tokens"), m.get("max_tokens_per_trial")
    max_tokens = v.int_min(mt, "budget.max_tokens", 1, 1) if mt is not None else None
    max_per_trial = v.int_min(mpt, "budget.max_tokens_per_trial", 1, 1) if mpt is not None else None
    if needs_tokens:
        if mt is None:
            v.err("budget.max_tokens", "required for gateway-backed Docker arms")
        if mpt is None:
            v.err("budget.max_tokens_per_trial", "required for gateway-backed Docker arms")
    return BudgetSpec(
        max_trials=v.int_min(m.get("max_trials"), "budget.max_trials", 1, 1),
        max_wall_hours=v.pos_float(m.get("max_wall_hours"), "budget.max_wall_hours", 1.0),
        max_tokens=max_tokens,
        max_tokens_per_trial=max_per_trial,
    )


def _parse_sandbox(v: _V, raw: object) -> SandboxConfig:
    if raw is None:
        return SandboxConfig()
    keys = frozenset(
        {
            "backend",
            "cpus",
            "memory",
            "pids",
            "tmp_size_mb",
            "user",
            "default_timeout",
            "max_log_mb",
            "max_tree_mb",
            "gateway_image",
            "openshell",
        }
    )
    m = v.mapping(raw, "sandbox", keys)
    if m is None:
        return SandboxConfig()
    mem_raw = m.get("memory", "4g")
    mem_m = _MEMORY.fullmatch(mem_raw) if isinstance(mem_raw, str) else None
    if mem_m is None:
        v.err("sandbox.memory", "invalid memory size (expected '<int>m' or '<int>g')")
        mem_str, mem_mb = "4g", 4096
    else:
        amt = int(mem_m.group(1))
        mem_str, mem_mb = str(mem_raw), amt * 1024 if mem_m.group(2).lower() == "g" else amt
    os_spec = OpenShellSpec()
    if m.get("openshell") is not None:
        om = v.mapping(
            m["openshell"],
            "sandbox.openshell",
            frozenset({"binary", "boundary_policy", "workspace", "max_parallel"}),
        )
        if om is not None:
            os_spec = OpenShellSpec(
                binary=v.text(om.get("binary", "openshell"), "sandbox.openshell.binary")
                or "openshell",
                boundary_policy=v.text(
                    om.get("boundary_policy", "policies/boundary.yaml"),
                    "sandbox.openshell.boundary_policy",
                )
                or "policies/boundary.yaml",
                workspace=v.text(om.get("workspace", "default"), "sandbox.openshell.workspace")
                or "default",
                max_parallel=v.int_min(
                    om.get("max_parallel", 2), "sandbox.openshell.max_parallel", 1, 2
                ),
            )
    return SandboxConfig(
        backend=v.choice(
            m.get("backend", "docker"), "sandbox.backend", ("docker", "openshell"), "docker"
        ),
        cpus=v.pos_float(m.get("cpus", 2.0), "sandbox.cpus", 2.0),
        memory=mem_str,
        memory_mb=mem_mb,
        pids=v.int_min(m.get("pids", 512), "sandbox.pids", 1, 512),
        tmp_size_mb=v.int_min(m.get("tmp_size_mb", 512), "sandbox.tmp_size_mb", 1, 512),
        user=v.text(m.get("user", "host"), "sandbox.user") or "host",
        default_timeout=v.dur(
            m.get("default_timeout", "30m"), "sandbox.default_timeout", timedelta(minutes=30)
        ),
        max_log_mb=v.int_min(m.get("max_log_mb", 20), "sandbox.max_log_mb", 1, 20),
        max_tree_mb=v.int_min(m.get("max_tree_mb", 500), "sandbox.max_tree_mb", 1, 500),
        gateway_image=_gateway_image(v, m.get("gateway_image", "")),
        openshell=os_spec,
    )


def _gateway_image(v: _V, raw: object) -> str:
    """The gateway's image, when one is named: pinned by digest, as a task's image must be."""
    image = (v.text(raw, "sandbox.gateway_image") or "") if raw else ""
    if image:
        try:
            pinned_ref(image)
        except ValueError as exc:
            v.err("sandbox.gateway_image", str(exc))
    return image


def _parse_trees(v: _V, raw: object, workdir: str) -> TreesSpec:
    default_cache = f"{workdir}/trees" if workdir else ""
    if raw is None:
        return TreesSpec(history="none", cache=default_cache)
    m = v.mapping(raw, "trees", frozenset({"history", "cache"}))
    if m is None:
        return TreesSpec(history="none", cache=default_cache)
    cache_raw = m.get("cache", default_cache)
    cache = v.text(cache_raw, "trees.cache") if cache_raw != "" else ""
    return TreesSpec(
        history=v.choice(m.get("history", "none"), "trees.history", ("none", "shallow"), "none"),
        cache=(cache or default_cache).replace("${workdir}", workdir),
    )


def _parse_patch(v: _V, raw: object) -> PatchSpec:
    if raw is None:
        return PatchSpec()
    m = v.mapping(raw, "patch", frozenset({"allow_binary", "max_kb"}))
    if m is None:
        return PatchSpec()
    return PatchSpec(
        allow_binary=v.flag(m.get("allow_binary", False), "patch.allow_binary"),
        max_kb=v.int_min(m.get("max_kb", 1024), "patch.max_kb", 1, 1024),
    )


def _parse_grading(v: _V, raw: object) -> GradingSpec:
    if raw is None:
        return GradingSpec()
    keys = frozenset({"runs", "timeout", "infra_retries", "protected_globs", "test_paths"})
    m = v.mapping(raw, "grading", keys)
    if m is None:
        return GradingSpec()
    globs = (
        v.str_list(m["protected_globs"], "grading.protected_globs")
        if "protected_globs" in m
        else DEFAULT_PROTECTED_GLOBS
    )
    return GradingSpec(
        runs=v.int_min(m.get("runs", 1), "grading.runs", 1, 1),
        timeout=v.dur(m.get("timeout", "15m"), "grading.timeout", timedelta(minutes=15)),
        infra_retries=v.int_min(m.get("infra_retries", 2), "grading.infra_retries", 0, 2),
        protected_globs=globs,
        test_paths=v.str_list(m.get("test_paths", []), "grading.test_paths"),
    )


def _parse_credentials(v: _V, raw: object, backend: str) -> tuple[CredentialSpec, ...]:
    if raw is None:
        return ()
    m = v.mapping(raw, "credentials")
    if m is None:
        return ()
    allowed = frozenset(
        {"env_var", "hosts", "source_env", "openshell_provider", "shape", "placeholder_prefix"}
    )
    out: list[CredentialSpec] = []
    for name, entry in sorted(m.items()):
        p = f"credentials.{name}"
        cm = v.mapping(entry, p, allowed)
        if cm is None:
            continue
        env_var = v.ref_name(cm.get("env_var"), f"{p}.env_var", _ENV_NAME, "env variable") or ""
        hosts = v.str_list(cm.get("hosts"), f"{p}.hosts", non_empty=True)
        for i, h in enumerate(hosts):
            if "*" in h:
                v.err(f"{p}.hosts[{i}]", "wildcards are not allowed")
        src_env: str | None = None
        if cm.get("source_env") is not None:
            src_env = v.ref_name(cm["source_env"], f"{p}.source_env", _ENV_NAME, "env variable")
        elif backend == "docker":
            v.err(f"{p}.source_env", "required for the docker backend")
        os_prov: str | None = None
        if cm.get("openshell_provider") is not None:
            os_prov = v.ref_name(
                cm["openshell_provider"], f"{p}.openshell_provider", _PROVIDER_NAME, "provider"
            )
        elif backend == "openshell":
            v.err(f"{p}.openshell_provider", "required for the openshell backend")
        out.append(
            CredentialSpec(
                name=name,
                env_var=env_var,
                hosts=hosts,
                source_env=src_env,
                openshell_provider=os_prov,
                shape=v.choice(
                    cm.get("shape", "anthropic"), f"{p}.shape", ("anthropic", "openai"), "anthropic"
                ),
                placeholder_prefix=v.text(
                    cm.get("placeholder_prefix", ""), f"{p}.placeholder_prefix", allow_empty=True
                )
                or "",
            )
        )
    return tuple(out)


def _parse_gateway(v: _V, raw: object, cred_names: set[str]) -> GatewayConfig:
    if raw is None:
        return GatewayConfig()
    m = v.mapping(raw, "gateway", frozenset({"upstreams"}))
    if m is None:
        return GatewayConfig()
    ups = m.get("upstreams", [])
    if not isinstance(ups, list):
        v.err("gateway.upstreams", "expected a list")
        return GatewayConfig()
    out: list[UpstreamSpec] = []
    allowed = frozenset({"credential", "base_url", "paths", "extra_headers"})
    for i, item in enumerate(ups):
        p = f"gateway.upstreams[{i}]"
        um = v.mapping(item, p, allowed)
        if um is None:
            continue
        cred = v.text(um.get("credential"), f"{p}.credential") or ""
        if cred and cred not in cred_names:
            v.err(f"{p}.credential", f"unknown credential {shown(cred)}")
        base_url = v.text(um.get("base_url"), f"{p}.base_url") or ""
        if base_url and not base_url.startswith("https://"):
            v.err(f"{p}.base_url", "expected an https:// URL")
        out.append(
            UpstreamSpec(
                credential=cred,
                base_url=base_url,
                paths=v.str_list(um.get("paths", []), f"{p}.paths"),
                extra_headers=v.str_map(um.get("extra_headers", {}), f"{p}.extra_headers"),
            )
        )
    return GatewayConfig(upstreams=tuple(out))


def _parse_stats(v: _V, raw: object) -> StatsSpec:
    if raw is None:
        return StatsSpec()
    m = v.mapping(
        raw, "stats", frozenset({"seed", "bootstrap", "permutations", "max_excluded_share"})
    )
    if m is None:
        return StatsSpec()
    seed_raw = m.get("seed", 11)
    if not _is_int(seed_raw):
        v.err("stats.seed", "expected an integer")
        seed = 11
    else:
        seed = seed_raw
    mes = m.get("max_excluded_share", 0.10)
    if not _is_num(mes) or not (0.0 <= float(mes) <= 1.0):
        v.err("stats.max_excluded_share", "expected a number between 0 and 1")
        share = 0.10
    else:
        share = float(mes)
    return StatsSpec(
        seed=seed,
        bootstrap=v.int_min(m.get("bootstrap", 10000), "stats.bootstrap", 1, 10000),
        permutations=v.int_min(m.get("permutations", 20000), "stats.permutations", 1, 20000),
        max_excluded_share=share,
    )


def _is_an_address(url: str) -> bool:
    """Whether ``url`` is an address in a form to read. One that is not, as with a bracket
    that is never closed, is refused before anything is read of it."""
    from urllib.parse import urlsplit

    try:
        urlsplit(url)
    except ValueError:
        return False
    return True


def _parse_replay(v: _V, raw: object) -> ReplaySpec:
    if raw is None:
        return ReplaySpec()
    m = v.mapping(raw, "replay", frozenset({"store", "max_mb"}))
    if m is None:
        return ReplaySpec()
    return ReplaySpec(
        store=v.choice(m.get("store", "all"), "replay.store", ("all", "failures", "none"), "all"),
        max_mb=v.int_min(m.get("max_mb", 20), "replay.max_mb", 1, 20),
    )


def _in_the_address(url: str) -> bool:
    """Whether ``url`` holds a credential in it: a password in its user information, or a user's
    name, a value of its query or a word bare in it that looks like one, each read as its
    percent-encoding decodes; a query is cut by `;` as by `&`, and a colon in a user's name
    holds a password behind it. An address is kept with the run and written into the sandbox
    as it is, and is refused where a word holding one is."""
    from urllib.parse import parse_qsl, unquote, urlsplit

    held = urlsplit(url)
    # The query's parts as a server that cuts them at a semicolon reads them, as at an
    # ampersand.
    bare = [word for part in held.query.split("&") for word in part.split(";")]
    values = [value for word in bare for _, value in parse_qsl(word)]
    return (
        held.password is not None
        or (held.username is not None and ":" in unquote(held.username))
        or any(
            looks_like_credential(unquote(said)) for said in (held.username, *values, *bare) if said
        )
    )


def _parse_setup(v: _V, raw: object) -> tuple[Any, ...]:
    """The setup block: each task source's command and the time it is given, by source id in
    order of it. A block left out names none, and so does one left to its settings.

    The command is a list of words, run as it is written: nothing in it is filled in. A word
    that looks like a credential is refused, as a harness's command's are.

    The types are imported here and not at the module's head: a line there has the mutation
    gate mutate the whole of this file, and what it holds beside this function is as it was.
    """
    from assay.eval.types import SETUP_TIMEOUT, SourceSetup

    if raw is None:
        return ()
    block = v.mapping(raw, "setup", frozenset({"sources"}))
    if block is None:
        return ()
    sources = v.mapping(block.get("sources", {}), "setup.sources")
    if sources is None:
        return ()
    out: list[SourceSetup] = []
    for source_id, entry in sorted(sources.items()):
        if not source_id.strip():
            v.err("setup.sources", "a source is named by its id, and an empty name is none")
        path = f"setup.sources.{source_id}"
        said = v.mapping(entry, path, frozenset({"command", "timeout"}))
        if said is None:
            continue
        command = v.str_list(said.get("command"), f"{path}.command", non_empty=True)
        for at, word in enumerate(command):
            if looks_like_credential(word):
                v.err(f"{path}.command[{at}]", "value looks like a credential")
        out.append(
            SourceSetup(
                source_id=source_id,
                command=command,
                timeout=v.dur(said.get("timeout", "10m"), f"{path}.timeout", SETUP_TIMEOUT),
            )
        )
    return tuple(out)


def _parse_hooks(v: _V, raw: object, path: str) -> tuple[Any, ...]:
    """The hooks of an arm's tools: each a command run when its event comes, for the tool its
    matcher names where it names any."""
    from assay.eval.types import Hook

    if not isinstance(raw, list):
        v.err(path, "expected a list")
        return ()
    out: list[Any] = []
    for at, item in enumerate(raw):
        where = f"{path}[{at}]"
        hm = v.mapping(item, where, frozenset({"event", "matcher", "command"}))
        if hm is None:
            continue
        command = v.words(hm.get("command", []), f"{where}.command", to_a_file=True)
        if not command:
            v.err(f"{where}.command", "must not be empty")
        out.append(
            Hook(
                event=v.text(hm.get("event"), f"{where}.event") or "",
                command=command,
                matcher=v.tool(hm.get("matcher", ""), f"{where}.matcher", allow_empty=True) or "",
            )
        )
    return tuple(out)


def _parse_mcp_args(v: _V, raw: object, path: str) -> tuple[str, ...]:
    """The words that name an MCP config file on a harness's command, with ``{mcp_config}``
    where the file's path goes: a list of non-empty strings, read as the harness's command's
    are, that name ``{mcp_config}`` once, as a word of its own, and no other placeholder
    nothing fills — and none that a sandbox gives after, as a server's words name none."""
    words = v.str_list(raw, path)
    if not words:
        return ()
    for at, word in enumerate(words):
        v.placeholders(word, f"{path}[{at}]", known=_FIXED_PLACEHOLDERS | frozenset({"mcp_config"}))
        v._sandbox_gives(word, f"{path}[{at}]")
        if looks_like_credential(word):
            v.err(f"{path}[{at}]", "value looks like a credential")
    said = sum(word.count("{mcp_config}") for word in words)
    if said != 1 or not any(word == "{mcp_config}" for word in words):
        v.err(path, "expected {mcp_config} once, as a word of its own, where the file's path goes")
    return words


def _parse_harnesses(v: _V, raw: object) -> tuple[HarnessSpec, ...]:
    if raw is None:
        v.err("harnesses", "required")
        return ()
    m = v.mapping(raw, "harnesses")
    if m is None:
        return ()
    allowed = frozenset(
        {"adapter", "version", "bundle", "command", "stdin", "env", "usage", "mcp_args"}
    )
    out: list[HarnessSpec] = []
    for name, entry in sorted(m.items()):
        p = f"harnesses.{name}"
        hm = v.mapping(entry, p, allowed)
        if hm is None:
            continue
        cmd = v.str_list(hm.get("command", []), f"{p}.command")
        for i, arg in enumerate(cmd):
            v.placeholders(arg, f"{p}.command[{i}]")
            if looks_like_credential(arg):
                v.err(f"{p}.command[{i}]", "value looks like a credential")
        out.append(
            HarnessSpec(
                name=name,
                adapter=v.text(hm.get("adapter"), f"{p}.adapter") or "",
                version=v.text(hm.get("version", ""), f"{p}.version", allow_empty=True) or "",
                bundle=v.text(hm["bundle"], f"{p}.bundle")
                if hm.get("bundle") is not None
                else None,
                command=cmd,
                stdin=v.choice(hm.get("stdin", "none"), f"{p}.stdin", ("prompt", "none"), "none"),
                env=v.str_map(hm.get("env", {}), f"{p}.env", check_placeholders=True),
                usage=v.choice(
                    hm.get("usage", "none"),
                    f"{p}.usage",
                    ("none", "anthropic_json", "openai_json"),
                    "none",
                ),
                mcp_args=_parse_mcp_args(v, hm.get("mcp_args", []), f"{p}.mcp_args"),
            )
        )
    return tuple(out)


def _parse_servers(v: _V, raw: object, path: str) -> tuple[Any, ...]:
    """The MCP servers of an arm's tools: each run by a command of its own or reached at a
    url, and never both; no two of one name, for the harness tells them apart by it."""
    from assay.eval.types import McpServer

    if not isinstance(raw, list):
        v.err(path, "expected a list")
        return ()
    out: list[Any] = []
    named: set[str] = set()
    for at, item in enumerate(raw):
        where = f"{path}[{at}]"
        sm = v.mapping(item, where, frozenset({"name", "command", "env", "url", "headers"}))
        if sm is None:
            continue
        name = v.tool(sm.get("name"), f"{where}.name") or ""
        if looks_like_credential(name):
            v.err(f"{where}.name", "value looks like a credential")
        if name in named:
            # The name is said as written only where it is a plain one.
            said = name if _a_name(name) else "str"
            v.err(f"{where}.name", f"two servers are named {said}")
        named.add(name)
        command = v.words(sm.get("command", []), f"{where}.command", to_a_file=True)
        url = v.tool(sm.get("url", ""), f"{where}.url", allow_empty=True) or ""
        if url and not _is_an_address(url):
            # Nothing is read of an address in no form to read: not its scheme, nor a credential.
            v.err(f"{where}.url", "expected an address")
            url = ""
        if url and not url.startswith(("http://", "https://")):
            v.err(f"{where}.url", "expected an http:// or https:// URL")
        if _in_the_address(url):
            v.err(f"{where}.url", "looks like it holds a credential")
        if command and url:
            v.err(where, "a server is run by a command or reached at a url, not both")
        elif not command and not url:
            v.err(
                where, "a server is run by a command or reached at a url, and this one is neither"
            )
        out.append(
            McpServer(
                name=name,
                command=command,
                env=v.tool_map(sm.get("env", {}), f"{where}.env"),
                url=url,
                headers=v.tool_map(sm.get("headers", {}), f"{where}.headers"),
            )
        )
    return tuple(out)


def _parse_arms(
    v: _V, raw: object, harness_names: set[str], cred_names: set[str]
) -> tuple[ArmSpec, ...]:
    if not isinstance(raw, list) or not raw:
        v.err("arms", "expected a non-empty list")
        return ()
    allowed = frozenset(
        {
            "id",
            "harness",
            "model",
            "credential",
            "allowed_models",
            "params",
            "timeout",
            "declared_confound",
            "tools",
        }
    )
    seen: set[str] = set()
    out: list[ArmSpec] = []
    for i, entry in enumerate(raw):
        p = f"arms[{i}]"
        am = v.mapping(entry, p, allowed)
        if am is None:
            continue
        arm_id = v.text(am.get("id"), f"{p}.id") or ""
        if arm_id:
            if _ARM_ID.fullmatch(arm_id) is None:
                v.err(f"{p}.id", "must match [a-z0-9][a-z0-9_-]*")
            elif arm_id in seen:
                v.err(f"{p}.id", f"duplicate arm id {shown(arm_id)}")
            seen.add(arm_id)
        harness = v.text(am.get("harness"), f"{p}.harness") or ""
        if harness and harness not in harness_names:
            v.err(f"{p}.harness", f"unknown harness {shown(harness)}")
        model = v.text(am.get("model"), f"{p}.model") or ""
        cred = (
            v.text(am["credential"], f"{p}.credential")
            if am.get("credential") is not None
            else None
        )
        if cred is not None and cred not in cred_names:
            v.err(f"{p}.credential", f"unknown credential {shown(cred)}")
        allowed_models = (
            v.str_list(am["allowed_models"], f"{p}.allowed_models", non_empty=True)
            if "allowed_models" in am
            else ((model,) if model else ())
        )
        timeout = (
            v.dur(am["timeout"], f"{p}.timeout", timedelta(minutes=30))
            if am.get("timeout") is not None
            else None
        )
        confound = (
            v.text(am["declared_confound"], f"{p}.declared_confound")
            if am.get("declared_confound") is not None
            else None
        )
        out.append(
            ArmSpec(
                id=arm_id,
                harness=harness,
                model=model,
                credential=cred,
                allowed_models=allowed_models,
                params=v.str_map(am.get("params", {}), f"{p}.params"),
                timeout=timeout,
                declared_confound=confound,
                tools=_parse_tools(v, am.get("tools"), f"{p}.tools"),
            )
        )
    return tuple(out)


def _parse_tools(v: _V, raw: object, path: str) -> Any:
    """An arm's tools: its MCP servers, its hooks and the arguments added to its command. The
    types are imported here and not at the module's head, as `_parse_setup`'s are."""
    from assay.eval.types import ToolsSpec

    if raw is None:
        return ToolsSpec()
    m = v.mapping(raw, path, frozenset({"mcp_servers", "hooks", "args"}))
    if m is None:
        return ToolsSpec()
    return ToolsSpec(
        mcp_servers=_parse_servers(v, m.get("mcp_servers", []), f"{path}.mcp_servers"),
        hooks=_parse_hooks(v, m.get("hooks", []), f"{path}.hooks"),
        args=v.words(m.get("args", []), f"{path}.args"),
    )
