"""An operation git stopped part-way in a worktree (a conflict, or a commit to edit), as an
object: `StoppedRebase`, `StoppedCherryPick`, `StoppedRevert`, `StoppedMerge` and `StoppedAm`,
whose methods go on with it, abort it or skip past where it stopped, through `continue_`,
`abort` and `skip`, returning what those return."""

from dataclasses import dataclass
from typing import ClassVar

from git_client.client import CLIENT_TIMEOUT, Git, Timeout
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
class _Stopped:
    """An operation stopped in `git`'s worktree, which goes on with `continue_` or is put back
    with `abort`. Each method is one git, as the function of its name, passing it the method's
    arguments (`committer`, and `author` for a merge's or a revert's commits, being who makes
    those going on makes: git's own identity if None), and returns what that function does: it
    raises ConflictError if git stops again, and a plain GitError if there's no such operation
    in progress."""

    git: Git
    _operation: ClassVar[SequenceOperation]

    def abort(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> None:
        """Put back what the operation changed: `abort(git, <operation>, ...)`."""
        abort(
            self.git,
            self._operation,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedRebase(_Stopped):
    """A rebase stopped in `git`'s worktree (`git rebase --continue`, `--abort`, `--skip`)."""

    _operation = "rebase"

    def continue_(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> RebaseResult:
        """Commit what the user resolved and go on: `continue_(git, "rebase", ...)`."""
        return continue_(
            self.git,
            "rebase",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> RebaseResult:
        """Drop the commit it stopped at and go on: `skip(git, "rebase", ...)`."""
        return skip(
            self.git,
            "rebase",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedCherryPick(_Stopped):
    """A cherry-pick stopped in `git`'s worktree (`git cherry-pick --continue`, ...)."""

    _operation = "cherry-pick"

    def continue_(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Commit what the user resolved and go on: `continue_(git, "cherry-pick", ...)`."""
        return continue_(
            self.git,
            "cherry-pick",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "cherry-pick", ...)`."""
        return skip(
            self.git,
            "cherry-pick",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedRevert(_Stopped):
    """A revert stopped in `git`'s worktree (`git revert --continue`, ...)."""

    _operation = "revert"

    def continue_(
        self,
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
            self.git,
            "revert",
            author=author,
            committer=committer,
            edit=edit,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        author: Signature | None = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "revert", ...)`."""
        return skip(
            self.git,
            "revert",
            author=author,
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedMerge(_Stopped):
    """A merge stopped in `git`'s worktree (`git merge --continue`, `--abort`; it has no
    `--skip`)."""

    _operation = "merge"

    def continue_(
        self,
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
            self.git,
            "merge",
            author=author,
            committer=committer,
            edit=edit,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )


@dataclass(frozen=True)
class StoppedAm(_Stopped):
    """A `git am` stopped in `git`'s worktree (`git am --continue`, ...)."""

    _operation = "am"

    def continue_(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Commit what the user resolved and go on: `continue_(git, "am", ...)`."""
        return continue_(
            self.git,
            "am",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )

    def skip(
        self,
        *,
        inherit_output: bool = False,
        stdout: Stdout = None,
        committer: Signature | None = None,
        timeout: Timeout = CLIENT_TIMEOUT,
    ) -> list[str]:
        """Drop the commit it stopped at and go on: `skip(git, "am", ...)`."""
        return skip(
            self.git,
            "am",
            committer=committer,
            inherit_output=inherit_output,
            stdout=stdout,
            timeout=timeout,
        )
