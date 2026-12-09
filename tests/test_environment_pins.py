"""The pin lint (E2, COLLECTOR 5.4): installs of npm, Go, cargo, Maven, Gradle and .NET.

Each rule of the two tables gets its example: the six error rules refuse a recipe
whose install pins nothing or installs without lockfile evidence, the three warning
rules advise where a pin is there but the command may move it. Lockfile evidence is
judged per stage — a ``FROM <stage>`` inherits the stage it is from, an ``ONBUILD``
starts empty, and ``COPY . .`` copies the whole context, which downgrades the
missing-lockfile refusal to the warning unless an explicit manifest was copied without
its lockfile. The commands are read the way a shell would read them: ``&&``, ``;`` and
``|`` end a command, quotes hide the boundaries inside them, ``sh -c`` scripts are
split into their commands, and leading ``VAR=value`` assignments are skipped. One
refusal and one warning go through the CLI, the way a run reports them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import GitRepo
from test_collect_cli import dockerfile_entry, fake_providers, write_config
from test_collect_pipeline import History, good
from test_environment import PIN, findings

import assay.collect.registry as registry
from assay.cli import main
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
    WARNING,
)
from assay.testing.fake_docker import FakeDocker
from assay.testing.fake_testrunner import FakeTestRunner

# --- the rule ids, as the findings and the docs name them --------------------------


def test_the_rule_ids_are_the_twelve_the_docs_list() -> None:
    assert (UNPINNED_BASE, UNPINNED_PIP, NETWORK_FETCH) == (
        "unpinned_base",
        "unpinned_pip",
        "network_fetch",
    )
    assert (UNPINNED_NPM, UNPINNED_GO, UNPINNED_CARGO) == (
        "unpinned_npm",
        "unpinned_go",
        "unpinned_cargo",
    )
    assert (UNPINNED_MAVEN, UNPINNED_GRADLE, UNPINNED_DOTNET) == (
        "unpinned_maven",
        "unpinned_gradle",
        "unpinned_dotnet",
    )
    assert (UNLOCKED_NPM_INSTALL, UNLOCKED_CARGO_BUILD, UNLOCKED_DOTNET_RESTORE, WARNING) == (
        "unlocked_npm_install",
        "unlocked_cargo_build",
        "unlocked_dotnet_restore",
        "warning",
    )


# --- npm: an install without lockfile evidence, or an unpinned package -------------

NPM_NO_LOCK = "'npm install' installs without a lockfile (npm ci, or copy package-lock.json first)"
NPM_UNLOCKED = "'npm install' may rewrite the lockfile it reads (npm ci does not)"


def test_an_npm_install_without_a_lockfile_in_evidence_is_refused() -> None:
    cases = [
        "RUN npm install\n",
        "RUN npm i\n",
        "RUN npm add\n",
        "RUN npm install --save-dev\n",
        "RUN apt-get update && npm install\n",
        "RUN npm ci | tee log && npm install\n",
    ]
    for cmd in cases:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == NPM_NO_LOCK, (cmd, found)


def test_npm_ci_is_clean_and_a_copied_lockfile_downgrades_to_the_warning() -> None:
    assert findings(f"FROM python@{PIN}\nRUN npm ci\n") == ()
    found = findings(f"FROM python@{PIN}\nCOPY package-lock.json ./\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_npm_install", 3, "warning")
    ], found
    assert found[0].message == NPM_UNLOCKED, found


def test_a_lockfile_counts_as_evidence_in_every_name_but_a_broad_glob() -> None:
    evidence = [
        "COPY npm-shrinkwrap.json ./\n",
        "COPY package*.json ./\n",
        "COPY app/package-lock.json ./\n",
    ]
    for copied in evidence:
        found = findings(f"FROM python@{PIN}\n{copied}\nRUN npm install\n")
        assert [(f.rule, f.severity) for f in found] == [("unlocked_npm_install", "warning")], (
            copied,
            found,
        )
    for broad in ("COPY *.json ./\n", "COPY * ./\n", "COPY *.* ./\n"):
        found = findings(f"FROM python@{PIN}\n{broad}\nRUN npm install\n")
        assert [(f.rule, f.severity) for f in found] == [("unpinned_npm", "error")], (broad, found)


def test_npm_package_arguments_are_held_to_exact_versions() -> None:
    flagged = [
        "RUN npm install typescript\n",
        "RUN npm install -g typescript\n",
        "RUN npm install typescript@next\n",
        "RUN npm install typescript@5.6\n",
        "RUN npm install @scope/pkg\n",
        "RUN npm install typescript@\n",
    ]
    for cmd in flagged:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == "'typescript' is not pinned exactly (name@version)" or (
            found[0].message.endswith("is not pinned exactly (name@version)")
        ), (cmd, found)
    clean = [
        "RUN npm install typescript@5.6.3\n",
        "RUN npm install -g typescript@5.6.3\n",
        "RUN npm install @scope/pkg@1.2.3\n",
        "RUN npm install typescript@v5.6.3\n",
        "RUN npm install typescript@5.6.3-beta.1\n",
        "RUN npm install x@1.2.3-beta.1+build.1\n",
        "RUN npm install --registry https://registry.npmjs.org typescript@5.6.3\n",
        "RUN npm install --prefix /app typescript@5.6.3\n",
        "RUN npm install --cache /tmp/npm typescript@5.6.3\n",
        "RUN npm install -C /app typescript@5.6.3\n",
        "RUN npm install --registry=https://registry.npmjs.org typescript@5.6.3\n",
        "RUN npm install --save-dev typescript@5.6.3\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


def test_an_unpinned_npm_package_is_named_even_beside_a_copied_lockfile() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY package-lock.json ./\nRUN npm install left-pad\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found
    assert "'left-pad'" in found[0].message, found


def test_a_value_flag_with_no_value_left_does_not_crash() -> None:
    found = findings(f"FROM python@{PIN}\nRUN npm install --registry\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found


def test_a_whole_context_copy_downgrades_the_npm_refusal_to_the_warning() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . /app\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_npm_install", 3, "warning")
    ], found
    assert found[0].message == NPM_UNLOCKED, found


def test_a_manifest_copied_whole_without_its_lockfile_keeps_the_npm_refusal() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . /app\nCOPY package.json ./\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 4, "error")], found
    assert found[0].message == NPM_NO_LOCK, found


# --- Go: an upgrade flag, or a remote path that pins nothing ------------------------

GO_NOT_PINNED = "'{}' is not pinned exactly (pkg@vX.Y.Z, or ./cmd/x of the module)"


def test_go_get_with_an_upgrade_flag_is_refused_whatever_the_paths() -> None:
    cases = [
        "RUN go get -u\n",
        "RUN go get -u=patch\n",
        "RUN go get -u ./...\n",
        "RUN go get -u example.com/x@v1.2.3\n",
    ]
    for cmd in cases:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_go", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == GO_NOT_PINNED.format("-u") or found[0].message.startswith(
            "'-u"
        ), (cmd, found)


def test_go_get_reports_the_flag_and_each_unpinned_path_too() -> None:
    found = findings(f"FROM python@{PIN}\nRUN go get -u example.com/x\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unpinned_go", 2, "error"),
        ("unpinned_go", 2, "error"),
    ], found
    assert found[0].message == GO_NOT_PINNED.format("-u"), found
    assert found[1].message == GO_NOT_PINNED.format("example.com/x"), found


def test_a_go_install_of_an_exact_pin_is_clean() -> None:
    clean = [
        "RUN go install example.com/x/cmd@v1.2.3\n",
        "RUN go install example.com/x/cmd@v1.2.3+incompatible\n",
        "RUN go install example.com/x/cmd@v1.2.3-beta.1\n",
        "RUN go install example.com/x/cmd@v0.0.0-20260101000000-abcdefabcdef\n",
        "RUN go install example.com/x/cmd@abcdef1234567\n",
        "RUN CGO_ENABLED=0 go install example.com/x/cmd@v1.2.3\n",
        "RUN go install ./cmd/x\n",
        "RUN go install\n",
        "RUN go get example.com/x@v1.2.3\n",
        "RUN go get -t ./...\n",
        "RUN go build ./...\n",
        "RUN go vet ./...\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


def test_a_go_install_of_a_remote_path_without_an_exact_pin_is_refused() -> None:
    flagged = [
        "RUN go install example.com/x/cmd\n",
        "RUN go get example.com/x\n",
        "RUN go install example.com/x/cmd@latest\n",
        "RUN go install example.com/x/cmd@master\n",
        "RUN go install example.com/x/cmd@v1.2\n",
        "RUN go install example.com/x/cmd@abc123\n",
        "RUN go install example.com/x/cmd@ABCDEF1\n",
        "RUN go install example.com/x/cmd@\n",
    ]
    for cmd in flagged:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_go", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message.startswith("'example.com/x"), (cmd, found)


def test_go_value_flags_are_not_packages() -> None:
    clean = [
        "RUN go install -tags=prod example.com/x/cmd@v1.2.3\n",
        "RUN go install -ldflags '-s -w' example.com/x/cmd@v1.2.3\n",
        "RUN go install -o /out/x example.com/x/cmd@v1.2.3\n",
        "RUN go install -u=patch ./cmd\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


def test_leading_env_assignments_are_skipped() -> None:
    found = findings(f"FROM python@{PIN}\nRUN CGO_ENABLED=0 GOOS=linux go install example.com/x\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_go", 2)], found
    assert found[0].message == GO_NOT_PINNED.format("example.com/x"), found


# --- cargo: an install that pins nothing, a build that may move the lock ------------

CARGO_PINS_NOTHING = "'cargo install' pins nothing (--locked --version X.Y.Z)"


def test_a_cargo_install_without_lock_and_version_pins_nothing() -> None:
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_cargo", 2, "error")], found
    assert found[0].message == CARGO_PINS_NOTHING, found


def test_a_cargo_install_from_a_path_needs_locked() -> None:
    found = findings(f"FROM python@{PIN}\nRUN cargo install --path crates/x\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_cargo", 2, "error")], found
    assert found[0].message == CARGO_PINS_NOTHING, found
    assert findings(f"FROM python@{PIN}\nRUN cargo install --path crates/x --locked\n") == ()


def test_a_cargo_version_is_held_to_an_exact_spelling() -> None:
    clean = [
        "RUN cargo install ripgrep --locked --version 14.1.0\n",
        "RUN cargo install ripgrep --locked --version=14.1.0\n",
        "RUN cargo install ripgrep --locked --vers 14.1.0\n",
        "RUN cargo install ripgrep --locked --version =14.1.0\n",
        "RUN cargo install ripgrep --locked --version 14.1.0-beta.1\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd
    flagged = [
        ("RUN cargo install ripgrep --version 14.1.0\n", CARGO_PINS_NOTHING),
        ("RUN cargo install ripgrep --locked\n", CARGO_PINS_NOTHING),
        (
            "RUN cargo install ripgrep --locked --version ^14.1.0\n",
            "'--version ^14.1.0' is not pinned exactly (X.Y.Z)",
        ),
        (
            "RUN cargo install ripgrep --locked --version ~14\n",
            "'--version ~14' is not pinned exactly (X.Y.Z)",
        ),
        (
            "RUN cargo install ripgrep --locked --version 14.*\n",
            "'--version 14.*' is not pinned exactly (X.Y.Z)",
        ),
        (
            "RUN cargo install ripgrep --locked --version 14.1\n",
            "'--version 14.1' is not pinned exactly (X.Y.Z)",
        ),
        (
            "RUN cargo install ripgrep --locked --version <14.1.0\n",
            "'--version <14.1.0' is not pinned exactly (X.Y.Z)",
        ),
    ]
    for cmd, message in flagged:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_cargo", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == message, (cmd, found)


def test_cargo_build_like_commands_warn_without_locked_or_frozen() -> None:
    for sub in ("build", "run", "test", "fetch", "nextest"):
        found = findings(f"FROM python@{PIN}\nRUN cargo {sub}\n")
        name = f"cargo {sub.split()[0]}"
        assert [(f.rule, f.line, f.severity) for f in found] == [
            ("unlocked_cargo_build", 2, "warning")
        ], (sub, found)
        assert found[0].message == f"'{name}' may change Cargo.lock (--locked keeps it)", (
            sub,
            found,
        )
    clean = [
        "RUN cargo build --locked\n",
        "RUN cargo test --frozen\n",
        "RUN cargo build --release --locked\n",
        "RUN cargo install x --locked --version 1.0.0\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


# --- Maven and Gradle: a build without wrapper or lockfile --------------------------

MAVEN_NO_LOCK = (
    "'mvn' builds without the wrapper or a lockfile"
    " (./mvnw, -o/--offline, or copy lockfile.json first)"
)
GRADLE_NO_LOCK = (
    "'gradle' builds without the wrapper or a lockfile"
    " (./gradlew, --offline, or copy the lockfile first)"
)


def test_a_maven_build_without_wrapper_or_lockfile_is_refused() -> None:
    for cmd in (
        "RUN mvn test\n",
        "RUN mvn -B package\n",
        "RUN mvn clean install\n",
        'RUN ["mvn", "test"]\n',
    ):
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == MAVEN_NO_LOCK, (cmd, found)


def test_maven_with_wrapper_or_lockfile_in_evidence_is_clean() -> None:
    clean = [
        f"FROM python@{PIN}\nCOPY .mvn/wrapper .\nRUN mvn test\n",
        f"FROM python@{PIN}\nCOPY .mvn .\nRUN mvn test\n",
        f"FROM python@{PIN}\nCOPY lockfile.json .\nRUN mvn test\n",
        f"FROM python@{PIN}\nRUN ./mvnw test\n",
        f"FROM python@{PIN}\nRUN mvn -o test\n",
        f"FROM python@{PIN}\nRUN mvn --offline test\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_a_whole_context_copy_downgrades_the_maven_refusal_to_a_warning() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . .\nRUN mvn test\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 3, "warning")], (
        found
    )
    assert found[0].message == MAVEN_NO_LOCK, found


def test_a_pom_copied_whole_without_a_lockfile_keeps_the_maven_refusal() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . .\nCOPY pom.xml .\nRUN mvn test\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 4, "error")], found


def test_a_copy_that_names_no_wrapper_parent_is_no_evidence() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY .mv .\nRUN mvn test\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_maven", "error")], found


def test_a_gradle_build_without_wrapper_or_lockfile_is_refused() -> None:
    for cmd in ("RUN gradle test\n", "RUN gradle --no-daemon test\n", "RUN gradle check\n"):
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_gradle", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == GRADLE_NO_LOCK, (cmd, found)


def test_gradle_with_wrapper_or_lockfile_in_evidence_is_clean() -> None:
    clean = [
        f"FROM python@{PIN}\nCOPY gradle/wrapper .\nRUN gradle test\n",
        f"FROM python@{PIN}\nCOPY gradle .\nRUN gradle test\n",
        f"FROM python@{PIN}\nCOPY gradle/dependency-locks .\nRUN gradle test\n",
        f"FROM python@{PIN}\nCOPY gradle.lockfile .\nRUN gradle test\n",
        f"FROM python@{PIN}\nRUN ./gradlew test\n",
        f"FROM python@{PIN}\nRUN gradle --offline test\n",
    ]
    for text in clean:
        assert findings(text) == (), text


def test_a_whole_context_copy_downgrades_the_gradle_refusal_to_a_warning() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY ./ .\nRUN gradle test\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_gradle", 3, "warning")], (
        found
    )
    assert found[0].message == GRADLE_NO_LOCK, found


def test_a_build_gradle_copied_whole_without_a_lockfile_keeps_the_gradle_refusal() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . .\nCOPY build.gradle ./\nRUN gradle test\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_gradle", 4, "error")], found


# --- .NET: an add or a tool install without an exact version ------------------------


def test_a_dotnet_add_package_without_an_exact_version_is_refused() -> None:
    flagged = [
        "RUN dotnet add package Serilog\n",
        "RUN dotnet add package Serilog --version 8.*\n",
        "RUN dotnet add package Serilog --version *\n",
        "RUN dotnet add package Serilog --version [1.0,2.0)\n",
        "RUN dotnet add package Serilog --version 1.0.0-*\n",
        "RUN dotnet add package Serilog --version 8.0\n",
        "RUN dotnet add src/Payments.csproj package Serilog\n",
    ]
    for cmd in flagged:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], (
            cmd,
            found,
        )
        assert found[0].message == "'Serilog' is not pinned exactly (--version N.N.N)", (cmd, found)
    clean = [
        "RUN dotnet add package Serilog --version 8.0.0\n",
        "RUN dotnet add package Serilog --version=8.0.0\n",
        "RUN dotnet add package Serilog --version [8.0.0]\n",
        "RUN dotnet add package Serilog --version 8.0.0.1\n",
        "RUN dotnet add package Serilog --version 8.0.0-preview.1\n",
        "RUN dotnet add package Serilog -v 8.0.0\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


def test_a_dotnet_tool_install_needs_an_exact_version() -> None:
    found = findings(f"FROM python@{PIN}\nRUN dotnet tool install -g dotnet-format\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'dotnet-format' is not pinned exactly (--version N.N.N)", found
    clean = [
        "RUN dotnet tool install -g dotnet-format --version 9.0.0\n",
        "RUN dotnet tool install --global dotnet-format -v 9.0.0\n",
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd


def test_a_dotnet_restore_warns_only_when_the_lockfile_is_in_evidence() -> None:
    assert findings(f"FROM python@{PIN}\nRUN dotnet restore\n") == ()
    found = findings(f"FROM python@{PIN}\nCOPY src/App/packages.lock.json .\nRUN dotnet restore\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_dotnet_restore", 3, "warning")
    ], found
    assert (
        found[0].message == "'dotnet restore' does not lock what it restores (--locked-mode does)"
    ), found
    for sub in ("build", "test", "publish"):
        found = findings(f"FROM python@{PIN}\nCOPY packages.lock.json .\nRUN dotnet {sub}\n")
        assert [(f.rule, f.severity) for f in found] == [("unlocked_dotnet_restore", "warning")], (
            sub,
            found,
        )
        assert found[0].message == (
            f"'dotnet {sub}' does not lock what it restores (--locked-mode does)"
        ), (sub, found)
    clean = [
        "RUN dotnet restore --locked-mode\n",
        "RUN dotnet build --no-restore\n",
        "RUN dotnet test --no-build\n",
        "RUN dotnet publish -p:RestoreLockedMode=true\n",
    ]
    for cmd in clean:
        text = f"FROM python@{PIN}\nCOPY packages.lock.json .\n{cmd}"
        assert findings(text) == (), cmd


# --- per-stage copy tracking --------------------------------------------------------


def test_a_stage_inherits_the_copies_of_the_stage_it_is_from() -> None:
    text = (
        f"FROM python@{PIN} AS build\n"
        "COPY package-lock.json ./\n"
        "FROM build AS runtime\n"
        "RUN npm install\n"
    )
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_npm_install", 4, "warning")
    ], found


def test_a_stage_from_an_image_starts_without_the_previous_stage_s_copies() -> None:
    text = (
        f"FROM python@{PIN} AS build\n"
        "COPY package-lock.json ./\n"
        f"FROM python@{PIN}\n"
        "RUN npm install\n"
    )
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 4, "error")], found


def test_an_inherited_record_is_not_changed_by_the_stage_that_inherited_it() -> None:
    text = (
        f"FROM python@{PIN} AS b\n"
        "COPY package.json ./\n"
        "FROM b\n"
        "COPY package-lock.json ./\n"
        "FROM b\n"
        "RUN npm install\n"
    )
    found = findings(text)
    assert [(f.rule, f.severity) for f in found] == [("unpinned_npm", "error")], found


def test_an_onbuild_starts_with_an_empty_copy_record_and_leaves_the_stage_untouched() -> None:
    text = f"FROM python@{PIN}\nCOPY package-lock.json ./\nONBUILD RUN npm install\n"
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found
    found = findings(text + "RUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unpinned_npm", 3, "error"),
        ("unlocked_npm_install", 4, "warning"),
    ], found
    text = f"FROM python@{PIN}\nONBUILD COPY package-lock.json ./\nONBUILD RUN npm install\n"
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found


# --- how the commands are read ------------------------------------------------------


def test_a_boundary_inside_quotes_is_not_a_command_boundary() -> None:
    assert findings(f'FROM python@{PIN}\nRUN echo "deps && mvn test"\n') == ()


def test_a_quoted_sh_c_script_is_split_into_its_commands() -> None:
    found = findings(f'FROM python@{PIN}\nRUN sh -c "npm ci && mvn test"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_maven", 2)], found
    found = findings(f'FROM python@{PIN}\nRUN sh -c "npm install"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_deeply_nested_sh_c_scripts_are_bounded_and_still_read() -> None:
    for depth, expected in ((23, "unpinned_npm"), (24, None)):
        script = "npm install"
        for _ in range(depth):
            script = f'sh -c "{script}"'
        found = findings(f"FROM python@{PIN}\nRUN {script}\n")
        rules = [f.rule for f in found]
        if expected is None:
            assert rules == [], (depth, found)
        else:
            assert rules == [expected], (depth, found)


def test_the_exec_form_is_read_as_the_commands_it_runs() -> None:
    found = findings(f'FROM python@{PIN}\nRUN ["mvn", "test"]\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN ["npm", "install"]\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN ["sh", "-c", "mvn test"]\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_maven", 2)], found
    # a newline inside an exec argument is part of the script, not a boundary
    found = findings(f'FROM python@{PIN}\nRUN ["sh", "-c", "npm\\ninstall"]\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found


def test_a_continuation_joins_the_command_across_lines() -> None:
    found = findings(f"FROM python@{PIN}\nRUN npm install \\\n    --save-dev\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f"FROM python@{PIN}\nRUN npm ci; go install \\\n    example.com/x\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_go", 3)], found


def test_commands_between_boundaries_are_read_one_by_one() -> None:
    found = findings(f"FROM python@{PIN}\nRUN npm ci && go get -u || mvn test\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_go", 2), ("unpinned_maven", 2)], found


def test_a_variable_indirected_command_is_not_judged() -> None:
    assert findings(f"FROM python@{PIN}\nRUN $MVN test\n") == ()


# --- the merge with the rest of the lint --------------------------------------------


def test_pin_findings_are_merged_into_the_lint_in_line_order() -> None:
    text = "FROM python:3.11-slim\nRUN npm install\nRUN pip install requests\nRUN go get -u\n"
    found = findings(text)
    assert [(f.rule, f.line) for f in found] == [
        ("unpinned_base", 1),
        ("unpinned_npm", 2),
        ("unpinned_pip", 3),
        ("unpinned_go", 4),
    ], found


def test_findings_on_one_line_keep_the_instruction_s_own_first() -> None:
    text = f"FROM python@{PIN}\nRUN pip install requests && npm install\n"
    found = findings(text)
    assert [(f.rule, f.line) for f in found] == [("unpinned_pip", 2), ("unpinned_npm", 2)], found


# --- quoted and hostile token spellings (the first mutation pass's survivors) -------


def test_quoted_tokens_are_judged_as_the_words_they_spell() -> None:
    """Quoted command words, subcommands, flags, version values and package names
    read as the words they spell: a quoted ``npm install`` without evidence is
    refused, a quoted ``--locked``/``--offline``/``--locked-mode`` keeps its command
    clean, quoted exact versions are exact, and a finding names the package stripped
    of the quotes."""
    found = findings(f'FROM python@{PIN}\nRUN "npm" "install"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN npm install "left-pad"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found
    assert found[0].message == "'left-pad' is not pinned exactly (name@version)", found
    found = findings(f'FROM python@{PIN}\nRUN "go" "get" "-u"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_go", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN "go" "install" "example.com/x"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_go", 2, "error")], found
    assert found[0].message == GO_NOT_PINNED.format("example.com/x"), found
    found = findings(f'FROM python@{PIN}\nRUN "cargo" "install" ripgrep\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_cargo", 2, "error")], found
    clean = [
        'RUN cargo install ripgrep "--locked" --version 14.1.0\n',
        'RUN cargo install ripgrep --version "14.1.0" --frozen\n',
        'RUN cargo install ripgrep --locked --version "14.1.0"\n',
        'RUN cargo install ripgrep --locked --vers="14.1.0"\n',
        'RUN mvn "-o" test\n',
        'RUN gradle "--offline" test\n',
        'RUN "dotnet" add package Serilog --version 8.0.0\n',
        'RUN dotnet add package Serilog "--version" 8.0.0\n',
        'RUN dotnet add package Serilog --version "8.0.0"\n',
        'RUN dotnet add package Serilog -v="8.0.0"\n',
    ]
    for cmd in clean:
        assert findings(f"FROM python@{PIN}\n{cmd}") == (), cmd
    found = findings(
        f'FROM python@{PIN}\nCOPY packages.lock.json .\nRUN dotnet restore "--locked-mode"\n'
    )
    assert [(f.rule, f.severity) for f in found] == [], found
    found = findings(f'FROM python@{PIN}\nRUN dotnet add package Serilog --version "8.0"\n')
    assert [(f.rule, f.severity) for f in found] == [("unpinned_dotnet", "error")], found


def test_quoted_sh_and_bash_scripts_are_split_into_their_commands() -> None:
    """``sh``/``bash`` with a quoted ``-c`` flag, ``bash`` itself, flags before
    ``-c``, a single-quoted script, and a script with a trailing quote all get their
    commands read; a script whose last word ends in a quote spells no subcommand and
    is passed over."""
    found = findings(f'FROM python@{PIN}\nRUN sh "-c" "npm install"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f'FROM python@{PIN}\nRUN bash -c "npm install"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f'FROM python@{PIN}\nRUN sh -e -c "npm install"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f"FROM python@{PIN}\nRUN sh -c 'npm install'\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f"FROM python@{PIN}\nRUN sh -c 'npm ci && mvn test'\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_maven", 2)], found
    found = findings(f'FROM python@{PIN}\nRUN sh -cX "npm install"\n')
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN sh -c : npm install'\n")
    assert found == (), found


def test_a_quoted_script_spanning_a_continuation_names_the_inner_line() -> None:
    """A quoted ``sh -c`` script written across a continuation maps its commands to
    the lines they were written on."""
    found = findings(f'FROM python@{PIN}\nRUN sh -c "npm ci \\\n&& mvn test"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_maven", 3)], found


def test_a_script_first_command_names_its_own_line() -> None:
    found = findings(f'FROM python@{PIN}\nRUN sh -c "mvn test && \\\n    npm ci"\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_maven", 2)], found


def test_a_one_word_script_and_a_bare_sh_c_are_answered() -> None:
    found = findings(f'FROM python@{PIN}\nRUN sh -c "mvn"\n')
    assert [(f.rule, f.severity) for f in found] == [("unpinned_maven", "error")], found
    assert findings("RUN sh -c\n") == (), "RUN sh -c\n"


def test_boundaries_inside_then_after_a_closed_quote_are_both_seen() -> None:
    found = findings(f'FROM python@{PIN}\nRUN echo "done" && npm install\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f'FROM python@{PIN}\nRUN echo "a";npm install\n')
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_a_boundary_in_the_first_character_is_still_a_boundary() -> None:
    found = findings(f"FROM python@{PIN}\nRUN && npm install\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_two_adjacent_boundary_characters_are_two_boundaries() -> None:
    found = findings(f"FROM python@{PIN}\nRUN npm ci;npm install\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_three_leading_env_assignments_are_all_skipped() -> None:
    found = findings(f"FROM python@{PIN}\nRUN A=1 B=2 C=3 npm install\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found
    found = findings(f"FROM python@{PIN}\nRUN A=b=c npm install\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_tokens_that_begin_or_end_with_x_are_judged_as_written() -> None:
    found = findings(f"FROM python@{PIN}\nRUN Xnpm install\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN npm install Xtypescript\n")
    assert found[0].message == "'Xtypescript' is not pinned exactly (name@version)", found
    found = findings(f"FROM python@{PIN}\nRUN Xgo install example.com/x\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN go install Xexample.com/x\n")
    assert found[0].message == GO_NOT_PINNED.format("Xexample.com/x"), found
    found = findings(f"FROM python@{PIN}\nRUN Xcargo install ripgrep\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN Xdotnet add package Serilog --version 8.0.0\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN mvn -oX test\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_maven", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN gradle --offlineX test\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_gradle", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add packageX Serilog\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add package Serilog X--version 8.0.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_dotnet", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add package Serilog -v=X8.0.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_dotnet", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add package Serilog --version X8.0.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_dotnet", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add package Serilog -V=8.0.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_dotnet", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep --locked --version X14.1.0\n")
    assert found[0].message == "'--version X14.1.0' is not pinned exactly (X.Y.Z)", found
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep X--version 14.1.0 --locked\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_cargo", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep --locked --vers=X14.1.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_cargo", "error")], found
    assert (
        findings(f'FROM python@{PIN}\nRUN cargo install ripgrep --locked --version="14.1.0"\n')
        == ()
    )
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep --locked --version=X14.1.0\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_cargo", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN go install -tags=prod example.com/x/cmd\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_go", "error")], found
    found = findings(f"FROM python@{PIN}\nRUN npm Xinstall\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN go Xinstall example.com/x\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN cargo Xinstall ripgrep\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN dotnet Xadd package Serilog\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN dotnet tool Xinstall Foo\n")
    assert found == (), found
    found = findings(f"FROM python@{PIN}\nRUN ;npm install\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_npm", 2)], found


def test_a_quoted_dotnet_command_is_judged_as_the_word_it_spells() -> None:
    found = findings(f'FROM python@{PIN}\nRUN "dotnet" add package Serilog\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'Serilog' is not pinned exactly (--version N.N.N)", found
    found = findings(f'FROM python@{PIN}\nRUN dotnet "add" package Serilog\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN dotnet add package "Serilog"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'Serilog' is not pinned exactly (--version N.N.N)", found


def test_quoted_and_x_led_dotnet_words_are_judged_as_written() -> None:
    found = findings(f'FROM python@{PIN}\nRUN dotnet tool "install" Foo\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN dotnet add "package" Serilog\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    found = findings(f'FROM python@{PIN}\nRUN dotnet tool install "dotnet-format"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'dotnet-format' is not pinned exactly (--version N.N.N)", found
    found = findings(f"FROM python@{PIN}\nRUN dotnet tool install Xdotnet-format\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'Xdotnet-format' is not pinned exactly (--version N.N.N)", found
    found = findings(f"FROM python@{PIN}\nRUN dotnet add package SerilogX\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'SerilogX' is not pinned exactly (--version N.N.N)", found
    found = findings(
        f"FROM python@{PIN}\nCOPY packages.lock.json .\nRUN dotnet restore X--locked-mode\n"
    )
    assert [(f.rule, f.severity) for f in found] == [("unlocked_dotnet_restore", "warning")], found


def test_go_local_paths_in_every_spelling_are_not_judged() -> None:
    assert findings(f"FROM python@{PIN}\nRUN go install .\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN go install ..\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN go install ../sibling\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN go install cmd/vet\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN go install pkg/a.b/c\n") == ()


def test_malformed_version_and_package_spellings_are_refused() -> None:
    """Version-only npm arguments, empty names before ``@``, Go tokens lacking ``@``
    with a dotted first segment, missing-hyphen pseudo-versions, and half-bracketed
    .NET versions are not exact pins."""
    cases = [
        ("RUN npm install 1.2.3\n", "unpinned_npm"),
        ("RUN npm install @1.2.3\n", "unpinned_npm"),
        ("RUN go install v1.2.3\n", "unpinned_go"),
        ("RUN go install example.com/x@v0.0.00.20260101000000-abcdefabcdef\n", "unpinned_go"),
        ("RUN dotnet add package Serilog --version [1.2.3\n", "unpinned_dotnet"),
        ("RUN dotnet add package Serilog --version 1.2.3]\n", "unpinned_dotnet"),
    ]
    for cmd, rule in cases:
        found = findings(f"FROM python@{PIN}\n{cmd}")
        assert [(f.rule, f.line, f.severity) for f in found] == [(rule, 2, "error")], (cmd, found)
    assert (
        findings(
            f"FROM python@{PIN}\n"
            "RUN go install example.com/x@v0.0.0-alpha.0.20260101000000-abcdefabcdef\n"
        )
        == ()
    )


def test_a_whole_context_copy_downgrades_the_gradle_refusal_despite_a_foreign_manifest() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY . .\nCOPY pom.xml .\nRUN gradle test\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_gradle", "warning")], found


# --- the remaining copy-tracking and command-reading edges ---------------------------


def test_a_from_with_a_flag_still_inherits_the_stage() -> None:
    text = (
        f"FROM python@{PIN} AS b\n"
        "COPY package-lock.json ./\n"
        "FROM --platform=linux/amd64 b\n"
        "RUN npm install\n"
    )
    found = findings(text)
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_npm_install", 4, "warning")
    ], found


def test_an_onbuild_continuation_reports_the_inner_line() -> None:
    found = findings(f"FROM python@{PIN}\nONBUILD \\\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found


def test_an_add_putting_the_lockfile_in_evidence_downgrades_to_the_warning() -> None:
    found = findings(f"FROM python@{PIN}\nADD package-lock.json ./\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [
        ("unlocked_npm_install", 3, "warning")
    ], found


def test_copy_spellings_that_name_the_wrapper_directory() -> None:
    assert findings(f"FROM python@{PIN}\nCOPY ./gradle .\nRUN gradle test\n") == ()
    assert findings(f"FROM python@{PIN}\nCOPY gradle/ .\nRUN gradle test\n") == ()
    found = findings(f"FROM python@{PIN}\nCOPY /gradle .\nRUN gradle test\n")
    assert [(f.rule, f.severity) for f in found] == [("unpinned_gradle", "error")], found


def test_a_glob_in_a_directory_puts_the_lockfile_in_evidence() -> None:
    found = findings(f"FROM python@{PIN}\nCOPY app/package*.json ./\nRUN npm install\n")
    assert [(f.rule, f.severity) for f in found] == [("unlocked_npm_install", "warning")], found


def test_a_copy_before_any_from_is_still_tracked() -> None:
    found = findings("COPY a b\nFROM python:3.11-slim\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_base", 2)], found


def test_a_recipe_without_a_from_is_judged_from_a_clean_stage() -> None:
    found = findings("RUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 1, "error")], found


def test_go_consumes_one_value_flag_value_only() -> None:
    found = findings(f"FROM python@{PIN}\nRUN go install -o /out/x example.com/x/cmd\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_go", 2)], found
    found = findings(f"FROM python@{PIN}\nRUN go install ./cmd example.com/x\n")
    assert [(f.rule, f.line) for f in found] == [("unpinned_go", 2)], found


def test_an_inline_cargo_path_or_vers_spelling_is_the_same_flag() -> None:
    assert findings(f"FROM python@{PIN}\nRUN cargo install --path=crates/x --locked\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN cargo install ripgrep --locked --vers=14.1.0\n") == ()
    found = findings(f"FROM python@{PIN}\nRUN cargo install ripgrep --version 14.1.0 --frozen\n")
    assert [(f.rule, f.severity) for f in found] == [], found


def test_dotnet_dispatch_edges_are_answered() -> None:
    assert findings(f"FROM python@{PIN}\nRUN dotnet tool uninstall dotnet-format\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN dotnet tool\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN dotnet tool install -g\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN dotnet add package\n") == ()
    assert findings(f"FROM python@{PIN}\nRUN dotnet add proj package Foo --version 1.2.3\n") == ()
    found = findings(f"FROM python@{PIN}\nRUN dotnet tool install Foo\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found
    assert found[0].message == "'Foo' is not pinned exactly (--version N.N.N)", found


def test_an_inline_npm_value_flag_does_not_eat_the_package() -> None:
    found = findings(
        f"FROM python@{PIN}\nCOPY package-lock.json ./\nRUN npm install --prefix=/app left-pad\n"
    )
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found
    assert found[0].message == "'left-pad' is not pinned exactly (name@version)", found


def test_a_continued_sh_c_script_keeps_its_start_and_token_offsets() -> None:
    """``sh -c`` continued onto the next line maps both a quoted and a bare single-word
    script to the physical line the script sits on, and a run starts scanning at offset 0."""
    found = findings(f'FROM node@{PIN}\nRUN sh -c \\\n    "mvn test"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 3, "error")], found
    found = findings(f"FROM node@{PIN}\nRUN sh -c \\\n    mvn\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 3, "error")], found
    found = findings(f'FROM node@{PIN}\nRUN sh -c "x &&\\\nmvn test"\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_maven", 2, "error")], found


def test_a_trailing_version_flag_with_no_value_is_refused_without_crashing() -> None:
    """A bare ``--version`` at the end of a ``cargo install`` or ``dotnet add package``
    command refuses the install instead of indexing past the end."""
    found = findings(f"FROM node@{PIN}\nRUN cargo install --locked --version\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_cargo", 2, "error")], found
    found = findings(f"FROM node@{PIN}\nRUN dotnet add package Serilog --version\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_dotnet", 2, "error")], found


def test_copy_normalization_and_directory_prefix_globs_are_exact() -> None:
    """Normalization strips only trailing slashes (never trailing letters such as ``X``),
    and a prefix glob carrying a directory segment (``.mvn/wrap*``) puts the wrapper in
    evidence."""
    found = findings(f"FROM node@{PIN}\nCOPY package-lock.jsonX .\nRUN npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 3, "error")], found
    assert findings(f"FROM node@{PIN}\nCOPY .mvn/wrap* .mvn/\nRUN mvn test\n") == ()


def test_ordinary_letters_and_empty_quoted_strings_do_not_swallow_following_commands() -> None:
    """An unquoted ``X`` is not a quote delimiter, and an empty quoted string ``""``
    closes immediately so the following ``&&`` boundary is still read."""
    found = findings(f"FROM node@{PIN}\nRUN echo X && npm install\n")
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found
    found = findings(f'FROM node@{PIN}\nRUN echo "" && npm install\n')
    assert [(f.rule, f.line, f.severity) for f in found] == [("unpinned_npm", 2, "error")], found


# --- one refusal and one warning through the CLI ------------------------------------


def test_an_unpinned_npm_install_refuses_the_source_through_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recipe = f"FROM python@{PIN}\nRUN npm install\n"
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/a", tmp_path, recipe)])
    monkeypatch.setattr(registry, "_BUILD_PROCESS", FakeDocker)
    monkeypatch.setattr(registry, "_RUNNER", lambda: FakeTestRunner(good(1)))

    rc = main(["collect", "--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 1
    assert "sources.a.environment.dockerfile:2: unpinned_npm" in err, err
    assert not (tmp_path / "catalog").exists()


def test_an_unlocked_npm_install_warns_and_the_build_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    git_repo: GitRepo,
) -> None:
    history = History(git_repo)
    history.land(1)
    recipe = f"FROM python@{PIN}\nCOPY package-lock.json ./\nRUN npm install\n"
    config = write_config(tmp_path, [dockerfile_entry("a", "acme/payments-core", tmp_path, recipe)])
    fake_providers(monkeypatch, {"a": history.source})
    fake = FakeDocker()
    monkeypatch.setattr(registry, "_BUILD_PROCESS", lambda: fake)
    runner = FakeTestRunner(good(1))
    monkeypatch.setattr(registry, "_RUNNER", lambda: runner)

    rc = main(["collect", "--config", str(config)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "warning" in captured.err and "unlocked_npm_install" in captured.err, captured.err
    assert "3" in captured.err  # the warning names the RUN line
    assert [call.argv[1] for call in fake.calls] == ["build", "image"], fake.calls
