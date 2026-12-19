"""What runs inside a sandbox for the backend, and what comes back from it (EV19).

The backend sends seven scripts in with ``sandbox exec`` and one archive in with ``sandbox
upload``, and reads the sandbox's log back. Each script's first line names it, so that a
double can tell the backend's commands from the agent's, and each says what it has to say one
fact to a line. ``sh`` in a task image is dash: no script has a bashism.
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
# what the variable holds inside and which process groups are the sandbox's own. The shell
# changes directory and not ``tar``: given ``-C``, ``tar`` opens the directory it is named, and
# a sandbox's root cannot be opened under the strict policy (the gateway, 5 Dec 2026). The
# variable is read through ``eval``, and the settle's own command group is left out of the
# sandbox's: it is gone before anything is killed, and a command that starts processes in a
# loop takes its number again (measured: such a command went through 145,993 process ids in
# seconds and was given the low ones again).
SETTLE = _script(
    """@MARK@settle
cd / && tar -xf "$1" || exit
eval "held=\\${$2}"
printf '@PLACEHOLDER@%s\\n' "$held"
groups_of() {
    for d in /proc/[0-9]*; do
        s=$(cat "$d/stat" 2>/dev/null) || continue
        set -- ${s##*) }
        [ "$3" = "$own" ] && continue
        echo "$3"
    done
}
s=$(cat /proc/$$/stat); set -- ${s##*) }; own=$3
echo "@GROUPS@$(groups_of | sort -u | tr '\\n' ' ')"
"""
)

# Arguments: none. The work tree listed for what it holds, so that a backend can tell what a
# command changed there: what `cksum` says of each file, its checksum and its size; a line for
# each file whose owner may run it; one for each directory; and one for each link, with where it
# points, and for each entry that is neither a file, a link nor a directory. A file's name on
# its line is the one `find` gave and not the one `cksum` wrote, as not every `cksum` writes a
# name as it is: uutils' writes one holding a backslash or a line break behind a leading
# backslash, the backslash doubled. The checksums of a batch of files are given back to that
# batch, one to a file in order; a line fewer than the files, or one more, ends the command, as
# the one missing would pass the next file's checksum on. A link's target is written as its
# bytes in hex, with the line break `readlink` ends it with, since a tab or a line break in the
# target itself would break the line; and a link whose own name holds a tab refuses the whole
# listing, as no line could then say which part is the name. The top-level `.git` is left out,
# as the patch leaves it.
# A file that cannot be read is no line, so the listing fails rather than say less than the
# tree holds. No bashism.
LIST = _script(
    """@MARK@list
where=/work
cd "$where" || exit 1
find . -mindepth 1 -path ./.git -prune -o -type f -exec sh -c \
    'sums=$(cksum "$@") || exit 1
    printf "%s\\n" "$sums" | {
        for p; do
            read -r crc size _ || exit 1
            printf "%s %s %s\\n" "${crc#\\\\}" "$size" "$p"
        done
        read -r _ && exit 1
        exit 0
    }' sh {} + || exit 1
find . -mindepth 1 -path ./.git -prune -o -type d -exec sh -c \
    'for p; do printf "d %s\\n" "$p"; done' sh {} + || exit 1
find . -mindepth 1 -path ./.git -prune -o -type f -perm -100 -exec sh -c \
    'for p; do printf "x %s\\n" "$p"; done' sh {} + || exit 1
find . -mindepth 1 -path ./.git -prune -o ! -type d ! -type f -exec sh -c \
    'for p; do
    if [ -L "$p" ]; then
        printf "l %s\\t%s\\n" "$(readlink "$p" | od -An -v -tx1 | tr -d "[:space:]")" "$p"
    else
        printf "o %s\\n" "$p"
    fi
done' sh {} + || exit 1
"""
)

# Arguments: a holding in the work tree, then paths in it. The work tree as an archive without
# them: each path is moved under the holding, and the archive leaves the holding out. Moved, as
# the tree is gone with the sandbox, and under one name of the archive's own: `tar` matches an
# exclude by its pattern, and a path of the tree could otherwise be named like one left out. A
# path that is no longer there is passed over; one that cannot be moved ends the command, so
# that the tree is not handed back as though it had been deleted. A holding already in the tree
# is none of this command's, and ends it before anything is moved: it would be handed back with
# all under it. Once the archive is written the holding is removed, with all under it: the tree
# is gone with the sandbox, and a copy taken again, holding nothing or holding others, is to
# carry neither. The exclude is the holding's name alone and not the path it was given as:
# a tar may match a pattern against the parts of a member's name, and not against the whole of
# it from the root. The shell changes directory and not `tar`: given `-C`, `tar` opens the
# directory it is named, and a sandbox's root cannot be opened under the strict policy (the
# gateway, 5 Dec 2026). No bashism.
TREE_HELD = _script(
    """@MARK@tree-held
where=/work
hold="$1"
shift
cd "$where" || exit 1
for held in ./.assay-held-*; do
    if [ -e "$held" ] || [ -L "$held" ]; then
        exit 1
    fi
done
mkdir -m 700 "$hold" || exit 1
n=0
for path in "$@"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        n=$((n + 1))
        mv "$path" "$hold/$n" || exit 1
    fi
done
tar -cf - --exclude="${hold#./}" .
code=$?
rm -rf "$hold"
exit $code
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


# Arguments: the most one file of the command's may hold, in blocks of 512 bytes, and the
# command. What the command writes goes into two files, printed once it has ended, with its
# exit code. A child of the command's that went on holding the output stream would keep the
# CLI waiting for it: 30 seconds, and then 74, ``exec output could not be delivered intact``,
# not the command's exit code (the gateway, 5 Dec 2026). The files are removed before they are
# written, so that a child of an earlier command's writes into a file nothing reads. A command
# that outlasts its wait prints nothing: what it wrote first is in the files (``SAID``).
RUN = _script(
    """@MARK@run
ulimit -f "$1"
shift
rm -f @OUT@ @ERR@
"$@" > @OUT@ 2> @ERR@
code=$?
cat @OUT@
cat @ERR@ >&2
exit $code
"""
)

# Arguments: a file the run keeps. What it holds.
SAID = _script(
    """@MARK@said
cat "$1"
"""
)


# A denial as the sandbox logs it: the line's time in seconds, then what was refused. A
# connection has the executable that opened it before it, with its pid; a refused name has
# neither that nor a port; a policy tag may be there; the reason is there from 0.1.11 on.
_DENIED = re.compile(
    r"^\[(?P<when>\d+(?:\.\d+)?)\] \[sandbox\] \[OCSF \] \[ocsf\] NET:(?:OPEN|REFUSE) \[\w+\]"
    r" DENIED (?:(?P<binary>\S+?)\(\d+\) -> )?(?P<host>\S+?)(?::(?P<port>\d+))?"
    r"(?: \[policy:[^\]]*\])?(?: \[reason:(?P<reason>[^\]]*)\])?\s*$"
)


def denials_in(log: str) -> tuple[EgressDenial, ...]:
    """The connections the sandbox's log says were denied, in the order it says them. A line
    in their form whose time is no time a clock keeps is passed over: the sandbox writes none."""
    found: list[EgressDenial] = []
    for line in log.splitlines():
        said = _DENIED.match(line)
        if said is None:
            continue
        try:
            when = datetime.fromtimestamp(float(said["when"]), tz=UTC)
        except (OSError, OverflowError, ValueError):
            continue
        found.append(
            EgressDenial(
                time=when,
                host=said["host"],
                port=int(said["port"] or 0),
                reason=said["reason"] or "",
                binary=said["binary"] or "",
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
