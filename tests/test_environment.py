"""The Dockerfile environment (E2): the static lint over the recipe, then the build.

The lint is a pure function over the Dockerfile text: every violation is reported, in
line order, and nothing is built while one stands. The build goes through the fake
docker process runner — no test here talks to a daemon.
"""

from __future__ import annotations

from assay.collect.environment import DockerfileFinding, lint_dockerfile

PIN = "sha256:" + "ca11" * 16  # a digest-pinned base image


def findings(text: str, *, context_has_tests: bool = False) -> tuple[DockerfileFinding, ...]:
    """The lint's verdict on ``text``."""
    return lint_dockerfile(text, context_has_tests=context_has_tests)


# --- the tests rule: no COPY/ADD of tests reaches the agent image -----------------


def test_copying_tests_is_refused_in_every_spelling() -> None:
    cases = [
        ("COPY tests /app\n", "tests", 2),
        ("COPY tests/ /app\n", "tests/", 2),
        ("COPY ./tests/ /app\n", "./tests/", 2),
        ("COPY ./tests/helpers /app\n", "./tests/helpers", 2),
        ("ADD tests/fixtures/small.tar /fixtures\n", "tests/fixtures/small.tar", 2),
        ("COPY --chown=1000:1000 tests /app\n", "tests", 2),
        ("COPY --from=builder tests /out\n", "tests", 2),
        ('COPY ["tests", "/app"]\n', "tests", 2),
        ('ADD ["tests/pkg", "/pkg"]\n', "tests/pkg", 2),
        ("COPY pkg \\\n     tests \\\n     /app\n", "tests", 3),
        ("copy tests /app\n", "tests", 2),
        ("ONBUILD COPY tests /app\n", "tests", 2),
        ("COPY foo/../tests /app\n", "foo/../tests", 2),
        ("COPY tests\n", "tests", 2),
    ]
    for text, token, line in cases:
        found = findings(f"FROM base@{PIN}\n{text}")
        assert [f.rule for f in found] == ["copy_tests"], (text, found)
        assert found[0].line == line, (text, found)
        assert token in found[0].message, (text, found)


def test_only_the_test_sources_are_named_on_a_multi_source_line() -> None:
    found = findings(f"FROM base@{PIN}\nCOPY src/ tests helpers/ /app\n")
    assert [(f.rule, f.line) for f in found] == [("copy_tests", 2)]
    assert "tests" in found[0].message


def test_copying_ordinary_paths_is_allowed() -> None:
    clean = [
        f"FROM base@{PIN}\nCOPY src/ /app\n",
        f"FROM base@{PIN}\nCOPY requirements.txt /app\n",
        f"FROM base@{PIN}\nADD https://example.com/pkg.tar /tmp/pkg.tar\n",
        f"FROM base@{PIN}\nCOPY --chown=1000:1000 src/ /app\n",
        f"FROM base@{PIN}\nCOPY --from=builder /out /app\n",
        f"FROM base@{PIN}\nCOPY /app tests\n",  # tests named as the destination, not a source
        f"FROM base@{PIN}\nCOPY Tests /app\n",  # paths are matched as written, case-sensitively
        f"# syntax=docker/dockerfile:1\nFROM base@{PIN}\n# COPY tests /app\nCOPY src /app\n",
        "",
        "\n\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_copying_the_whole_context_is_refused_only_when_it_holds_tests() -> None:
    recipe = f"FROM base@{PIN}\nCOPY . /app\n"
    assert findings(recipe) == (), recipe
    found = findings(recipe, context_has_tests=True)
    assert [(f.rule, f.line) for f in found] == [("copy_context", 2)]
    assert found[0].message, recipe
    found = findings(f"FROM base@{PIN}\nADD ./ /app\n", context_has_tests=True)
    assert [(f.rule, f.line) for f in found] == [("copy_context", 2)]


# --- the base rule: every FROM pins its image by digest ---------------------------


def test_an_unpinned_base_image_is_refused() -> None:
    cases = [
        ("FROM python:3.11-slim\n", "python:3.11-slim", 1),
        ("FROM python\n", "python", 1),
        ("FROM python:3.11\n", "python:3.11", 1),
        (f"FROM python@sha256:{'AB12' * 16}\n", None, 1),  # the hex is uppercase
        (f"FROM python@sha256:{'ab12' * 8}\n", None, 1),  # half the digest is missing
        ("FROM $BASE_IMAGE\n", "$BASE_IMAGE", 1),  # an ARG-substituted name proves nothing
        ("FROM ${BASE_IMAGE}\n", "${BASE_IMAGE}", 1),
        ("FROM python:3.11-slim AS build\n", "python:3.11-slim", 1),
        ("from python:3.11-slim\n", "python:3.11-slim", 1),
    ]
    for text, token, line in cases:
        found = findings(text)
        assert [f.rule for f in found] == ["unpinned_base"], (text, found)
        assert found[0].line == line, (text, found)
        if token is not None:
            assert token in found[0].message, (text, found)


def test_a_digest_pinned_base_is_allowed_in_every_spelling() -> None:
    clean = [
        f"FROM python@{PIN}\n",
        f"FROM python:3.11@{PIN}\n",  # a tag beside the digest: the digest wins
        f"FROM registry.example.com/acme/python@{PIN}\n",
        f"FROM --platform=linux/amd64 python@{PIN}\n",
        f"from python@{PIN}\n",  # the keyword is matched case-insensitively
        f"FROM python@{PIN} AS build\n",
        "FROM scratch\n",
        f"FROM {PIN}\n",  # a bare digest, no name
    ]
    for text in clean:
        assert findings(text) == (), text


def test_a_reference_to_an_earlier_stage_is_allowed_and_stage_names_are_exact() -> None:
    both = f"FROM python@{PIN} AS builder\nFROM builder AS inner\nCOPY --from=inner /out /app\n"
    assert findings(both) == (), both
    # stage names are matched as written: a case difference is not the stage
    assert [f.rule for f in findings(f"FROM python@{PIN} AS builder\nFROM Builder\n")] == [
        "unpinned_base"
    ]
    # a stage only counts once it has been declared
    assert [f.rule for f in findings("FROM builder\n")] == ["unpinned_base"]


# --- the pip rule: every installed requirement is pinned exactly -------------------


def test_an_unpinned_pip_requirement_is_refused() -> None:
    cases = [
        ("RUN pip install requests\n", "requests", 2),
        ("RUN python -m pip install requests\n", "requests", 2),
        ("RUN python3 -m pip install requests\n", "requests", 2),
        ("RUN pip3 install requests\n", "requests", 2),
        ("RUN pip install --no-cache-dir -U requests\n", "requests", 2),
        ("RUN pip install --upgrade pip\n", "pip", 2),
        ("RUN pip install requests>=2.31\n", "requests>=2.31", 2),
        ("RUN pip install requests~=2.31.0\n", "requests~=2.31.0", 2),
        ("RUN pip install requests==2.*\n", None, 2),  # a wildcard is not an exact pin
        ("RUN pip install git+https://github.com/acme/x\n", None, 2),
        ("RUN pip install https://example.com/x.whl\n", None, 2),
        ("RUN pip install .\n", None, 2),
        ("RUN pip install -e .\n", None, 2),
        ("RUN pip install -r requirements.txt\n", "requirements.txt", 2),
        ("RUN pip install --requirement requirements.txt\n", "requirements.txt", 2),
        ('RUN sh -c "pip install requests"\n', "requests", 2),
        ("RUN apt-get update && pip install requests\n", "requests", 2),
        ("RUN pip install \\\n    requests\n", "requests", 3),
    ]
    for text, token, line in cases:
        found = findings(f"FROM python@{PIN}\n{text}")
        assert [f.rule for f in found] == ["unpinned_pip"], (text, found)
        assert found[0].line == line, (text, found)
        if token is not None:
            assert token in found[0].message, (text, found)


def test_an_exactly_pinned_requirement_and_hash_lockfiles_are_allowed() -> None:
    clean = [
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0\n",
        f"FROM python@{PIN}\nRUN pip install --no-cache-dir requests==2.31.0\n",
        f"FROM python@{PIN}\nRUN pip install 'requests[security]==2.31.0'\n",
        f"FROM python@{PIN}\nRUN pip install requests==2.31.0 --hash=sha256:{PIN[7:]}\n",
        f"FROM python@{PIN}\nRUN python -m pip install a==1.0 b==2.0\n",
        f"FROM python@{PIN}\nRUN pip install --require-hashes -r requirements.txt\n",
        f"FROM python@{PIN}\nRUN pip install -r requirements.txt --require-hashes\n",
        f"FROM python@{PIN}\nRUN apt-get install -y curl\n",
        f"FROM python@{PIN}\nRUN pip --version\n",
        f"FROM python@{PIN}\nRUN pip install --index-url https://pypi.invalid/simple x==1.0\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_every_offender_is_reported_in_order() -> None:
    recipe = (
        f"FROM python@{PIN}\n"
        "COPY tests /app\n"
        "FROM python:3.11-slim\n"
        "RUN pip install a c\n"
        "RUN pip install -e .\n"
        "COPY pkg /app\n"
    )
    found = findings(recipe)
    assert [(f.rule, f.line) for f in found] == [
        ("copy_tests", 2),
        ("unpinned_base", 3),
        ("unpinned_pip", 4),
        ("unpinned_pip", 4),
        ("unpinned_pip", 5),
    ], found
    assert "'a'" in found[2].message and "'c'" not in found[2].message
    assert "'c'" in found[3].message
    assert "-e" in found[4].message or "editable" in found[4].message


