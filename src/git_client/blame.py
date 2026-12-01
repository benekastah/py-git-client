"""Which commit each line of a file came from, by `git blame --porcelain`."""

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from git_client.client import (
    CLIENT_TIMEOUT,
    ReadOnlyGit,
    Timeout,
    check_sequence,
    decode,
    read_output,
)
from git_client.current import check_on_branch
from git_client.errors import GitError
from git_client.performance import record_read
from git_client.revisions import Rev, commit_arg

# The header of a line's entry: its commit, its line in that commit, its line in the file
# blamed, then, for the first line of a group of lines from the same commit, how many.
_LINE = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64}) ([0-9]+) ([0-9]+)(?: ([0-9]+))?")
# What a backslash in a quoted path stands for, but octal (as git's quote_c_style writes them).
_ESCAPES = {b"a": 7, b"b": 8, b"t": 9, b"n": 10, b"v": 11, b"f": 12, b"r": 13, b'"': 34, b"\\": 92}
_OCTAL = re.compile(rb"[0-3][0-7]{2}")


@dataclass(frozen=True)
class BlameRequest:
    """A file to blame: its `path`, from the top of the worktree, in `end`, a revision (`Rev`,
    e.g. a commit id, "main"), or with `start`, in the range `start..end`, where a line older than
    `start` is blamed on `start`'s commit, a boundary. With `reverse` (git's `--reverse`,
    which needs `start`, an ancestor of `end`), each line of the file in `start` is blamed on
    the last commit up to `end` that has it. Commits listed in `ignore_revs_file` (a path
    from the client's directory, as git's `--ignore-revs-file` reads it) are passed over, and
    only those: not `blame.ignoreRevsFile`'s."""

    path: str
    end: Rev
    start: Rev | None = None
    reverse: bool = False
    ignore_revs_file: Path | None = None


@dataclass(frozen=True)
class BlameLine:
    """A line of a blamed file, as `git blame --porcelain` gives it: its number in the file (1
    for the first), the commit it's blamed on, its number and path there, and its content
    (bytes, without its newline, as a file can hold any bytes: git ends a last line that has
    none with one); `boundary` where the commit is the range's start, and the commit before
    it that git looked in, with the path there, where there's one."""

    line: int
    commit: str
    original_line: int
    path: str
    content: bytes
    boundary: bool = False
    previous_commit: str | None = None
    previous_path: str | None = None


@record_read("git")
def blame(
    git: ReadOnlyGit, requests: Sequence[BlameRequest], *, timeout: Timeout = CLIENT_TIMEOUT
) -> list[list[BlameLine]]:
    """Each request's file's lines, in order, each with the commit it's blamed on. git blames
    one file per process, so it's one `git blame --porcelain` for each (within `timeout`),
    after `cdup()`, for the paths from the top. Renames are followed, as git follows them by
    default; moved and copied lines (`-M`, `-C`) aren't looked for. The lines are the file's
    own, through no textconv (a program the repository's config could name).

    Raises ValueError for a request git would read otherwise: a path that is empty or holds a
    NUL, a str revision that isn't only a name (see `Rev`), or `reverse` with no `start`;
    TypeError for a revision that's a path (`TreePath`, `IndexPath`), which names no commit.
    Raises UnknownRevisionError for a revision that names nothing, and GitError for another
    failure (e.g. a path the revision doesn't have)."""
    check_sequence(requests, "blame's requests")
    for request in requests:
        # None of which starts with "-" (an option: blame has no `--end-of-options`), nor is
        # a path: blame walks, so git would read a `..` in one as a range (see commit_arg).
        commit_arg(request.end)
        if request.start is not None:
            commit_arg(request.start)
        # A path goes on git's command line, which can hold no NUL.
        if not request.path or "\0" in request.path:
            raise ValueError(f"not a request git reads as it is: {request!r}")
        if request.reverse and request.start is None:
            raise ValueError(f"reverse needs a start: {request!r}")
    if not requests:
        return []
    check_on_branch(git, requests, timeout=timeout)
    # blame takes a path from the client's directory (not a pathspec).
    cdup = git.cdup(timeout=timeout)
    found: list[list[BlameLine]] = []
    for request in requests:
        # --root, so a root commit isn't a boundary, whatever blame.showRoot says; an empty
        # file first, which drops blame.ignoreRevsFile's; and no textconv, a program the
        # repository's config can name, which blame runs by default.
        args = ["blame", "--porcelain", "--root", "--no-textconv", "--ignore-revs-file="]
        if request.ignore_revs_file is not None:
            args.append(f"--ignore-revs-file={os.fspath(request.ignore_revs_file)}")
        args += ["--reverse"] if request.reverse else []
        args += [] if request.start is None else [f"^{commit_arg(request.start)}"]
        args += [commit_arg(request.end), "--", os.path.join(cdup, request.path)]
        found.append(_Porcelain(tuple(args)).lines(read_output(git, *args, timeout=timeout)))
    return found


@dataclass
class _Porcelain:
    """A reader of `git blame --porcelain`'s output, and the command, for errors."""

    args: tuple[str, ...]

    def lines(self, output: bytes) -> list[BlameLine]:
        """The lines `output` gives: for each, a header (`_LINE`), then, the first time its
        commit comes, that commit's details (and `boundary`), then `previous` and `filename`,
        which come again only for a commit with lines from more than one path; then the
        line, after a tab."""
        rows = output.split(b"\n")
        if rows.pop() != b"":
            self.fail(f"a last line with no newline: {output[-100:]!r}")
        found: list[BlameLine] = []
        # Each commit's path, and the commit and path before it, and whether it's a boundary.
        suspects: dict[str, tuple[str, str | None, str | None]] = {}
        boundaries: set[str] = set()
        left = 0  # the group's lines still to come
        at = 0
        while at < len(rows):
            header = _LINE.fullmatch(rows[at])
            if header is None:
                self.fail(f"no line's header: {rows[at][:100]!r}")
            commit, original, line = decode(header[1]), int(header[2]), int(header[3])
            count = None if header[4] is None else int(header[4])
            if (count is None) != (left > 0) or count == 0 or line != len(found) + 1:
                self.fail(f"a header out of place: {rows[at][:100]!r}")
            left = left if count is None else count
            fields: dict[bytes, bytes] = {}
            at += 1
            while at < len(rows) and not rows[at].startswith(b"\t"):
                key, _, value = rows[at].partition(b" ")
                fields[key] = value
                at += 1
            if at == len(rows):
                self.fail(f"no line after {commit}'s header")
            if b"boundary" in fields:
                boundaries.add(commit)
            if b"filename" in fields:
                suspects[commit] = self.suspect(fields[b"filename"], fields.get(b"previous"))
            if commit not in suspects:
                self.fail(f"no filename for {commit}")
            path, previous_commit, previous_path = suspects[commit]
            content = rows[at][1:]
            found.append(
                BlameLine(
                    line,
                    commit,
                    original,
                    path,
                    content,
                    commit in boundaries,
                    previous_commit,
                    previous_path,
                )
            )
            left -= 1
            at += 1
        if left:
            self.fail(f"{left} lines fewer than its count")
        return found

    def suspect(
        self, filename: bytes, previous: bytes | None
    ) -> tuple[str, str | None, str | None]:
        """A commit's path, and the commit and path before it, from `filename` and
        `previous` ("<commit> <path>")."""
        if previous is None:
            return self.path(filename), None, None
        commit, space, path = previous.partition(b" ")
        if not space or _LINE.fullmatch(commit + b" 1 1") is None:
            self.fail(f"a previous that isn't a commit and a path: {previous[:100]!r}")
        return self.path(filename), decode(commit), self.path(path)

    def path(self, quoted: bytes) -> str:
        """A path git printed, quoted as git quotes one with a byte it must ("\\" and an
        escape, or three octal digits), unquoted."""
        if not quoted.startswith(b'"'):
            return decode(quoted)
        if len(quoted) < 2 or not quoted.endswith(b'"'):
            self.fail(f"a quoted path with no end: {quoted[:100]!r}")
        body = quoted[1:-1]
        path = bytearray()
        at = 0
        while at < len(body):
            byte = body[at : at + 1]
            if byte == b'"':
                self.fail(f"a quote in a quoted path: {quoted[:100]!r}")
            if byte != b"\\":
                path += byte
                at += 1
            elif (escape := body[at + 1 : at + 2]) in _ESCAPES:
                path.append(_ESCAPES[escape])
                at += 2
            elif _OCTAL.fullmatch(body, at + 1, at + 4):
                path.append(int(body[at + 1 : at + 4], 8))
                at += 4
            else:
                self.fail(f"an escape git doesn't make in {quoted[:100]!r}")
        return decode(bytes(path))

    def fail(self, what: str) -> NoReturn:
        raise GitError(self.args, 0, f"blame printed {what}")
