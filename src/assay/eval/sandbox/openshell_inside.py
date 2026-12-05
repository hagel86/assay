"""What runs inside a sandbox for the backend, and what comes back from it (EV19).

The backend sends three scripts in with ``sandbox exec`` and one archive in with ``sandbox
upload``, and reads the sandbox's log back. Each script's first line names it, so that a
double can tell the backend's commands from the agent's, and each says what it has to say one
fact to a line.
"""

from __future__ import annotations

import io
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path

from assay.eval.sandbox.base import EgressDenial, SandboxError, SandboxSpec, check_input_path

# Every command the backend runs in a sandbox for itself starts with this line.
HELPER_MARK = "# assay:"
# What such a command says, one fact to a line.
PLACEHOLDER_LINE = "assay:placeholder="
GROUPS_LINE = "assay:groups="
KILLED_LINE = "assay:killed="
# Where the run keeps what the agent's command wrote.
OUT_FILE = "/tmp/assay-out"
ERR_FILE = "/tmp/assay-err"

# Where each of the three goes in the archive, which is where the Docker backend mounts it,
# without the leading slash: unpacked at the root, each lands there.
WORK = "work"
INPUTS = "assay/in"
HARNESS = "opt/harness"


VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _script(text: str) -> str:
    """A script for ``sh -c``, with its marks and its lines filled in."""
    return (
        text.replace("@MARK@", HELPER_MARK)
        .replace("@PLACEHOLDER@", PLACEHOLDER_LINE)
        .replace("@GROUPS@", GROUPS_LINE)
        .replace("@KILLED@", KILLED_LINE)
        .replace("@OUT@", OUT_FILE)
        .replace("@ERR@", ERR_FILE)
    )


# Arguments: the archive's path and the credential's variable, which is a name (VARIABLE_NAME).
# Unpacks the archive under the root, where each member's name says where it goes, and says
# what the variable holds inside and which process groups are the sandbox's own. ``sh`` in a
# task image is dash: no bashism, so the variable is read through ``eval``. The shell changes
# directory and not ``tar``: given ``-C``, ``tar`` opens the directory it is named, and a
# sandbox's root cannot be opened under the strict policy (the gateway, 5 Dec 2026).
SETTLE = _script(
    """@MARK@settle
cd / && tar -xf "$1" || exit
eval "held=\\${$2}"
printf '@PLACEHOLDER@%s\\n' "$held"
groups_of() {
    for d in /proc/[0-9]*; do
        s=$(cat "$d/stat" 2>/dev/null) || continue
        set -- ${s##*) }
        echo "$3"
    done
}
echo "@GROUPS@$(groups_of | sort -u | tr '\\n' ' ')"
"""
)

# The work tree as an archive on stdout, the directory itself named ".".
TREE = _script(
    """@MARK@tree
tar -cf - -C /work .
"""
)

# Arguments: the process groups to keep. Kills what earlier commands left running: every
# process outside those groups and this command's own, one pid at a time, since a sandbox
# refuses a kill by group.
KILL_LEFT = _script(
    """@MARK@kill-left
keep=" $* "
s=$(cat /proc/$$/stat); set -- ${s##*) }; keep="$keep$3 "
for d in /proc/[0-9]*; do
    p=${d#/proc/}
    s=$(cat "$d/stat" 2>/dev/null) || continue
    set -- ${s##*) }
    case "$keep" in *" $3 "*) ;; *) kill -9 "$p" 2>/dev/null ;; esac
done
echo "@KILLED@"
"""
)


# STUB
RUN = _script("""@MARK@run
""")

# STUB
SAID = _script("""@MARK@said
""")


# A denial as the sandbox logs it: the line's time in seconds, then what was refused. A
# refused name has no port; a policy tag may be there; the reason is there from 0.1.11 on.
_DENIED = re.compile(
    r"^\[(?P<when>\d+(?:\.\d+)?)\] \[sandbox\] \[OCSF \] \[ocsf\] NET:(?:OPEN|REFUSE) \[\w+\]"
    r" DENIED (?:\S+?\(\d+\) -> )?(?P<host>\S+?)(?::(?P<port>\d+))?(?: \[policy:[^\]]*\])?"
    r"(?: \[reason:(?P<reason>[^\]]*)\])?\s*$"
)


def denials_in(log: str) -> tuple[EgressDenial, ...]:
    """The connections the sandbox's log says were denied, in the order it says them."""
    found: list[EgressDenial] = []
    for line in log.splitlines():
        said = _DENIED.match(line)
        if said is not None:
            found.append(
                EgressDenial(
                    time=datetime.fromtimestamp(float(said["when"]), tz=UTC),
                    host=said["host"],
                    port=int(said["port"] or 0),
                    reason=said["reason"] or "",
                )
            )
    return tuple(found)


def pack(archive: Path, spec: SandboxSpec) -> None:
    """Write one archive of what goes into the trial's sandbox.

    The work tree under ``work``, the inputs under ``assay/in`` and the bundle under
    ``opt/harness``, so that unpacked at the root each lands where the Docker backend mounts
    it. The three directories themselves are not members: they are the image's, and a command
    in the sandbox can change neither their mode nor their time, so ``tar`` would fail on
    them. Nothing is written until everything has been checked.
    """
    for what, where in (("the work tree", spec.work_tree), ("the bundle", spec.bundle)):
        if where is not None and not where.is_dir():
            raise SandboxError(f"{what} is not a directory on this host: {where}")
    for name in spec.input_files:
        check_input_path(name)
    with tarfile.open(archive, "w") as tar:
        _add_tree(tar, spec.work_tree, WORK)
        for name, data in sorted(spec.input_files.items()):
            info = tarfile.TarInfo(f"{INPUTS}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if spec.bundle is not None:
            _add_tree(tar, spec.bundle, HARNESS)


def _add_tree(tar: tarfile.TarFile, root: Path, under: str) -> None:
    """A directory's own tree, each path under ``under``, with its mode and its links as they
    are. The root itself is not a member."""
    for path in sorted(root.rglob("*")):
        tar.add(path, arcname=f"{under}/{path.relative_to(root).as_posix()}", recursive=False)
