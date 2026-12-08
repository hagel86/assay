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

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from assay.collect.environment import DockerfileFinding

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


def pin_findings(text: str) -> tuple[DockerfileFinding, ...]:
    """Every pin finding in the Dockerfile ``text``, in instruction order; the caller
    merges them with the rest of the lint and sorts by line."""
    raise NotImplementedError
