"""Packing: `pack_refs`, `repack` and `verify_pack`, a git command each."""

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from git_client.client import (
    CLIENT_TIMEOUT,
    Git,
    ReadOnlyGit,
    Timeout,
    check_sequence,
    decode,
    git_process,
    read_output,
    stdout_of,
)
from git_client.errors import GitError


def pack_refs(git: Git, *, all: bool = False, timeout: Timeout = CLIENT_TIMEOUT) -> None:
    """Pack the repository's refs into `packed-refs`, with one `git pack-refs`: tags and refs
    already packed, or with `all`, every ref (`--all`). Raises GitError if git fails."""
    args = ["pack-refs", *(["--all"] if all else [])]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


def repack(
    git: Git, *, all: bool = False, delete: bool = False, timeout: Timeout = CLIENT_TIMEOUT
) -> None:
    """Pack the repository's loose objects, with one `git repack -q`; with `all`, everything
    into one pack (`-a`), and with `delete`, the packs and loose objects that made redundant
    removed (`-d`). Raises GitError if git fails."""
    args = ["repack", "-q", *(["-a"] if all else []), *(["-d"] if delete else [])]
    stdout_of(args, git_process(git, *args, capture_output=True, timeout=timeout))


@dataclass(frozen=True)
class PackedObject:
    """An object in a pack, as `git verify-pack -v` lists it: its id, type, size, size in the
    pack and offset there; and for a delta, how deep its chain is and the object it's a delta
    against."""

    id: str
    type: str
    size: int
    packed_size: int
    offset: int
    depth: int | None = None
    base: str | None = None


_OBJECT = re.compile(r"([0-9a-f]{40,64}) (\w+) +(\d+) (\d+) (\d+)(?: (\d+) ([0-9a-f]{40,64}))?")


def verify_pack(
    git: ReadOnlyGit,
    indexes: Sequence[str | os.PathLike[str]],
    *,
    timeout: Timeout = CLIENT_TIMEOUT,
) -> list[list[PackedObject]]:
    """The objects each pack holds, given its index (a `.idx` file), in order, from one `git
    verify-pack -v` for all, which checks each too; none for no indexes. Raises GitError if git
    finds a pack broken, or prints a line it doesn't document."""
    check_sequence(indexes, "verify_pack's indexes")
    if not indexes:
        return []
    # A path starting with "-" from "./": after "--", verify-pack takes it as a path, but
    # passes it on to `git index-pack` with none, which would read it as an option. (pathlib
    # would drop the "./".)
    paths = [os.fspath(index) for index in indexes]
    paths = [os.path.join(os.curdir, path) if path.startswith("-") else path for path in paths]
    args = ["verify-pack", "-v", "--", *paths]
    found: list[list[PackedObject]] = [[]]
    for line in decode(read_output(git, *args, timeout=timeout)).split("\n"):
        if match := _OBJECT.fullmatch(line):
            oid, kind, size, packed, offset, depth, base = match.groups()
            found[-1].append(
                PackedObject(oid, kind, int(size), int(packed), int(offset),
                             None if depth is None else int(depth), base)
            )  # fmt: skip
        elif line.endswith(": ok") and Path(line.removesuffix(": ok")).suffix == ".pack":
            found.append([])
        elif line and not line.startswith(("non delta:", "chain length")):
            raise GitError(args, 0, "", message=f"verify-pack printed {line!r}")
    found.pop()  # after the last pack's "ok"
    if len(found) != len(indexes):
        raise GitError(args, 0, "", message=f"verify-pack checked {len(found)} packs")
    return found
