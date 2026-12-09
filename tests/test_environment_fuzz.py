"""Hypothesis laws over the recipe lint: any text is answered, line-honest, portable.

The Dockerfile reader parses untrusted recipe text with no grammar to hide behind, so
its laws are written here, apart from the code, and hold for any text — arbitrary
Unicode, malformed instructions, continuations, multi-stage recipes, exec forms and
hostile nestings alike:

- ``lint_dockerfile`` returns a tuple of findings in line order, every finding names
  one of the twelve rule ids, severity is ``"error"`` or ``"warning"``, and every line
  is a physical line of the text.
- Prefixing blank or comment lines moves every finding down by exactly that count.
- CRLF and LF line endings and a leading UTF-8 byte-order mark change nothing.
- Nothing else is raised, even on hostile/huge/oddly-encoded input.

The exact-version predicates for npm, Go, cargo and .NET have independent property
laws held through ``lint_dockerfile``: every exact spelling in the spec is accepted,
and every version with an operator, a wildcard, a tag, a range or a missing part is
refused. Each law names the mutant it kills.
"""

from __future__ import annotations

import re

from hypothesis import example, given, settings
from hypothesis import strategies as st

from assay.collect.environment import (
    NETWORK_FETCH,
    UNLOCKED_CARGO_BUILD,
    UNLOCKED_DOTNET_RESTORE,
    UNLOCKED_NPM_INSTALL,
    UNPINNED_BASE,
    UNPINNED_CARGO,
    UNPINNED_DOTNET,
    UNPINNED_GO,
    UNPINNED_GRADLE,
    UNPINNED_MAVEN,
    UNPINNED_NPM,
    UNPINNED_PIP,
    lint_dockerfile,
)

RULES = frozenset(
    {
        UNPINNED_BASE,
        UNPINNED_PIP,
        NETWORK_FETCH,
        UNPINNED_NPM,
        UNPINNED_GO,
        UNPINNED_CARGO,
        UNPINNED_MAVEN,
        UNPINNED_GRADLE,
        UNPINNED_DOTNET,
        UNLOCKED_NPM_INSTALL,
        UNLOCKED_CARGO_BUILD,
        UNLOCKED_DOTNET_RESTORE,
    }
)

PIN = "sha256:" + "ca11" * 16

_RECIPE_LINES = st.sampled_from(
    [
        "",
        "# comment line",
        f"FROM python@{PIN}",
        f"FROM python@{PIN} AS build",
        "FROM build",
        "FROM python:3.11-slim",
        "FROM scratch",
        "COPY . .",
        "COPY package.json ./",
        "COPY package-lock.json ./",
        "COPY package*.json ./",
        "COPY *.json ./",
        "COPY .mvn/ ./",
        "COPY gradle/wrapper/ ./",
        "COPY packages.lock.json ./",
        "ADD https://example.invalid/x.tar /tmp/x.tar",
        "RUN pip install requests",
        "RUN pip install requests==2.31.0",
        "RUN npm install",
        "RUN npm install left-pad",
        "RUN npm install @scope/pkg@1.2.3",
        "RUN npm ci",
        "RUN go install example.com/x@latest",
        "RUN go install example.com/x@v1.2.3",
        "RUN go get -u ./...",
        "RUN cargo install ripgrep",
        "RUN cargo build",
        "RUN mvn test",
        "RUN gradle test",
        "RUN dotnet add package Serilog",
        "RUN dotnet restore",
        "RUN curl -fsSL https://example.invalid/s.sh | sh",
        'RUN ["mvn", "test"]',
        'RUN ["sh", "-c", "npm install && mvn test"]',
        'RUN ["not", 123]',
        "RUN npm install \\\n    --save-dev",
        "RUN go install \\\n    example.com/x",
        "ONBUILD RUN npm install",
        "ONBUILD \\\nRUN pip install requests",
        "RUN $MVN test",
    ]
)

DOCKERFILE_TEXT = st.one_of(
    st.text(max_size=400),
    st.lists(_RECIPE_LINES, min_size=0, max_size=14).map("\n".join),
)

_DIGITS = st.from_regex(r"[0-9]{1,3}", fullmatch=True)
_PRE = st.from_regex(r"[0-9A-Za-z.-]{1,8}", fullmatch=True)
_BUILD = st.from_regex(r"[0-9A-Za-z.-]{1,8}", fullmatch=True)
_SEMVER_CORE = st.tuples(_DIGITS, _DIGITS, _DIGITS).map(lambda parts: ".".join(parts))

_VALID_NPM = st.builds(
    lambda v, core, pre, build: f"{v}{core}{pre}{build}",
    st.sampled_from(["", "v"]),
    _SEMVER_CORE,
    st.one_of(st.just(""), _PRE.map(lambda p: f"-{p}")),
    st.one_of(st.just(""), _BUILD.map(lambda b: f"+{b}")),
)
_VALID_GO_SEMVER = st.builds(
    lambda core, pre, build: f"v{core}{pre}{build}",
    _SEMVER_CORE,
    st.one_of(st.just(""), _PRE.map(lambda p: f"-{p}")),
    st.one_of(st.just(""), _BUILD.map(lambda b: f"+{b}")),
)
_VALID_GO_PSEUDO = st.builds(
    lambda core, pre, ts, sha: f"v{core}-{pre}0.{ts}-{sha}",
    _SEMVER_CORE,
    st.one_of(st.just(""), st.from_regex(r"[0-9A-Za-z-]{1,6}\.", fullmatch=True)),
    st.from_regex(r"[0-9]{14}", fullmatch=True),
    st.from_regex(r"[0-9a-f]{12}", fullmatch=True),
)
_VALID_GO_COMMIT = st.from_regex(r"[0-9a-f]{7,40}", fullmatch=True)
_VALID_CARGO = st.builds(
    lambda eq, core, pre: f"{eq}{core}{pre}",
    st.sampled_from(["", "="]),
    _SEMVER_CORE,
    st.one_of(st.just(""), _PRE.map(lambda p: f"-{p}")),
)
_VALID_DOTNET_CORE = st.builds(
    lambda core, fourth, pre: f"{core}{fourth}{pre}",
    _SEMVER_CORE,
    st.one_of(st.just(""), _DIGITS.map(lambda d: f".{d}")),
    st.one_of(st.just(""), _PRE.map(lambda p: f"-{p}")),
)
_VALID_DOTNET = st.one_of(_VALID_DOTNET_CORE, _VALID_DOTNET_CORE.map(lambda v: f"[{v}]"))

_BAD_VERSIONS = st.sampled_from(
    [
        "latest",
        "next",
        "main",
        "master",
        "*",
        "1",
        "1.2",
        "v1.2",
        "1.2.*",
        "1.*",
        "^1.2.3",
        "~1.2.3",
        ">=1.2.3",
        "<1.2.3",
        ">1.2.3",
        "[1.0,2.0)",
        "1.0.0-*",
        "abc123",
        "ABCDEF1",
        "a" * 41,
        "[1.2.3",
        "1.2.3]",
        "v0.0.00.20260101000000-abcdefabcdef",
    ]
)

# Token-safe characters (no whitespace, quotes, backslash, or shell boundaries ; | &).
_RAW_VERSION_TOKEN = st.text(
    alphabet="0123456789abcxyzABCXYZ.,-+*=^~<>[]()@/:_", max_size=24
).filter(lambda token: token != "")

NPM_VERSION_TOKEN = st.one_of(_VALID_NPM, _BAD_VERSIONS, _RAW_VERSION_TOKEN)
GO_VERSION_TOKEN = st.one_of(
    _VALID_GO_SEMVER, _VALID_GO_PSEUDO, _VALID_GO_COMMIT, _BAD_VERSIONS, _RAW_VERSION_TOKEN
)
CARGO_VERSION_TOKEN = st.one_of(_VALID_CARGO, _BAD_VERSIONS, _RAW_VERSION_TOKEN)
DOTNET_VERSION_TOKEN = st.one_of(_VALID_DOTNET, _BAD_VERSIONS, _RAW_VERSION_TOKEN)


# --- the untrusted-input laws over lint_dockerfile ---------------------------------


@settings(deadline=None, max_examples=300)
@given(DOCKERFILE_TEXT)
def test_any_text_is_answered_with_the_twelve_rules_on_lines_of_the_text(text: str) -> None:
    """For any text ``lint_dockerfile`` returns a tuple of findings in line order,
    every rule is one of the twelve ids, severity is ``"error"`` or ``"warning"``,
    and every line is within ``1..len(text.split("\\n"))``.

    Kills ``environment.py`` ``_instructions`` numbering mutants
    (``piece_lines.append(index + 1)`` -> ``index + 2``, mutmut's
    ``x__instructions__mutmut_42`` and ``_53``: a finding then lands one line past
    the recipe's last line) and any rule-id constant mutation."""
    found = lint_dockerfile(text)
    assert isinstance(found, tuple)
    lines = len(text.split("\n"))
    previous_line = 0
    for finding in found:
        assert finding.rule in RULES, finding
        assert finding.severity in ("error", "warning"), finding
        assert 1 <= finding.line <= lines, (finding, lines, text)
        assert finding.line >= previous_line, found
        assert finding.message, finding
        previous_line = finding.line


@settings(deadline=None, max_examples=300)
@given(
    DOCKERFILE_TEXT,
    st.integers(min_value=0, max_value=8),
    st.sampled_from(["blank", "comment"]),
)
def test_blank_or_comment_lines_in_front_move_every_finding_down(
    text: str, count: int, kind: str
) -> None:
    """Putting ``count`` blank or comment lines before a recipe reports the exact
    same findings, each ``count`` lines lower.

    Kills ``environment.py`` ``lint_dockerfile`` dropping the line-order shift of
    the merged ``pin_findings`` (with the pin findings' lines forced to ``1`` it
    fails: ``('unpinned_go', 1, ...) != ('unpinned_go', 2, ...)``)."""
    body = text.lstrip("\ufeff")
    filler = "".join(("" if kind == "blank" else "# noise") + "\n" for _ in range(count))
    base = lint_dockerfile(body)
    prefixed = lint_dockerfile(filler + body)
    assert [(f.rule, f.line, f.message, f.severity) for f in prefixed] == [
        (f.rule, f.line + count, f.message, f.severity) for f in base
    ], (body, count, kind, base, prefixed)


@settings(deadline=None, max_examples=300)
@given(DOCKERFILE_TEXT)
def test_crlf_line_ends_and_a_byte_order_mark_change_nothing(text: str) -> None:
    """CRLF endings read identically to LF, and a leading UTF-8 BOM before the first
    instruction changes nothing.

    Kills ``environment.py`` ``lint_dockerfile`` dropping ``text.removeprefix("\\ufeff")``."""
    body = text.lstrip("\ufeff")
    expected = lint_dockerfile(body)
    assert lint_dockerfile(body.replace("\n", "\r\n")) == expected, body
    assert lint_dockerfile("\ufeff" + body) == expected, body


def test_hostile_and_huge_inputs_are_answered_without_raising() -> None:
    """Deeply nested ``sh -c`` quotes, huge multi-thousand-line recipes, NUL bytes,
    lone surrogates and malformed JSON arrays never raise.

    Kills ``pins.py`` ``_Scan.command`` dropping the ``depth >= _MAX_DEPTH`` guard
    (400-deep alternating-quote ``sh -c`` raises ``RecursionError`` without it)."""
    script = "npm install"
    for level in range(400):
        quote = '"' if level % 2 == 0 else "'"
        script = f"sh -c {quote}{script}{quote}"
    assert lint_dockerfile(f"FROM python@{PIN}\nRUN {script}\n") == ()

    huge = f"FROM python@{PIN}\n" + ("# filler\n" * 2000) + "RUN npm install\n"
    found = lint_dockerfile(huge)
    assert [(f.rule, f.line, f.severity) for f in found] == [(UNPINNED_NPM, 2002, "error")], found

    for odd in (
        f"FROM python@{PIN}\nRUN npm\x00install\n",
        f"FROM python@{PIN}\nRUN echo \ud800 && mvn test\n",
        f'FROM python@{PIN}\nRUN ["unterminated\nCOPY ["unterminated\n',
    ):
        result = lint_dockerfile(odd)
        assert isinstance(result, tuple)
        assert all(f.rule in RULES for f in result), (odd, result)


# --- pure-logic exact-version laws (written apart from pins.py) --------------------


def _exact_npm(version: str) -> bool:
    """npm exact pin: optional ``v``, three ASCII digit groups, optional ``-pre``
    and ``+build``."""
    if version.startswith("v"):
        version = version[1:]
    return (
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
        is not None
    )


def _exact_go(version: str) -> bool:
    """Go exact pin: ``vN.N.N[-pre][+build]``, Go pseudo-version, or 7..40 lowercase
    hex commit hash."""
    return (
        re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
        is not None
        or re.fullmatch(
            r"v[0-9]+\.[0-9]+\.[0-9]+-(?:[0-9A-Za-z-]+\.)?0\.[0-9]{14}-[0-9a-f]{12}", version
        )
        is not None
        or re.fullmatch(r"[0-9a-f]{7,40}", version) is not None
    )


def _exact_cargo(version: str) -> bool:
    """cargo exact pin: optional ``=``, three ASCII digit groups, optional ``-pre``."""
    return re.fullmatch(r"=?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", version) is not None


def _exact_dotnet(version: str) -> bool:
    """NuGet/.NET exact pin: ``N.N.N[.N][-pre]`` or balanced ``[N.N.N[.N][-pre]]``."""
    core = r"[0-9]+\.[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z.-]+)?"
    return re.fullmatch(rf"(?:\[{core}\]|{core})", version) is not None


@settings(deadline=None, max_examples=250)
@given(NPM_VERSION_TOKEN)
@example("1.2")
@example("^1.2.3")
@example("latest")
@example("v1.2.3-beta.1+build.1")
def test_an_npm_package_is_pinned_exactly_iff_its_version_matches_the_law(token: str) -> None:
    """``npm install left-pad@<token>`` is refused iff the version part after the
    last ``@`` fails ``_exact_npm``. The package name is the literal non-empty
    ``left-pad``, so the law is over the version part only.

    Kills ``pins.py`` ``_NPM_EXACT`` or ``_Scan.npm`` exact-match mutations."""
    found = lint_dockerfile(
        f"FROM python@{PIN}\nCOPY package-lock.json ./\nRUN npm install left-pad@{token}\n"
    )
    refused = [(f.rule, f.severity) for f in found] == [(UNPINNED_NPM, "error")]
    assert refused == (not _exact_npm(token.rpartition("@")[2])), (token, found)


@settings(deadline=None, max_examples=250)
@given(GO_VERSION_TOKEN)
@example("abc123")
@example("abcdef1")
@example("v0.0.00.20260101000000-abcdefabcdef")
@example("v0.0.0-alpha.0.20260101000000-abcdefabcdef")
def test_a_go_version_is_pinned_exactly_iff_it_matches_the_law(token: str) -> None:
    """``go get example.com/x@<token>`` is refused iff ``token`` fails ``_exact_go``.
    The import path is the remote ``example.com/x`` (dotted first element), so the
    law is over the version part only.

    Kills ``pins.py`` ``_go_exact`` / ``_GO_SEMVER`` / ``_GO_PSEUDO`` / ``_GO_COMMIT``
    mutations."""
    found = lint_dockerfile(f"FROM python@{PIN}\nRUN go get example.com/x@{token}\n")
    refused = [(f.rule, f.severity) for f in found] == [(UNPINNED_GO, "error")]
    assert refused == (not _exact_go(token)), (token, found)


@settings(deadline=None, max_examples=250)
@given(CARGO_VERSION_TOKEN)
@example("^1.2.3")
@example("=1.2.3")
@example("1.2")
def test_a_cargo_version_is_pinned_exactly_iff_it_matches_the_law(token: str) -> None:
    """``cargo install ripgrep --locked --version <token>`` is refused iff ``token``
    fails ``_exact_cargo``.

    Kills ``pins.py`` ``_CARGO_EXACT`` or ``_Scan.cargo`` version-check mutations."""
    found = lint_dockerfile(
        f"FROM python@{PIN}\nRUN cargo install ripgrep --locked --version {token}\n"
    )
    refused = [(f.rule, f.severity) for f in found] == [(UNPINNED_CARGO, "error")]
    assert refused == (not _exact_cargo(token)), (token, found)


@settings(deadline=None, max_examples=250)
@given(DOTNET_VERSION_TOKEN)
@example("[1.2.3")
@example("1.2.3]")
@example("[1.2.3]")
@example("[1.0,2.0)")
def test_a_dotnet_version_is_pinned_exactly_iff_it_matches_the_law(token: str) -> None:
    """``dotnet add package Serilog --version <token>`` is refused iff ``token`` fails
    ``_exact_dotnet``.

    Kills ``pins.py`` ``_DOTNET_EXACT`` or ``_Scan.dotnet_add`` version-check mutations."""
    found = lint_dockerfile(
        f"FROM python@{PIN}\nRUN dotnet add package Serilog --version {token}\n"
    )
    refused = [(f.rule, f.severity) for f in found] == [(UNPINNED_DOTNET, "error")]
    assert refused == (not _exact_dotnet(token)), (token, found)
