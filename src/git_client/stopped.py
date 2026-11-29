"""An operation git stopped part-way in a worktree (a conflict, or a commit to edit), as an
object: `StoppedRebase`, `StoppedCherryPick`, `StoppedRevert`, `StoppedMerge` and `StoppedAm`,
whose methods go on with it, abort it or skip past where it stopped, through `continue_`,
`abort` and `skip`, returning what those return. Each is generic over the client it holds: a
`ReadOnlyGit`'s (e.g. from `rebase_in_progress(reader)`) says what's stopped, but only one
holding a `Git` writes (its methods take a `self` holding a `Git`, so a type checker refuses
them on the other, and they raise TypeError there at runtime)."""

from dataclasses import dataclass
from typing import ClassVar

from git_client.client import CLIENT_TIMEOUT, Git, ReadOnlyGit, Timeout, writer
from git_client.history import Signature
from git_client.porcelain import (
    MergeResult,
    RebaseResult,
    SequenceOperation,
    Stdout,
    abort,
    continue_,
    skip,
)


@dataclass(frozen=True)
class _Stopped[C: ReadOnlyGit]:
    """An operation stopped in `git`'s worktree, which goes on with `continue_` or is put back
    with `abort`. Each method is one git, as the function of its name, passing it the method's
    arguments (`committer`, and `author` for a merge's or a revert's commits, being who makes
    those going on makes: git's own identity if None), and returns what that function does: it
    raises ConflictError if git stops again, and a plain GitError if there's no such operation
    in progress. Each method needs `git` to be a `Git` (TypeError otherwise)."""

    git: C
    _operation: ClassVar[SequenceOperation]

    def abort(
        self: _Stopped[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> None:
        """Put back what the operation changed: `abort(git, <operation>, ...)`."""
        abort(
            writer(self.git),
            self._operation,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedRebase[C: ReadOnlyGit](_Stopped[C]):
    """A rebase stopped in `git`'s worktree (`git rebase --continue`, `--abort`, `--skip`)."""

    _operation = "rebase"

    def continue_(
        self: StoppedRebase[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> RebaseResult:
        """Commit what the user resolved and go on: `continue_(git, "rebase", ...)`."""
        return continue_(
            writer(self.git),
            "rebase",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self: StoppedRebase[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> RebaseResult:
        """Drop the commit it stopped at and go on: `skip(git, "rebase", ...)`."""
        return skip(
            writer(self.git),
            "rebase",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedCherryPick[C: ReadOnlyGit](_Stopped[C]):
    """A cherry-pick stopped in `git`'s worktree (`git cherry-pick --continue`, ...)."""

    _operation = "cherry-pick"

    def continue_(
        self: StoppedCherryPick[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Commit what the user resolved and go on: `continue_(git, "cherry-pick", ...)`."""
        return continue_(
            writer(self.git),
            "cherry-pick",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self: StoppedCherryPick[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "cherry-pick", ...)`."""
        return skip(
            writer(self.git),
            "cherry-pick",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedRevert[C: ReadOnlyGit](_Stopped[C]):
    """A revert stopped in `git`'s worktree (`git revert --continue`, ...)."""

    _operation = "revert"

    def continue_(
        self: StoppedRevert[Git],
        *,
        edit: bool = False,
        inherit_output: bool = False,
        stdout: Stdout = None,
        author: Signature | None = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Commit what the user resolved and go on, `edit` opening the editor on the commit
        (with `inherit_output`): `continue_(git, "revert", edit=edit, ...)`."""
        return continue_(
            writer(self.git),
            "revert",
            author=author,
            committer=committer,
            edit=edit,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self: StoppedRevert[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        author: Signature | None = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "revert", ...)`."""
        return skip(
            writer(self.git),
            "revert",
            author=author,
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedMerge[C: ReadOnlyGit](_Stopped[C]):
    """A merge stopped in `git`'s worktree (`git merge --continue`, `--abort`; it has no
    `--skip`)."""

    _operation = "merge"

    def continue_(
        self: StoppedMerge[Git],
        *,
        edit: bool = False,
        inherit_output: bool = False,
        stdout: Stdout = None,
        author: Signature | None = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> MergeResult:
        """Commit what the user resolved, `edit` opening the editor on the commit (with
        `inherit_output`): `continue_(git, "merge", edit=edit, ...)`."""
        return continue_(
            writer(self.git),
            "merge",
            author=author,
            committer=committer,
            edit=edit,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedAm[C: ReadOnlyGit](_Stopped[C]):
    """A `git am` stopped in `git`'s worktree (`git am --continue`, ...)."""

    _operation = "am"

    def continue_(
        self: StoppedAm[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Commit what the user resolved and go on: `continue_(git, "am", ...)`."""
        return continue_(
            writer(self.git),
            "am",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self: StoppedAm[Git],
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "am", ...)`."""
        return skip(
            writer(self.git),
            "am",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )
