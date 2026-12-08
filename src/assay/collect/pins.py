"""The pin lint over a recipe (E2, COLLECTOR 5.4): installs held to exact pins.

Beside the base and pip rules, six languages' package managers are held to the same
bar: npm, Go, cargo, Maven, Gradle and .NET. An install that pins nothing — ``npm
install`` without a lockfile in evidence, ``go get -u``, a ``cargo install`` without
``--locked --version``, a ``mvn`` or ``gradle`` build without wrapper or lockfile, a
``dotnet add package`` without a version — is refused; where the pin is there but only
advisory — an ``npm install`` that may rewrite the lockfile it reads, a ``cargo
build`` without ``--locked``, a ``dotnet restore`` that locks nothing — the finding
warns. :func:`pin_findings` returns them all; ``lint_dockerfile`` merges them with the
rest of the lint and sorts by line.

Whether a lockfile is "in evidence" is judged per stage from what the build copies: a
``FROM <stage>`` inherits the stage it is from, ``FROM <image>`` starts fresh, an
``ONBUILD`` starts empty, and ``COPY . .`` copies everything — there a
missing-lockfile refusal is downgraded to the warning, unless an explicit manifest was
copied without its lockfile. The commands are read the way a shell would: ``&&``, ``;
`` and ``|`` end a command, quotes hide the boundaries inside them, ``sh -c`` scripts
are split into their commands, and leading ``VAR=value`` assignments are skipped.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from assay.collect.environment import DockerfileFinding, _Instruction

# The nine rule ids: six refusals, three advisories. Re-exported by
# collect/environment.py beside its own, so every caller names them from there.
UNPINNED_NPM = "unpinned_npm"
UNPINNED_GO = "unpinned_go"
UNPINNED_CARGO = "unpinned_cargo"
UNPINNED_MAVEN = "unpinned_maven"
UNPINNED_GRADLE = "unpinned_gradle"
UNPINNED_DOTNET = "unpinned_dotnet"
UNLOCKED_NPM_INSTALL = "unlocked_npm_install"
UNLOCKED_CARGO_BUILD = "unlocked_cargo_build"
UNLOCKED_DOTNET_RESTORE = "unlocked_dotnet_restore"

# An exactly pinned version, per ecosystem: a full N.N.N, never a range, a tag, a
# wildcard or a missing part. npm tolerates a leading ``v``; cargo a leading ``=``;
# .NET a bracketed ``[...]`` spelling and a fourth part; Go needs the ``v``, or a
# pseudo-version, or a 7--40 hex commit hash.
_NPM_EXACT = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
_GO_SEMVER = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
_GO_PSEUDO = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-(?:[0-9A-Za-z-]+\.)?0\.[0-9]{14}-[0-9a-f]{12}")
_GO_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_CARGO_EXACT = re.compile(r"=?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
_DOTNET_CORE = r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z.-]+)?"
_DOTNET_EXACT = re.compile(rf"(?:\[{_DOTNET_CORE}\]|{_DOTNET_CORE})")

# The lockfile names and wrapper directories whose copy puts a lock in evidence, and
# the manifest whose copy without its lockfile keeps the refusal.
_NPM_LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
_NPM_MANIFEST = "package.json"
_MAVEN_LOCKS = ("lockfile.json",)
_MAVEN_WRAPPERS = (".mvn/wrapper",)
_MAVEN_MANIFEST = "pom.xml"
_GRADLE_LOCKS = ("gradle.lockfile",)
_GRADLE_WRAPPERS = ("gradle/wrapper", "gradle/dependency-locks")
_GRADLE_MANIFEST = "build.gradle*"
_DOTNET_LOCKS = ("packages.lock.json",)

# Flags whose value is the next token: a registry, a directory — never a package.
_NPM_VALUE_FLAGS = frozenset({"--cache", "--prefix", "--registry", "-C"})
_GO_VALUE_FLAGS = frozenset(
    {"-asmflags", "-buildmode", "-C", "-gcflags", "-ldflags", "-mod", "-modfile", "-o", "-tags"}
)
# The properties and flags that keep a ``dotnet`` command off the lockfile.
_DOTNET_LOCKED = frozenset(
    {"--locked-mode", "--no-build", "--no-restore", "-p:RestoreLockedMode=true"}
)

# How deep ``sh -c`` scripts are followed: deep enough for any real recipe, bounded so
# a hostile recipe cannot exhaust the stack.
_MAX_DEPTH = 24

_NPM_INSTALL_MESSAGE = (
    "'npm install' installs without a lockfile (npm ci, or copy package-lock.json first)"
)
_NPM_UNLOCKED_MESSAGE = "'npm install' may rewrite the lockfile it reads (npm ci does not)"
_GO_NOT_EXACT = "'{}' is not pinned exactly (pkg@vX.Y.Z, or ./cmd/x of the module)"
_CARGO_PINS_NOTHING = "'cargo install' pins nothing (--locked --version X.Y.Z)"
_MAVEN_MESSAGE = (
    "'mvn' builds without the wrapper or a lockfile"
    " (./mvnw, -o/--offline, or copy lockfile.json first)"
)
_GRADLE_MESSAGE = (
    "'gradle' builds without the wrapper or a lockfile"
    " (./gradlew, --offline, or copy the lockfile first)"
)


def pin_findings(text: str) -> tuple[DockerfileFinding, ...]:
    """Every pin finding in the Dockerfile ``text``, in instruction order; the caller
    merges them with the rest of the lint and sorts by line."""
    from assay.collect.environment import (  # deferred: environment re-exports this module
        WARNING,
        DockerfileFinding,
        _copy_sources,
        _exec_form,
        _instructions,
        _stage_names,
    )

    scan = _Scan(DockerfileFinding, WARNING, _instructions, _exec_form, _copy_sources, _stage_names)
    scan.recipe(text)
    return tuple(scan.findings)


class _Copies:
    """What one stage has copied from its context, and every earlier stage's record.

    A ``FROM <stage>`` inherits the stage it names, when an earlier ``FROM`` declared
    it; a ``FROM <image>`` starts fresh; an ``ONBUILD`` starts empty and its copies
    are thrown away when it ends. ``COPY . .`` is remembered as a whole-context copy.
    """

    def __init__(self) -> None:
        self.copied: set[str] = set()
        self.copied_all = False
        self._stages: dict[str, tuple[set[str], bool]] = {}
        self._names: list[str] = []

    def from_stage(
        self, instruction: _Instruction, stage_names: Callable[[str], list[str]]
    ) -> None:
        """Settle the stage that ends here under its ``AS`` names, then start the one
        this ``FROM`` opens: the image token names an earlier stage's copies, or an
        image, and nothing is copied yet."""
        for name in self._names:
            self._stages[name] = (self.copied, self.copied_all)
        tokens = [token for token in instruction.args.split() if not token.startswith("--")]
        inherited = self._stages.get(tokens[0]) if tokens else None
        if inherited is None:
            self.copied, self.copied_all = set(), False
        else:
            self.copied, self.copied_all = set(inherited[0]), inherited[1]
        self._names = stage_names(instruction.args)

    def track(
        self, instruction: _Instruction, copy_sources: Callable[[str], list[tuple[int, str]]]
    ) -> None:
        """Record what a ``COPY``/``ADD`` copies: every source as written, and a whole
        context (``.``/``./``) as ``copied_all``."""
        for _offset, source in copy_sources(instruction.args):
            normalized = _normalize(source)
            if normalized:
                self.copied.add(normalized)
            else:
                self.copied_all = True

    def hold(self) -> tuple[set[str], bool]:
        """The stage's copy record, for an ``ONBUILD`` to hand back when it ends."""
        return (self.copied, self.copied_all)

    def start_empty(self) -> None:
        self.copied, self.copied_all = set(), False

    def resume(self, saved: tuple[set[str], bool]) -> None:
        self.copied, self.copied_all = saved


class _Scan:
    """The pin scan over one recipe: it keeps the per-stage copy record and appends
    every finding, put back onto the line that wrote it (an ``ONBUILD``'s, when the
    instruction sits behind one)."""

    def __init__(
        self,
        finding: type[DockerfileFinding],
        warning: str,
        instructions: Callable[[str], list[_Instruction]],
        exec_form: Callable[[_Instruction], _Instruction | None],
        copy_sources: Callable[[str], list[tuple[int, str]]],
        stage_names: Callable[[str], list[str]],
    ) -> None:
        self._finding = finding
        self._warning = warning
        self._instructions = instructions
        self._exec_form = exec_form
        self._copy_sources = copy_sources
        self._stage_names = stage_names
        self.findings: list[DockerfileFinding] = []
        self.copies = _Copies()

    def recipe(self, text: str) -> None:
        """Every instruction of ``text``, in order."""
        for instruction in self._instructions(text):
            self.instruction(instruction, 0)

    def instruction(self, instruction: _Instruction, base: int) -> None:
        word = instruction.word
        if word == "from":
            self.copies.from_stage(instruction, self._stage_names)
        elif word == "onbuild" and instruction.args.strip():
            saved = self.copies.hold()
            self.copies.start_empty()
            offset = base + instruction.line_at(0) - 1
            for sub in self._instructions(instruction.args):
                self.instruction(sub, offset)
            self.copies.resume(saved)
        elif word in ("copy", "add"):
            self.copies.track(instruction, self._copy_sources)
        elif word == "run":
            self.run(instruction, base)

    def run(self, instruction: _Instruction, base: int) -> None:
        """Every shell command of one ``RUN``, in exec form rewritten as the command
        line docker hands the executable."""
        exec_form = self._exec_form(instruction)
        scanned = instruction if exec_form is None else exec_form
        self.commands(scanned.args, 0, scanned.line_at, base, 0)

    def commands(
        self,
        args: str,
        at: int,
        line_at: Callable[[int], int],
        base: int,
        depth: int,
    ) -> None:
        """The commands of one shell script — a RUN's arguments, or a ``sh -c`` body
        — each split out at the boundaries and judged on its own."""
        for offset, segment in _segments(args):
            self.command(_tokens(segment, offset + at), line_at, base, depth)

    def command(
        self,
        tokens: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        depth: int,
    ) -> None:
        """One command: its leading ``NAME=value`` assignments come off, and the
        command word names the ecosystem that judges the rest."""
        while tokens and _is_env_prefix(tokens[0][1]):
            tokens = tokens[1:]
        if not tokens or depth >= _MAX_DEPTH:
            return
        offset, token = tokens[0]
        name = token.strip("\"'")
        rest = tokens[1:]
        if name in ("sh", "bash"):
            self.shell(rest, line_at, base, depth)
        elif name == "npm":
            self.npm(rest, line_at, base, offset)
        elif name == "go":
            self.go(rest, line_at, base)
        elif name == "cargo":
            self.cargo(rest, line_at, base, offset)
        elif name == "mvn":
            self.maven(rest, line_at, base, offset)
        elif name == "gradle":
            self.gradle(rest, line_at, base, offset)
        elif name == "dotnet":
            self.dotnet(rest, line_at, base, offset)

    def shell(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        depth: int,
    ) -> None:
        """A ``sh``/``bash`` ``-c`` script: its commands, one nesting level deeper."""
        for index, (token_offset, token) in enumerate(rest):
            if token.strip("\"'") != "-c":
                continue
            script = " ".join(part for _offset, part in rest[index + 1 :])
            if script.startswith(("'", '"')) and script.endswith(("'", '"')):
                script = script[1:-1]
            start = rest[index + 1][0] if index + 1 < len(rest) else token_offset + len(token)
            self.commands(script, start, line_at, base, depth + 1)
            return

    def npm(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        offset: int,
    ) -> None:
        """The npm rule over one command: with package arguments, every package is
        held to ``name@version``; without, a lockfile must be in evidence — there the
        advisory warns that ``npm install`` may rewrite it, and a whole-context copy
        without an explicit manifest downgrades the refusal to that warning."""
        if not rest:
            return
        if rest[0][1].strip("\"'") not in ("add", "i", "install"):
            return
        packages: list[tuple[int, str]] = []
        index = 1
        while index < len(rest):
            token_offset, token = rest[index]
            bare = token.strip("\"'")
            index += 1
            if bare.startswith("-"):
                if bare in _NPM_VALUE_FLAGS and index < len(rest):
                    index += 1
                continue
            packages.append((token_offset, bare))
        if packages:
            for package_offset, package in packages:
                name, sep, version = package.rpartition("@")
                if not (sep and name and _NPM_EXACT.fullmatch(version)):
                    self._report(
                        UNPINNED_NPM,
                        line_at(package_offset),
                        f"'{package}' is not pinned exactly (name@version)",
                        base,
                        "error",
                    )
            return
        if _named(self.copies.copied, _NPM_LOCKS) or (
            self.copies.copied_all
            and not _without_lock(self.copies.copied, _NPM_MANIFEST, _NPM_LOCKS)
        ):
            self._report(
                UNLOCKED_NPM_INSTALL, line_at(offset), _NPM_UNLOCKED_MESSAGE, base, self._warning
            )
        else:
            self._report(UNPINNED_NPM, line_at(offset), _NPM_INSTALL_MESSAGE, base, "error")

    def go(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
    ) -> None:
        """The Go rule over one command: ``go get -u`` upgrades whatever it names and
        is refused whatever the paths; a remote import path is refused unless its
        ``@`` part pins an exact version, a pseudo-version or a commit hash."""
        if not rest:
            return
        sub = rest[0][1].strip("\"'")
        if sub not in ("get", "install"):
            return
        upgrade: tuple[int, str] | None = None
        packages: list[tuple[int, str]] = []
        index = 1
        while index < len(rest):
            token_offset, token = rest[index]
            bare = token.strip("\"'")
            index += 1
            if bare.startswith("-"):
                if sub == "get" and (bare == "-u" or bare.startswith("-u=")):
                    upgrade = (token_offset, bare)
                elif bare in _GO_VALUE_FLAGS and index < len(rest):
                    index += 1
                continue
            packages.append((token_offset, bare))
        if upgrade is not None:
            self._report(
                UNPINNED_GO, line_at(upgrade[0]), _GO_NOT_EXACT.format(upgrade[1]), base, "error"
            )
        for package_offset, package in packages:
            path, _sep, version = package.partition("@")
            if not _is_remote_go(path) or _go_exact(version):
                continue
            self._report(
                UNPINNED_GO, line_at(package_offset), _GO_NOT_EXACT.format(package), base, "error"
            )

    def cargo(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        offset: int,
    ) -> None:
        """The cargo rule over one command: an install from ``--path`` needs
        ``--locked``, one from crates.io needs ``--locked`` and an exact ``--version``;
        a build-like command without ``--locked``/``--frozen`` may change Cargo.lock."""
        if not rest:
            return
        sub = rest[0][1].strip("\"'")
        locked = False
        from_path = False
        version: tuple[int, str, str] | None = None
        index = 1
        while index < len(rest):
            token_offset, token = rest[index]
            bare = token.strip("\"'")
            index += 1
            if bare in ("--frozen", "--locked"):
                locked = True
            elif bare == "--path" or bare.startswith("--path="):
                from_path = True
            elif bare in ("--vers", "--version") and index < len(rest):
                value_offset, value = rest[index]
                bare_value = value.strip("\"'")
                version = (value_offset, f"{bare} {bare_value}", bare_value)
                index += 1
            elif bare.startswith("--vers="):
                version = (token_offset, bare, bare[len("--vers=") :].strip("\"'"))
            elif bare.startswith("--version="):
                version = (token_offset, bare, bare[len("--version=") :].strip("\"'"))
        if sub == "install":
            if not locked or (not from_path and version is None):
                self._report(UNPINNED_CARGO, line_at(offset), _CARGO_PINS_NOTHING, base, "error")
            if version is not None and not _CARGO_EXACT.fullmatch(version[2]):
                self._report(
                    UNPINNED_CARGO,
                    line_at(version[0]),
                    f"'{version[1]}' is not pinned exactly (X.Y.Z)",
                    base,
                    "error",
                )
            return
        if sub in ("build", "fetch", "nextest", "run", "test") and not locked:
            self._report(
                UNLOCKED_CARGO_BUILD,
                line_at(offset),
                f"'cargo {sub}' may change Cargo.lock (--locked keeps it)",
                base,
                self._warning,
            )

    def maven(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        offset: int,
    ) -> None:
        """The Maven rule over one command: ``mvn`` needs the wrapper or a lockfile in
        evidence; offline builds fetch nothing, and a whole-context copy without an
        explicit ``pom.xml`` downgrades the refusal to the warning."""
        if any(token.strip("\"'") in ("-o", "--offline") for _offset, token in rest):
            return
        if _named(self.copies.copied, _MAVEN_LOCKS) or _named(self.copies.copied, _MAVEN_WRAPPERS):
            return
        if self.copies.copied_all and not _without_lock(
            self.copies.copied, _MAVEN_MANIFEST, _MAVEN_LOCKS
        ):
            self._report(UNPINNED_MAVEN, line_at(offset), _MAVEN_MESSAGE, base, self._warning)
        else:
            self._report(UNPINNED_MAVEN, line_at(offset), _MAVEN_MESSAGE, base, "error")

    def gradle(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        offset: int,
    ) -> None:
        """The Gradle rule over one command: ``gradle`` needs the wrapper, the
        dependency locks or a lockfile in evidence; offline builds fetch nothing, and
        a whole-context copy without an explicit ``build.gradle*`` downgrades the
        refusal to the warning."""
        if any(token.strip("\"'") in ("--offline",) for _offset, token in rest):
            return
        if _named(self.copies.copied, _GRADLE_LOCKS) or _named(
            self.copies.copied, _GRADLE_WRAPPERS
        ):
            return
        if self.copies.copied_all and not _without_lock(
            self.copies.copied, _GRADLE_MANIFEST, _GRADLE_LOCKS
        ):
            self._report(UNPINNED_GRADLE, line_at(offset), _GRADLE_MESSAGE, base, self._warning)
        else:
            self._report(UNPINNED_GRADLE, line_at(offset), _GRADLE_MESSAGE, base, "error")

    def dotnet(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
        offset: int,
    ) -> None:
        """The .NET rule over one command: ``dotnet add package`` and ``dotnet tool
        install`` hold their package to an exact version, and a restore-like command
        with ``packages.lock.json`` in evidence warns unless it locks the restore."""
        if not rest:
            return
        sub = rest[0][1].strip("\"'")
        if sub == "add":
            self.dotnet_add(rest[1:], line_at, base)
        elif sub == "tool" and len(rest) > 1 and rest[1][1].strip("\"'") == "install":
            self.dotnet_tool(rest[2:], line_at, base)
        elif sub in ("build", "publish", "restore", "test") and _named(
            self.copies.copied, _DOTNET_LOCKS
        ):
            if not any(token.strip("\"'") in _DOTNET_LOCKED for _offset, token in rest[1:]):
                self._report(
                    UNLOCKED_DOTNET_RESTORE,
                    line_at(offset),
                    f"'dotnet {sub}' does not lock what it restores (--locked-mode does)",
                    base,
                    self._warning,
                )

    def dotnet_add(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
    ) -> None:
        """``dotnet add [<project>] package <Pkg>``: the package named after
        ``package`` is held to an exact ``--version``."""
        for index, (_token_offset, token) in enumerate(rest):
            if token.strip("\"'") != "package" or index + 1 >= len(rest):
                continue
            package_offset, package_token = rest[index + 1]
            package = package_token.strip("\"'")
            version = _version_after(rest[index + 2 :])
            if version is None or not _DOTNET_EXACT.fullmatch(version):
                self._report(
                    UNPINNED_DOTNET,
                    line_at(package_offset),
                    f"'{package}' is not pinned exactly (--version N.N.N)",
                    base,
                    "error",
                )
            return

    def dotnet_tool(
        self,
        rest: list[tuple[int, str]],
        line_at: Callable[[int], int],
        base: int,
    ) -> None:
        """``dotnet tool install <Tool>``: the first non-flag token is the tool, and
        it is held to an exact ``--version``."""
        tool: tuple[int, str] | None = None
        for token_offset, token in rest:
            bare = token.strip("\"'")
            if bare.startswith("-"):
                continue
            tool = (token_offset, bare)
            break
        if tool is None:
            return
        version = _version_after(rest)
        if version is None or not _DOTNET_EXACT.fullmatch(version):
            self._report(
                UNPINNED_DOTNET,
                line_at(tool[0]),
                f"'{tool[1]}' is not pinned exactly (--version N.N.N)",
                base,
                "error",
            )

    def _report(self, rule: str, line: int, message: str, base: int, severity: str) -> None:
        self.findings.append(self._finding(rule, line + base, message, severity))


def _normalize(source: str) -> str:
    """A copied source as it names the context: ``./`` prefixes and trailing slashes
    come off, and ``.``/``./`` become the empty whole-context copy."""
    while source.startswith("./"):
        source = source[2:]
    if source == ".":
        return ""
    return source.rstrip("/")


def _named(copied: set[str], names: tuple[str, ...]) -> bool:
    """Whether any copied source names one of ``names``: exactly, by basename, as the
    directory (or a parent of it) copied whole, or as a prefix glob that could match —
    ``package*.json`` counts, ``*`` and ``*.json`` do not."""
    for source in copied:
        base = source.rsplit("/", 1)[-1]
        for name in names:
            if base == name or source == name or name.startswith(source + "/"):
                return True
            if "*" in source and source.split("*", 1)[0] and fnmatch.fnmatchcase(name, source):
                return True
            if "*" in base and base.split("*", 1)[0] and fnmatch.fnmatchcase(name, base):
                return True
            if "*" in name and fnmatch.fnmatchcase(base, name):
                return True
    return False


def _without_lock(copied: set[str], manifest: str, locks: tuple[str, ...]) -> bool:
    """Whether the manifest was copied without its lockfile: that is the explicit
    spelling of "unpinned", and no whole-context copy downgrades it."""
    return _named(copied, (manifest,)) and not _named(copied, locks)


def _is_env_prefix(token: str) -> bool:
    """A leading ``NAME=value`` assignment: the command comes after it."""
    name, equals, _value = token.partition("=")
    return equals == "=" and name.isidentifier()


def _segments(args: str) -> list[tuple[int, str]]:
    """The shell commands inside one RUN's arguments, each with its start offset.

    ``&&``, ``||``, ``;`` and ``|`` end a command (each boundary character of its
    own, the empty pieces skipped by the caller); quotes hide the boundaries inside a
    quoted word, so ``sh -c "npm ci && mvn test"`` is one. Newlines inside the
    arguments — a continuation's join, or an exec form's elements — end nothing.
    """
    segments: list[tuple[int, str]] = []
    start = 0
    quote = ""
    index = 0
    while index < len(args):
        char = args[index]
        if quote:
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "\"'":
            quote = char
            index += 1
            continue
        if char in ";|&":
            segments.append((start, args[start:index]))
            index += 1
            start = index
            continue
        index += 1
    segments.append((start, args[start:]))
    return segments


def _tokens(segment: str, offset: int) -> list[tuple[int, str]]:
    """The whitespace-split tokens of ``segment``, each with its offset in the whole."""
    return [(offset + match.start(), match.group()) for match in re.finditer(r"\S+", segment)]


def _is_remote_go(path: str) -> bool:
    """A remote Go import path: its first path element carries a dot, excluding local
    paths ``.``, ``..``, ``./...`` and ``../...``."""
    first = path.partition("/")[0]
    return "." in first and first not in (".", "..")


def _go_exact(version: str) -> bool:
    """An exactly pinned Go version: ``vN.N.N[-pre][+build]``, any pseudo-version, or
    a 7--40 hex commit hash."""
    return bool(
        version
        and (
            _GO_SEMVER.fullmatch(version)
            or _GO_PSEUDO.fullmatch(version)
            or _GO_COMMIT.fullmatch(version)
        )
    )


def _version_after(tokens: list[tuple[int, str]]) -> str | None:
    """The first ``--version``/``-v`` value in ``tokens``, as written."""
    index = 0
    while index < len(tokens):
        token = tokens[index][1]
        bare = token.strip("\"'")
        index += 1
        if bare in ("-v", "--version") and index < len(tokens):
            return tokens[index][1].strip("\"'")
        for flag in ("-v=", "--version="):
            if bare.startswith(flag):
                return bare[len(flag) :].strip("\"'")
    return None
